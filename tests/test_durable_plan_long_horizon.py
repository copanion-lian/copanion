from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from copanion.core.agent import Agent
from copanion.core.completion.decision import CompletionDecision, CompletionStatus
from copanion.core.plan import PlanEvidence, TaskPlan
from copanion.core.runtime.planning import public_plan
from copanion.core.runtime.services import AgentLoopControlService


class _NoopLLM:
    _INJECTED_MSG_PREFIXES = ("[[AGENT_HINT:",)

    def validate_config(self) -> bool:
        return True


class _DurablePlanScriptedLLM(_NoopLLM):
    """Scripted LLM for realistic resume/reconcile agent-loop tests."""

    def __init__(self, *, scenario: str):
        self.scenario = scenario
        self.workspace_judge_calls = 0
        self.planner_calls = 0
        self.main_calls = 0
        self.dynamic_hints: list[str] = []
        self.main_prompt_texts: list[str] = []

    async def call(self, **kwargs: Any) -> dict[str, Any]:
        system = kwargs.get("system_prompt", "") or ""
        if "You decide whether a user's new request continues" in system:
            self.workspace_judge_calls += 1
            return {
                "content": json.dumps({
                    "request_kind": "continuation",
                    "reuse": True,
                    "workspace_index": 0,
                    "confidence": 0.95,
                    "scope": "pipeline_resume",
                    "rationale": "The user is continuing the same durable task.",
                }),
                "tool_calls": None,
                "usage": {},
            }
        if "You are a task planner" in system:
            self.planner_calls += 1
            return {"content": "DIRECT", "tool_calls": None, "usage": {}}
        if "task quality/completion inspector" in system:
            return {
                "content": '{"is_complete": true, "next_action": null}',
                "tool_calls": None,
                "usage": {},
            }
        if "You are judging" in system:
            return {"content": "A", "tool_calls": None, "usage": {}}

        messages = kwargs.get("messages") or []
        self.main_prompt_texts.append(
            "\n\n".join(str(m.get("content") or "") for m in messages if isinstance(m, dict))
        )
        dynamic_hint = ""
        if messages and isinstance(messages[-1], dict):
            content = messages[-1].get("content") or ""
            if str(content).startswith("[[AGENT_HINT: Active Context]]"):
                dynamic_hint = str(content)
        self.dynamic_hints.append(dynamic_hint)

        self.main_calls += 1
        if self.scenario == "resume_and_extend":
            return self._resume_and_extend_response()
        if self.scenario == "completed_plan_extension":
            return self._completed_plan_extension_response()
        raise AssertionError(f"unknown scenario: {self.scenario}")

    def _resume_and_extend_response(self) -> dict[str, Any]:
        if self.main_calls == 1:
            assert "## Durable Plan Reconciliation" in self.main_prompt_texts[-1]
            assert "## Plan Status" in self.main_prompt_texts[-1]
            assert "## Durable Plan Reconciliation" in self.dynamic_hints[-1]
            assert "## Plan Status" in self.dynamic_hints[-1]
            assert "Cached Context Frame: Plan" not in self.dynamic_hints[-1]
            return {
                "content": "I will preserve the existing progress and add the requested risk matrix.",
                "tool_calls": [{
                    "id": "plan-extend-1",
                    "name": "plan_task",
                    "input": {
                        "goal": "AI safety literature review with deployment risk matrix",
                        "steps": [
                            {
                                "id": 1,
                                "description": "Define research question and scope",
                                "status": "done",
                                "result": "Scope locked to long-horizon AI safety deployment risks.",
                                "evidence": [{
                                    "type": "manual_reason",
                                    "ref": "seed:scope",
                                    "timestamp": 1780000000.0,
                                    "summary": "Original scope persisted from prior run.",
                                }],
                            },
                            {
                                "id": 2,
                                "description": "Collect source candidates",
                                "status": "done",
                                "result": "Candidate list exists.",
                            },
                            {
                                "id": 3,
                                "description": "Screen sources and remove weak entries",
                                "status": "done",
                                "result": "Weak entries removed.",
                            },
                            {
                                "id": 4,
                                "description": "Extract evidence table",
                                "status": "done",
                                "result": "Evidence table drafted.",
                            },
                            {
                                "id": 5,
                                "description": "Draft findings synthesis",
                                "status": "doing",
                            },
                            {
                                "id": 6,
                                "description": "Add limitations and uncertainty notes",
                                "status": "todo",
                            },
                            {
                                "id": 7,
                                "description": "Build final report artifact",
                                "status": "todo",
                            },
                            {
                                "id": 8,
                                "description": "Verify citations and factual claims",
                                "status": "todo",
                            },
                            {
                                "id": 9,
                                "description": "Add deployment risk matrix requested in continuation",
                                "status": "todo",
                            },
                        ],
                    },
                }],
                "usage": {},
            }
        assert "## Durable Plan Reconciliation" not in self.dynamic_hints[-1]
        return {
            "content": "Updated the durable plan to include the deployment risk matrix.",
            "tool_calls": None,
            "usage": {},
        }

    def _completed_plan_extension_response(self) -> dict[str, Any]:
        if self.main_calls == 1:
            assert "## Durable Plan Reconciliation" in self.main_prompt_texts[-1]
            assert "All steps are complete" in self.main_prompt_texts[-1]
            assert "## Durable Plan Reconciliation" in self.dynamic_hints[-1]
            assert "All steps are complete" in self.dynamic_hints[-1]
            assert "Cached Context Frame: Plan" not in self.dynamic_hints[-1]
            return {
                "content": "The previous plan is complete; I will append the new comparison task first.",
                "tool_calls": [{
                    "id": "plan-extend-complete-1",
                    "name": "plan_task",
                    "input": {
                        "goal": "Completed report with added competitor comparison",
                        "steps": [
                            {
                                "id": idx,
                                "description": desc,
                                "status": "done",
                                "result": "Completed in prior run.",
                                "evidence": [{
                                    "type": "manual_reason",
                                    "ref": f"seed:done:{idx}",
                                    "timestamp": 1780000000.0 + idx,
                                    "summary": "Persisted completed work.",
                                }],
                            }
                            for idx, desc in enumerate([
                                "Collect product requirements",
                                "Map user workflows",
                                "Draft architecture",
                                "Write implementation notes",
                                "Prepare final answer",
                            ], start=1)
                        ] + [{
                            "id": 6,
                            "description": "Add competitor comparison requested after completion",
                            "status": "todo",
                        }],
                    },
                }],
                "usage": {},
            }
        assert "## Durable Plan Reconciliation" not in self.dynamic_hints[-1]
        return {
            "content": "Appended the competitor comparison as follow-up work before finalizing.",
            "tool_calls": None,
            "usage": {},
        }


async def _noop_async(*args: Any, **kwargs: Any) -> None:
    return None


async def _accept_completion(**kwargs: Any) -> CompletionDecision:
    return CompletionDecision(status=CompletionStatus.PASS, source="test")


def _shown_plans(events: list[dict[str, Any]]) -> list[list[str]]:
    return [
        [step["description"] for step in event["plan"]["steps"]]
        for event in events if event["type"] == "plan_update"
    ]


def _make_seed_plan(*, complete: bool = False) -> TaskPlan:
    if complete:
        plan = TaskPlan(goal="Completed product strategy report")
        for desc in [
            "Collect product requirements",
            "Map user workflows",
            "Draft architecture",
            "Write implementation notes",
            "Prepare final answer",
        ]:
            step = plan.add_step(desc, status="done")
            step.result = "Completed in prior run."
            step.evidence.append(PlanEvidence(
                type="manual_reason",
                ref=f"seed:{step.id}",
                timestamp=1780000000.0 + step.id,
                summary="Persisted completed work.",
            ))
        return plan

    plan = TaskPlan(goal="AI safety literature review")
    for desc in [
        "Define research question and scope",
        "Collect source candidates",
        "Screen sources and remove weak entries",
        "Extract evidence table",
    ]:
        step = plan.add_step(desc, status="done")
        step.result = (
            "Scope locked to long-horizon AI safety deployment risks."
            if step.id == 1
            else f"{desc} completed."
        )
        step.evidence.append(PlanEvidence(
            type="manual_reason",
            ref=f"seed:{step.id}",
            timestamp=1780000000.0 + step.id,
            summary="Persisted completed work.",
        ))
    plan.add_step("Draft findings synthesis", status="doing")
    plan.add_step("Add limitations and uncertainty notes", status="todo")
    plan.add_step("Build final report artifact", status="todo")
    plan.add_step("Verify citations and factual claims", status="todo")
    return plan


def _prepare_runtime_agent(llm: _DurablePlanScriptedLLM, session_id: str) -> Agent:
    agent = Agent(llm, tools=[], max_steps=4, memory_manager=None, debug=False)
    agent.set_session_id(session_id)
    agent._reset_browser_state = _noop_async
    agent._maybe_compact = _noop_async
    agent._build_system_prompt = lambda soul_context="", **kwargs: "system"
    agent._completion_contract_failure_reason = lambda task: None
    agent._completion_controller.evaluate_completion = _accept_completion
    agent._finalize_task = _noop_async
    return agent


@pytest.fixture(autouse=True)
def _isolated_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    monkeypatch.setenv("AGENT_CACHE_POLICY_ENABLED", "false")
    from copanion.utils.config import get_settings

    settings = get_settings()
    settings.file_base_path = str(tmp_path)
    settings.agent_cache_policy_enabled = False
    yield settings


@pytest.mark.asyncio
async def test_long_horizon_resume_reconciles_partial_plan_and_appends_extension(tmp_path: Path):
    session_id = "session_long_resume"
    seed = Agent(_NoopLLM(), tools=[], debug=False)
    seed.set_session_id(session_id)
    await seed._resolve_and_apply_workspace(
        "Build a detailed AI safety literature review with evidence tables"
    )
    workspace = Path(seed._exec_ctx.workspace_root)
    seed._set_current_plan(_make_seed_plan())

    llm = _DurablePlanScriptedLLM(scenario="resume_and_extend")
    agent = _prepare_runtime_agent(llm, session_id)

    events = [
        event
        async for event in agent.run_stream(
            "Continue the AI safety literature review and add a deployment risk matrix."
        )
    ]

    final_events = [event for event in events if event["type"] == "final_result"]
    assert final_events
    assert "deployment risk matrix" in final_events[-1]["content"]
    assert llm.workspace_judge_calls == 1
    assert llm.planner_calls == 1
    assert llm.main_calls == 2

    payload = json.loads((workspace / "plan.json").read_text(encoding="utf-8"))
    steps = payload["plan"]["steps"]
    assert len(steps) == 9
    assert steps[0]["result"] == "Scope locked to long-horizon AI safety deployment risks."
    assert steps[-1]["description"] == "Add deployment risk matrix requested in continuation"
    # Viewers get this request's steps, not the four an earlier one finished.
    assert _shown_plans(events) == [[
        "Draft findings synthesis",
        "Add limitations and uncertainty notes",
        "Build final report artifact",
        "Verify citations and factual claims",
        "Add deployment risk matrix requested in continuation",
    ]]
    assert payload["plan"]["goal"] == "AI safety literature review with deployment risk matrix"


@pytest.mark.asyncio
async def test_long_horizon_completed_plan_is_revised_before_followup_final(tmp_path: Path):
    session_id = "session_long_completed"
    seed = Agent(_NoopLLM(), tools=[], debug=False)
    seed.set_session_id(session_id)
    await seed._resolve_and_apply_workspace(
        "Build a complete product strategy report for a developer tool"
    )
    workspace = Path(seed._exec_ctx.workspace_root)
    seed._set_current_plan(_make_seed_plan(complete=True))

    llm = _DurablePlanScriptedLLM(scenario="completed_plan_extension")
    agent = _prepare_runtime_agent(llm, session_id)

    events = [
        event
        async for event in agent.run_stream(
            "The report is good; now add a competitor comparison section."
        )
    ]

    assert any(
        event["type"] == "tool_result" and event.get("tool_name") == "plan_task"
        for event in events
    )
    final_events = [event for event in events if event["type"] == "final_result"]
    assert final_events
    assert "competitor comparison" in final_events[-1]["content"]
    assert llm.planner_calls == 1

    payload = json.loads((workspace / "plan.json").read_text(encoding="utf-8"))
    steps = payload["plan"]["steps"]
    assert len(steps) == 6
    assert steps[-1]["description"] == "Add competitor comparison requested after completion"
    assert steps[-1]["status"] == "todo"
    assert _shown_plans(events) == [["Add competitor comparison requested after completion"]]


def test_a_plan_left_by_an_earlier_request_shows_only_what_this_one_does():
    agent = SimpleNamespace(_current_plan=_make_seed_plan())
    agent._plan_before_run = (public_plan(agent._current_plan), agent._current_plan.finished_steps())
    control = AgentLoopControlService(agent)

    def shown():
        event = control.plan_update_event(None, None)
        return event and [(s["description"], s["status"]) for s in event["plan"]["steps"]]

    # Loaded, but not taken up: nothing to show.
    assert shown() is None
    # A step finished during this request stays, and so does a new step that
    # got the number of an old one.
    plan = agent._current_plan
    plan.steps = plan.steps[1:5]
    plan.steps[0].description = "Search again"
    plan.steps[-1].status = "done"
    assert shown() == [("Search again", "done"), ("Draft findings synthesis", "done")]
    assert shown() is None
    # A run restored in the middle owns the whole plan.
    agent._plan_before_run = None
    plan.steps[-1].status = "doing"
    assert len(shown()) == 4


@pytest.mark.asyncio
async def test_set_current_workspace_rebinds_durable_plan_scope(tmp_path: Path):
    session_id = "session_plan_rebind"
    agent = Agent(_NoopLLM(), tools=[], debug=False)
    agent.set_session_id(session_id)
    task = (
        "[deep research] Summarize AI Scientist progress.\n"
        'use this dir as workspace: "deepsearch20260420v4"'
    )
    agent.context.state.current_task = task
    await agent._resolve_and_apply_workspace(task)
    original_workspace = Path(agent._exec_ctx.workspace_root)
    agent._set_current_plan(_make_seed_plan())

    explicit_workspace = tmp_path / "deepsearch20260420v4"
    explicit_workspace.mkdir()
    result = await agent.tools["set_current_workspace"].execute(
        path=str(explicit_workspace),
        rationale="Use the user-requested workspace.",
    )

    assert json.loads(result)["status"] == "ok"
    assert agent._exec_ctx.workspace_root == str(explicit_workspace)
    assert agent.context.get_environment_state("active_workspace") == str(explicit_workspace)
    assert (explicit_workspace / "plan.json").exists()
    assert (explicit_workspace / "task.json").exists()

    status = json.loads((tmp_path / "sessions" / session_id / "status.json").read_text())
    assert status["active_workspace_root"] == str(explicit_workspace)
    assert status["current_workspace_root"] == str(explicit_workspace)
    assert status["active_plan_path"] == str(explicit_workspace / "plan.json")
    assert status["task_workspaces"]["T001"]["workspace_root"] == str(explicit_workspace)

    rebound_plan = json.loads((explicit_workspace / "plan.json").read_text(encoding="utf-8"))
    assert rebound_plan["workspace_root"] == str(explicit_workspace)
    assert rebound_plan["task_id"] == "T001"
    assert rebound_plan["plan"]["goal"] == "AI safety literature review"
    assert original_workspace != explicit_workspace
