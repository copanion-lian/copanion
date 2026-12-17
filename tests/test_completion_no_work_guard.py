"""Guard against completing a fresh request without doing any work this run.

Regression tests for the stale-plan / stale-workflow false-completion bug: a
workspace reused across turns can carry a fully-completed plan whose skill
validator passes trivially. Without a guard, the deterministic "skill
validation passed" fast path in the completion adapter would accept a brand-new
request after the agent did nothing (or only planning / workspace bookkeeping)
this run. The fix requires at least one *substantive* action this run before the
fast path may short-circuit; otherwise the decision defers to the LLM judge.
"""

from __future__ import annotations

import asyncio
import types

from copanion.core.completion.adapter import (
    CompletionReflectionAgent,
    ReflectionRuntime,
)
from copanion.core.completion.reflection import EnvFeedback


def _make_agent(
    context, *, skill_executor=None, completion_controller=None
) -> CompletionReflectionAgent:
    state = {"continuation_memory_query": None, "last_validation_hard_block": None}
    runtime = ReflectionRuntime(
        get_llm_client=lambda: None,
        get_context=lambda: context,
        get_skill_executor=lambda: skill_executor,
        get_memory_manager=lambda: None,
        get_current_plan=lambda: None,
        get_completion_controller=lambda: completion_controller,
        get_max_reflections=lambda: 2,
        get_temperature=lambda: 0.0,
        completion_runtime_facts=lambda: {},
        get_budget_summary=lambda: "",
        is_scoped_followup_answer_task=lambda _task=None: False,
        sanitize_final_response=lambda text: text,
        build_execution_summary=lambda: "",
        get_last_validation_hard_block=lambda: state["last_validation_hard_block"],
        set_last_validation_hard_block=lambda value: state.__setitem__(
            "last_validation_hard_block", value
        ),
        get_continuation_memory_query=lambda: state["continuation_memory_query"],
        set_continuation_memory_query=lambda value: state.__setitem__(
            "continuation_memory_query", value
        ),
    )
    return CompletionReflectionAgent(runtime)


def _ctx(tool_names, start_index=0):
    calls = [types.SimpleNamespace(tool_name=name) for name in tool_names]
    return types.SimpleNamespace(
        action_history=calls,
        _task_action_start_index=start_index,
    )


# ── _substantive_actions_this_run ──────────────────────────────────────


def test_no_actions_this_run_counts_zero():
    agent = _make_agent(_ctx([]))
    assert agent._substantive_actions_this_run() == 0


def test_only_bookkeeping_actions_count_zero():
    # Exactly the false-completion signature from the bug: the run consisted of
    # a workspace bind + a plan call and nothing else.
    agent = _make_agent(_ctx(["set_current_workspace", "plan_task"]))
    assert agent._substantive_actions_this_run() == 0


def test_real_work_counts_positive():
    agent = _make_agent(_ctx(["plan_task", "read_file", "write_file"]))
    assert agent._substantive_actions_this_run() == 2


def test_only_actions_after_task_start_are_counted():
    # Earlier-turn work (index 0..1) must not count toward THIS run, which
    # starts at index 2 and only did bookkeeping.
    ctx = _ctx(["write_file", "execute_command", "set_current_workspace", "plan_task"], start_index=2)
    agent = _make_agent(ctx)
    assert agent._substantive_actions_this_run() == 0


def test_dict_shaped_history_is_supported():
    ctx = types.SimpleNamespace(
        action_history=[{"tool_name": "plan_task"}, {"tool_name": "execute_command"}],
        _task_action_start_index=0,
    )
    agent = _make_agent(ctx)
    assert agent._substantive_actions_this_run() == 1


def test_missing_start_index_defaults_to_all_history():
    ctx = types.SimpleNamespace(action_history=[types.SimpleNamespace(tool_name="read_file")])
    agent = _make_agent(ctx)
    assert agent._substantive_actions_this_run() == 1


# ── fast-path behaviour in _reflect_on_completion ──────────────────────


def _run(coro):
    return asyncio.run(coro)


def test_fast_path_accepts_when_work_was_done(monkeypatch):
    agent = _make_agent(_ctx(["plan_task", "write_file"]))
    monkeypatch.setattr(agent, "_skill_ever_active", lambda: True)
    monkeypatch.setattr(
        agent, "_gather_env_feedback", lambda **kw: (EnvFeedback(), True)
    )

    judge_calls = {"n": 0}

    async def _judge(_inp):
        judge_calls["n"] += 1
        raise AssertionError("judge must not run on the clean fast path")

    monkeypatch.setattr(agent._reflection, "judge", _judge)

    is_complete, next_action = _run(
        agent._reflect_on_completion(
            task="Fix the two weaknesses",
            response="Done.",
            step=5,
            completion_scope="task",
        )
    )
    assert is_complete is True
    assert next_action is None
    assert judge_calls["n"] == 0


def test_fast_path_defers_to_judge_when_no_work_done(monkeypatch):
    # Stale completed plan/workflow: validation is clean, but the run only did
    # bookkeeping. The fast path must NOT short-circuit; the judge decides.
    agent = _make_agent(_ctx(["set_current_workspace", "plan_task"]))
    monkeypatch.setattr(agent, "_skill_ever_active", lambda: True)
    monkeypatch.setattr(
        agent, "_gather_env_feedback", lambda **kw: (EnvFeedback(), True)
    )
    monkeypatch.setattr(agent, "_build_input", lambda **kw: object())

    judge_calls = {"n": 0}

    async def _judge(_inp):
        judge_calls["n"] += 1
        return types.SimpleNamespace(
            is_complete=False,
            next_action="Actually perform the requested edits.",
            memory_query=None,
        )

    monkeypatch.setattr(agent._reflection, "judge", _judge)

    is_complete, next_action = _run(
        agent._reflect_on_completion(
            task="Fix the two weaknesses",
            response="Done.",
            step=2,
            completion_scope="task",
        )
    )
    assert judge_calls["n"] == 1
    assert is_complete is False
    assert next_action == "Actually perform the requested edits."


def test_prefixed_skill_validation_signal_defers_to_judge(monkeypatch):
    from copanion.core.policy import PolicySeverity, PolicySignal

    skill_executor = types.SimpleNamespace(
        get_critical_unvisited_stages=lambda: ["research-presentation-review"]
    )
    completion_controller = types.SimpleNamespace(
        collect_policy_signals=lambda **kw: [
            PolicySignal(
                code="skill_validation:latex-export:contract",
                severity=PolicySeverity.BLOCK,
                source="skill_validation",
                message="Root workflow incomplete",
            )
        ]
    )
    agent = _make_agent(
        _ctx(["write_file"]),
        skill_executor=skill_executor,
        completion_controller=completion_controller,
    )
    monkeypatch.setattr(agent, "_skill_ever_active", lambda: True)
    captured = {}
    monkeypatch.setattr(
        agent,
        "_build_input",
        lambda **kwargs: captured.setdefault("input", kwargs),
    )

    async def _judge(inp):
        assert inp is captured["input"]
        return types.SimpleNamespace(
            is_complete=True,
            next_action=None,
            memory_query=None,
        )

    monkeypatch.setattr(agent._reflection, "judge", _judge)
    is_complete, next_action = _run(
        agent._reflect_on_completion(
            task="Finish the paper",
            response="Done.",
            step=5,
            completion_scope="task",
        )
    )

    assert captured["input"]["env_feedback"].has_hard_block
    assert captured["input"]["env_feedback"].first_hard_block == (
        "Root workflow incomplete"
    )
    assert is_complete is True
    assert next_action is None
