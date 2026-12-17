import asyncio
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from copanion.skills.executor import SkillExecutor
from copanion.skills.loader import parse_skill_md
from copanion.skills.registry import SkillRegistry
from copanion.tools.skill_tools import (
    ActivateSkillTool,
    DeactivateSkillTool,
    UpdateWorkflowStepsTool,
    _extract_next_stage_override,
)


def _agent(task: str = "test orchestrator task"):
    agent = MagicMock()
    agent.context.state.current_task = task
    return agent


def test_transition_route_override_is_extracted_and_hidden():
    route, cleaned = _extract_next_stage_override(
        "[NEXT_STAGE_OVERRIDE:research-code-generation]\n"
        "Stage-10 route: activate `research-code-generation` next."
    )

    assert route == "research-code-generation"
    assert "NEXT_STAGE_OVERRIDE" not in cleaned
    assert "research-code-generation" in cleaned


def test_research_bundle_has_complete_stage_and_helper_dependencies():
    root = Path(__file__).resolve().parents[1] / "skills"
    registry = SkillRegistry([root])
    master = registry.get("auto-research")
    stages = {step.skill for step in master.metadata.steps}
    assert len(stages) == 12
    names = set(registry.list_skills())
    assert names == {"auto-research"} | stages | {n for n in names if n.startswith("iai-")}
    for name in names:
        skill = registry.get(name)
        dependencies = list(skill.metadata.requires)
        dependencies += [step.skill for step in skill.metadata.steps]
        if skill.metadata.parent_skill:
            dependencies.append(skill.metadata.parent_skill)
        assert all(registry.get(dependency) is not None for dependency in dependencies), name
    light = root / "research-method-optimization/scripts/ml-trainer-light"
    for resource in ("SKILL.md", "scripts/memory.py", "scripts/pareto.py", "scripts/evidence.py"):
        assert (light / resource).is_file()


@pytest.mark.asyncio
async def test_deactivation_route_override_suppresses_sequential_hint():
    active = MagicMock()
    active.name = "research-result-analysis"
    active.path = Path("/skills/auto-research")
    executor = MagicMock()
    executor.get_active_skill.return_value = active
    executor.has_active_helper.return_value = False
    executor.stage_tracking_name.return_value = "research-result-analysis"
    executor.is_legacy_stage_alias.return_value = False
    executor.is_workflow_step_skill.return_value = True
    executor.has_completion_validator.return_value = False
    executor.has_completion_criteria.return_value = False
    executor.validate_completion.return_value = ""
    executor.deactivate_skill.return_value = None
    executor.next_workflow_step.return_value = {"skill": "research-paper-draft"}
    executor.run_step_transition_hook.return_value = (
        "[NEXT_STAGE_OVERRIDE:research-code-generation]\n"
        "Stage-10 route: activate `research-code-generation` next."
    )
    executor.registry.get.side_effect = lambda name: (
        MagicMock() if name == "research-code-generation" else None
    )
    executor.registry.list_skills.return_value = ["research-code-generation"]
    tool = DeactivateSkillTool(executor)

    message = await tool.execute()

    assert "activate_skill('research-code-generation')" in message
    assert "activate_skill('research-paper-draft')" not in message
    assert "NEXT_STAGE_OVERRIDE" not in message


@pytest.mark.asyncio
async def test_terminal_route_override_suppresses_all_next_stage_hints():
    active = MagicMock()
    active.name = "research-novelty-check"
    active.path = Path("/skills/auto-research")
    executor = MagicMock()
    executor.get_active_skill.return_value = active
    executor.has_active_helper.return_value = False
    executor.stage_tracking_name.return_value = "research-novelty-check"
    executor.is_legacy_stage_alias.return_value = False
    executor.is_workflow_step_skill.return_value = True
    executor.has_completion_validator.return_value = False
    executor.has_completion_criteria.return_value = False
    executor.validate_completion.return_value = ""
    executor.deactivate_skill.return_value = None
    executor.next_workflow_step.return_value = {"skill": "research-method-design"}
    executor.run_step_transition_hook.return_value = (
        "[NEXT_STAGE_OVERRIDE:none]\n"
        "M1 candidate terminal decision: ACCEPT_CANDIDATE."
    )
    executor.registry.get.return_value = None
    executor.registry.list_skills.return_value = []
    tool = DeactivateSkillTool(executor)

    message = await tool.execute()

    assert "M1 candidate terminal decision" in message
    assert "activate_skill(" not in message
    assert "NEXT_STAGE_OVERRIDE" not in message


def _write_skill_tree(root: Path) -> Path:
    skills_dir = root / "skills"
    orchestrator = skills_dir / "general-project"
    stages = orchestrator / "stages"
    stages.mkdir(parents=True)

    (orchestrator / "SKILL.md").write_text(
        """---
name: general-project
description: General project workflow
kind: orchestrator
workspace_pattern: "projects/*/workspace"
steps:
  - skill: intake
    description: Understand the user's goal.
  - skill: survey
    description: Gather background information.
  - skill: experiment-run
    description: Run experiments only when evidence is needed.
  - skill: report-draft
    description: Draft the final deliverable.
---
# General Project
Use the steps when useful, but adapt to the request.
""",
        encoding="utf-8",
    )

    for name in [
        "01-intake",
        "02-survey",
        "03-experiment-run",
        "04-report-draft",
    ]:
        (stages / f"{name}.md").write_text(
            f"""---
name: {name}
description: {name} step
---
# {name}
Do this step.
""",
            encoding="utf-8",
        )

    for name in ["provider-helper", "format-helper"]:
        helper = skills_dir / name
        helper.mkdir()
        (helper / "SKILL.md").write_text(
            f"""---
name: {name}
description: Temporary atomic helper {name}
---
# {name}
Help the active workflow without replacing it.
""",
            encoding="utf-8",
        )

    other = skills_dir / "other-project"
    other.mkdir()
    (other / "SKILL.md").write_text(
        """---
name: other-project
description: Another root workflow
kind: orchestrator
steps: []
---
# Other Project
""",
        encoding="utf-8",
    )

    return skills_dir


def test_parse_orchestrator_metadata_steps():
    metadata, _ = parse_skill_md(
        """---
name: demo
description: Demo orchestrator
kind: orchestrator
when_to_use: Use for multi-step demos.
steps:
  - skill: intake
    description: Understand the goal.
  - survey
aliases:
  - old-demo
---
# Demo
"""
    )

    assert metadata.kind == "orchestrator"
    assert metadata.when_to_use == "Use for multi-step demos."
    assert [step.skill for step in metadata.steps] == ["intake", "survey"]
    assert metadata.steps[0].required is None
    assert metadata.aliases == ["old-demo"]


def test_stage_files_register_as_ordinary_skills_without_legacy_aliases(tmp_path):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])

    assert "intake" in registry.list_primary_skills()
    assert "01-intake" not in registry.list_skills()
    assert registry.canonical_name("01-intake") == "01-intake"
    assert registry.get("01-intake") is None

    intake = registry.get("intake")
    assert intake is not None
    assert intake.metadata.parent_skill == "general-project"
    assert intake.metadata.legacy_stage_name is None
    assert intake.metadata.aliases == []


def test_orchestrator_workflow_can_skip_insert_and_track_steps(tmp_path):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    executor = SkillExecutor(agent=_agent(), registry=registry)

    assert executor.activate_skill("general-project") is not None
    context = executor.get_active_workflow_context()
    assert "Active Orchestrator Workflow" in context
    assert "activate_skill('intake')" in context

    assert executor.activate_skill("intake") is not None
    state = executor._workflow_state
    assert state["steps"][0]["skill"] == "intake"
    assert state["steps"][0]["status"] == "doing"
    assert "Suggested next skill: activate_skill('intake')" in executor.get_active_workflow_context()

    result = executor.update_workflow(
        skipped=["experiment-run"],
        inserted=[
            {
                "skill": "dataset-analysis",
                "description": "Analyze an existing dataset supplied by the user.",
            }
        ],
        reason="User only asked for a survey plus lightweight dataset inspection.",
    )

    assert result["ok"] is True
    statuses = {step["skill"]: step["status"] for step in state["steps"]}
    assert statuses["experiment-run"] == "skipped"
    assert statuses["dataset-analysis"] == "todo"
    assert "experiment-run" not in executor.get_unvisited_stages()
    assert "dataset-analysis" in executor.get_active_workflow_context()

    assert executor.activate_skill("survey") is not None
    executor.deactivate_skill()
    result = executor.update_workflow(
        done=["survey"], reason="Survey completed in this workflow."
    )

    assert result["ok"] is True
    assert "survey" in executor._activated_stages
    assert "survey" not in executor.get_unvisited_stages()


def test_workflow_changes_push_status_to_plan_sync_callback(tmp_path):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    agent = _agent()
    synchronized = []
    agent._sync_current_plan_from_workflow = lambda status: synchronized.append(status)
    executor = SkillExecutor(agent=agent, registry=registry)

    assert executor.activate_skill("general-project") is not None
    assert executor.activate_skill("intake") is not None
    executor.complete_workflow_step("intake", result="completed")

    assert synchronized
    intake = next(
        step for step in synchronized[-1]["steps"] if step["skill"] == "intake"
    )
    assert intake["status"] == "done"


def test_next_workflow_step_respects_current_scope(tmp_path, monkeypatch):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    executor = SkillExecutor(agent=_agent(), registry=registry)

    assert executor.activate_skill("general-project") is not None
    monkeypatch.setattr(
        executor,
        "_resolve_critical_stage_ids",
        lambda: {"intake", "survey", "report-draft"},
    )
    executor._activated_stages.add("intake")
    executor.update_workflow(done=["intake"], reason="already completed")
    executor.complete_workflow_step("survey")

    next_step = executor.next_workflow_step()
    assert next_step is not None
    assert next_step["skill"] == "report-draft"

    context = executor.get_active_workflow_context()
    assert "Suggested next skill: activate_skill('report-draft')" in context
    assert "Suggested next skill: activate_skill('experiment-run')" not in context


def test_activate_skill_rejects_out_of_scope_workflow_step(tmp_path, monkeypatch):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    executor = SkillExecutor(agent=_agent(), registry=registry)
    activate = ActivateSkillTool(executor)

    assert asyncio.run(activate.execute("general-project")).startswith("Skill")
    monkeypatch.setattr(
        executor,
        "_resolve_critical_stage_ids",
        lambda: {"intake", "survey", "report-draft"},
    )

    msg = asyncio.run(activate.execute("experiment-run"))
    assert "outside the current task scope" in msg
    assert "activate_skill('intake')" in msg
    assert executor.get_active_skill().name == "general-project"


def test_activate_skill_blocks_skipping_earlier_scoped_workflow_steps(tmp_path, monkeypatch):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    executor = SkillExecutor(agent=_agent(), registry=registry)
    activate = ActivateSkillTool(executor)

    assert asyncio.run(activate.execute("general-project")).startswith("Skill")
    monkeypatch.setattr(
        executor,
        "_resolve_critical_stage_ids",
        lambda: {"intake", "survey", "experiment-run", "report-draft"},
    )
    executor._activated_stages.add("intake")
    executor.update_workflow(done=["intake"], reason="already completed")

    msg = asyncio.run(activate.execute("report-draft"))
    assert "critical stage 'survey' has not been completed yet" in msg
    assert "activate_skill('survey')" in msg
    assert executor.get_active_skill().name == "general-project"


def test_activate_next_stage_requires_deactivating_current_stage_first(
    tmp_path, monkeypatch
):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    executor = SkillExecutor(agent=_agent(), registry=registry)
    activate = ActivateSkillTool(executor)

    assert asyncio.run(activate.execute("general-project")).startswith("Skill")
    monkeypatch.setattr(
        executor,
        "_resolve_critical_stage_ids",
        lambda: {"intake", "survey", "experiment-run", "report-draft"},
    )
    assert "activated" in asyncio.run(activate.execute("intake"))
    executor._workflow_state["orchestrator"] = "auto-research"

    msg = asyncio.run(activate.execute("survey"))

    assert "workflow stage 'intake' is still active" in msg
    assert "Stage transitions require two ordered tool calls" in msg
    assert "First call deactivate_skill() by itself" in msg
    assert "wait for it to succeed" in msg
    assert "activate_skill('survey') in a later tool call" in msg
    assert "same parallel tool batch" in msg
    assert executor.get_active_skill().name == "intake"


def test_activate_earlier_stage_also_requires_deactivating_current_stage_first(
    tmp_path, monkeypatch
):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    executor = SkillExecutor(agent=_agent(), registry=registry)
    activate = ActivateSkillTool(executor)
    deactivate = DeactivateSkillTool(executor)

    assert asyncio.run(activate.execute("general-project")).startswith("Skill")
    monkeypatch.setattr(
        executor,
        "_resolve_critical_stage_ids",
        lambda: {"intake", "survey", "experiment-run", "report-draft"},
    )
    assert "activated" in asyncio.run(activate.execute("intake"))
    assert "deactivated" in asyncio.run(deactivate.execute())
    assert "activated" in asyncio.run(activate.execute("survey"))
    executor._workflow_state["orchestrator"] = "auto-research"

    msg = asyncio.run(activate.execute("intake"))

    assert "workflow stage 'survey' is still active" in msg
    assert "First call deactivate_skill() by itself" in msg
    assert "activate_skill('intake') in a later tool call" in msg
    assert executor.get_active_skill().name == "survey"


def test_non_auto_research_workflow_keeps_direct_stage_transition(
    tmp_path, monkeypatch
):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    executor = SkillExecutor(agent=_agent(), registry=registry)
    activate = ActivateSkillTool(executor)

    assert asyncio.run(activate.execute("general-project")).startswith("Skill")
    monkeypatch.setattr(
        executor,
        "_resolve_critical_stage_ids",
        lambda: {"intake", "survey", "experiment-run", "report-draft"},
    )
    assert "activated" in asyncio.run(activate.execute("intake"))

    msg = asyncio.run(activate.execute("survey"))

    assert "activated" in msg
    assert executor.get_active_skill().name == "survey"


def test_deactivate_hint_skips_out_of_scope_workflow_step(tmp_path, monkeypatch):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    executor = SkillExecutor(agent=_agent(), registry=registry)
    activate = ActivateSkillTool(executor)
    deactivate = DeactivateSkillTool(executor)

    assert "activated" in asyncio.run(activate.execute("general-project"))
    monkeypatch.setattr(
        executor,
        "_resolve_critical_stage_ids",
        lambda: {"intake", "survey", "report-draft"},
    )
    executor._activated_stages.add("intake")
    executor.update_workflow(done=["intake"], reason="already completed")
    assert "activated" in asyncio.run(activate.execute("survey"))

    msg = asyncio.run(deactivate.execute())
    assert "Next workflow step: activate_skill('report-draft')" in msg
    assert "activate_skill('experiment-run')" not in msg


def test_skill_tools_support_followup_revision_without_plan_reset(tmp_path):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    executor = SkillExecutor(agent=_agent("Revise only the draft and citation checks."), registry=registry)
    reset_calls = []
    activate = ActivateSkillTool(executor, reset_plan=lambda: reset_calls.append("reset"))
    deactivate = DeactivateSkillTool(executor)
    update = UpdateWorkflowStepsTool(executor)

    msg = asyncio.run(activate.execute("general-project"))
    assert "activated" in msg
    assert reset_calls == ["reset"]

    msg = asyncio.run(activate.execute("report-draft"))
    assert "activated" in msg
    assert reset_calls == ["reset"]

    msg = asyncio.run(deactivate.execute())
    assert "report-draft" in msg
    statuses = {step["skill"]: step["status"] for step in executor._workflow_state["steps"]}
    assert statuses["report-draft"] == "done"

    msg = asyncio.run(
        update.execute(
            skipped=["experiment-run"],
            inserted=[{"skill": "citation-check", "description": "Verify citations in the revised draft."}],
            reason="Follow-up request only revises an existing draft.",
        )
    )
    assert "skipped:experiment-run" in msg
    assert "inserted:citation-check" in msg

    tool_state = json.dumps(executor._workflow_state)
    assert "citation-check" in tool_state
    assert "Follow-up request only revises" in tool_state


def test_atomic_helpers_overlay_and_restore_orchestrator_workflow(
    tmp_path, monkeypatch
):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    executor = SkillExecutor(agent=_agent(), registry=registry)
    reset_calls = []
    activate = ActivateSkillTool(
        executor,
        reset_plan=lambda: reset_calls.append("reset"),
    )
    deactivate = DeactivateSkillTool(executor)

    assert "activated" in asyncio.run(activate.execute("general-project"))
    assert "activated" in asyncio.run(activate.execute("intake"))
    workflow_before = json.dumps(executor._workflow_state, sort_keys=True)
    workspace_before = executor._current_workspace_key
    family_before = executor._last_skill_family_key

    executor._record_completion_contract_block(
        message="HARD BLOCK: parent workflow issue",
        active_stage="intake",
        validation_skill=executor.get_active_orchestrator(),
        reason="test",
    )

    msg = asyncio.run(activate.execute("provider-helper"))
    assert "Temporary helper" in msg
    assert "## ACTIVE SKILL INSTRUCTIONS\n" in msg
    assert executor.get_active_skill_context(include_workflow=False) in msg
    assert executor.get_active_skill().name == "provider-helper"
    assert executor.get_active_orchestrator().name == "general-project"
    assert reset_calls == ["reset"]
    assert json.dumps(executor._workflow_state, sort_keys=True) == workflow_before
    assert executor._current_workspace_key == workspace_before
    assert executor._last_skill_family_key == family_before

    executor._record_completion_contract_block(
        message="HARD BLOCK: helper issue",
        active_stage="provider-helper",
        validation_skill=executor.get_active_skill(),
        reason="test",
    )
    assert "parent workflow issue" in executor.completion_contract_block_reason()
    assert "helper issue" not in executor.completion_contract_block_reason()

    other_workspace = tmp_path / "other-workspace"
    other_workspace.mkdir()
    executor.bind_workspace_scope(str(other_workspace))
    assert executor._current_workspace_key == str(other_workspace)
    assert executor.get_active_skill() is None
    assert executor.get_active_orchestrator() is None
    assert executor.has_active_helper() is False

    executor.bind_workspace_scope(workspace_before)
    assert executor.activate_skill("intake") is not None
    assert "Temporary helper" in asyncio.run(
        activate.execute("provider-helper")
    )

    validation_target, active_stage = executor._completion_validation_target(
        whole_task=True
    )
    assert validation_target.name == "general-project"
    assert active_stage == ""
    monkeypatch.setattr(
        executor,
        "_incomplete_pipeline_block_message",
        lambda skill: (
            "HARD BLOCK: root workflow incomplete"
            if skill.name == "general-project"
            else None
        ),
    )
    assert executor.validate_completion(reason="task_completion") == (
        "HARD BLOCK: root workflow incomplete"
    )

    helper = registry.get("provider-helper")
    helper.metadata.on_complete = "helper_validate.py"
    owner, stage, hook, _skill_dir = executor._resolve_on_complete_contract(
        whole_task=True
    )
    assert owner.name == "general-project"
    assert stage == ""
    assert hook is None

    msg = asyncio.run(activate.execute("format-helper"))
    assert "Temporary helper" in msg
    assert executor.get_active_skill().name == "format-helper"

    msg = asyncio.run(activate.execute("provider-helper"))
    assert "Deactivate the helper first" in msg
    assert executor.get_active_skill().name == "format-helper"

    assert executor.activate_skill("report-draft") is None
    assert executor.get_active_skill().name == "format-helper"

    msg = asyncio.run(activate.execute("report-draft"))
    assert "Deactivate the helper first" in msg
    assert executor.get_active_skill().name == "format-helper"

    msg = asyncio.run(deactivate.execute())
    assert "Restored suspended skill 'provider-helper'" in msg
    assert executor.get_active_skill_context(include_workflow=False) in msg
    assert executor.get_active_skill().name == "provider-helper"

    msg = asyncio.run(deactivate.execute())
    assert "Restored suspended skill 'intake'" in msg
    assert executor.get_active_skill_context(include_workflow=False) in msg
    assert executor.get_active_skill().name == "intake"
    assert reset_calls == ["reset"]
    assert json.dumps(executor._workflow_state, sort_keys=True) == workflow_before


def test_atomic_helper_between_stages_restores_root_orchestrator(tmp_path):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    executor = SkillExecutor(agent=_agent(), registry=registry)
    activate = ActivateSkillTool(executor)
    deactivate = DeactivateSkillTool(executor)

    assert "activated" in asyncio.run(activate.execute("general-project"))
    assert "activated" in asyncio.run(activate.execute("intake"))
    executor.deactivate_skill()
    assert executor.get_active_skill() is None

    assert "Temporary helper" in asyncio.run(
        activate.execute("provider-helper")
    )
    assert executor.get_active_skill().name == "provider-helper"

    msg = asyncio.run(deactivate.execute())
    assert "Restored suspended skill 'general-project'" in msg
    assert executor.get_active_skill().name == "general-project"


def test_dynamic_atomic_workflow_step_is_not_treated_as_helper(tmp_path):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    executor = SkillExecutor(agent=_agent(), registry=registry)
    reset_calls = []
    activate = ActivateSkillTool(
        executor,
        reset_plan=lambda: reset_calls.append("reset"),
    )
    deactivate = DeactivateSkillTool(executor)

    assert "activated" in asyncio.run(activate.execute("general-project"))
    family_before = executor._last_skill_family_key
    workspace_before = executor._current_workspace_key
    executor._activated_stages.update(
        {"intake", "survey", "experiment-run", "report-draft"}
    )
    executor.update_workflow(
        done=["intake", "survey", "experiment-run", "report-draft"],
        inserted=[
            {
                "skill": "provider-helper",
                "description": "Dynamically inserted provider step.",
            }
        ],
        reason="Provider setup is part of this workflow.",
    )

    msg = asyncio.run(activate.execute("provider-helper"))
    assert "Temporary helper" not in msg
    assert executor.has_active_helper() is False
    statuses = {
        step["skill"]: step["status"] for step in executor._workflow_state["steps"]
    }
    assert statuses["provider-helper"] == "doing"
    assert reset_calls == ["reset"]
    assert executor._last_skill_family_key == family_before
    assert executor._current_workspace_key == workspace_before

    msg = asyncio.run(activate.execute("format-helper"))
    assert "Temporary helper" in msg
    assert executor.get_active_skill().name == "format-helper"
    assert executor.has_active_helper() is True
    assert reset_calls == ["reset"]

    msg = asyncio.run(deactivate.execute())
    assert "Restored suspended skill 'provider-helper'" in msg
    assert executor.get_active_skill().name == "provider-helper"
    statuses = {
        step["skill"]: step["status"] for step in executor._workflow_state["steps"]
    }
    assert statuses["provider-helper"] == "doing"

    asyncio.run(deactivate.execute())
    statuses = {
        step["skill"]: step["status"] for step in executor._workflow_state["steps"]
    }
    assert statuses["provider-helper"] == "done"


def test_pending_dynamic_step_is_visible_to_root_completion(tmp_path):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    executor = SkillExecutor(agent=_agent(), registry=registry)
    assert executor.activate_skill("general-project") is not None
    executor.update_workflow(
        inserted=[
            {
                "skill": "provider-helper",
                "description": "Dynamically inserted provider step.",
            }
        ],
        reason="Provider setup is required.",
    )

    assert "provider-helper" in executor.get_unvisited_stages()
    assert "provider-helper" in executor.get_critical_unvisited_stages()


def test_update_workflow_rejects_unvisited_done_steps(tmp_path):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    executor = SkillExecutor(agent=_agent(), registry=registry)
    assert executor.activate_skill("general-project") is not None

    result = executor.update_workflow(
        done=["intake", "survey"], reason="claimed complete"
    )

    assert result["ok"] is False
    assert result["rejected_done"] == ["intake", "survey"]
    assert executor.get_unvisited_stages()[:2] == ["intake", "survey"]


def test_update_workflow_rejects_done_step_when_completion_validation_fails(
    tmp_path, monkeypatch
):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    executor = SkillExecutor(agent=_agent(), registry=registry)
    assert executor.activate_skill("general-project") is not None
    executor._activated_stages.add("intake")
    monkeypatch.setattr(
        executor,
        "validate_stage_completion",
        lambda _name: "HARD BLOCK: durable review receipt is missing",
    )

    result = executor.update_workflow(
        done=["intake"], reason="claimed complete"
    )

    assert result["ok"] is False
    assert result["rejected_validation"] == {
        "intake": "HARD BLOCK: durable review receipt is missing"
    }
    status = {
        step["skill"]: step["status"]
        for step in executor._workflow_state["steps"]
    }
    assert status["intake"] == "todo"


def test_ad_hoc_insertion_remains_pending_until_evidence_backed_completion(tmp_path):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    executor = SkillExecutor(agent=_agent(), registry=registry)
    assert executor.activate_skill("general-project") is not None

    result = executor.update_workflow(
        skipped=["survey"],
        inserted=[{"skill": "missing-helper"}],
        reason="Adapt workflow.",
    )

    assert result["ok"] is True
    assert executor.get_skip_reason("survey") == "Adapt workflow."
    assert "missing-helper" in executor.get_unvisited_stages()
    assert "missing-helper" in executor.get_critical_unvisited_stages()
    assert executor.mark_stages_completed(
        ["missing-helper"], evidence="Inspected completed helper output."
    ) == ["missing-helper"]
    assert "missing-helper" not in executor.get_unvisited_stages()


def test_noncanonical_step_is_suggested_when_script_omits_it(tmp_path):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    executor = SkillExecutor(agent=_agent(), registry=registry)
    assert executor.activate_skill("general-project") is not None
    executor.update_workflow(
        inserted=[{"skill": "provider-helper"}], reason="Required helper work."
    )
    executor._resolve_critical_stage_ids = lambda: {"intake"}
    executor._activated_stages.add("intake")
    executor.complete_workflow_step("intake")

    assert executor.next_workflow_step()["skill"] == "provider-helper"


def test_malformed_persisted_workflow_order_uses_list_position(tmp_path):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    executor = SkillExecutor(agent=_agent(), registry=registry)
    assert executor.activate_skill("general-project") is not None
    executor._workflow_state["steps"][-1]["order"] = "last"

    assert executor.get_final_stage_id() == "report-draft"


def test_successful_run_reconciles_validated_active_final_stage(tmp_path, monkeypatch):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    executor = SkillExecutor(agent=_agent(), registry=registry)
    assert executor.activate_skill("general-project") is not None
    for stage in ("intake", "survey", "experiment-run"):
        executor._activated_stages.add(stage)
        executor.complete_workflow_step(stage, result="completed")
    assert executor.activate_skill("report-draft") is not None
    validations = []

    def validate_completion(*, reason="validation"):
        validations.append(reason)
        return None

    monkeypatch.setattr(executor, "validate_completion", validate_completion)

    assert executor.reconcile_successful_final_stage() is True
    assert validations == [
        "successful_run_stage_reconciliation",
        "task_completion",
    ]
    final = executor._workflow_state["steps"][-1]
    assert final["status"] == "done"
    assert final["result"] == "completed"


def test_successful_run_reconciliation_rolls_back_on_final_contract(tmp_path, monkeypatch):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    executor = SkillExecutor(agent=_agent(), registry=registry)
    assert executor.activate_skill("general-project") is not None
    for stage in ("intake", "survey", "experiment-run"):
        executor._activated_stages.add(stage)
        executor.complete_workflow_step(stage, result="completed")
    assert executor.activate_skill("report-draft") is not None
    answers = iter([None, "HARD BLOCK: final contract failed"])
    monkeypatch.setattr(
        executor,
        "validate_completion",
        lambda *, reason="validation": next(answers),
    )

    assert executor.reconcile_successful_final_stage() is False
    final = executor._workflow_state["steps"][-1]
    assert final["status"] == "doing"
    assert final["result"] == ""


def test_update_workflow_rejects_active_stage_done(tmp_path):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    executor = SkillExecutor(agent=_agent(), registry=registry)
    assert executor.activate_skill("general-project") is not None
    assert executor.activate_skill("intake") is not None

    result = executor.update_workflow(done=["intake"], reason="claimed complete")

    assert result["ok"] is False
    assert result["rejected_done"] == ["intake"]
    status = {
        step["skill"]: step["status"] for step in executor._workflow_state["steps"]
    }
    assert status["intake"] == "doing"
    assert "intake" in executor.get_unvisited_stages()


def test_update_workflow_rejects_suspended_stage_done(tmp_path):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    executor = SkillExecutor(agent=_agent(), registry=registry)
    assert executor.activate_skill("general-project") is not None
    assert executor.activate_skill("intake") is not None
    assert executor.activate_skill("provider-helper") is not None

    result = executor.update_workflow(done=["intake"], reason="claimed complete")

    assert result["ok"] is False
    assert result["rejected_done"] == ["intake"]


@pytest.mark.parametrize("origin", ["dynamic", "legacy_unclassified"])
def test_noncanonical_step_remains_critical_with_script_filter(tmp_path, origin):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    executor = SkillExecutor(agent=_agent(), registry=registry)
    assert executor.activate_skill("general-project") is not None
    executor.update_workflow(
        inserted=[{"skill": "provider-helper"}],
        reason="Provider setup is required.",
    )
    executor._workflow_state["steps"][-1]["origin"] = origin
    executor._resolve_critical_stage_ids = lambda: {"intake"}

    critical = executor.get_critical_unvisited_stages()

    assert "provider-helper" in critical


def test_mark_stages_completed_updates_canonical_workflow_status(tmp_path):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    executor = SkillExecutor(agent=_agent(), registry=registry)
    assert executor.activate_skill("general-project") is not None
    critical = {step["skill"] for step in executor._workflow_state["steps"]}
    executor._resolve_critical_stage_ids = lambda: critical

    marked = executor.mark_stages_completed(["intake"], evidence="goal exists")

    assert marked == ["intake"]
    status = {
        step["skill"]: step["status"] for step in executor._workflow_state["steps"]
    }
    assert status["intake"] == "done"


def test_inserted_unvisited_step_cannot_start_done(tmp_path):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    executor = SkillExecutor(agent=_agent(), registry=registry)
    assert executor.activate_skill("general-project") is not None

    executor.update_workflow(
        inserted=[{"skill": "provider-helper", "status": "done"}],
        reason="insert provider work",
    )

    status = {
        step["skill"]: step["status"] for step in executor._workflow_state["steps"]
    }
    assert status["provider-helper"] == "todo"


def test_inserted_activated_step_cannot_bypass_done_validation(tmp_path):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    executor = SkillExecutor(agent=_agent(), registry=registry)
    assert executor.activate_skill("general-project") is not None
    executor._activated_stages.add("provider-helper")

    executor.update_workflow(
        inserted=[{"skill": "provider-helper", "status": "done"}],
        reason="insert provider work",
    )

    status = {
        step["skill"]: step["status"] for step in executor._workflow_state["steps"]
    }
    assert status["provider-helper"] == "todo"


def test_inserted_skipped_step_is_not_unvisited(tmp_path):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    executor = SkillExecutor(agent=_agent(), registry=registry)
    assert executor.activate_skill("general-project") is not None

    executor.update_workflow(
        inserted=[{"skill": "provider-helper", "status": "skipped"}],
        reason="Provider work is out of scope.",
    )

    assert "provider-helper" not in executor.get_unvisited_stages()
    assert "provider-helper" in executor.get_skipped_stages()


def test_rejected_done_update_is_transactional(tmp_path):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    executor = SkillExecutor(agent=_agent(), registry=registry)
    assert executor.activate_skill("general-project") is not None

    result = executor.update_workflow(
        done=["intake"],
        skipped=["survey"],
        inserted=[{"skill": "provider-helper"}],
        reason="Mixed update",
    )

    assert result["ok"] is False
    status = {
        step["skill"]: step["status"] for step in executor._workflow_state["steps"]
    }
    assert status["survey"] == "todo"
    assert "provider-helper" not in status


def test_root_deactivation_preserves_completion_ownership(tmp_path):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    executor = SkillExecutor(agent=_agent(), registry=registry)
    assert executor.activate_skill("general-project") is not None

    executor.deactivate_skill()

    owner, stage = executor._completion_validation_target(whole_task=True)
    assert owner.name == "general-project"
    assert stage == ""
    assert executor.has_history() is True


def test_direct_stage_workflow_plan_projects_parent_workflow_status(tmp_path):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    registry.get("general-project").metadata.plan_projection = "canonical"
    executor = SkillExecutor(agent=_agent(), registry=registry)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "workflow_plan.json").write_text(
        json.dumps({
            "schema_version": 1,
            "planned_stages": ["survey", "experiment-run"],
            "rationale": "delegated subset",
        }),
        encoding="utf-8",
    )
    executor.bind_workspace_scope(str(workspace))
    executor._completed_stages.add("intake")
    executor._save_workflow_state()
    plan_before = (workspace / "workflow_plan.json").read_bytes()

    assert executor.activate_skill("survey") is not None
    status = executor.get_active_workflow_status()

    assert status["workflow"]["id"] == "general-project"
    assert status["workflow"]["plan_projection"] is None
    assert [step["step_id"] for step in status["steps"]] == [
        "intake", "survey", "experiment-run", "report-draft",
    ]
    assert [step["status"] for step in status["steps"]] == [
        "done", "doing", "todo", "todo",
    ]
    assert status["progress"]["label"] == "1/4 workflow steps"
    assert status["next_step"]["skill"] == "experiment-run"

    executor.complete_workflow_step("survey", result="completed")
    executor.deactivate_skill()
    assert (workspace / "workflow_plan.json").read_bytes() == plan_before
    assert [
        step["status"] for step in executor.get_active_workflow_status()["steps"]
    ] == ["done", "done", "todo", "todo"]
    resumed = SkillExecutor(agent=_agent(), registry=registry)
    resumed.bind_workspace_scope(str(workspace))
    assert [
        step["status"] for step in resumed.get_active_workflow_status()["steps"]
    ] == ["done", "done", "todo", "todo"]


@pytest.mark.parametrize(
    "payload",
    [
        ["survey"],
        {"planned_stages": ["survey", 17]},
        {"planned_stages": "survey"},
        {"planned_stages": None},
    ],
)
def test_malformed_direct_workflow_plan_fails_closed(tmp_path, payload):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    executor = SkillExecutor(agent=_agent(), registry=registry)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "workflow_plan.json").write_text(
        json.dumps(payload),
        encoding="utf-8",
    )
    executor.bind_workspace_scope(str(workspace))

    assert executor._load_workflow_plan() is None
    assert executor.get_active_workflow_status() == {}


def test_direct_stage_status_matches_parent_workflow_shape(tmp_path):
    from copanion.contracts.events import workflow_shape_signature

    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    registry.get("general-project").metadata.steps[1].id = "custom-survey-id"
    parent = SkillExecutor(agent=_agent(), registry=registry)
    child = SkillExecutor(agent=_agent(), registry=registry)
    workspace = tmp_path / "child"
    workspace.mkdir()
    (workspace / "workflow_plan.json").write_text(
        json.dumps({
            "planned_stages": ["survey", "experiment-run"],
        }),
        encoding="utf-8",
    )

    assert parent.activate_skill("general-project") is not None
    child.bind_workspace_scope(str(workspace))
    child._completed_stages.add("intake")
    assert child.activate_skill("survey") is not None

    parent_status = parent.get_active_workflow_status()
    child_status = child.get_active_workflow_status()
    assert workflow_shape_signature(child_status) == workflow_shape_signature(
        parent_status
    )
    assert [step["status"] for step in child_status["steps"]] == [
        "done", "doing", "todo", "todo",
    ]
    assert child_status["steps"][1]["step_id"] == "custom-survey-id"


def test_interrupted_direct_stage_is_not_reported_complete_after_restart(tmp_path):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "workflow_plan.json").write_text(
        json.dumps({
            "planned_stages": ["survey", "experiment-run"],
        }),
        encoding="utf-8",
    )
    first = SkillExecutor(agent=_agent(), registry=registry)
    first.bind_workspace_scope(str(workspace))
    first._completed_stages.add("intake")
    first._save_workflow_state()
    assert first.activate_skill("survey") is not None

    resumed = SkillExecutor(agent=_agent(), registry=registry)
    resumed.bind_workspace_scope(str(workspace))
    assert [
        step["status"] for step in resumed.get_active_workflow_status()["steps"]
    ] == ["done", "todo", "todo", "todo"]
    assert resumed.get_critical_unvisited_stages() == [
        "survey", "experiment-run",
    ]


def test_reset_live_state_does_not_resurrect_persisted_orchestrator(tmp_path):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    executor = SkillExecutor(agent=_agent(), registry=registry)
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    assert executor.activate_skill("general-project") is not None
    executor.bind_workspace_scope(str(workspace))
    assert executor.get_active_orchestrator().name == "general-project"

    executor.reset_live_state()
    executor.bind_workspace_scope(str(workspace))

    assert executor.get_active_orchestrator() is None
    assert executor.can_overlay_atomic_helper("provider-helper") is False

    executor.reset_live_state()
    assert executor._workflow_state["orchestrator"] is None
    assert executor._last_skill_family_key is None


def test_workspace_with_different_orchestrator_clears_live_stage(tmp_path):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    executor = SkillExecutor(agent=_agent(), registry=registry)
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()

    assert executor.activate_skill("general-project") is not None
    executor.bind_workspace_scope(str(first))
    assert executor.activate_skill("intake") is not None

    executor._workflow_states_by_ws[str(second)] = {
        "orchestrator": "other-project",
        "steps": [],
    }
    executor._hydrated_workflow_keys.add(str(second))
    executor.bind_workspace_scope(str(second))

    assert executor.get_active_skill() is None
    assert executor.get_active_orchestrator() is None


def test_fresh_workspace_rebind_clears_live_workflow_owner(tmp_path):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    executor = SkillExecutor(agent=_agent(), registry=registry)
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()

    assert executor.activate_skill("general-project") is not None
    executor.bind_workspace_scope(str(first))
    assert executor.activate_skill("intake") is not None
    executor.bind_workspace_scope(str(second))

    assert executor.get_active_skill() is None
    assert executor.get_active_orchestrator() is None


def test_stage_scoped_pipeline_state_hides_later_steps(tmp_path):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    executor = SkillExecutor(agent=_agent(), registry=registry)

    assert executor.activate_skill("general-project") is not None
    assert executor.activate_skill("intake") is not None

    task_state = executor.render_reflection_pipeline_state()
    assert "intake" in task_state
    assert "survey" in task_state
    assert "report-draft" in task_state

    stage_state = executor.render_reflection_pipeline_state(scope="skill")
    assert "intake" in stage_state
    # Later stages only start once this one closes, so requiring them here
    # would make the stage impossible to exit.
    assert "survey" not in stage_state
    assert "report-draft" not in stage_state
    assert "Suggested next skill" not in stage_state
    assert "never a reason to keep this stage open" in stage_state


def test_orchestrator_exit_still_sees_every_unfinished_step(tmp_path):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    executor = SkillExecutor(agent=_agent(), registry=registry)

    assert executor.activate_skill("general-project") is not None

    # The orchestrator has no step of its own, so its completion really does
    # depend on the whole pipeline and must not be scoped down.
    stage_state = executor.render_reflection_pipeline_state(scope="skill")
    assert "survey" in stage_state
    assert "report-draft" in stage_state
    assert "never a reason to keep this stage open" not in stage_state


def _advance_to_report_draft(executor):
    for name in ["intake", "survey", "experiment-run", "report-draft"]:
        assert executor.activate_skill(name) is not None
        executor.deactivate_skill()


def test_revisiting_a_stage_without_edits_keeps_downstream_work(tmp_path, monkeypatch):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    executor = SkillExecutor(agent=_agent(), registry=registry)
    assert executor.activate_skill("general-project") is not None
    _advance_to_report_draft(executor)

    monkeypatch.setattr(type(executor), "_workspace_fingerprint", lambda self: "stable")
    assert executor.activate_skill("survey") is not None
    executor.deactivate_skill()

    statuses = {s["skill"]: s["status"] for s in executor._workflow_state["steps"]}
    assert statuses["report-draft"] != "todo"
    assert "report-draft" in executor.get_activated_stage_names()


def test_revisiting_a_stage_and_editing_invalidates_downstream(tmp_path, monkeypatch):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    executor = SkillExecutor(agent=_agent(), registry=registry)
    assert executor.activate_skill("general-project") is not None
    _advance_to_report_draft(executor)

    fingerprint = {"value": "before"}
    monkeypatch.setattr(
        type(executor), "_workspace_fingerprint", lambda self: fingerprint["value"]
    )
    assert executor.activate_skill("survey") is not None
    # The watch must survive activation's own _save_workflow_state call.
    assert executor._rollback_watch is not None
    fingerprint["value"] = "after"
    executor.deactivate_skill()

    statuses = {s["skill"]: s["status"] for s in executor._workflow_state["steps"]}
    assert statuses["report-draft"] == "todo"
    assert "report-draft" not in executor.get_activated_stage_names()


def test_workspace_fingerprint_ignores_declared_volatile_json_fields(
    tmp_path,
    monkeypatch,
):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    executor = SkillExecutor(agent=_agent(), registry=registry)
    orchestrator = registry.get("general-project")
    executor._active_orchestrator = orchestrator
    orchestrator.metadata.workflow_fingerprint_ignore_paths = ["LSM/status.md"]
    orchestrator.metadata.workflow_fingerprint_ignore_json_fields = {
        "LSM/state.json": ["updated_at", "current_activity", "budget"]
    }
    workspace = tmp_path / "workspace"
    lsm = workspace / "LSM"
    lsm.mkdir(parents=True)
    state_path = lsm / "state.json"
    status_path = lsm / "status.md"
    state_path.write_text(json.dumps({
        "current_milestone": 2,
        "current_activity": "before",
        "updated_at": "before",
        "budget": {"remaining_seconds": 100},
    }))
    status_path.write_text("100 seconds remain")
    monkeypatch.setattr(
        executor,
        "get_active_workspace_path",
        lambda: str(workspace),
    )
    before = executor._workspace_fingerprint()

    state_path.write_text(json.dumps({
        "current_milestone": 2,
        "current_activity": "heartbeat",
        "updated_at": "after",
        "budget": {"remaining_seconds": 40},
    }))
    status_path.write_text("40 seconds remain")
    assert executor._workspace_fingerprint() == before

    payload = json.loads(state_path.read_text())
    payload["current_milestone"] = 3
    state_path.write_text(json.dumps(payload))
    assert executor._workspace_fingerprint() != before


def test_unverifiable_workspace_invalidates_downstream_immediately(tmp_path, monkeypatch):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    executor = SkillExecutor(agent=_agent(), registry=registry)
    assert executor.activate_skill("general-project") is not None
    _advance_to_report_draft(executor)

    # No readable workspace means the revisit cannot be proven harmless.
    monkeypatch.setattr(type(executor), "_workspace_fingerprint", lambda self: None)
    assert executor.activate_skill("survey") is not None

    statuses = {s["skill"]: s["status"] for s in executor._workflow_state["steps"]}
    assert statuses["report-draft"] == "todo"
    assert executor._rollback_watch is None


def test_helper_skill_exit_does_not_discard_the_revisit_watch(tmp_path, monkeypatch):
    registry = SkillRegistry([_write_skill_tree(tmp_path)])
    executor = SkillExecutor(agent=_agent(), registry=registry)
    assert executor.activate_skill("general-project") is not None
    _advance_to_report_draft(executor)

    fingerprint = {"value": "before"}
    monkeypatch.setattr(
        type(executor), "_workspace_fingerprint", lambda self: fingerprint["value"]
    )
    assert executor.activate_skill("survey") is not None
    assert executor._rollback_watch is not None

    # A helper skill leaving mid-revisit must not end the watch, or edits made
    # after it would never invalidate downstream work.
    assert executor.activate_skill("provider-helper") is not None
    executor.deactivate_skill()
    assert executor._rollback_watch is not None

    fingerprint["value"] = "after"
    executor.deactivate_skill()

    statuses = {s["skill"]: s["status"] for s in executor._workflow_state["steps"]}
    assert statuses["report-draft"] == "todo"
