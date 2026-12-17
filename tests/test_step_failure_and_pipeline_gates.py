"""Tests for three resilience fixes in the agent loop and skill completion gate.

1. ``deep_think`` deliberation must not reason over an in-flight assistant
   tool-call turn whose tool result has not been appended yet (orphaned
   ``tool_calls`` would 400 the provider). Covered at both the agent call site
   and the OpenAI client's symmetric orphan guard.
2. A terminal model-provider failure at a step boundary must degrade to a
   graceful partial result instead of discarding the whole run.
3. A whole-task completion gate must hard-block while critical orchestrator
   stages remain unvisited, while ordinary stage transitions stay lenient.
"""

from __future__ import annotations

import json
import importlib.util
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from copanion.core.agent import Agent
from copanion.core.context import MessageRole
from copanion.core.exceptions import LLMError
from copanion.skills.executor import SkillExecutor
from copanion.skills.loader import Skill, SkillMetadata, SkillStep
from copanion.tools.base import BaseTool
from copanion.tools.skill_tools import DeactivateSkillTool


def test_stage12_snapshot_is_not_overwritten(tmp_path: Path):
    script = (
        Path(__file__).resolve().parents[1]
        / "skills/auto-research/scripts/step_transition.py"
    )
    spec = importlib.util.spec_from_file_location("step_transition_snapshot", script)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    paper = tmp_path / "paper"
    paper.mkdir()
    draft = paper / "main.tex"
    draft.write_text("original evidence", encoding="utf-8")
    reproducibility = tmp_path / "reproducibility"
    reproducibility.mkdir()
    (reproducibility / "report.md").write_text(
        "original reproducibility evidence",
        encoding="utf-8",
    )
    module._snapshot_review_input(str(tmp_path))
    draft.write_text("shortened rewrite", encoding="utf-8")

    note = module._snapshot_review_input(str(tmp_path))

    assert "Reusing" in note
    assert (paper / "review_input.tex").read_text(encoding="utf-8") == "original evidence"


def test_stage12_prepares_full_revised_working_copies(tmp_path: Path):
    script = (
        Path(__file__).resolve().parents[1]
        / "skills/auto-research/scripts/step_transition.py"
    )
    spec = importlib.util.spec_from_file_location("step_transition_working_copy", script)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    paper = tmp_path / "paper"
    reproducibility = tmp_path / "reproducibility"
    paper.mkdir()
    reproducibility.mkdir()
    paper_text = "# Paper\n\nClaim. [source: analysis.md#L1]\n"
    report_text = "# Report\n\nProcedure. [source: experiment/results.md#L1]\n"
    (paper / "main.tex").write_text(paper_text, encoding="utf-8")
    (reproducibility / "report.md").write_text(report_text, encoding="utf-8")
    module._snapshot_review_input(str(tmp_path))

    note = module._prepare_review_working_copies(str(tmp_path))

    assert "Stripped" in note
    assert (paper / "main.tex").read_text(encoding="utf-8") == (
        "# Paper\n\nClaim.\n"
    )
    assert (reproducibility / "report.md").read_text(encoding="utf-8") == (
        "# Report\n\nProcedure.\n"
    )


def test_stage12_working_copy_is_idempotent_once_tags_are_gone(tmp_path: Path):
    script = (
        Path(__file__).resolve().parents[1]
        / "skills/auto-research/scripts/step_transition.py"
    )
    spec = importlib.util.spec_from_file_location("step_transition_existing_revision", script)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for directory_name, working in (("paper", "main.tex"), ("reproducibility", "report.md")):
        directory = tmp_path / directory_name
        directory.mkdir()
        (directory / working).write_text("existing revision", encoding="utf-8")

    note = module._prepare_review_working_copies(str(tmp_path))

    assert "already carry no audit tags" in note
    assert (tmp_path / "paper/main.tex").read_text(encoding="utf-8") == (
        "existing revision"
    )


def test_stage11_reentry_archives_and_replaces_review_baseline(tmp_path: Path):
    script = (
        Path(__file__).resolve().parents[1]
        / "skills/auto-research/scripts/step_transition.py"
    )
    spec = importlib.util.spec_from_file_location("step_transition_generation", script)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    paper = tmp_path / "paper"
    paper.mkdir()
    draft = paper / "main.tex"
    draft.write_text("first generation", encoding="utf-8")
    reproducibility = tmp_path / "reproducibility"
    reproducibility.mkdir()
    reproducibility_draft = reproducibility / "report.md"
    reproducibility_draft.write_text("first reproducibility generation", encoding="utf-8")
    module._snapshot_review_input(str(tmp_path))

    note = module._archive_review_input(str(tmp_path))
    draft.write_text("second generation", encoding="utf-8")
    reproducibility_draft.write_text("second reproducibility generation", encoding="utf-8")
    module._snapshot_review_input(str(tmp_path))

    assert (paper / "review_input.tex").read_text(encoding="utf-8") == "second generation"
    assert (reproducibility / "review_input.md").read_text(
        encoding="utf-8"
    ) == "second reproducibility generation"
    backups = list(
        (tmp_path / ".copanion/auto-research/review-baselines").glob("*/")
    )
    assert "Archived" in note
    assert len(backups) == 1
    assert (backups[0] / "paper/review_input.tex").read_text(
        encoding="utf-8"
    ) == "first generation"
    assert (backups[0] / "reproducibility/review_input.md").read_text(
        encoding="utf-8"
    ) == "first reproducibility generation"


def test_stage12_snapshot_rejects_symlinked_paper_directory(tmp_path: Path):
    script = (
        Path(__file__).resolve().parents[1]
        / "skills/auto-research/scripts/step_transition.py"
    )
    spec = importlib.util.spec_from_file_location("step_transition_symlink", script)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    outside = tmp_path.parent / f"{tmp_path.name}-outside-paper"
    outside.mkdir()
    (outside / "draft.md").write_text("outside", encoding="utf-8")
    (tmp_path / "paper").symlink_to(outside, target_is_directory=True)

    note = module._snapshot_review_input(str(tmp_path))

    assert "unsafe" in note
    assert not (outside / "review_input.tex").exists()


def test_stage11_archive_preflights_before_moving_baseline(tmp_path: Path):
    script = (
        Path(__file__).resolve().parents[1]
        / "skills/auto-research/scripts/step_transition.py"
    )
    spec = importlib.util.spec_from_file_location("step_transition_reset", script)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    paper = tmp_path / "paper"
    paper.mkdir()
    baseline = paper / "review_input.tex"
    baseline.write_text("trusted baseline", encoding="utf-8")
    outside = tmp_path / "outside.sha256"
    outside.write_text("digest", encoding="utf-8")
    (paper / "review_input.sha256").symlink_to(outside)

    note = module._archive_review_input(str(tmp_path))

    assert "invalid paper baseline" in note
    assert baseline.read_text(encoding="utf-8") == "trusted baseline"


def test_stage11_archive_rejects_tampered_baseline(tmp_path: Path):
    script = (
        Path(__file__).resolve().parents[1]
        / "skills/auto-research/scripts/step_transition.py"
    )
    spec = importlib.util.spec_from_file_location("step_transition_tampered", script)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    paper = tmp_path / "paper"
    paper.mkdir()
    (paper / "main.tex").write_text("original paper", encoding="utf-8")
    reproducibility = tmp_path / "reproducibility"
    reproducibility.mkdir()
    (reproducibility / "report.md").write_text("original report", encoding="utf-8")
    module._snapshot_review_input(str(tmp_path))
    baseline = paper / "review_input.tex"
    baseline.write_text("tampered", encoding="utf-8")

    note = module._archive_review_input(str(tmp_path))

    assert "failed SHA-256 verification" in note
    assert baseline.read_text(encoding="utf-8") == "tampered"
    assert not (tmp_path / ".copanion/auto-research/review-baselines").exists()


def test_stage12_snapshot_rejects_hardlinked_baseline(tmp_path: Path):
    script = (
        Path(__file__).resolve().parents[1]
        / "skills/auto-research/scripts/step_transition.py"
    )
    spec = importlib.util.spec_from_file_location("step_transition_hardlink", script)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    paper = tmp_path / "paper"
    paper.mkdir()
    draft = paper / "main.tex"
    draft.write_text("paper evidence", encoding="utf-8")
    baseline = paper / "review_input.tex"
    baseline.hardlink_to(draft)
    digest = module.hashlib.sha256(baseline.read_bytes()).hexdigest()
    (paper / "review_input.sha256").write_text(digest + "\n", encoding="ascii")

    note = module._snapshot_review_input(str(tmp_path))

    assert "must not be hardlinked" in note


def test_stage11_archive_rolls_back_mid_commit_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    script = (
        Path(__file__).resolve().parents[1]
        / "skills/auto-research/scripts/step_transition.py"
    )
    spec = importlib.util.spec_from_file_location("step_transition_rollback", script)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for directory, working, suffix, content in (
        ("paper", "main.tex", ".tex", "paper evidence"),
        ("reproducibility", "report.md", ".md", "reproducibility evidence"),
    ):
        path = tmp_path / directory
        path.mkdir()
        (path / working).write_text(content, encoding="utf-8")
    module._snapshot_review_input(str(tmp_path))
    original_replace = module.os.replace
    failing_source = tmp_path / "reproducibility/review_input.md"

    def fail_mid_archive(source, destination):
        if Path(source) == failing_source:
            raise OSError("injected archive failure")
        return original_replace(source, destination)

    monkeypatch.setattr(module.os, "replace", fail_mid_archive)

    note = module._archive_review_input(str(tmp_path))

    assert "failed atomically" in note
    for directory, suffix in (("paper", ".tex"), ("reproducibility", ".md")):
        assert (tmp_path / directory / f"review_input{suffix}").is_file()
        assert (tmp_path / directory / "review_input.sha256").is_file()


def test_stage12_snapshot_does_not_require_lsm_state(tmp_path: Path, capsys):
    script = (
        Path(__file__).resolve().parents[1]
        / "skills/auto-research/scripts/step_transition.py"
    )
    spec = importlib.util.spec_from_file_location("step_transition_no_lsm", script)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    paper = tmp_path / "paper"
    paper.mkdir()
    (paper / "main.tex").write_text("full evidence", encoding="utf-8")
    reproducibility = tmp_path / "reproducibility"
    reproducibility.mkdir()
    (reproducibility / "report.md").write_text(
        "full reproducibility evidence",
        encoding="utf-8",
    )
    old_argv = module.sys.argv
    module.sys.argv = [
        str(script),
        str(tmp_path),
        "activate",
        "research-review-verification",
    ]
    try:
        assert module.main() == 0
    finally:
        module.sys.argv = old_argv

    assert (paper / "review_input.tex").read_text(encoding="utf-8") == "full evidence"
    assert (
        reproducibility / "review_input.md"
    ).read_text(encoding="utf-8") == "full reproducibility evidence"
    assert "Snapshotted" in capsys.readouterr().out


def test_stage12_snapshot_is_atomic_when_reproducibility_draft_missing(tmp_path: Path):
    script = (
        Path(__file__).resolve().parents[1]
        / "skills/auto-research/scripts/step_transition.py"
    )
    spec = importlib.util.spec_from_file_location("step_transition_atomic", script)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    paper = tmp_path / "paper"
    paper.mkdir()
    (paper / "main.tex").write_text("paper evidence", encoding="utf-8")

    note = module._snapshot_review_input(str(tmp_path))

    assert "missing or empty reproducibility/report.md" in note
    assert not (paper / "review_input.tex").exists()


class _NoopLLM:
    _INJECTED_MSG_PREFIXES = ("[[AGENT_HINT:",)

    def validate_config(self) -> bool:
        return True


async def _noop_async(*args, **kwargs):
    return None


@pytest.fixture(autouse=True)
def _isolated_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    monkeypatch.setenv("AGENT_CACHE_POLICY_ENABLED", "false")
    from copanion.utils.config import get_settings

    settings = get_settings()
    settings.file_base_path = str(tmp_path)
    settings.agent_cache_policy_enabled = False
    yield settings


# ----------------------------------------------------------------------
# 1. deep_think must exclude the in-flight tool-call turn
# ----------------------------------------------------------------------


class _RecordingLLM(_NoopLLM):
    def __init__(self) -> None:
        self.last_messages = None

    async def call(self, **kwargs):
        self.last_messages = kwargs.get("messages")
        # New two-phase deep_think: this canned reply serves both the reasoning
        # rounds and the memo synthesis. The memo phase asks for the note
        # directly; ``_clean_deep_think_memo`` strips only a single LEADING
        # label, so return a clean note-to-self (no combined "Deep think:/
        # Response:" envelope, which the new architecture no longer parses).
        return {
            "content": "take the next concrete step.",
            "tool_calls": None,
            "usage": {},
        }


@pytest.mark.asyncio
async def test_deep_think_excludes_inflight_tool_call_turn():
    llm = _RecordingLLM()
    agent = Agent(llm, tools=[], debug=False)

    agent.context.add_message(MessageRole.USER, "Investigate the repository structure.")
    # Simulate the live loop: the assistant tool-call turn is appended to
    # history BEFORE the tool (deep_think) executes, so at deliberation time
    # its matching tool result message does not exist yet.
    agent.context.add_message(
        MessageRole.ASSISTANT,
        "Let me deliberate.",
        metadata={"tool_calls": [{"id": "call_dt", "name": "deep_think", "input": {}}]},
    )

    memo = await agent._deep_think_deliberate()

    assert memo == "take the next concrete step."
    assert llm.last_messages is not None
    # The unanswered assistant tool_calls turn must have been stripped so the
    # provider never receives a dangling tool_calls message.
    orphan_turns = [
        m
        for m in llm.last_messages
        if m.get("role") == "assistant" and m.get("tool_calls")
    ]
    assert orphan_turns == []


# ----------------------------------------------------------------------
# 1b. OpenAI client symmetric orphan guard (generic safety net)
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_openai_client_demotes_unanswered_assistant_tool_calls(monkeypatch):
    from copanion.llm.openai_client import OpenAIClient
    from tests.stream_helpers import chat_stream

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-dummy")
    client = OpenAIClient(
        api_key="sk-test-dummy",
        model="gpt-4o-mini",
        base_url="https://api.openai.com/v1",
        timeout=30,
    )

    captured = {}

    async def _fake_create(**kwargs):
        captured["messages"] = kwargs.get("messages")
        msg = SimpleNamespace(content="ok", tool_calls=None)
        choice = SimpleNamespace(message=msg, finish_reason="stop")
        return chat_stream(SimpleNamespace(choices=[choice], usage=None))

    fake_async_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=_fake_create))
    )
    monkeypatch.setattr(client, "async_client", fake_async_client)

    history = [
        {"role": "user", "content": "do X"},
        {
            "role": "assistant",
            "content": "calling a tool",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "t", "arguments": "{}"},
                }
            ],
        },
    ]

    result = await client.call(system_prompt="sys", messages=history)

    assert result["content"] == "ok"
    sent = captured["messages"]
    # No assistant turn may carry unanswered tool_calls...
    assert not any(
        m.get("role") == "assistant" and m.get("tool_calls") for m in sent
    )
    # ...but the assistant's reasoning text is preserved as a plain turn.
    assert any(
        m.get("role") == "assistant" and m.get("content") == "calling a tool"
        for m in sent
    )


# ----------------------------------------------------------------------
# 2. Graceful partial on terminal provider failure
# ----------------------------------------------------------------------


class _RecordNoteTool(BaseTool):
    @property
    def name(self) -> str:
        return "record_note"

    @property
    def description(self) -> str:
        return "record a short note"

    @property
    def input_schema(self):
        return {
            "type": "object",
            "properties": {"note": {"type": "string"}},
            "required": ["note"],
        }

    async def execute(self, **kwargs) -> str:
        return "noted: " + str(kwargs.get("note", ""))


class _ProviderFailureLLM(_NoopLLM):
    """Does one unit of real work, then the provider fails terminally."""

    def __init__(self) -> None:
        self.main_calls = 0

    async def call(self, **kwargs):
        system = kwargs.get("system_prompt", "") or ""
        if "You decide whether a user's new request continues" in system:
            return {
                "content": json.dumps(
                    {
                        "request_kind": "new_task",
                        "reuse": False,
                        "workspace_index": None,
                        "confidence": 0.0,
                        "scope": "new_task",
                        "rationale": "new",
                    }
                ),
                "tool_calls": None,
                "usage": {},
            }
        if "You are a task planner" in system:
            return {"content": "DIRECT", "tool_calls": None, "usage": {}}

        self.main_calls += 1
        if self.main_calls == 1:
            return {
                "content": "Recording a note first.",
                "tool_calls": [
                    {"id": "c1", "name": "record_note", "input": {"note": "alpha"}}
                ],
                "usage": {},
            }
        raise LLMError("Hard deadline (900s) exceeded")


def _build_provider_failure_agent(llm: _ProviderFailureLLM) -> Agent:
    agent = Agent(llm, tools=[_RecordNoteTool()], max_steps=6, memory_manager=None, debug=False)
    agent.set_session_id("session_provider_fail")
    agent._reset_browser_state = _noop_async
    agent._maybe_compact = _noop_async
    agent._maybe_plan_first = _noop_async
    agent._build_system_prompt = lambda soul_context="", **kwargs: "system"
    agent._finalize_task = _noop_async
    return agent


@pytest.mark.asyncio
async def test_step_provider_failure_returns_graceful_partial():
    llm = _ProviderFailureLLM()
    agent = _build_provider_failure_agent(llm)

    events = [
        event
        async for event in agent.run_stream("Do a multi-step research task.")
    ]
    types = [e["type"] for e in events]

    assert "final_result" in types
    assert "error" not in types  # must NOT crash the whole run

    final = [e for e in events if e["type"] == "final_result"][-1]
    content = final["content"]
    assert "model provider became unavailable" in content
    assert "Hard deadline" in content
    # The partial result surfaces the work already done.
    assert "record_note" in content


@pytest.mark.asyncio
async def test_provider_failure_prefers_best_earlier_answer():
    agent = Agent(_NoopLLM(), tools=[], debug=False)
    summary = agent._build_provider_failure_summary(
        best_response="Here is a complete earlier answer.",
        error_text="Hard deadline (900s) exceeded",
    )
    assert summary.startswith("Here is a complete earlier answer.")
    assert "model provider became unavailable" in summary


# ----------------------------------------------------------------------
# 3. Completion gate blocks finalizing while critical stages remain
# ----------------------------------------------------------------------


def _build_orchestrator_executor(tmp_path: Path) -> tuple[SkillExecutor, Skill]:
    skill_dir = tmp_path / "auto-research"
    skill_dir.mkdir(parents=True, exist_ok=True)
    stage_names = [
        "research-topic-init",
        "research-literature-search",
        "research-paper-draft",
        "research-latex-export",
        "research-review-verification",
        "research-presentation-review",
    ]
    master = Skill(
        path=skill_dir,
        metadata=SkillMetadata(
            name="auto-research",
            description="orchestrator",
            kind="orchestrator",
            on_complete="validate_completion.py",
            steps=[SkillStep(skill=name) for name in stage_names],
        ),
        instructions="# auto-research",
    )
    skills = {"auto-research": master}
    for name in stage_names:
        skills[name] = Skill(
            path=skill_dir / name,
            metadata=SkillMetadata(
                name=name, description=name, parent_skill="auto-research"
            ),
            instructions=f"# {name}",
        )
    registry = MagicMock()
    registry.list_skills.return_value = list(skills)
    registry.get.side_effect = lambda n: skills.get(n)

    ex = SkillExecutor(agent=MagicMock(), registry=registry)
    ex._active_skill = master
    ex._last_skill_family_key = "parent:auto-research"
    ex._start_orchestrator_workflow(master)
    # Only the first two stages were visited; export + verification remain.
    ex._activated_stages.update(stage_names[:3])
    ex._resolve_critical_stage_ids = lambda: set(stage_names)  # type: ignore[method-assign]
    return ex, master


def test_validate_completion_blocks_final_completion_with_unvisited_critical_stages(tmp_path):
    ex, _master = _build_orchestrator_executor(tmp_path)

    # Sanity: there really are unvisited critical stages.
    assert ex.get_critical_unvisited_stages()

    msg = ex.validate_completion(reason="task_completion")
    assert msg is not None
    assert msg.startswith("HARD BLOCK:")
    assert "research-latex-export" in msg
    assert "research-review-verification" in msg


def test_final_completion_uses_orchestrator_gate_while_last_child_is_active(tmp_path):
    ex, master = _build_orchestrator_executor(tmp_path)
    stage_names = [step.skill for step in master.metadata.steps]
    ex._active_skill = ex.registry.get("research-latex-export")
    ex._activated_stages.update(stage_names[:-1])
    for step in ex._workflow_state["steps"]:
        step["status"] = (
            "todo"
            if step["skill"] == "research-presentation-review"
            else "done"
        )

    msg = ex.validate_completion(reason="task_completion")

    assert msg is not None
    assert msg.startswith("HARD BLOCK:")
    assert "research-presentation-review" in msg


def test_final_completion_cannot_bypass_parent_validator_with_passing_child(
    tmp_path, monkeypatch
):
    ex, master = _build_orchestrator_executor(tmp_path)
    child = ex.registry.get("research-latex-export")
    child.metadata.on_complete = "child_validator.py"
    child_scripts = child.path / "scripts"
    child_scripts.mkdir(parents=True)
    (child_scripts / "child_validator.py").write_text(
        "raise SystemExit(0)\n", encoding="utf-8"
    )
    master_scripts = master.path / "scripts"
    master_scripts.mkdir()
    (master_scripts / "validate_completion.py").write_text(
        "print('HARD BLOCK: presentation review is missing')\nraise SystemExit(1)\n",
        encoding="utf-8",
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    ex._current_workspace_key = str(workspace)
    ex._active_skill = child
    stage_names = [step.skill for step in master.metadata.steps]
    ex._activated_stages.update(stage_names)
    for step in ex._workflow_state["steps"]:
        step["status"] = "done"
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))

    msg = ex.validate_completion(reason="task_completion")

    assert msg == "HARD BLOCK: presentation review is missing"


def test_final_completion_falls_back_to_child_validator_without_parent_hook(
    tmp_path, monkeypatch
):
    ex, master = _build_orchestrator_executor(tmp_path)
    master.metadata.on_complete = None
    child = ex.registry.get("research-latex-export")
    child.metadata.on_complete = "child_validator.py"
    child_scripts = child.path / "scripts"
    child_scripts.mkdir(parents=True)
    (child_scripts / "child_validator.py").write_text(
        "print('HARD BLOCK: child export is invalid')\nraise SystemExit(1)\n",
        encoding="utf-8",
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    ex._current_workspace_key = str(workspace)
    ex._active_skill = child
    ex._activated_stages.update(step.skill for step in master.metadata.steps)
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))

    msg = ex.validate_completion(reason="task_completion")

    assert msg == "HARD BLOCK: child export is invalid"


def test_noncritical_unvisited_step_does_not_skip_final_parent_validator(
    tmp_path, monkeypatch
):
    ex, master = _build_orchestrator_executor(tmp_path)
    scripts = master.path / "scripts"
    scripts.mkdir()
    (scripts / "validate_completion.py").write_text(
        "print('HARD BLOCK: terminal artifact is invalid')\nraise SystemExit(1)\n",
        encoding="utf-8",
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    ex._current_workspace_key = str(workspace)
    ex._active_skill = master
    ex._resolve_critical_stage_ids = lambda: set()  # type: ignore[method-assign]
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))

    msg = ex.validate_completion(reason="task_completion")

    assert msg == "HARD BLOCK: terminal artifact is invalid"


def test_final_completion_blocks_when_validator_script_is_missing(tmp_path):
    ex, master = _build_orchestrator_executor(tmp_path)
    ex._activated_stages.update(step.skill for step in master.metadata.steps)
    ex._resolve_critical_stage_ids = lambda: set()  # type: ignore[method-assign]

    msg = ex.validate_completion(reason="task_completion")

    assert msg is not None
    assert msg.startswith("HARD BLOCK: completion validator is missing:")


def test_final_completion_blocks_when_validator_times_out(tmp_path, monkeypatch):
    import subprocess

    ex, master = _build_orchestrator_executor(tmp_path)
    scripts = master.path / "scripts"
    scripts.mkdir()
    (scripts / "validate_completion.py").write_text(
        "raise SystemExit(0)\n", encoding="utf-8"
    )
    ex._activated_stages.update(step.skill for step in master.metadata.steps)
    ex._resolve_critical_stage_ids = lambda: set()  # type: ignore[method-assign]
    monkeypatch.setattr(
        "copanion.skills.executor.completion.subprocess.run",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            subprocess.TimeoutExpired(args[0], kwargs["timeout"])
        ),
    )

    msg = ex.validate_completion(reason="task_completion")

    assert msg is not None
    assert msg.startswith("HARD BLOCK: completion validator timed out")
    assert "[NON_OVERRIDABLE]" in msg


@pytest.mark.asyncio
async def test_critical_workflow_stage_blocks_when_validator_times_out(
    tmp_path,
    monkeypatch,
):
    import subprocess

    ex, _master = _build_orchestrator_executor(tmp_path)
    stage = ex.registry.get("research-paper-draft")
    stage.metadata.on_complete = "validate_completion.py"
    scripts = stage.path / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "validate_completion.py").write_text(
        "raise SystemExit(0)\n", encoding="utf-8"
    )
    ex._active_skill = stage
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    ex._current_workspace_key = str(workspace)
    monkeypatch.setattr(
        "copanion.skills.executor.completion.subprocess.run",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            subprocess.TimeoutExpired(args[0], kwargs["timeout"])
        ),
    )

    msg = await DeactivateSkillTool(ex).execute()

    assert "HARD BLOCK: completion validator timed out" in msg
    assert "[NON_OVERRIDABLE]" in msg
    assert ex.get_active_skill() is stage


def test_noncritical_workflow_stage_also_blocks_when_validator_times_out(
    tmp_path,
    monkeypatch,
):
    import subprocess

    ex, _master = _build_orchestrator_executor(tmp_path)
    stage = ex.registry.get("research-paper-draft")
    stage.metadata.on_complete = "validate_completion.py"
    scripts = stage.path / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "validate_completion.py").write_text(
        "raise SystemExit(0)\n", encoding="utf-8"
    )
    ex._active_skill = stage
    ex._resolve_critical_stage_ids = (  # type: ignore[method-assign]
        lambda: {"research-latex-export"}
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    ex._current_workspace_key = str(workspace)
    monkeypatch.setattr(
        "copanion.skills.executor.completion.subprocess.run",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            subprocess.TimeoutExpired(args[0], kwargs["timeout"])
        ),
    )

    msg = ex.validate_completion()

    assert msg is not None
    assert msg.startswith("HARD BLOCK: completion validator timed out")
    assert "[NON_OVERRIDABLE]" in msg


def test_completion_validator_timeout_respects_operational_phase(
    tmp_path, monkeypatch
):
    ex, master = _build_orchestrator_executor(tmp_path)
    scripts = master.path / "scripts"
    scripts.mkdir()
    (scripts / "validate_completion.py").write_text(
        "raise SystemExit(0)\n", encoding="utf-8"
    )
    ex._activated_stages.update(step.skill for step in master.metadata.steps)
    ex._resolve_critical_stage_ids = lambda: set()  # type: ignore[method-assign]
    ex.agent._exec_ctx = SimpleNamespace(
        deadline=SimpleNamespace(
            snapshot=lambda: SimpleNamespace(foreground_remaining_seconds=17.5)
        )
    )
    observed = {}

    def _run(*args, **kwargs):
        observed["timeout"] = kwargs["timeout"]
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(
        "copanion.skills.executor.completion.subprocess.run",
        _run,
    )

    assert ex.validate_completion(reason="task_completion") is None
    assert observed["timeout"] == 17.5


def test_completion_validator_keeps_legacy_cap_without_deadline(
    tmp_path, monkeypatch
):
    ex, master = _build_orchestrator_executor(tmp_path)
    scripts = master.path / "scripts"
    scripts.mkdir()
    (scripts / "validate_completion.py").write_text(
        "raise SystemExit(0)\n", encoding="utf-8"
    )
    ex._activated_stages.update(step.skill for step in master.metadata.steps)
    ex._resolve_critical_stage_ids = lambda: set()  # type: ignore[method-assign]
    ex.agent._exec_ctx = SimpleNamespace(deadline=None)
    observed = {}

    def _run(*args, **kwargs):
        observed["timeout"] = kwargs["timeout"]
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(
        "copanion.skills.executor.completion.subprocess.run",
        _run,
    )

    assert ex.validate_completion(reason="task_completion") is None
    assert observed["timeout"] == 900


def test_validate_completion_skips_on_intermediate_stage_transition(tmp_path):
    ex, _master = _build_orchestrator_executor(tmp_path)

    # The default (stage-transition) reason stays lenient: skipping the
    # whole-pipeline validator while steps remain returns no block.
    assert ex.validate_completion(reason="validation") is None


def test_validate_completion_allows_final_completion_when_all_critical_done(tmp_path):
    ex, master = _build_orchestrator_executor(tmp_path)
    # Mark every critical stage as visited -> no unvisited critical stages.
    ex._resolve_critical_stage_ids = lambda: set()  # type: ignore[method-assign]

    assert ex.get_critical_unvisited_stages() == []
    # With no unfinished critical stages the whole-workflow skip no longer
    # fires, so completion is not hard-blocked by the new gate.
    msg = ex.validate_completion(reason="task_completion")
    assert msg is None or not msg.startswith("HARD BLOCK: cannot finalize the task yet")
