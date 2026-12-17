"""Tests for the plan_task batched-done substantiation logic.

The validator blocks marking 2+ steps as ``done`` in one call when they
were ``todo`` (the anti-hallucination rule). Two substantiation paths
unblock that rejection:

  1. Skill-stage match — the step description names a ``Stage N`` whose
     skill sub-skill was activated.
  2. Action-history match — recent tool calls plausibly carried out
     the step (keyword overlap with the tool name / input / output).

These tests exercise the new action-history path while preserving the
existing skill-stage path and the rejection of unsubstantiated mass
todo→done.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, List

import pytest

from copanion.core.agent import Agent
from copanion.core.plan import PlanEvidence, TaskPlan
from copanion.tools.plan_tool import (
    PlanTaskTool,
    _step_keywords,
    _step_substantiated_by_history,
    normalize_plan_steps_from_workflow,
    plan_is_canonical_workflow_projection,
)


# ── Helpers ────────────────────────────────────────────────────────


def _run_async(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _make_tool(
    *,
    activated_stages: List[str] | None = None,
    action_history: List[Dict[str, Any]] | None = None,
) -> tuple[PlanTaskTool, Dict[str, Any]]:
    """Build a PlanTaskTool wired to in-memory state.

    Returns (tool, state) where state["plan"] is the current plan.
    """
    state: Dict[str, Any] = {"plan": None}

    def _get_plan():
        return state["plan"]

    def _set_plan(p):
        state["plan"] = p

    tool = PlanTaskTool(
        get_plan=_get_plan,
        set_plan=_set_plan,
        get_skill_stages=lambda: activated_stages or [],
        get_activated_stages=lambda: activated_stages or [],
        get_action_history=(lambda: list(action_history)) if action_history is not None else None,
    )
    return tool, state


def _create_plan_via_tool(tool: PlanTaskTool, steps: List[Dict[str, Any]], goal: str = "Test goal") -> str:
    return _run_async(tool.execute(goal=goal, steps=steps))


def test_plan_schema_has_provider_compatible_object_root():
    tool, _ = _make_tool()
    schema = tool.input_schema
    assert schema["type"] == "object"
    assert not {"oneOf", "anyOf", "allOf", "enum", "const", "not"} & schema.keys()
    assert {"steps", "step_updates"} <= schema["properties"].keys()


@pytest.mark.parametrize("arguments", [{}, {"goal": "No plan steps supplied"}])
def test_missing_plan_payload_is_rejected_without_state_mutation(arguments):
    tool, state = _make_tool()
    result = json.loads(_run_async(tool.execute(**arguments)))
    assert result["status"] == "error"
    assert "steps or step_updates" in result["message"]
    assert state["plan"] is None


def test_partial_updates_preserve_other_steps_and_evidence():
    tool, state = _make_tool()
    _create_plan_via_tool(tool, [
        {"id": 1, "description": "Run baseline", "status": "doing",
         "result": "Initial measurement", "evidence": [{"type": "artifact_exists", "ref": "metrics.json"}]},
        {"id": 2, "description": "Write summary", "status": "todo"},
    ])
    first = state["plan"].steps[0].to_dict()
    result = json.loads(_run_async(tool.execute(step_updates=[{"id": 2, "status": "doing"}])))
    assert result["status"] == "ok"
    assert result["changed_step_ids"] == [2]
    assert "plan" not in result
    assert result["plan_location"] == "Active Context > Plan Status"
    assert state["plan"].steps[0].to_dict() == first
    assert state["plan"].steps[1].description == "Write summary"
    assert state["plan"].steps[1].status == "doing"


@pytest.mark.parametrize("updates", [
    [{"id": 1, "status": "doing"}, {"id": 99, "status": "doing"}],
    [{"id": 1, "status": "doing"}, {"id": 1, "result": "duplicate"}],
    [{"id": 1, "status": ["doing"]}],
    [{"id": True, "status": "doing"}],
    [{"id": 1, "unexpected": "field"}],
    [{"id": 1, "evidence": "invalid"}],
    [],
])
def test_invalid_partial_update_does_not_mutate_plan(updates):
    tool, state = _make_tool()
    _create_plan_via_tool(tool, [{"id": 1, "description": "Run experiment", "status": "todo"}])
    before = state["plan"].to_dict()
    result = json.loads(_run_async(tool.execute(step_updates=updates)))
    assert result["status"] == "error"
    assert state["plan"].to_dict() == before


def test_partial_updates_require_existing_plan_and_exclude_full_list():
    tool, state = _make_tool()
    assert json.loads(_run_async(tool.execute(step_updates=[{"id": 1, "status": "doing"}])))['status'] == 'error'
    assert state["plan"] is None
    _create_plan_via_tool(tool, [{"id": 1, "description": "Run experiment", "status": "todo"}])
    result = json.loads(_run_async(tool.execute(steps=[], step_updates=[{"id": 1, "status": "doing"}])))
    assert result["status"] == "error"
    assert state["plan"].steps[0].status == "todo"


def test_partial_update_still_requires_positive_completion_evidence(monkeypatch):
    monkeypatch.setenv("PLAN_EVIDENCE_STRICT", "1")
    tool, state = _make_tool()
    _create_plan_via_tool(tool, [{"id": 1, "description": "Run baseline model", "status": "doing"}])
    result = json.loads(_run_async(tool.execute(step_updates=[{"id": 1, "status": "done"}])))
    assert result["status"] == "error"
    assert "positive evidence" in result["message"]
    assert "plan" not in result
    assert state["plan"].steps[0].status == "doing"


def test_large_plan_create_noop_and_rejection_do_not_echo_full_plan():
    tool, state = _make_tool()
    steps = [{"id": i, "description": f"Action {i}: " + "long task description " * 50, "status": "todo"}
             for i in range(1, 21)]
    created = json.loads(_create_plan_via_tool(tool, steps))
    noop = json.loads(_run_async(tool.execute(steps=steps)))
    rejected = json.loads(_run_async(tool.execute(steps=steps[:1])))
    assert noop["noop"] is True
    assert noop["changed_step_ids"] == []
    assert rejected["status"] == "error"
    for result in (created, noop, rejected):
        assert "plan" not in result
        assert "long task description" not in json.dumps(result)
        assert len(json.dumps(result)) < 600
    assert len(state["plan"].steps) == 20


# ── _step_keywords unit tests ──────────────────────────────────────


def test_step_keywords_filters_stopwords_and_short_tokens():
    out = _step_keywords("Take a screenshot of the Business tab content")
    assert "screenshot" in out
    assert "business" in out
    assert "tab" in out
    # Stopwords / short tokens dropped.
    assert "the" not in out
    assert "a" not in out
    assert "of" not in out


def test_step_keywords_dedupes_and_lowercases():
    out = _step_keywords("Open the Open Page and Open it")
    # Only one "open" survives despite three appearances.
    assert out.count("open") == 1


def test_step_keywords_drops_pure_numbers():
    out = _step_keywords("Run experiment 42 with 100 examples")
    # Pure-numeric tokens never make it past the regex (it requires
    # a leading letter), so ensure no all-digit keyword survives.
    assert all(not k.isdigit() for k in out)


def test_plan_evidence_accepts_iso_timestamp_with_timezone():
    evidence = PlanEvidence.from_dict({
        "type": "manual_reason",
        "ref": "plan_step:1",
        "timestamp": "2026-06-05T00:12:21+0800",
        "summary": "done",
    })

    assert evidence.timestamp == pytest.approx(1780589541.0)


def test_workflow_status_is_authoritative_for_matching_plan_steps():
    state: Dict[str, Any] = {"plan": None}
    workflow = {
        "steps": [
            {
                "skill": "research-latex-export",
                "description": "Export LaTeX, bibliography, and final deliverables.",
                "status": "doing",
                "result": "",
            },
            {
                "skill": "research-presentation-review",
                "description": "Review every rendered PDF page and route visual repairs.",
                "status": "todo",
                "result": "",
            },
        ]
    }
    tool = PlanTaskTool(
        get_plan=lambda: state["plan"],
        set_plan=lambda plan: state.__setitem__("plan", plan),
        get_workflow_status=lambda: workflow,
    )

    result = json.loads(_create_plan_via_tool(tool, [
        {
            "id": 1,
            "description": "Run research-latex-export",
            "status": "skipped",
            "result": "tooling unavailable",
        },
        {
            "id": 2,
            "description": "Run research-presentation-review on the final rendered PDF",
            "status": "done",
            "result": "deferred",
        },
    ]))

    assert result["status"] == "ok"
    assert [step.status for step in state["plan"].steps] == ["doing", "todo"]
    assert [step.result for step in state["plan"].steps] == [None, None]
    assert "workflow-aligned plan step" in result["notes"]


def test_workflow_status_does_not_mutate_fuzzy_description_match():
    raw_steps = [{
        "id": 1,
        "description": "Review PDF citations requested by the user",
        "status": "todo",
    }]
    workflow = {"steps": [{
        "skill": "research-presentation-review",
        "description": "Review rendered PDF pages and citations",
        "status": "done",
        "result": "canonical review completed",
    }]}

    assert normalize_plan_steps_from_workflow(raw_steps, workflow) == 0
    assert raw_steps[0]["status"] == "todo"


def test_workflow_status_does_not_match_stage_name_as_substring():
    raw_steps = [{"description": "Preview intake form", "status": "todo"}]
    workflow = {"steps": [{"skill": "view", "status": "done"}]}

    assert normalize_plan_steps_from_workflow(raw_steps, workflow) == 0


def test_workflow_sync_counts_result_and_evidence_mutations():
    raw_steps = [{
        "description": "Run research-latex-export",
        "status": "done",
    }]
    workflow = {"steps": [{
        "skill": "research-latex-export",
        "status": "done",
        "result": "Export validated.",
    }]}

    assert normalize_plan_steps_from_workflow(raw_steps, workflow) == 1
    assert raw_steps[0]["result"] == "Export validated."
    assert raw_steps[0]["evidence"][0]["ref"] == "research-latex-export"


def test_agent_workflow_sync_rebuilds_aggregated_plan_projection():
    agent = Agent.__new__(Agent)
    agent._current_plan = TaskPlan.from_dict({
        "goal": "Complete research",
        "time_strategy": "Preserve validation time",
        "steps": [{
            "id": 1,
            "description": "Research and publish the paper",
            "status": "doing",
        }],
    })
    synced = []
    agent._sync_current_plan_to_disk = lambda: synced.append(True)
    workflow = {
        "workflow": {
            "id": "research-workflow",
            "goal": "research-workflow",
            "kind": "orchestrator",
            "plan_projection": "canonical",
        },
        "steps": [
            {
                "skill": "research-topic-init",
                "description": "Initialize the topic",
                "status": "done",
                "result": "Topic frozen",
            },
            {
                "skill": "research-paper-draft",
                "description": "Draft the paper",
                "status": "doing",
            },
        ],
    }

    Agent._sync_current_plan_from_workflow(agent, workflow)

    assert agent._current_plan.goal == "Complete research"
    assert agent._current_plan.time_strategy == "Preserve validation time"
    assert [step.status for step in agent._current_plan.steps] == ["done", "doing"]
    assert [step.description for step in agent._current_plan.steps] == [
        "research-topic-init: Initialize the topic",
        "research-paper-draft: Draft the paper",
    ]
    assert synced == [True]


def test_agent_workflow_sync_projects_only_planned_stages():
    agent = Agent.__new__(Agent)
    agent._current_plan = TaskPlan.from_dict({
        "goal": "Complete research",
        "steps": [{
            "id": 1,
            "description": "Research and publish the paper",
            "status": "doing",
        }],
    })
    synced = []
    agent._sync_current_plan_to_disk = lambda: synced.append(True)
    workflow = {
        "workflow": {
            "id": "auto-research",
            "kind": "orchestrator",
            "plan_projection": "canonical",
            "planned_stages": [
                "research-topic-init",
                "research-paper-draft",
            ],
        },
        "steps": [
            {
                "skill": "research-topic-init",
                "description": "Initialize the topic",
                "status": "done",
            },
            {
                "skill": "research-method-design",
                "description": "Design the method",
                "status": "todo",
            },
            {
                "skill": "research-paper-draft",
                "description": "Draft the paper",
                "status": "doing",
            },
        ],
    }

    Agent._sync_current_plan_from_workflow(agent, workflow)

    assert [step.description for step in agent._current_plan.steps] == [
        "research-topic-init: Initialize the topic",
        "research-paper-draft: Draft the paper",
    ]
    assert [step.status for step in agent._current_plan.steps] == ["done", "doing"]
    assert synced == [True]


def test_agent_workflow_sync_preserves_independent_orchestrator_plan():
    agent = Agent.__new__(Agent)
    agent._current_plan = TaskPlan.from_dict({
        "goal": "Complete project",
        "steps": [{
            "id": 1,
            "description": "Aggregate project work",
            "status": "doing",
        }],
    })
    synced = []
    agent._sync_current_plan_to_disk = lambda: synced.append(True)
    workflow = {
        "orchestrator": "general-project",
        "steps": [{
            "skill": "project-init",
            "description": "Initialize the project",
            "status": "done",
        }],
    }

    Agent._sync_current_plan_from_workflow(agent, workflow)

    assert agent._current_plan.steps[0].description == "Aggregate project work"
    assert agent._current_plan.steps[0].status == "doing"
    assert synced == []


def test_agent_workflow_sync_preserves_nonterminal_other_orchestrator_plan():
    agent = Agent.__new__(Agent)
    agent._current_plan = TaskPlan.from_dict({
        "goal": "Complete project",
        "steps": [{
            "id": 1,
            "description": "Aggregate project work",
            "status": "doing",
        }],
    })
    synced = []
    agent._sync_current_plan_to_disk = lambda: synced.append(True)
    workflow = {
        "orchestrator": "general-project",
        "steps": [{
            "skill": "project-init",
            "description": "Initialize the project",
            "status": "doing",
        }],
    }

    Agent._sync_current_plan_from_workflow(agent, workflow)

    assert agent._current_plan.steps[0].description == "Aggregate project work"
    assert agent._current_plan.steps[0].status == "doing"
    assert synced == []


def test_independent_plan_mentioning_stage_is_not_normalized():
    agent = Agent.__new__(Agent)
    agent._current_plan = TaskPlan.from_dict({
        "goal": "Aggregate project",
        "steps": [{
            "id": 1,
            "description": "Run project-init and complete external review",
            "status": "doing",
        }],
    })
    synced = []
    agent._sync_current_plan_to_disk = lambda: synced.append(True)
    workflow = {
        "workflow": {
            "id": "general-project",
            "kind": "orchestrator",
            "plan_projection": None,
        },
        "steps": [{"skill": "project-init", "status": "done"}],
    }

    Agent._sync_current_plan_from_workflow(agent, workflow)

    assert agent._current_plan.steps[0].status == "doing"
    assert synced == []


def test_canonical_workflow_projection_requires_stage_order():
    workflow = {
        "steps": [
            {"skill": "research-topic-init"},
            {"skill": "research-paper-draft"},
        ],
    }
    reversed_steps = [
        {"description": "research-paper-draft: Draft"},
        {"description": "research-topic-init: Initialize"},
    ]

    assert not plan_is_canonical_workflow_projection(reversed_steps, workflow)


def test_plan_debounce_rechecks_changed_workflow_status():
    state: Dict[str, Any] = {"plan": None}
    workflow = {
        "steps": [{
            "skill": "research-latex-export",
            "description": "Export LaTeX and PDF.",
            "status": "todo",
            "result": "",
        }]
    }
    tool = PlanTaskTool(
        get_plan=lambda: state["plan"],
        set_plan=lambda plan: state.__setitem__("plan", plan),
        get_workflow_status=lambda: workflow,
    )
    payload = [{
        "id": 1,
        "description": "Run research-latex-export",
        "status": "todo",
    }]
    _create_plan_via_tool(tool, payload)
    workflow["steps"][0]["status"] = "done"
    workflow["steps"][0]["result"] = "exported"

    result = json.loads(_create_plan_via_tool(tool, payload))

    assert result.get("noop") is not True
    assert state["plan"].steps[0].status == "done"


def test_incomplete_workflow_rejects_terminal_overall_plan():
    state: Dict[str, Any] = {"plan": None}
    workflow = {
        "steps": [
            {"skill": "stage-a", "status": "done", "result": "complete"},
            {"skill": "stage-b", "status": "todo", "result": ""},
        ]
    }
    tool = PlanTaskTool(
        get_plan=lambda: state["plan"],
        set_plan=lambda plan: state.__setitem__("plan", plan),
        get_workflow_status=lambda: workflow,
    )
    _create_plan_via_tool(tool, [{
        "id": 1,
        "description": "Complete the overall project",
        "status": "doing",
    }])

    result = json.loads(_create_plan_via_tool(tool, [{
        "id": 1,
        "description": "Complete the overall project",
        "status": "done",
        "result": "finished",
        "evidence": [{
            "type": "manual_reason",
            "ref": "plan_step:1",
            "summary": "all work complete",
        }],
    }]))

    assert result["status"] == "error"
    assert "canonical workflow still has 1 incomplete step" in result["message"]
    assert state["plan"].steps[0].status == "doing"


def test_incomplete_workflow_allows_intermediate_plan_progress():
    state: Dict[str, Any] = {"plan": None}
    workflow = {"steps": [{"skill": "stage-a", "status": "todo"}]}
    tool = PlanTaskTool(
        get_plan=lambda: state["plan"],
        set_plan=lambda plan: state.__setitem__("plan", plan),
        get_workflow_status=lambda: workflow,
    )

    result = json.loads(_create_plan_via_tool(tool, [
        {"id": 1, "description": "Prepare inputs", "status": "doing"},
        {"id": 2, "description": "Complete the overall project", "status": "todo"},
    ]))

    assert result["status"] == "ok"


# ── _step_substantiated_by_history unit tests ──────────────────────


def test_history_match_by_tool_name():
    history = [
        {"tool_name": "screenshot", "tool_input": {}, "tool_output": "Screenshot captured"},
    ]
    assert _step_substantiated_by_history(
        "Take a screenshot of the page", history
    )


def test_history_match_by_tool_output_substring():
    history = [
        {"tool_name": "click", "tool_input": {"selector": "text=Business"},
         "tool_output": "Successfully clicked element: text=Business"},
    ]
    assert _step_substantiated_by_history(
        "Navigate to the Business tab and ensure its content is visible",
        history,
    )


def test_history_no_match_when_unrelated_tools_only():
    history = [
        {"tool_name": "calculate", "tool_input": {"expr": "2+2"}, "tool_output": "4"},
    ]
    assert not _step_substantiated_by_history(
        "Take a screenshot of the page", history,
    )


def test_history_match_with_underscore_tool_name():
    """``get_text`` should match a step that mentions "text"."""
    history = [
        {"tool_name": "get_text", "tool_input": {"selector": "body"},
         "tool_output": "Page body text"},
    ]
    assert _step_substantiated_by_history(
        "Capture the page text content", history,
    )


def test_history_window_excludes_old_calls():
    # Pad the history with 50 unrelated calls; the screenshot is at
    # the very front, so it falls outside the default 30-call window.
    history = [{"tool_name": "screenshot", "tool_input": {}, "tool_output": "ok"}]
    history += [
        {"tool_name": "calculate", "tool_input": {}, "tool_output": str(i)}
        for i in range(50)
    ]
    assert not _step_substantiated_by_history(
        "Take a screenshot of the page", history,
    )


def test_history_only_stopword_step_falls_back_to_any_call():
    # Step with no content words after stopword filtering — falls back
    # to "any tool call in the window substantiates".
    history = [{"tool_name": "noop", "tool_input": {}, "tool_output": ""}]
    # "do it" filters to nothing → fallback path.
    assert _step_substantiated_by_history("do it", history)


# ── End-to-end: PlanTaskTool.execute ────────────────────────────────


_GNEWS_STEPS_TODO = [
    {"id": 1, "description": "Open the Google News homepage and wait for the page to load",
     "status": "todo"},
    {"id": 2, "description": "Navigate to the Business tab and ensure its content is visible",
     "status": "todo"},
    {"id": 3, "description": "Take a screenshot of the Business tab content",
     "status": "todo"},
]


_GNEWS_STEPS_ALL_DONE = [
    {"id": 1, "description": "Open the Google News homepage and wait for the page to load",
     "status": "done", "result": "Opened Google News homepage."},
    {"id": 2, "description": "Navigate to the Business tab and ensure its content is visible",
     "status": "done", "result": "Clicked the Business tab."},
    {"id": 3, "description": "Take a screenshot of the Business tab content",
     "status": "done", "result": "Captured screenshot."},
]


def test_batched_done_blocked_without_substantiation():
    """No skill stages, no action history → batched todo→done is rejected."""
    tool, _state = _make_tool(activated_stages=[], action_history=[])
    _create_plan_via_tool(tool, _GNEWS_STEPS_TODO)
    res = json.loads(_run_async(tool.execute(steps=_GNEWS_STEPS_ALL_DONE)))
    assert res["status"] == "error"
    assert "Cannot mark" in res["message"]
    assert "never started" in res["message"]


def test_plan_tool_calls_setter_after_step_mutation():
    """The setter is the agent's persistence boundary for durable plans."""
    state: Dict[str, Any] = {"plan": None, "snapshots": []}

    def _get_plan():
        return state["plan"]

    def _set_plan(plan):
        state["plan"] = plan
        state["snapshots"].append(plan.to_dict())

    tool = PlanTaskTool(get_plan=_get_plan, set_plan=_set_plan)

    res = json.loads(_run_async(tool.execute(
        goal="Build report",
        steps=[{"id": 1, "description": "Collect evidence", "status": "todo"}],
    )))

    assert res["status"] == "ok"
    assert state["snapshots"][-1]["steps"][0]["description"] == "Collect evidence"
    assert state["snapshots"][-1]["steps"][0]["status"] == "todo"


def test_batched_done_allowed_when_action_history_substantiates():
    """The Google News reproducer: navigate + click + screenshot in
    history should unblock the batched done."""
    history = [
        {"tool_name": "navigate", "tool_input": {"url": "https://news.google.com/home"},
         "tool_output": "Navigated to Google News"},
        {"tool_name": "click", "tool_input": {"selector": "text=Business"},
         "tool_output": "Successfully clicked element: text=Business"},
        {"tool_name": "screenshot", "tool_input": {},
         "tool_output": "Screenshot captured of Business tab"},
    ]
    tool, _state = _make_tool(activated_stages=[], action_history=history)
    _create_plan_via_tool(tool, _GNEWS_STEPS_TODO)
    res = json.loads(_run_async(tool.execute(steps=_GNEWS_STEPS_ALL_DONE)))
    assert res["status"] == "ok", f"expected ok, got: {res}"
    assert res["progress"] == "3/3 done"


def test_batched_done_allowed_when_skill_stage_substantiates():
    """Backward compat: the legacy skill-stage path still unblocks."""
    steps_todo = [
        {"id": 1, "description": "Stage 1 — query analysis", "status": "todo"},
        {"id": 2, "description": "Stage 2 — source collection", "status": "todo"},
        {"id": 3, "description": "Stage 3 — synthesis", "status": "todo"},
    ]
    steps_done = [
        {**s, "status": "done", "result": "ok"} for s in steps_todo
    ]
    tool, _state = _make_tool(
        activated_stages=["01-query-analysis", "02-source-collection", "03-synthesis"],
        action_history=[],
    )
    _create_plan_via_tool(tool, steps_todo)
    res = json.loads(_run_async(tool.execute(steps=steps_done)))
    assert res["status"] == "ok"
    assert res["progress"] == "3/3 done"


def test_batched_done_allowed_with_mixed_substantiation():
    """A plan where stage-substantiation covers one step and
    history-substantiation covers the other."""
    steps_todo = [
        {"id": 1, "description": "Stage 1 — search literature", "status": "todo"},
        {"id": 2, "description": "Take a screenshot of the results", "status": "todo"},
    ]
    steps_done = [
        {**s, "status": "done", "result": "ok"} for s in steps_todo
    ]
    history = [
        {"tool_name": "screenshot", "tool_input": {}, "tool_output": "Screenshot captured"},
    ]
    tool, _state = _make_tool(
        activated_stages=["01-search-literature"],
        action_history=history,
    )
    _create_plan_via_tool(tool, steps_todo)
    res = json.loads(_run_async(tool.execute(steps=steps_done)))
    assert res["status"] == "ok"


def test_unsubstantiated_steps_still_rejected():
    """Two steps without any substantiation path → reject (the
    anti-hallucination guard still works)."""
    steps_todo = [
        {"id": 1, "description": "Compose a poem about the moon", "status": "todo"},
        {"id": 2, "description": "Email the result to the user", "status": "todo"},
    ]
    steps_done = [
        {**s, "status": "done", "result": "claimed done"} for s in steps_todo
    ]
    history = [
        # An unrelated tool call — keywords don't overlap.
        {"tool_name": "navigate", "tool_input": {"url": "https://example.com"},
         "tool_output": "Navigated to example.com"},
    ]
    tool, _state = _make_tool(activated_stages=[], action_history=history)
    _create_plan_via_tool(tool, steps_todo)
    res = json.loads(_run_async(tool.execute(steps=steps_done)))
    assert res["status"] == "error"


def test_partial_substantiation_one_step_unsubstantiated_passes():
    """If only ONE step lacks substantiation while the others have it,
    the validator allows the call (the threshold is 2+ unsubstantiated)."""
    steps_todo = [
        {"id": 1, "description": "Take a screenshot of the page", "status": "todo"},
        {"id": 2, "description": "Send a follow-up email to the user", "status": "todo"},
    ]
    steps_done = [{**s, "status": "done", "result": "ok"} for s in steps_todo]
    history = [
        {"tool_name": "screenshot", "tool_input": {}, "tool_output": "captured"},
    ]
    tool, _state = _make_tool(activated_stages=[], action_history=history)
    _create_plan_via_tool(tool, steps_todo)
    res = json.loads(_run_async(tool.execute(steps=steps_done)))
    # Only ``email`` is unsubstantiated → 1 unsubstantiated < threshold of 2 → allow.
    assert res["status"] == "ok"


def test_single_todo_to_done_always_allowed():
    """The mass-fabrication block triggers only on 2+ todo→done. A
    single todo→done is never affected, regardless of history."""
    steps_todo = [
        {"id": 1, "description": "Compose a haiku", "status": "todo"},
    ]
    tool, _state = _make_tool(activated_stages=[], action_history=[])
    _create_plan_via_tool(tool, steps_todo)
    res = json.loads(_run_async(tool.execute(steps=[
        {"id": 1, "description": "Compose a haiku", "status": "done", "result": "ok"},
    ])))
    assert res["status"] == "ok"


def test_completed_multi_step_plan_cannot_be_collapsed_to_summary_step():
    """A late final-summary plan_task call must not erase durable progress."""
    tool, state = _make_tool(activated_stages=[], action_history=[])
    _create_plan_via_tool(tool, [
        {"id": 1, "description": "Collect sources", "status": "todo"},
        {"id": 2, "description": "Synthesize findings", "status": "todo"},
        {"id": 3, "description": "Write report", "status": "todo"},
    ])
    res = json.loads(_run_async(tool.execute(steps=[
        {
            "id": 1,
            "description": "Collect sources",
            "status": "done",
            "result": "Sources collected.",
            "evidence": [{"type": "manual_reason", "ref": "test:1"}],
        },
        {
            "id": 2,
            "description": "Synthesize findings",
            "status": "done",
            "result": "Findings synthesized.",
            "evidence": [{"type": "manual_reason", "ref": "test:2"}],
        },
        {
            "id": 3,
            "description": "Write report",
            "status": "done",
            "result": "Report written.",
            "evidence": [{"type": "manual_reason", "ref": "test:3"}],
        },
    ])))
    assert res["status"] == "ok"

    collapsed = json.loads(_run_async(tool.execute(steps=[{
        "id": 1,
        "description": "Run the deep-research skill pipeline",
        "status": "done",
        "result": "Completed report.",
    }])))

    assert collapsed["status"] == "ok"
    assert "Ignored request to reduce" in collapsed["message"]
    assert len(state["plan"].steps) == 3
    assert state["plan"].progress_summary() == "3/3 done"
