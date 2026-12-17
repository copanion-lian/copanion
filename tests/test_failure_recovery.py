"""Tests for the failure tracker (deterministic loop detector) and the
``escalate_blocked`` tool."""

from __future__ import annotations

import os

import pytest

from copanion.core.failure_tracker import (
    FailureRecord,
    adaptive_replan_hint,
    evaluate_failures,
)
from copanion.core.plan import PlanStep, TaskPlan
from copanion.tools.escalation import EscalateBlockedTool


# ── evaluate_failures ─────────────────────────────────────────────────


def _rec(tool="t", key="k", msg="err"):
    return FailureRecord(tool_name=tool, key_arg=key, error_excerpt=msg)


def test_evaluate_empty_history():
    decision = evaluate_failures([])
    assert decision.level == "none"
    assert decision.message == ""


def test_evaluate_single_failure_no_escalation():
    decision = evaluate_failures([_rec()])
    assert decision.level == "none"
    assert decision.repeat_count == 1


def test_evaluate_two_identical_failures_suggests():
    history = [_rec(), _rec()]
    decision = evaluate_failures(history)
    assert decision.level == "suggest"
    assert decision.repeat_count == 2
    assert "same failure repeated" in decision.message.lower()
    # Raw error excerpt is passed through verbatim so the LLM can diagnose.
    assert "err" in decision.message


def test_evaluate_three_identical_failures_forces_strategy_change():
    history = [_rec()] * 3
    decision = evaluate_failures(history)
    assert decision.level == "force"
    assert decision.repeat_count == 3
    assert "STRATEGY MUST CHANGE" in decision.message
    assert "escalate_blocked" in decision.message


def test_evaluate_five_identical_failures_demands_escalation():
    history = [_rec()] * 5
    decision = evaluate_failures(history)
    assert decision.level == "escalate"
    assert decision.repeat_count == 5
    assert "ESCALATION REQUIRED" in decision.message
    assert "escalate_blocked" in decision.message


def test_evaluate_run_breaks_on_different_tool():
    history = [_rec(tool="A"), _rec(tool="A"), _rec(tool="B")]
    decision = evaluate_failures(history)
    assert decision.level == "none"
    assert decision.repeat_count == 1


def test_evaluate_run_breaks_on_different_key():
    history = [_rec(key="x"), _rec(key="x"), _rec(key="y")]
    decision = evaluate_failures(history)
    assert decision.level == "none"
    assert decision.repeat_count == 1


def test_evaluate_only_tail_run_counts():
    # 2x A then 3x B → tail run of length 3 → force-level on B.
    history = [_rec(tool="A"), _rec(tool="A")] + [_rec(tool="B")] * 3
    decision = evaluate_failures(history)
    assert decision.level == "force"
    assert decision.repeat_count == 3


def test_evaluate_includes_raw_error_in_force_message():
    history = [_rec(msg="FileNotFoundError: /no/such/path")] * 3
    decision = evaluate_failures(history)
    assert "FileNotFoundError" in decision.message


def test_evaluate_runs_are_error_agnostic():
    # Different error excerpts but same (tool, key) → still a run.
    # Semantic interpretation is the LLM's job, not the tracker's.
    history = [
        _rec(msg="timed out"),
        _rec(msg="connection refused"),
        _rec(msg="503 service unavailable"),
    ]
    decision = evaluate_failures(history)
    assert decision.level == "force"
    assert decision.repeat_count == 3


def test_changing_validation_failures_request_model_owned_replan():
    history = [
        FailureRecord(
            tool_name="execute_command",
            key_arg="validate evidence",
            error_excerpt="coverage is stale",
            failure_class="validation_failed",
            workflow_stage="research-experiment-run",
        ),
        FailureRecord(
            tool_name="execute_command",
            key_arg="validate receipts",
            error_excerpt="receipt binding is stale",
            failure_class="validation_failed",
            workflow_stage="research-experiment-run",
        ),
    ]

    hint = adaptive_replan_hint(history)

    assert "ADAPTIVE REPLAN CHECKPOINT" in hint
    assert "continue repair, narrow scope" in hint
    assert "must not use unvalidated results downstream" in hint


def test_adaptive_replan_does_not_cross_workflow_stages():
    history = [
        FailureRecord(
            "execute_command", "first", "blocked", "validation_failed", "stage-a"
        ),
        FailureRecord(
            "execute_command", "second", "blocked", "validation_failed", "stage-b"
        ),
    ]

    assert adaptive_replan_hint(history) == ""


# ── EscalateBlockedTool ───────────────────────────────────────────────


@pytest.fixture
def tmp_workspace(tmp_path):
    return str(tmp_path)


@pytest.fixture
def tool_factory(tmp_workspace):
    state = {"plan": None}

    def make_tool(plan=None):
        state["plan"] = plan
        return EscalateBlockedTool(
            get_plan=lambda: state["plan"],
            set_plan=lambda p: state.update(plan=p),
            get_workspace_dir=lambda: tmp_workspace,
        ), state

    return make_tool


@pytest.mark.asyncio
async def test_escalate_rejects_too_few_attempts(tool_factory):
    tool, _ = tool_factory()
    out = await tool.execute(
        summary="stuck on pdf",
        attempts=["tried once"],
        last_error="boom",
        recommended_action="skip_step",
    )
    assert "at least 3" in out


@pytest.mark.asyncio
async def test_escalate_rejects_invalid_action(tool_factory):
    tool, _ = tool_factory()
    out = await tool.execute(
        summary="x",
        attempts=["a", "b", "c"],
        last_error="boom",
        recommended_action="give_up",
    )
    assert "invalid recommended_action" in out


@pytest.mark.asyncio
async def test_escalate_writes_diagnostic(tool_factory, tmp_workspace):
    tool, _ = tool_factory()
    out = await tool.execute(
        summary="build_paper_tex keeps producing bad math envs",
        attempts=[
            "Re-ran build_paper_tex with --template ACL",
            "Manually inspected draft.md for math typos",
            "Tried generic template",
        ],
        last_error="! Bad math environment delimiter at line 42",
        hypotheses=["wrap_math_lines double-wraps existing \\(...\\)"],
        recommended_action="skip_step",
        step_id=13,
    )
    assert "Escalation recorded" in out
    blocked_dir = os.path.join(tmp_workspace, "blocked_steps")
    assert os.path.isdir(blocked_dir)
    files = os.listdir(blocked_dir)
    assert len(files) == 1
    contents = open(os.path.join(blocked_dir, files[0])).read()
    assert "step 13" in contents
    assert "wrap_math_lines" in contents
    assert "Bad math environment" in contents


@pytest.mark.asyncio
async def test_escalate_marks_plan_step_skipped(tool_factory):
    plan = TaskPlan(
        goal="finish the paper",
        steps=[
            PlanStep(id=1, description="compile pdf", status="doing"),
            PlanStep(id=2, description="review output", status="todo"),
        ],
    )
    tool, state = tool_factory(plan=plan)
    out = await tool.execute(
        summary="latex compile broken",
        attempts=["a", "b", "c"],
        last_error="x",
        recommended_action="skip_step",
        step_id=1,
    )
    assert "marked `skipped`" in out
    updated = state["plan"]
    target = next(s for s in updated.steps if s.id == 1)
    assert target.status == "skipped"
    assert "escalated:" in (target.result or "")


@pytest.mark.asyncio
async def test_escalate_rejects_abort_plan(tool_factory):
    plan = TaskPlan(
        goal="finish the paper",
        steps=[PlanStep(id=1, description="x", status="doing")],
    )
    tool, state = tool_factory(plan=plan)
    out = await tool.execute(
        summary="catastrophic",
        attempts=["a", "b", "c"],
        last_error="x",
        recommended_action="abort_plan",
        step_id=1,
    )
    assert "invalid recommended_action" in out
    assert state["plan"].steps[0].status == "doing"


@pytest.mark.asyncio
async def test_escalate_rejects_defer_to_next_run(tool_factory):
    plan = TaskPlan(
        goal="finish the paper",
        steps=[PlanStep(id=1, description="validate evidence", status="doing")],
    )
    tool, state = tool_factory(plan=plan)

    out = await tool.execute(
        summary="evidence rebuild requires a clean next run",
        attempts=["rebuilt rows", "rebuilt receipts", "reran validation"],
        last_error="provenance mismatch",
        recommended_action="defer_to_next_run",
        step_id=1,
    )

    assert "invalid recommended_action" in out
    assert state["plan"].steps[0].status == "doing"


@pytest.mark.asyncio
async def test_escalate_returns_semantic_recovery_guidance(tool_factory):
    plan = TaskPlan(
        goal="finish the paper",
        steps=[PlanStep(id=1, description="validate evidence", status="doing")],
    )
    tool, state = tool_factory(plan=plan)

    out = await tool.execute(
        summary="one evidence source cannot be verified",
        attempts=["retried source", "checked metadata", "used alternate index"],
        last_error="source unavailable",
        recommended_action="skip_step",
        step_id=1,
    )

    assert "run remains active" in out
    assert "repair, narrow or remove unsupported material, pivot" in out
    assert "cannot make the overall plan terminal" in out
    assert state["plan"].steps[0].status == "doing"


@pytest.mark.asyncio
async def test_escalate_ignores_legacy_terminal_callback(tmp_workspace):
    requested = []
    tool = EscalateBlockedTool(
        get_plan=lambda: None,
        set_plan=lambda _plan: None,
        get_workspace_dir=lambda: tmp_workspace,
        request_terminal_stop=requested.append,
    )

    out = await tool.execute(
        summary="blocked operation",
        attempts=["a", "b", "c"],
        last_error="x",
        recommended_action="skip_step",
    )

    assert "run remains active" in out
    assert requested == []


@pytest.mark.asyncio
async def test_escalate_no_plan_still_writes_diagnostic(tool_factory, tmp_workspace):
    tool, _ = tool_factory(plan=None)
    out = await tool.execute(
        summary="no plan but stuck",
        attempts=["a", "b", "c"],
        last_error="x",
        recommended_action="ask_human",
        step_id=0,
    )
    assert "Escalation recorded" in out
    blocked_dir = os.path.join(tmp_workspace, "blocked_steps")
    assert os.path.isdir(blocked_dir)
