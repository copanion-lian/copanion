"""Verification tests for the hybrid completion-validation system.

Covers:
  * SkillMetadata + parse_skill_md round-trip with completion_criteria.
  * SkillExecutor.get_completion_criteria() resolves master + sub-skill.
  * Reviewer criteria reference the ordinary read_file tool.
  * The shrunk validate_completion.py kernels behave correctly:
      - HARD BLOCK when required deliverables are missing.
      - Pass when minimal required files exist.
"""

from __future__ import annotations

import hashlib
import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from copanion.core.agent import Agent
from copanion.core.completion.providers import SkillValidationPolicyProvider
from copanion.core.policy import PolicyContext
from copanion.skills.executor import SkillExecutor
from copanion.skills.loader import (
    Skill,
    SkillMetadata,
    SkillStep,
    parse_skill_md,
)
from copanion.skills.registry import SkillRegistry
from copanion.tools.skill_tools import ActivateSkillTool, DeactivateSkillTool

# ─────────────────────────────────────────────────────────────────────
# Loader: completion_criteria roundtrip
# ─────────────────────────────────────────────────────────────────────


def test_parse_skill_md_extracts_completion_criteria():
    content = """---
name: my-skill
description: a test
on_complete: validate_completion.py
completion_criteria: completion_criteria.md
---

# Body
"""
    metadata, instructions = parse_skill_md(content)
    assert metadata.completion_criteria == "completion_criteria.md"
    assert metadata.on_complete == "validate_completion.py"
    assert "Body" in instructions


def test_parse_skill_md_completion_criteria_optional():
    content = """---
name: my-skill
description: a test
---

Body
"""
    metadata, _ = parse_skill_md(content)
    assert metadata.completion_criteria is None


def test_parse_skill_md_extracts_copanion_extension_metadata():
    content = """---
name: my-skill
description: a test
metadata:
  parent_skill: workflow
  completion_criteria: completion_criteria.md
  completion_evidence:
    - output.json
---

Body
"""
    metadata, _ = parse_skill_md(content)
    assert metadata.parent_skill == "workflow"
    assert metadata.completion_criteria == "completion_criteria.md"
    assert metadata.completion_evidence == ["output.json"]


def test_skill_metadata_to_dict_includes_completion_criteria():
    md = SkillMetadata(
        name="x", description="y", completion_criteria="criteria.md",
        on_terminal="terminal.py",
    )
    d = md.to_dict()
    assert d["completion_criteria"] == "criteria.md"
    assert d["on_terminal"] == "terminal.py"


# ─────────────────────────────────────────────────────────────────────
# Real skills declare completion_criteria + the file exists & non-empty
# ─────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("skill_name", ["auto-research"])
def test_builtin_skills_declare_completion_criteria(skill_name):
    skills_dir = Path(__file__).resolve().parent.parent / "skills"
    skill_dir = skills_dir / skill_name
    assert skill_dir.is_dir(), f"{skill_dir} not found"
    md_text = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
    metadata, _ = parse_skill_md(md_text)
    assert metadata.completion_criteria, (
        f"{skill_name} SKILL.md is missing completion_criteria frontmatter"
    )
    criteria_path = skill_dir / metadata.completion_criteria
    assert criteria_path.is_file(), f"{criteria_path} does not exist"
    text = criteria_path.read_text(encoding="utf-8")
    assert len(text) > 500, (
        f"{criteria_path} is suspiciously small ({len(text)} bytes)"
    )
    # Sanity: the criteria should mention the read tool.
    assert "read_file" in text, (
        f"{criteria_path} does not reference the read_file tool"
    )


# ─────────────────────────────────────────────────────────────────────
# Executor: get_completion_criteria with master + sub-skill fallback
# ─────────────────────────────────────────────────────────────────────


def _build_skill(
    path: Path,
    name: str,
    completion_criteria: str | None = None,
    on_complete: str | None = None,
) -> Skill:
    return Skill(
        path=path,
        metadata=SkillMetadata(
            name=name,
            description=f"{name} desc",
            completion_criteria=completion_criteria,
            on_complete=on_complete,
        ),
        instructions=f"# {name}",
    )


def test_get_completion_criteria_returns_master_content(tmp_path):
    master = _build_skill(tmp_path, "master", "criteria.md")
    (tmp_path / "criteria.md").write_text("MASTER CRITERIA TEXT")

    registry = SkillRegistry()
    registry.register(master)
    executor = SkillExecutor(
        agent=MagicMock(), registry=registry
    )
    executor._active_skill = master
    out = executor.get_completion_criteria()
    assert out == "MASTER CRITERIA TEXT"


def test_get_completion_criteria_subskill_inherits_from_master(tmp_path):
    master = _build_skill(tmp_path, "master", "criteria.md")
    (tmp_path / "criteria.md").write_text("MASTER CRITERIA")
    # Sub-skill shares the master's path (matches registry convention).
    sub = _build_skill(tmp_path, "01-stage", completion_criteria=None)

    registry = SkillRegistry()
    registry.register(master)
    registry.register(sub)
    executor = SkillExecutor(agent=MagicMock(), registry=registry)
    executor._active_skill = sub
    out = executor.get_completion_criteria()
    assert out == "MASTER CRITERIA"


def test_get_completion_criteria_returns_none_when_unset(tmp_path):
    master = _build_skill(tmp_path, "master", completion_criteria=None)
    registry = SkillRegistry()
    registry.register(master)
    executor = SkillExecutor(agent=MagicMock(), registry=registry)
    executor._active_skill = master
    assert executor.get_completion_criteria() is None


def test_get_completion_criteria_returns_none_when_file_missing(tmp_path):
    master = _build_skill(tmp_path, "master", "missing.md")
    registry = SkillRegistry()
    registry.register(master)
    executor = SkillExecutor(agent=MagicMock(), registry=registry)
    executor._active_skill = master
    assert executor.get_completion_criteria() is None


def test_get_completion_criteria_uses_master_after_stage_deactivation(tmp_path):
    master = _build_skill(tmp_path, "master", "criteria.md")
    (tmp_path / "criteria.md").write_text("MASTER FINAL CRITERIA")
    stage = _build_skill(tmp_path, "13-final", completion_criteria=None)

    registry = SkillRegistry()
    registry.register(master)
    registry.register(stage)
    executor = SkillExecutor(agent=MagicMock(), registry=registry)
    executor._active_skill = None
    executor._activated_stages.add("13-final")
    executor._last_skill_path = tmp_path
    executor._last_master_skill_path = tmp_path

    assert executor.get_completion_criteria() == "MASTER FINAL CRITERIA"


def test_validate_completion_runs_master_after_staged_skill_deactivation(tmp_path, monkeypatch):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    validator = scripts / "validate_completion.py"
    validator.write_text(
        "import sys\n"
        "print(f\"stage={sys.argv[2]!r};visited={sys.argv[3]}\")\n"
        "raise SystemExit(1)\n",
        encoding="utf-8",
    )

    master = _build_skill(tmp_path, "master", on_complete="validate_completion.py")
    stage = _build_skill(tmp_path, "13-final", on_complete=None)
    registry = SkillRegistry()
    registry.register(master)
    registry.register(stage)
    executor = SkillExecutor(agent=MagicMock(), registry=registry)
    executor._activated_stages.add("13-final")
    executor._last_skill_path = tmp_path
    executor._last_master_skill_path = tmp_path
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))

    msg = executor.validate_completion()

    assert msg is not None
    assert "stage=''" in msg
    assert "visited=13-final" in msg


def test_whole_workflow_validator_skips_until_critical_stages_visited(
    tmp_path,
    monkeypatch,
):
    skill_dir = tmp_path / "workflow"
    scripts = skill_dir / "scripts"
    scripts.mkdir(parents=True)
    calls_file = tmp_path / "validator_calls.txt"
    (scripts / "validate_completion.py").write_text(
        "from pathlib import Path\n"
        "import sys\n"
        f"calls = Path({str(calls_file)!r})\n"
        "calls.write_text((calls.read_text() if calls.exists() else '') + sys.argv[2] + '\\n')\n"
        "print('HARD BLOCK: final contract unmet')\n"
        "raise SystemExit(1)\n",
        encoding="utf-8",
    )

    master = Skill(
        path=skill_dir,
        metadata=SkillMetadata(
            name="workflow",
            description="workflow",
            kind="orchestrator",
            on_complete="validate_completion.py",
            steps=[
                SkillStep(skill="draft"),
                SkillStep(skill="review"),
            ],
        ),
        instructions="# workflow",
    )
    draft = Skill(
        path=tmp_path / "draft",
        metadata=SkillMetadata(
            name="draft",
            description="draft",
            parent_skill="workflow",
        ),
        instructions="# draft",
    )
    review = Skill(
        path=tmp_path / "review",
        metadata=SkillMetadata(
            name="review",
            description="review",
            parent_skill="workflow",
        ),
        instructions="# review",
    )
    other_master = Skill(
        path=tmp_path / "other-workflow",
        metadata=SkillMetadata(
            name="other-workflow",
            description="other workflow",
            kind="orchestrator",
            steps=[
                SkillStep(skill="other-step"),
            ],
        ),
        instructions="# other workflow",
    )
    registry = SkillRegistry()
    for skill in (master, draft, review, other_master):
        registry.register(skill)
    executor = SkillExecutor(agent=MagicMock(), registry=registry)
    executor._start_orchestrator_workflow(master)
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))

    assert not executor._should_skip_whole_workflow_validation(
        other_master,
        "other-workflow",
    )

    executor._active_skill = master
    assert executor.validate_completion() is None
    assert not calls_file.exists()

    executor._active_skill = None
    executor._activated_stages.add("draft")
    executor.complete_workflow_step("draft")
    executor._last_master_skill_path = skill_dir
    assert executor.validate_completion() is None
    assert not calls_file.exists()

    executor._activated_stages.add("review")
    executor.complete_workflow_step("review")
    msg = executor.validate_completion()
    assert msg is not None
    assert "final contract unmet" in msg
    assert calls_file.read_text(encoding="utf-8").strip() == ""


def test_completion_validation_is_not_run_when_reflection_is_disabled(tmp_path):
    skill_dir = tmp_path / "skill"
    scripts = skill_dir / "scripts"
    scripts.mkdir(parents=True)
    marker = tmp_path / "validator-ran"
    (scripts / "validate.py").write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('ran')\n",
        encoding="utf-8",
    )
    skill = Skill(
        path=skill_dir,
        metadata=SkillMetadata(
            name="skill",
            description="skill",
            on_complete="validate.py",
        ),
        instructions="# skill",
    )
    registry = SkillRegistry()
    registry.register(skill)
    agent = MagicMock()
    agent._completion_controller.reflection_disabled = True
    executor = SkillExecutor(agent=agent, registry=registry)
    executor._active_skill = skill

    assert executor.validate_completion(reason="task_completion") is None
    assert not marker.exists()


def test_agent_binds_unowned_executor_for_disabled_validation(tmp_path):
    skill_dir = tmp_path / "skill"
    scripts = skill_dir / "scripts"
    scripts.mkdir(parents=True)
    marker = tmp_path / "validator-ran"
    (scripts / "validate.py").write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('ran')\n",
        encoding="utf-8",
    )
    skill = Skill(
        path=skill_dir,
        metadata=SkillMetadata(
            name="skill",
            description="skill",
            on_complete="validate.py",
        ),
        instructions="# skill",
    )
    registry = SkillRegistry()
    registry.register(skill)
    executor = SkillExecutor(agent=None, registry=registry)

    agent = Agent(MagicMock(), tools=[], skill_executor=executor)
    agent._completion_controller.set_reflection_disabled(True)
    executor._active_skill = skill

    assert executor.agent is agent
    assert executor.validate_completion(reason="task_completion") is None
    assert not marker.exists()


def test_agent_rebinds_executor_from_stale_owner(tmp_path):
    executor = SkillExecutor(agent=SimpleNamespace(), registry=SkillRegistry())

    agent = Agent(MagicMock(), tools=[], skill_executor=executor)

    assert executor.agent is agent


def test_validate_completion_reuses_cached_result_after_validator_side_effects(
    tmp_path,
    monkeypatch,
):
    skill_dir = tmp_path / "skill"
    scripts = skill_dir / "scripts"
    scripts.mkdir(parents=True)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "artifact.md").write_text("ready", encoding="utf-8")
    counter = tmp_path / "validator_count.txt"

    (scripts / "validate_completion.py").write_text(
        "from pathlib import Path\n"
        "import os\n"
        f"counter = Path({str(counter)!r})\n"
        "count = int(counter.read_text() or '0') if counter.exists() else 0\n"
        "counter.write_text(str(count + 1))\n"
        "workspace = Path(os.environ['_COPANION_VALIDATOR_WORKSPACE'])\n"
        "# Validators may write reports as a side effect; immediate rechecks\n"
        "# should reuse that after-state unless the agent changes artifacts.\n"
        "(workspace / 'validator_report.md').write_text('ok')\n"
        "print('ok')\n",
        encoding="utf-8",
    )

    skill = _build_skill(
        skill_dir,
        "cached-skill",
        on_complete="validate_completion.py",
    )
    registry = SkillRegistry()
    registry.register(skill)
    executor = SkillExecutor(agent=MagicMock(), registry=registry)
    executor._active_skill = skill
    executor.bind_workspace_scope(str(workspace))
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))

    assert executor.validate_completion() is None
    assert executor.validate_completion() is None
    assert counter.read_text(encoding="utf-8") == "1"

    (workspace / "artifact.md").write_text(
        "ready after agent edit",
        encoding="utf-8",
    )
    assert executor.validate_completion() is None
    assert counter.read_text(encoding="utf-8") == "2"


def test_validate_completion_does_not_cache_failures(tmp_path, monkeypatch):
    skill_dir = tmp_path / "skill"
    scripts = skill_dir / "scripts"
    scripts.mkdir(parents=True)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    counter = tmp_path / "validator_count.txt"

    (scripts / "validate_completion.py").write_text(
        "from pathlib import Path\n"
        f"counter = Path({str(counter)!r})\n"
        "count = int(counter.read_text() or '0') if counter.exists() else 0\n"
        "counter.write_text(str(count + 1))\n"
        "print('HARD BLOCK: required artifact is missing')\n"
        "raise SystemExit(1)\n",
        encoding="utf-8",
    )

    skill = _build_skill(
        skill_dir,
        "failing-skill",
        on_complete="validate_completion.py",
    )
    registry = SkillRegistry()
    registry.register(skill)
    executor = SkillExecutor(agent=MagicMock(), registry=registry)
    executor._active_skill = skill
    executor.bind_workspace_scope(str(workspace))
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))

    assert "HARD BLOCK" in (executor.validate_completion() or "")
    assert "HARD BLOCK" in (executor.validate_completion() or "")
    assert counter.read_text(encoding="utf-8") == "2"


def test_validation_generation_invalidates_cached_pass(tmp_path, monkeypatch):
    skill_dir = tmp_path / "skill"
    scripts = skill_dir / "scripts"
    scripts.mkdir(parents=True)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    counter = tmp_path / "validator_count.txt"

    (scripts / "validate_completion.py").write_text(
        "from pathlib import Path\n"
        f"counter = Path({str(counter)!r})\n"
        "count = int(counter.read_text() or '0') if counter.exists() else 0\n"
        "counter.write_text(str(count + 1))\n"
        "print('ok')\n",
        encoding="utf-8",
    )

    skill = _build_skill(
        skill_dir,
        "cached-skill",
        on_complete="validate_completion.py",
    )
    registry = SkillRegistry()
    registry.register(skill)
    executor = SkillExecutor(agent=MagicMock(), registry=registry)
    executor._active_skill = skill
    executor.bind_workspace_scope(str(workspace))
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))

    assert executor.validate_completion() is None
    assert executor.validate_completion() is None
    assert counter.read_text(encoding="utf-8") == "1"

    executor._bump_completion_validation_generation("test workflow mutation")

    assert executor.validate_completion() is None
    assert counter.read_text(encoding="utf-8") == "2"


def test_unresolved_hard_block_survives_different_stage_pass_until_final(
    tmp_path,
    monkeypatch,
):
    skill_dir = tmp_path / "workflow"
    scripts = skill_dir / "scripts"
    scripts.mkdir(parents=True)
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    (scripts / "validate_completion.py").write_text(
        "import sys\n"
        "stage = sys.argv[2]\n"
        "if stage == 'review':\n"
        "    print('HARD BLOCK: review contract is still unmet')\n"
        "    raise SystemExit(1)\n"
        "print('ok')\n",
        encoding="utf-8",
    )

    master = Skill(
        path=skill_dir,
        metadata=SkillMetadata(
            name="workflow",
            description="workflow",
            kind="orchestrator",
            on_complete="validate_completion.py",
            steps=[
                SkillStep(skill="draft"),
                SkillStep(skill="review"),
            ],
        ),
        instructions="# workflow",
    )
    draft = Skill(
        path=tmp_path / "draft",
        metadata=SkillMetadata(
            name="draft",
            description="draft",
            parent_skill="workflow",
        ),
        instructions="# draft",
    )
    review = Skill(
        path=tmp_path / "review",
        metadata=SkillMetadata(
            name="review",
            description="review",
            parent_skill="workflow",
        ),
        instructions="# review",
    )
    registry = SkillRegistry()
    for skill in (master, draft, review):
        registry.register(skill)
    agent = MagicMock()
    agent._is_scoped_followup_answer_task.return_value = False
    executor = SkillExecutor(agent=agent, registry=registry)
    agent.skill_executor = executor
    executor.bind_workspace_scope(str(workspace))
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))

    executor._active_skill = review
    assert "HARD BLOCK" in (executor.validate_completion() or "")

    executor._active_skill = draft
    assert executor.validate_completion() is None
    block_reason = executor.completion_contract_block_reason()
    assert block_reason is not None
    assert "review contract is still unmet" in block_reason

    provider = SkillValidationPolicyProvider(agent)
    signals = provider.collect(PolicyContext(task="finish workflow"))
    assert len(signals) == 1
    assert signals[0].blocks_completion
    assert "review contract is still unmet" in signals[0].message

    executor._active_skill = None
    executor._activated_stages.update({"draft", "review"})
    executor._last_master_skill_path = skill_dir
    assert executor.validate_completion() is None
    assert executor.completion_contract_block_reason() is None


def test_completion_contract_block_migrates_with_workspace_binding(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    skill = _build_skill(tmp_path / "skill", "blocked-skill")
    agent = SimpleNamespace(
        _session_id="session-test",
        _exec_ctx=None,
        context=SimpleNamespace(
            state=SimpleNamespace(current_task="no-workspace task")
        ),
    )
    executor = SkillExecutor(agent=agent, registry=SkillRegistry())

    executor._bump_completion_validation_generation("test block")
    executor._record_completion_contract_block(
        message="HARD BLOCK: contract still unmet",
        active_stage="review",
        validation_skill=skill,
        reason="test",
    )

    executor.bind_workspace_scope(str(workspace))

    assert executor.completion_contract_block_reason() is not None
    assert "contract still unmet" in executor.completion_contract_block_reason()
    assert executor._completion_validation_generation() == 1


def test_completion_scope_migration_moves_out_of_weaker_scope(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    skill = _build_skill(tmp_path / "skill", "blocked-skill")
    agent = SimpleNamespace(
        _session_id="session-test",
        _exec_ctx=None,
        context=SimpleNamespace(
            state=SimpleNamespace(current_task="no-workspace task")
        ),
    )
    executor = SkillExecutor(agent=agent, registry=SkillRegistry())

    weak_scope = executor._completion_validation_scope_key()
    executor._bump_completion_validation_generation("test block")
    executor._record_completion_contract_block(
        message="HARD BLOCK: contract still unmet",
        active_stage="review",
        validation_skill=skill,
        reason="test",
    )

    executor.bind_workspace_scope(str(workspace))

    assert weak_scope not in executor._unresolved_completion_blocks_by_scope
    assert weak_scope not in executor._completion_validation_generation_by_scope
    assert executor.completion_contract_block_reason() is not None


def test_reset_live_state_preserves_workspace_completion_block(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    skill = _build_skill(tmp_path / "skill", "blocked-skill")
    agent = SimpleNamespace(
        _session_id="session-test",
        _exec_ctx=None,
        context=SimpleNamespace(
            state=SimpleNamespace(current_task="workspace task")
        ),
    )
    executor = SkillExecutor(agent=agent, registry=SkillRegistry())
    executor.bind_workspace_scope(str(workspace))
    executor._record_completion_contract_block(
        message="HARD BLOCK: workspace contract still unmet",
        active_stage="review",
        validation_skill=skill,
        reason="test",
    )

    executor.reset_live_state()
    executor.bind_workspace_scope(str(workspace))

    block_reason = executor.completion_contract_block_reason()
    assert block_reason is not None
    assert "workspace contract still unmet" in block_reason


def test_completion_scope_uses_bound_workspace_path_before_directory_exists(tmp_path):
    missing_workspace = tmp_path / "future-workspace"
    skill = _build_skill(tmp_path / "skill", "blocked-skill")
    agent = SimpleNamespace(
        _session_id="session-test",
        _exec_ctx=None,
        context=SimpleNamespace(
            state=SimpleNamespace(current_task="initial no-workspace task")
        ),
    )
    executor = SkillExecutor(agent=agent, registry=SkillRegistry())

    executor._bump_completion_validation_generation("test block")
    executor._record_completion_contract_block(
        message="HARD BLOCK: future workspace contract unmet",
        active_stage="review",
        validation_skill=skill,
        reason="test",
    )

    executor.bind_workspace_scope(str(missing_workspace))

    agent.context.state.current_task = "same run, revised wording"
    block_reason = executor.completion_contract_block_reason()
    assert block_reason is not None
    assert "future workspace contract unmet" in block_reason
    assert executor._completion_validation_generation() == 1


def test_completion_cache_key_requires_existing_workspace(tmp_path):
    script = tmp_path / "validate.py"
    script.write_text("print('ok')\n")
    executor = SkillExecutor(agent=MagicMock(), registry=SkillRegistry())

    cache_key = executor._completion_cache_key(
        script_path=script,
        script_sig=(1, 1),
        workspace=str(tmp_path / "future-workspace"),
        active_stage="",
        visited_csv="",
    )

    assert cache_key is None


def test_completion_cache_is_disabled_while_shared_time_is_active(tmp_path):
    skill = _build_skill(tmp_path / "skill", "timed-skill")
    agent = SimpleNamespace(
        _exec_ctx=SimpleNamespace(
            subprocess_env={"COPANION_TIME_AWARENESS_SNAPSHOT": "{}"}
        )
    )
    executor = SkillExecutor(agent=agent, registry=SkillRegistry())
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    script = tmp_path / "validate.py"
    script.write_text("raise SystemExit(0)\n", encoding="utf-8")

    key = executor._completion_cache_key(
        script_path=script,
        script_sig=(script.stat().st_size, script.stat().st_mtime_ns),
        workspace=str(workspace),
        active_stage=skill.name,
        visited_csv="",
    )

    assert key is None


def test_no_workspace_completion_blocks_are_task_hash_scoped():
    skill = _build_skill(Path("/tmp/no-workspace-skill"), "blocked-skill")
    agent = SimpleNamespace(
        _session_id="session-test",
        _exec_ctx=None,
        context=SimpleNamespace(state=SimpleNamespace(current_task="first task")),
    )
    executor = SkillExecutor(agent=agent, registry=SkillRegistry())

    executor._record_completion_contract_block(
        message="HARD BLOCK: first task contract unmet",
        active_stage="",
        validation_skill=skill,
        reason="test",
    )
    assert "first task contract unmet" in (
        executor.completion_contract_block_reason() or ""
    )

    agent.context.state.current_task = "second task"
    assert executor.completion_contract_block_reason() is None

    agent.context.state.current_task = "first task"
    assert "first task contract unmet" in (
        executor.completion_contract_block_reason() or ""
    )


def test_no_workspace_completion_scope_prefers_runtime_task_id():
    skill = _build_skill(Path("/tmp/no-workspace-skill"), "blocked-skill")
    exec_ctx = SimpleNamespace(
        session_id="session-test",
        task_id="T001",
        parent_task_id=None,
    )
    agent = SimpleNamespace(
        _session_id="session-test",
        _exec_ctx=exec_ctx,
        context=SimpleNamespace(state=SimpleNamespace(current_task="first wording")),
    )
    executor = SkillExecutor(agent=agent, registry=SkillRegistry())

    executor._record_completion_contract_block(
        message="HARD BLOCK: task-id contract unmet",
        active_stage="",
        validation_skill=skill,
        reason="test",
    )

    agent.context.state.current_task = "changed wording"
    assert "task-id contract unmet" in (
        executor.completion_contract_block_reason() or ""
    )

    exec_ctx.task_id = "T002"
    assert executor.completion_contract_block_reason() is None


def test_final_pass_only_clears_matching_completion_contract_block(tmp_path):
    skill_a = _build_skill(tmp_path / "skill-a", "skill-a")
    skill_b = _build_skill(tmp_path / "skill-b", "skill-b")
    executor = SkillExecutor(agent=MagicMock(), registry=SkillRegistry())
    executor._record_completion_contract_block(
        message="HARD BLOCK: skill-a final contract unmet",
        active_stage="",
        validation_skill=skill_a,
        reason="test",
    )

    executor._clear_completion_contract_block_if_resolved(
        active_stage="",
        validation_skill=skill_b,
    )
    assert executor.completion_contract_block_reason() is not None

    executor._clear_completion_contract_block_if_resolved(
        active_stage="",
        validation_skill=skill_a,
    )
    assert executor.completion_contract_block_reason() is None


@pytest.mark.asyncio
async def test_deactivate_skill_runs_semantic_reflection_before_deactivation(
    tmp_path,
    monkeypatch,
):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "validate_completion.py").write_text(
        "print('ok')\n",
        encoding="utf-8",
    )
    (tmp_path / "criteria.md").write_text("semantic rubric", encoding="utf-8")

    skill = _build_skill(
        tmp_path,
        "semantic-skill",
        completion_criteria="criteria.md",
        on_complete="validate_completion.py",
    )
    registry = SkillRegistry()
    registry.register(skill)
    executor = SkillExecutor(agent=MagicMock(), registry=registry)
    executor._active_skill = skill
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))

    calls = []

    async def reject_once(**kwargs):
        calls.append(kwargs)
        return False, "Write a stronger results section."

    tool = DeactivateSkillTool(
        executor,
        on_completion_reflection=reject_once,
    )

    rejected = await tool.execute()

    assert "semantic criteria are not yet satisfied" in rejected
    assert "Write a stronger results section" in rejected
    assert executor.get_active_skill() is skill
    assert calls == [{
        "skill_name": "semantic-skill",
        "tracking_name": "semantic-skill",
        "validation_already_passed": True,
    }]

    async def accept(**kwargs):
        calls.append(kwargs)
        return True, None

    tool = DeactivateSkillTool(
        executor,
        on_completion_reflection=accept,
    )

    accepted = await tool.execute()

    assert "Skill 'semantic-skill' deactivated." in accepted
    assert executor.get_active_skill() is None


@pytest.mark.asyncio
async def test_forward_activation_consults_judge_for_hard_block(
    tmp_path,
    monkeypatch,
):
    """A HARD validator block is surfaced to the completion judge (the final
    guard). When the judge agrees it is a real blocker, the transition is
    blocked (regression guard for BUG-D-VALIDATOR-OVERRIDE: the judge must
    actually be consulted and must default to honoring HARD blocks)."""
    current_dir = tmp_path / "current"
    current_dir.mkdir()
    scripts = current_dir / "scripts"
    scripts.mkdir()
    (scripts / "validate_completion.py").write_text(
        "print('HARD BLOCK: validator evidence for judge')\n"
        "raise SystemExit(1)\n",
        encoding="utf-8",
    )
    current = _build_skill(
        current_dir,
        "current-stage",
        on_complete="validate_completion.py",
    )
    target_dir = tmp_path / "target"
    target_dir.mkdir()
    target = _build_skill(target_dir, "target-stage")

    registry = SkillRegistry()
    registry.register(current)
    registry.register(target)
    agent = MagicMock()
    agent.context.state.current_task = "workflow transition test"
    executor = SkillExecutor(agent=agent, registry=registry)
    executor._active_skill = current
    executor._workflow_state["orchestrator"] = "workflow"
    executor._workflow_state["steps"] = [
        {"order": 1, "skill": "current-stage", "status": "doing"},
        {"order": 2, "skill": "target-stage", "status": "todo"},
    ]
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))

    calls = []

    async def reject(**kwargs):
        calls.append(kwargs)
        return False, "Produce the missing deliverable first."

    tool = ActivateSkillTool(
        executor,
        on_completion_reflection=reject,
    )

    msg = await tool.execute("target-stage")

    # Judge IS consulted (final guard) and, agreeing with the HARD block,
    # blocks the transition.
    assert calls == [{
        "skill_name": "current-stage",
        "tracking_name": "current-stage",
        "validation_already_passed": False,
    }]
    assert executor.get_active_skill() is current
    assert "Produce the missing deliverable first." in msg


@pytest.mark.asyncio
async def test_forward_activation_judge_may_override_hard_block(
    tmp_path,
    monkeypatch,
):
    """The completion judge is the FINAL guard: when it identifies a HARD-block
    false positive and accepts, the transition proceeds. Validators are
    rules/programs and can be wrong, so this override path must exist."""
    current_dir = tmp_path / "current"
    current_dir.mkdir()
    scripts = current_dir / "scripts"
    scripts.mkdir()
    (scripts / "validate_completion.py").write_text(
        "print('HARD BLOCK: validator evidence for judge')\n"
        "raise SystemExit(1)\n",
        encoding="utf-8",
    )
    current = _build_skill(
        current_dir,
        "current-stage",
        on_complete="validate_completion.py",
    )
    target_dir = tmp_path / "target"
    target_dir.mkdir()
    target = _build_skill(target_dir, "target-stage")

    registry = SkillRegistry()
    registry.register(current)
    registry.register(target)
    agent = MagicMock()
    agent.context.state.current_task = "workflow transition test"
    executor = SkillExecutor(agent=agent, registry=registry)
    executor._active_skill = current
    executor._workflow_state["orchestrator"] = "workflow"
    executor._workflow_state["steps"] = [
        {"order": 1, "skill": "current-stage", "status": "doing"},
        {"order": 2, "skill": "target-stage", "status": "todo"},
    ]
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))

    calls = []

    async def accept(**kwargs):
        calls.append(kwargs)
        return True, None

    tool = ActivateSkillTool(
        executor,
        on_completion_reflection=accept,
    )

    msg = await tool.execute("target-stage")

    assert "Skill 'target-stage' activated." in msg
    assert executor.get_active_skill() is target
    by_skill = {
        step["skill"]: step for step in executor._workflow_state["steps"]
    }
    assert by_skill["current-stage"]["status"] == "done"
    assert by_skill["target-stage"]["status"] == "doing"
    assert calls == [{
        "skill_name": "current-stage",
        "tracking_name": "current-stage",
        "validation_already_passed": False,
    }]


# ─────────────────────────────────────────────────────────────────────
# Kernel scripts: auto-research validate_completion.py
# ─────────────────────────────────────────────────────────────────────


def _run_kernel(
    script_path: Path,
    workspace: Path,
    stage: str,
    *,
    env_overrides: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    env = os.environ.copy()
    env["_COPANION_VALIDATOR_WORKSPACE"] = str(workspace)
    env.update(env_overrides or {})
    proc = subprocess.run(
        [sys.executable, str(script_path), str(workspace.parent), stage, ""],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return proc.returncode, proc.stdout, proc.stderr


def _write_test_pdf(path: Path, text: str) -> None:
    import pymupdf

    words = text.split()
    document = pymupdf.open()
    for start in range(0, len(words), 60):
        page = document.new_page()
        page.insert_textbox(
            pymupdf.Rect(72, 72, 540, 760),
            " ".join(words[start : start + 60]),
            fontsize=10,
        )
    document.save(path)
    document.close()
    if path.stat().st_size < 25_000:
        with path.open("ab") as handle:
            handle.write(b"\n%" + (b"x" * 25_000) + b"\n%%EOF\n")


def _write_review_snapshot(source: Path) -> None:
    snapshot = source.parent / f"review_input{source.suffix}"
    snapshot.write_bytes(source.read_bytes())
    (source.parent / "review_input.sha256").write_text(
        hashlib.sha256(snapshot.read_bytes()).hexdigest() + "\n",
        encoding="ascii",
    )


def _write_bound_export(workspace: Path, stem: str, source: Path, text: str) -> None:
    _write_review_snapshot(source)
    # Papers build beside their source; only the finished PDF is delivered.
    build_dir = workspace / "paper" if stem == "paper" else workspace / "deliverables"
    deliverables = workspace / "deliverables"
    build_dir.mkdir(parents=True, exist_ok=True)
    deliverables.mkdir(exist_ok=True)
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    (build_dir / f"{stem}.tex").write_text(
        f"% COPANION_SOURCE_SHA256:{digest}\n"
        "\\documentclass{article}\n\\begin{document}\n"
        f"{text}\n\\end{{document}}\n",
        encoding="utf-8",
    )
    _write_test_pdf(build_dir / f"{stem}.pdf", text)
    if stem == "paper":
        (deliverables / f"{stem}.pdf").write_bytes((build_dir / f"{stem}.pdf").read_bytes())


def _write_reproducibility_fixture(workspace: Path, *, exported: bool = False) -> None:
    reproducibility = workspace / "reproducibility"
    artifacts = workspace / "artifacts"
    reproducibility.mkdir(parents=True, exist_ok=True)
    artifacts.mkdir(parents=True, exist_ok=True)
    (artifacts / "results.json").write_text("{}\n", encoding="utf-8")
    detail = " ".join(["Recorded deterministic validation evidence."] * 30)
    report = (
        "# Reproducibility Report\n\n"
        "## Environment and Models\nPython and model versions are recorded.\n\n"
        "## Data and Inputs\nThe test uses controlled fixture inputs.\n\n"
        "## Execution Procedure\nThe validator executes the canonical workflow.\n\n"
        "## Artifact Index\n`artifacts/results.json` contains the result fixture.\n\n"
        "## Validation Checks\nSchema and freshness checks are required.\n\n"
        "## Limitations and Deviations\nThis is a synthetic validator fixture.\n\n"
        + detail
        + "\n"
    )
    working = reproducibility / "report.md"
    working.write_text(report, encoding="utf-8")
    _write_review_snapshot(working)
    if exported:
        # The reproducibility document ships as Markdown for the review agent,
        # so the export is a published copy rather than a typeset build.
        deliverables = workspace / "deliverables"
        deliverables.mkdir(parents=True, exist_ok=True)
        (deliverables / "reproducibility.md").write_text(report, encoding="utf-8")


def test_auto_research_kernel_blocks_stage_3_without_candidates(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "topic.md").write_text("topic")
    (workspace / "problem.md").write_text("problem")
    # No candidates.md
    script = (
        Path(__file__).resolve().parent.parent
        / "skills" / "auto-research" / "scripts" / "validate_completion.py"
    )
    rc, stdout, _ = _run_kernel(script, workspace, "03-literature-search")
    assert rc == 1
    assert "HARD BLOCK" in stdout
    assert "candidates.md" in stdout


def test_auto_research_kernel_passes_stage_2_with_minimal_files(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "topic.md").write_text("topic")
    (workspace / "problem.md").write_text("problem")
    script = (
        Path(__file__).resolve().parent.parent
        / "skills" / "auto-research" / "scripts" / "validate_completion.py"
    )
    rc, stdout, stderr = _run_kernel(script, workspace, "02-problem-decompose")
    assert rc == 0, f"stdout={stdout!r} stderr={stderr!r}"


def test_auto_research_kernel_leaves_review_adequacy_to_judge(tmp_path):
    workspace = tmp_path / "ws"
    paper = workspace / "paper"
    paper.mkdir(parents=True)
    (paper / "main.tex").write_text("word " * 4000, encoding="utf-8")
    _write_review_snapshot(paper / "main.tex")
    (paper / "quality_report.md").write_text(
        "# Quality Report\n\n- Effective word count: **4000**\n"
        "- **Minimum effective word count**: 5,500\n",
        encoding="utf-8",
    )
    (paper / "verification_report.md").write_text(
        "# Verification Report\n\nLightweight manual verification skipped the script.\n",
        encoding="utf-8",
    )
    _write_reproducibility_fixture(workspace)

    script = (
        Path(__file__).resolve().parent.parent
        / "skills" / "auto-research" / "scripts" / "validate_completion.py"
    )
    rc, stdout, _ = _run_kernel(script, workspace, "research-review-verification")

    assert rc == 0, stdout


def test_auto_research_kernel_passes_stage_12_with_quality_and_verifier(tmp_path):
    workspace = tmp_path / "ws"
    paper = workspace / "paper"
    paper.mkdir(parents=True)
    body = "word " * 5600
    (paper / "main.tex").write_text(body, encoding="utf-8")
    _write_review_snapshot(paper / "main.tex")
    (paper / "quality_report.md").write_text(
        "# Quality Report\n\n- Effective word count: **5600**\n"
        "- **Minimum effective word count**: 5,500\n",
        encoding="utf-8",
    )
    (paper / "verify_draft.py").write_text("print('PASS')\n", encoding="utf-8")
    (paper / "verification_report.md").write_text(
        "# Verification Report\n\n## Errors\n\nNo errors.\n",
        encoding="utf-8",
    )
    _write_reproducibility_fixture(workspace)

    script = (
        Path(__file__).resolve().parent.parent
        / "skills" / "auto-research" / "scripts" / "validate_completion.py"
    )
    rc, stdout, stderr = _run_kernel(script, workspace, "research-review-verification")

    assert rc == 0, f"stdout={stdout!r} stderr={stderr!r}"


def test_auto_research_kernel_accepts_total_word_count_range_target(tmp_path):
    workspace = tmp_path / "ws"
    paper = workspace / "paper"
    paper.mkdir(parents=True)
    body = "word " * 5600
    (paper / "main.tex").write_text(body, encoding="utf-8")
    _write_review_snapshot(paper / "main.tex")
    (paper / "quality_report.md").write_text(
        "# Quality Report\n\n- Effective word count: **5600**\n"
        "- Total effective word count target: **5,500-7,500 words**\n",
        encoding="utf-8",
    )
    (paper / "verify_draft.py").write_text("print('PASS')\n", encoding="utf-8")
    (paper / "verification_report.md").write_text(
        "# Verification Report\n\n## Status\nPASS\n",
        encoding="utf-8",
    )
    _write_reproducibility_fixture(workspace)

    script = (
        Path(__file__).resolve().parent.parent
        / "skills" / "auto-research" / "scripts" / "validate_completion.py"
    )
    rc, stdout, stderr = _run_kernel(script, workspace, "research-review-verification")

    assert rc == 0, f"stdout={stdout!r} stderr={stderr!r}"


def test_auto_research_kernel_leaves_requested_artifact_judgment_to_criteria(tmp_path):
    workspace = tmp_path / "ws"
    paper = workspace / "paper"
    paper.mkdir(parents=True)
    (workspace / "task.json").write_text(
        "Generate a diverse set of scenario bank entries (roughly 500-900 "
        "words each). Each entry must enumerate Context, Expected Signal, "
        "and Scoring Rule. The scenario bank is a required deliverable.",
        encoding="utf-8",
    )
    body = "word " * 5600
    (paper / "main.tex").write_text(body, encoding="utf-8")
    _write_review_snapshot(paper / "main.tex")
    (paper / "quality_report.md").write_text(
        "# Quality Report\n\nminimum word count target: 5500\n"
        "measured effective word count: 5600\n",
        encoding="utf-8",
    )
    (paper / "verify_draft.py").write_text("print('PASS')\n", encoding="utf-8")
    (paper / "verification_report.md").write_text(
        "# Verification Report\n\n## Status\nPASS\n",
        encoding="utf-8",
    )
    _write_reproducibility_fixture(workspace)

    script = (
        Path(__file__).resolve().parent.parent
        / "skills" / "auto-research" / "scripts" / "validate_completion.py"
    )
    rc, stdout, _ = _run_kernel(script, workspace, "research-review-verification")

    assert rc == 0, stdout

    criteria = (
        Path(__file__).resolve().parent.parent
        / "skills"
        / "research-review-verification"
        / "completion_criteria.md"
    ).read_text(encoding="utf-8")
    assert "user-requested" in criteria
    assert "deliverables" in criteria


def test_auto_research_kernel_accepts_full_requested_reusable_artifact(tmp_path):
    workspace = tmp_path / "ws"
    paper = workspace / "paper"
    deliverables = workspace / "deliverables"
    paper.mkdir(parents=True)
    deliverables.mkdir(parents=True)
    (workspace / "task.json").write_text(
        "Generate a diverse set of scenario bank entries (roughly 500-900 "
        "words each). Each entry must enumerate Context, Expected Signal, "
        "and Scoring Rule. The scenario bank is a required deliverable.",
        encoding="utf-8",
    )
    body = "word " * 5600
    (paper / "main.tex").write_text(body, encoding="utf-8")
    _write_review_snapshot(paper / "main.tex")
    (paper / "quality_report.md").write_text(
        "# Quality Report\n\nminimum word count target: 5500\n"
        "measured effective word count: 5600\n",
        encoding="utf-8",
    )
    (paper / "verify_draft.py").write_text("print('PASS')\n", encoding="utf-8")
    (paper / "verification_report.md").write_text(
        "# Verification Report\n\n## Status\nPASS\n",
        encoding="utf-8",
    )
    _write_reproducibility_fixture(workspace)
    entry_body = (
        "## Scenario {i}\n\n"
        "### Context\n"
        + ("context detail " * 180)
        + "\n\n### Expected Signal\n"
        + ("expected signal detail " * 180)
        + "\n\n### Scoring Rule\n"
        + ("scoring rule detail " * 180)
        + "\n"
    )
    repository = "# Scenario Bank\n\n" + "\n".join(
        entry_body.format(i=i) for i in range(1, 3)
    )
    (deliverables / "scenario_bank.md").write_text(repository, encoding="utf-8")

    script = (
        Path(__file__).resolve().parent.parent
        / "skills" / "auto-research" / "scripts" / "validate_completion.py"
    )
    rc, stdout, stderr = _run_kernel(script, workspace, "research-review-verification")

    assert rc == 0, f"stdout={stdout!r} stderr={stderr!r}"


def test_auto_research_kernel_accepts_h1_requested_artifact_entries(tmp_path):
    workspace = tmp_path / "ws"
    paper = workspace / "paper"
    deliverables = workspace / "deliverables"
    paper.mkdir(parents=True)
    deliverables.mkdir(parents=True)
    (workspace / "task.json").write_text(
        "Generate a diverse set of scenario bank entries (roughly 500-900 "
        "words each). Each entry must enumerate Context, Expected Signal, "
        "and Scoring Rule. The scenario bank is a required deliverable.",
        encoding="utf-8",
    )
    body = "word " * 5600
    (paper / "main.tex").write_text(body, encoding="utf-8")
    _write_review_snapshot(paper / "main.tex")
    (paper / "quality_report.md").write_text(
        "# Quality Report\n\nminimum word count target: 5500\n"
        "measured effective word count: 5600\n",
        encoding="utf-8",
    )
    (paper / "verify_draft.py").write_text("print('PASS')\n", encoding="utf-8")
    (paper / "verification_report.md").write_text(
        "# Verification Report\n\n## Status\nPASS\n",
        encoding="utf-8",
    )
    _write_reproducibility_fixture(workspace)
    entry_body = (
        "# {i}. Scenario\n\n"
        "## Context\n"
        + ("context detail " * 180)
        + "\n\n## Expected Signal\n"
        + ("expected signal detail " * 180)
        + "\n\n## Scoring Rule\n"
        + ("scoring rule detail " * 180)
        + "\n"
    )
    repository = "# Scenario Bank\n\n" + "\n".join(
        entry_body.format(i=i) for i in range(1, 3)
    )
    (deliverables / "scenario_bank.md").write_text(repository, encoding="utf-8")

    script = (
        Path(__file__).resolve().parent.parent
        / "skills" / "auto-research" / "scripts" / "validate_completion.py"
    )
    rc, stdout, stderr = _run_kernel(script, workspace, "research-review-verification")

    assert rc == 0, f"stdout={stdout!r} stderr={stderr!r}"


def test_latex_export_pdf_quality_blocks_placeholder_metadata(tmp_path):
    workspace = tmp_path / "ws"
    paper = workspace / "paper"
    paper.mkdir(parents=True, exist_ok=True)
    review = workspace / "review"
    review.mkdir(parents=True, exist_ok=True)
    deliverables = workspace / "deliverables"
    deliverables.mkdir(parents=True)
    (workspace / "paper" / "main.tex").write_text("\\section{Body}\nText.\n", encoding="utf-8")
    (workspace / "paper" / "references.bib").write_text(
        "@article{smith2024,title={T},author={Smith},year={2024}}\n",
        encoding="utf-8",
    )
    (paper / "paper.tex").write_text(
        "\\documentclass{article}\n"
        "\\title{Paper}\n"
        "\\author{Anonymous \\\\ Affiliation \\\\ \\texttt{email@example.com}}\n"
        "\\begin{document}\\maketitle Body\\end{document}\n",
        encoding="utf-8",
    )
    pdf_bytes = b"%PDF-1.7\n" + (b"0" * 25_000) + b"\n%%EOF\n"
    (paper / "paper.pdf").write_bytes(pdf_bytes)
    (deliverables / "paper.pdf").write_bytes(pdf_bytes)
    script = (
        Path(__file__).resolve().parent.parent
        / "skills"
        / "research-latex-export"
        / "scripts"
        / "validate_completion.py"
    )
    spec = importlib.util.spec_from_file_location("latex_export_validate", script)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)

    issue = module._pdf_quality_issue(str(workspace))

    assert issue is not None
    assert "generic placeholder text" in issue
    report = (review / "pdf_quality_report.md").read_text(encoding="utf-8")
    assert "Status: FAIL" in report
    assert "no_generic_placeholders: FAIL" in report


def test_latex_export_pdf_quality_allows_venue_affiliation_macros(tmp_path):
    workspace = tmp_path / "ws"
    paper = workspace / "paper"
    paper.mkdir(parents=True, exist_ok=True)
    review = workspace / "review"
    review.mkdir(parents=True, exist_ok=True)
    deliverables = workspace / "deliverables"
    deliverables.mkdir(parents=True)
    (paper / "main.tex").write_text("\\section{Body}\nText.\n", encoding="utf-8")
    (paper / "references.bib").write_text(
        "@article{smith2024,title={T},author={Smith},year={2024}}\n",
        encoding="utf-8",
    )
    # ICML requires these macros; their names must not read as placeholder prose.
    (paper / "paper.tex").write_text(
        "\\documentclass{article}\n"
        "\\usepackage[accepted]{icml2026}\n"
        "\\icmltitle{A Real Title}\n"
        "\\icmlaffiliation{omitted}{Author information omitted.}\n"
        "\\begin{document}\\printAffiliationsAndNotice{}\n"
        "Body with \\citep{smith2024}.\n"
        "\\includegraphics{figures/a.png}\n"
        "\\end{document}\n",
        encoding="utf-8",
    )
    pdf_bytes = b"%PDF-1.7\n" + (b"0" * 25_000) + b"\n%%EOF\n"
    (paper / "paper.pdf").write_bytes(pdf_bytes)
    (deliverables / "paper.pdf").write_bytes(pdf_bytes)
    script = (
        Path(__file__).resolve().parent.parent
        / "skills"
        / "research-latex-export"
        / "scripts"
        / "validate_completion.py"
    )
    spec = importlib.util.spec_from_file_location("latex_export_affiliation", script)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)

    module._pdf_quality_issue(str(workspace))

    report = (review / "pdf_quality_report.md").read_text(encoding="utf-8")
    assert "Placeholder hits: 0" in report


def _latex_export_module():
    script = (
        Path(__file__).resolve().parent.parent
        / "skills"
        / "research-latex-export"
        / "scripts"
        / "validate_completion.py"
    )
    spec = importlib.util.spec_from_file_location("latex_export_placeholders", script)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


def _placeholder_hits(tex, pdf_text):
    # Call production directly: a reimplementation here would drift silently.
    return _latex_export_module()._placeholder_hits(tex, pdf_text)


def test_placeholder_scan_ignores_cited_anonymous_preprints():
    """A bibliography may legitimately cite anonymous or affiliation work."""
    tex = "\\section{Intro}Body \\citep{anon}.\n\\bibliography{references}\n"
    pdf_text = (
        "Body text.\n\nReferences\n\n"
        "Anonymous. A blind submission. 2025.\n"
        "Smith. Affiliation bias in peer review. 2024.\n"
    )
    assert _placeholder_hits(tex, pdf_text) == []


def test_placeholder_scan_ignores_prose_about_placeholders():
    tex = "\\section{Intro}\nWe study placeholder tokens in prompts.\n"
    assert _placeholder_hits(tex, "We study placeholder tokens in prompts.") == []


def test_placeholder_scan_still_blocks_generic_author_metadata():
    tex = (
        "\\author{Anonymous \\\\ Affiliation \\\\ \\texttt{email@example.com}}\n"
        "\\section{Intro}\nBody.\n"
    )
    pdf_text = "Anonymous\nAffiliation\nemail@example.com\nBody."
    assert _placeholder_hits(tex, pdf_text) == [
        "Affiliation",
        "Anonymous",
        "email@example.com",
    ]


def test_placeholder_scan_still_blocks_authoring_remnants():
    tex = "\\section{Intro}\nTODO: write the analysis.\n"
    assert _placeholder_hits(tex, "TODO: write the analysis.") == ["TODO"]


def test_reproducibility_placeholder_scan_allows_the_word_placeholder():
    module = _latex_export_module()
    assert not module._AUTHORING_PLACEHOLDER_RE.search(
        "We replaced the placeholder seed with 42 before the final run."
    )
    assert module._AUTHORING_PLACEHOLDER_RE.search("TODO: rerun the sweep.")


_ANON_AUTHOR_BLOCK = (
    "\\icmlauthor{Anonymous Authors}{anon}\n"
    "\\icmlaffiliation{anon}{Anonymous Institution, Anonymous City}\n"
    "\\icmlcorrespondingauthor{Anonymous Authors}{anon.email@example.com}\n"
)


def test_anonymous_submission_keeps_its_anonymous_author_block():
    """A paper under review is *supposed* to read 'Anonymous Authors'."""
    tex = (
        "\\documentclass{article}\n\\usepackage{icml2026}\n"
        + _ANON_AUTHOR_BLOCK
        + "\\section{Intro}Body.\n"
    )
    assert _placeholder_hits(tex, "") == []


def test_camera_ready_must_name_real_authors():
    tex = (
        "\\documentclass{article}\n\\usepackage[accepted]{icml2026}\n"
        + _ANON_AUTHOR_BLOCK
        + "\\section{Intro}Body.\n"
    )
    assert _placeholder_hits(tex, "") == ["Anonymous", "email@example.com"]


def test_unfilled_template_token_is_caught_in_either_mode():
    for options in ("", "[accepted]"):
        tex = (
            f"\\documentclass{{article}}\n\\usepackage{options}{{icml2026}}\n"
            "\\icmltitle{TITLE_PLACEHOLDER}\n\\section{Intro}Body.\n"
        )
        assert _placeholder_hits(tex, "") == ["PLACEHOLDER"]


def test_latex_export_pdf_quality_blocks_numbered_caption_prefix(tmp_path):
    workspace = tmp_path / "ws"
    paper = workspace / "paper"
    paper.mkdir(parents=True, exist_ok=True)
    review = workspace / "review"
    review.mkdir(parents=True, exist_ok=True)
    deliverables = workspace / "deliverables"
    deliverables.mkdir(parents=True)
    (workspace / "paper" / "main.tex").write_text("\\section{Body}\nText.\n", encoding="utf-8")
    (workspace / "paper" / "references.bib").write_text(
        "@article{smith2024,title={T},author={Smith},year={2024}}\n",
        encoding="utf-8",
    )
    (paper / "paper.tex").write_text(
        "\\documentclass{article}\n"
        "\\title{Paper}\n"
        "\\author{}\n"
        "\\begin{document}\\maketitle\n"
        "\\begin{figure}\\caption{Figure 2. Taxonomy framework}\\end{figure}\n"
        "\\end{document}\n",
        encoding="utf-8",
    )
    pdf_bytes = b"%PDF-1.7\n" + (b"0" * 25_000) + b"\n%%EOF\n"
    (paper / "paper.pdf").write_bytes(pdf_bytes)
    (deliverables / "paper.pdf").write_bytes(pdf_bytes)
    script = (
        Path(__file__).resolve().parent.parent
        / "skills"
        / "research-latex-export"
        / "scripts"
        / "validate_completion.py"
    )
    spec = importlib.util.spec_from_file_location("latex_export_validate", script)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)

    issue = module._pdf_quality_issue(str(workspace))

    assert issue is not None
    assert "embedded numbering" in issue
    report = (review / "pdf_quality_report.md").read_text(encoding="utf-8")
    assert "Status: FAIL" in report
    assert "no_numbered_caption_prefixes: FAIL" in report


def test_auto_research_kernel_master_blocks_when_pipeline_incomplete(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "topic.md").write_text("topic")
    script = (
        Path(__file__).resolve().parent.parent
        / "skills" / "auto-research" / "scripts" / "validate_completion.py"
    )
    rc, stdout, _ = _run_kernel(script, workspace, "")  # master deactivation
    assert rc == 1
    assert "HARD BLOCK" in stdout


def test_auto_research_kernel_master_mirrors_stage13_then_requires_stage14(tmp_path):
    workspace = tmp_path / "ws"
    paper = workspace / "paper"
    deliverables = workspace / "deliverables"
    paper.mkdir(parents=True)
    deliverables.mkdir(parents=True)
    paper_source = paper / "main.tex"
    paper_source.write_text(
        "# Revised Paper\n\n" + ("Complete scientific result. " * 100),
        encoding="utf-8",
    )
    (paper / "references.bib").write_text(
        "@article{real2024,title={A Real Paper},author={A. Author},year={2024}}\n",
        encoding="utf-8",
    )
    _write_bound_export(
        workspace,
        "paper",
        paper_source,
        "Complete scientific result. " * 100,
    )
    _write_reproducibility_fixture(workspace, exported=True)

    script = (
        Path(__file__).resolve().parent.parent
        / "skills" / "auto-research" / "scripts" / "validate_completion.py"
    )
    rc, stdout, stderr = _run_kernel(script, workspace, "")  # master deactivation

    assert rc == 1, f"stdout={stdout!r} stderr={stderr!r}"
    assert "LSM/pdf_review/latest.json" in stdout
    assert (workspace / "paper" / "main.tex").is_file()
    assert (workspace / "paper" / "references.bib").is_file()
    assert (workspace / "paper" / "paper.pdf").is_file()
    assert (workspace / "paper" / "main.tex").is_file()


def test_auto_research_kernel_master_blocks_stale_final_pdf(tmp_path):
    workspace = tmp_path / "ws"
    paper = workspace / "paper"
    deliverables = workspace / "deliverables"
    paper.mkdir(parents=True)
    deliverables.mkdir(parents=True)

    (paper / "main.tex").write_text(
        "\\documentclass{article}\n\\begin{document}\nOld.\n\\end{document}\n",
        encoding="utf-8",
    )
    (paper / "references.bib").write_text(
        "@article{real2024,title={A Real Paper},author={A. Author},year={2024}}\n",
        encoding="utf-8",
    )
    (paper / "paper.tex").write_text((paper / "main.tex").read_text(encoding="utf-8"), encoding="utf-8")
    (paper / "references.bib").write_text((paper / "references.bib").read_text(encoding="utf-8"), encoding="utf-8")
    pdf = paper / "paper.pdf"
    pdf.write_bytes(b"%PDF-1.7\n" + (b"0" * 25_000) + b"\n%%EOF\n")
    (deliverables / "paper.pdf").write_bytes(pdf.read_bytes())
    old_time = pdf.stat().st_mtime - 20
    os.utime(pdf, (old_time, old_time))

    revised = paper / "main.tex"
    revised.write_text("# Revised paper\n\n" + ("new body\n" * 200), encoding="utf-8")
    _write_review_snapshot(revised)
    _write_reproducibility_fixture(workspace, exported=True)

    script = (
        Path(__file__).resolve().parent.parent
        / "skills" / "auto-research" / "scripts" / "validate_completion.py"
    )
    rc, stdout, _ = _run_kernel(
        script,
        workspace,
        "",
        env_overrides={"PATH": ""},
    )  # master deactivation

    assert rc == 1
    assert (
        "older than paper/main.tex" in stdout
        or "older than paper/paper.tex" in stdout
        or "does not match its reviewed source" in stdout
        or "paper.pdf was not generated" in stdout
        or "xelatex did not produce a valid paper.pdf" in stdout
    )


def test_auto_research_kernel_leaves_metric_drift_to_semantic_criteria(tmp_path):
    workspace = tmp_path / "ws"
    paper = workspace / "paper"
    deliverables = workspace / "deliverables"
    summaries = workspace / "experiment" / "results"
    paper.mkdir(parents=True)
    deliverables.mkdir(parents=True)
    summaries.mkdir(parents=True)

    (summaries / "summary__proposed_system.json").write_text(
        """
{
  "method": "proposed_system",
  "accuracy": 0.8367,
  "macro_f1": 0.885,
  "calibration_error": 0.031,
  "num_examples": 720
}
""".strip(),
        encoding="utf-8",
    )
    (workspace / "experiment" / "results.md").write_text(
        "| Method | Accuracy | Macro F1 | Calibration Error | N cases |\n"
        "|---|---:|---:|---:|---:|\n"
        "| proposed_system | 0.8191 | 0.8850 | 0.0310 | 720 |\n",
        encoding="utf-8",
    )
    (paper / "main.tex").write_text(
        "# Paper\n\nThe proposed system achieves Accuracy = 0.8191 and Macro F1 = 0.8850.\n",
        encoding="utf-8",
    )
    _write_review_snapshot(paper / "main.tex")
    (paper / "references.bib").write_text(
        "@article{real2024,title={A Real Paper},author={A. Author},year={2024}}\n",
        encoding="utf-8",
    )
    paper_digest = hashlib.sha256((paper / "main.tex").read_bytes()).hexdigest()
    (paper / "paper.tex").write_text(
        f"% COPANION_SOURCE_SHA256:{paper_digest}\n"
        + (paper / "main.tex").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    _write_test_pdf(
        paper / "paper.pdf",
        "The proposed system achieves Accuracy 0.8191 and Macro F1 0.8850. "
        * 80,
    )
    (deliverables / "paper.pdf").write_bytes(
        (paper / "paper.pdf").read_bytes()
    )
    _write_reproducibility_fixture(workspace, exported=True)

    script = (
        Path(__file__).resolve().parent.parent
        / "skills" / "auto-research" / "scripts" / "validate_completion.py"
    )
    rc, stdout, _ = _run_kernel(
        script, workspace, "research-latex-export"
    )

    assert rc == 0, stdout

    criteria = (
        Path(__file__).resolve().parent.parent
        / "skills"
        / "research-result-analysis"
        / "completion_criteria.md"
    ).read_text(encoding="utf-8")
    assert "match the durable artifacts" in criteria


def test_auto_research_kernel_skips_workspace_for_early_stage(tmp_path):
    nonexistent = tmp_path / "nope"
    script = (
        Path(__file__).resolve().parent.parent
        / "skills" / "auto-research" / "scripts" / "validate_completion.py"
    )
    env = os.environ.copy()
    env.pop("_COPANION_VALIDATOR_WORKSPACE", None)
    proc = subprocess.run(
        [sys.executable, str(script), str(nonexistent), "01-topic-init", ""],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout!r} stderr={proc.stderr!r}"
