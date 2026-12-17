"""Successful activation returns instructions once; failed gates expose none."""

from __future__ import annotations

from typing import Any, List
from unittest.mock import MagicMock

import pytest

from copanion.tools.skill_tools import ActivateSkillTool


pytestmark = pytest.mark.asyncio


def _make_tool(skill_returns_instructions: str = "SKILL BODY — long markdown") -> ActivateSkillTool:
    """Build an ActivateSkillTool with a mock executor whose
    ``activate_skill`` returns the given text (simulating successful
    activation). The registry surface is mocked to report an empty
    active skill so the stage-transition validators are no-ops."""
    executor = MagicMock()
    executor.get_active_skill.return_value = None  # no current skill → no transition checks
    executor.activate_skill.return_value = skill_returns_instructions
    executor.get_active_skill_context.return_value = skill_returns_instructions
    executor._activated_stages = set()
    executor.get_critical_unvisited_stages.return_value = []
    executor.registry = MagicMock()
    executor.registry.get.return_value = MagicMock()
    executor.registry.list_skills.return_value = ["some-skill"]
    executor.run_step_transition_guard.return_value = None
    executor.consume_pre_activation_advisory.return_value = ""
    return ActivateSkillTool(executor=executor)


async def test_activate_skill_result_contains_full_instructions_after_success() -> None:
    body = "SKILL INSTRUCTION BODY " + "X" * 50_000
    tool = _make_tool(body)
    result = await tool.execute(skill_name="some-skill")
    assert result.endswith("## ACTIVE SKILL INSTRUCTIONS\n" + body)
    assert result.count(body) == 1
    assert "Cached Context Frame" not in result
    tool._executor.activate_skill.assert_called_once_with("some-skill")


async def test_activate_skill_error_path_unchanged() -> None:
    """When the skill isn't found, the error message still lists
    available skills — this pathway was not touched by the dedup."""
    executor = MagicMock()
    executor.get_active_skill.return_value = None
    executor._activated_stages = set()
    executor.get_critical_unvisited_stages.return_value = []
    executor.activate_skill.return_value = None  # simulate "not found"
    executor.registry = MagicMock()
    executor.registry.get.return_value = None
    executor.registry.list_skills.return_value = ["skill-a", "skill-b"]
    executor.run_step_transition_guard.return_value = None
    tool = ActivateSkillTool(executor=executor)

    result = await tool.execute(skill_name="nonexistent")

    assert "not found" in result
    assert "skill-a" in result and "skill-b" in result


async def test_activate_skill_master_skill_still_resets_plan() -> None:
    """Master-skill activation still triggers the plan-reset path and
    returns the CRITICAL plan_task reminder — dedup must not drop
    operational guidance."""
    plan_resets: List[bool] = []
    activations: List[str] = []

    executor = MagicMock()
    executor.get_active_skill.return_value = None
    executor._activated_stages = set()
    executor.get_critical_unvisited_stages.return_value = []
    executor.activate_skill.return_value = "body"
    executor.registry = MagicMock()
    executor.registry.get.return_value = MagicMock()
    executor.registry.list_skills.return_value = ["auto-research"]
    executor.run_step_transition_guard.return_value = None

    tool = ActivateSkillTool(
        executor=executor,
        reset_plan=lambda: plan_resets.append(True),
        on_master_skill_activated=lambda name: activations.append(name),
    )

    result = await tool.execute(skill_name="auto-research")

    # Side effects fired.
    assert plan_resets == [True]
    assert activations == ["auto-research"]
    # Operational guidance preserved.
    assert "plan has been RESET" in result
    assert "plan_task" in result
    assert result.endswith("## ACTIVE SKILL INSTRUCTIONS\nbody")


async def test_pre_activation_guard_blocks_before_executor_mutation() -> None:
    executor = MagicMock()
    executor.get_active_skill.return_value = None
    executor._activated_stages = set()
    executor._workflow_state = {}
    executor.workflow_stage_order.return_value = None
    executor.registry = MagicMock()
    executor.registry.get.return_value = MagicMock()
    executor.registry.list_skills.return_value = ["experiment-run"]
    executor.run_step_transition_guard.return_value = "M3 RESERVE ACTIVE"
    tool = ActivateSkillTool(executor=executor)

    result = await tool.execute(skill_name="experiment-run")

    assert "M3 RESERVE ACTIVE" in result
    executor.activate_skill.assert_not_called()
    executor.get_active_skill_context.assert_not_called()
    assert "## ACTIVE SKILL INSTRUCTIONS" not in result


async def test_pre_activation_checkpoint_reaches_model_without_blocking() -> None:
    tool = _make_tool()
    tool._executor.consume_pre_activation_advisory.return_value = (
        "MODEL-OWNED TIME CHECKPOINT: choose the complete remaining path"
    )

    result = await tool.execute(skill_name="some-skill")

    assert "Pre-activation checkpoint" in result
    assert "MODEL-OWNED TIME CHECKPOINT" in result
    tool._executor.activate_skill.assert_called_once_with("some-skill")


async def test_activate_already_active_stage_is_noop() -> None:
    executor = MagicMock()
    current = MagicMock()
    current.name = "some-skill"
    executor.get_active_skill.return_value = current
    executor.can_overlay_atomic_helper.return_value = False
    executor.has_active_helper.return_value = False
    executor._tracking_name_for_input.return_value = "some-skill"
    executor.workflow_stage_id.return_value = "some-skill"
    executor.registry.list_skills.return_value = ["some-skill"]
    tool = ActivateSkillTool(executor=executor)

    result = await tool.execute(skill_name="some-skill")

    assert "already active" in result
    executor.run_step_transition_guard.assert_not_called()
    executor.activate_skill.assert_not_called()
