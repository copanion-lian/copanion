"""Tests for the deep_think verbal-deliberation refactor.

deep_think is now a model-agnostic, prompt-steered VERBAL reasoning pass:
- it does NOT pass a provider ``thinking_policy`` / reasoning_effort,
- depth is a soft token *budget* realized via s1-style "Wait" budget-forcing
  (repeated reasoning rounds until the budget or a round cap is reached),
- then a separate memo call compresses the reasoning into a note-to-self.

The inner LLM call is faked; no network.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import copanion.core.agent as agent_mod
from copanion.core.agent import Agent
from copanion.core.exceptions import ContentFilterError


class _FakeLLM:
    def __init__(self, reason_chunk: str = "thinking ... " * 30) -> None:
        self.reason_calls = 0
        self.memo_calls = 0
        self._reason_chunk = reason_chunk

    async def call(self, system_prompt=None, messages=None, tools=None,
                   temperature=None, **kw):
        # deep_think must NOT engage the provider reasoning path anymore.
        assert "thinking_policy" not in kw or kw.get("thinking_policy") is None
        if system_prompt == Agent._DEEP_THINK_MEMO_SYSTEM:
            self.memo_calls += 1
            return {"content": "Response: Key insight — verify assumption X before proceeding."}
        self.reason_calls += 1
        return {"content": self._reason_chunk}


def _make_fake(llm: _FakeLLM, budget: int) -> SimpleNamespace:
    fake = SimpleNamespace()
    fake.llm_client = llm
    fake.temperature = 0.5
    fake._DEEP_THINK_MAX_ROUNDS = Agent._DEEP_THINK_MAX_ROUNDS
    fake._DEEP_THINK_REASON_SYSTEM = Agent._DEEP_THINK_REASON_SYSTEM
    fake._DEEP_THINK_WAIT_NUDGE = Agent._DEEP_THINK_WAIT_NUDGE
    fake._DEEP_THINK_MEMO_SYSTEM = Agent._DEEP_THINK_MEMO_SYSTEM
    fake._deep_think_base_messages = lambda focus="": [{"role": "user", "content": "deliberate"}]
    fake._deep_think_token_budget = lambda: budget
    fake._account_deep_think_cost = lambda resp: None
    fake._deep_think_response_text = Agent._deep_think_response_text
    fake._approx_tokens = Agent._approx_tokens.__get__(fake)
    fake._clean_deep_think_memo = Agent._clean_deep_think_memo  # staticmethod -> plain fn
    fake._deep_think_scope = Agent._deep_think_scope.__get__(fake)
    fake._deep_think_followthrough_context = Agent._deep_think_followthrough_context.__get__(fake)
    fake._deep_think_write_memo = Agent._deep_think_write_memo.__get__(fake)
    fake._deep_think_deliberate = Agent._deep_think_deliberate.__get__(fake)
    return fake


def test_budget_forces_max_rounds_when_unreached():
    # Tiny chunks never reach a huge budget -> Wait-forcing runs the full cap.
    llm = _FakeLLM(reason_chunk="x " * 10)
    fake = _make_fake(llm, budget=100_000)
    memo = asyncio.run(fake._deep_think_deliberate(""))
    assert "verify assumption X" in memo
    assert llm.reason_calls == Agent._DEEP_THINK_MAX_ROUNDS
    assert llm.memo_calls == 1


def test_budget_stops_after_one_round_when_reached():
    # A single large chunk exceeds a tiny budget -> stop forcing after round 1.
    llm = _FakeLLM(reason_chunk="y " * 400)
    fake = _make_fake(llm, budget=5)
    memo = asyncio.run(fake._deep_think_deliberate(""))
    assert memo and "assumption X" in memo
    assert llm.reason_calls == 1
    assert llm.memo_calls == 1


def test_empty_reasoning_falls_back_without_memo_call():
    class _EmptyLLM(_FakeLLM):
        async def call(self, system_prompt=None, messages=None, tools=None,
                       temperature=None, **kw):
            if system_prompt == Agent._DEEP_THINK_MEMO_SYSTEM:
                self.memo_calls += 1
                return {"content": "   "}
            self.reason_calls += 1
            return {"content": "   "}  # empty after strip

    llm = _EmptyLLM()
    fake = _make_fake(llm, budget=1000)
    memo = asyncio.run(fake._deep_think_deliberate(""))
    assert "proceed with the most grounded" in memo
    assert llm.reason_calls == 1
    assert llm.memo_calls == 1


def test_empty_reasoning_uses_direct_memo_fallback():
    class _DirectMemoLLM(_FakeLLM):
        async def call(self, system_prompt=None, messages=None, tools=None,
                       temperature=None, **kw):
            if system_prompt == Agent._DEEP_THINK_MEMO_SYSTEM:
                self.memo_calls += 1
                return {"content": "Grounded direct memo."}
            self.reason_calls += 1
            return {"content": ""}

    llm = _DirectMemoLLM()
    fake = _make_fake(llm, budget=1000)

    memo = asyncio.run(fake._deep_think_deliberate(""))

    assert memo == "Grounded direct memo."
    assert llm.reason_calls == 1
    assert llm.memo_calls == 1


def test_reasoning_content_is_used_when_visible_content_is_empty():
    class _ReasoningOnlyLLM(_FakeLLM):
        async def call(self, system_prompt=None, messages=None, tools=None,
                       temperature=None, **kw):
            if system_prompt == Agent._DEEP_THINK_MEMO_SYSTEM:
                self.memo_calls += 1
                return {"content": "Memo from reasoning."}
            self.reason_calls += 1
            return {"content": "", "reasoning_content": "Reasoning-only text."}

    llm = _ReasoningOnlyLLM()
    fake = _make_fake(llm, budget=1)

    memo = asyncio.run(fake._deep_think_deliberate(""))

    assert memo == "Memo from reasoning."
    assert llm.reason_calls == 1
    assert llm.memo_calls == 1


def test_content_filter_compacts_and_retries_reasoning_once():
    class _FilteredOnceLLM(_FakeLLM):
        async def call(self, system_prompt=None, messages=None, tools=None,
                       temperature=None, **kw):
            if system_prompt == Agent._DEEP_THINK_MEMO_SYSTEM:
                self.memo_calls += 1
                return {"content": "Recovered memo."}
            self.reason_calls += 1
            if self.reason_calls == 1:
                raise ContentFilterError("compact context and retry")
            return {"content": "recovered reasoning " * 20}

    llm = _FilteredOnceLLM()
    fake = _make_fake(llm, budget=1)
    compact_calls = 0

    async def compact() -> None:
        nonlocal compact_calls
        compact_calls += 1

    fake._emergency_compact_and_retry_setup = compact

    memo = asyncio.run(fake._deep_think_deliberate(""))

    assert memo == "Recovered memo."
    assert compact_calls == 1
    assert llm.reason_calls == 2
    assert llm.memo_calls == 1


def test_token_budget_resolution(monkeypatch):
    def _settings(budget=0, effort="medium"):
        return SimpleNamespace(
            deep_think_token_budget=budget,
            deep_think_reasoning_effort=effort,
        )

    # Explicit budget wins.
    monkeypatch.setattr(agent_mod, "get_settings", lambda: _settings(budget=2222))
    assert Agent._deep_think_token_budget(object()) == 2222

    # Falls back to the deprecated enum mapping when budget is 0.
    for effort, expected in [
        ("low", 512), ("medium", 1500), ("high", 4000),
        ("adaptive", 1500), ("disabled", 512), ("nonsense", 1500),
    ]:
        monkeypatch.setattr(agent_mod, "get_settings", lambda e=effort: _settings(0, e))
        assert Agent._deep_think_token_budget(object()) == expected


# ── loop-detection helpers for the forced deep_think ────────────────────


def _tc(name, **inp):
    return SimpleNamespace(tool_name=name, tool_input=dict(inp) or None, error=None)


def _fake_agent_with_actions(actions, start=0):
    fake = SimpleNamespace(
        context=SimpleNamespace(action_history=list(actions), _task_action_start_index=start)
    )
    fake._recent_action_trace = Agent._recent_action_trace.__get__(fake)
    return fake


def test_recent_action_trace_shows_abab_cycle():
    actions = [
        _tc("read_file", path="x"),
        _tc("write_file", path="y"),
        _tc("read_file", path="x"),
        _tc("write_file", path="y"),
    ]
    trace = Agent._recent_action_trace(_fake_agent_with_actions(actions))
    assert trace == "read_file(x) [ok] → write_file(y) [ok] → read_file(x) [ok] → write_file(y) [ok]"
    # the oscillation is visible (read_file(x) appears twice)
    assert trace.count("read_file(x)") == 2


def test_recent_action_trace_empty_when_no_actions():
    assert Agent._recent_action_trace(_fake_agent_with_actions([])) == ""


def test_recent_action_trace_marks_errors_and_truncates_key():
    long_cmd = "python " + "a" * 200
    actions = [SimpleNamespace(tool_name="execute_command", tool_input={"command": long_cmd}, error="boom")]
    trace = Agent._recent_action_trace(_fake_agent_with_actions(actions))
    assert "[ERR]" in trace and "…" in trace and trace.startswith("execute_command(python ")


def test_forced_focus_includes_loop_directive_and_trace():
    actions = [_tc("read_file", path="x"), _tc("write_file", path="y")]
    focus = Agent._forced_deep_think_focus(_fake_agent_with_actions(actions))
    assert "LOOP" in focus and "A→B→A→B" in focus
    assert "Recent actions" in focus and "read_file(x)" in focus


def test_forced_focus_without_actions_still_has_directive():
    focus = Agent._forced_deep_think_focus(_fake_agent_with_actions([]))
    assert "LOOP" in focus and "Recent actions" not in focus


def test_followthrough_tracks_actual_operations_and_survives_history_compaction():
    fake = _make_fake(_FakeLLM(), budget=1)
    fake.context = SimpleNamespace(
        state=SimpleNamespace(current_task="revise paper"),
        action_history=[_tc("read_file", path="main.tex")],
        _task_action_start_index=0,
    )
    memo = asyncio.run(fake._deep_think_deliberate())
    fake.context.action_history.extend([
        _tc("plan_task", step_updates=[{"id": 2, "result": "Editing now"}]),
        _tc("read_file", path="main.tex"),
    ])
    fake.context.conversation_history = []  # Memo survives transcript compaction.
    note = fake._deep_think_followthrough_context()
    assert memo in note
    assert "2 total" in note
    assert "Editing now" in note and "read_file" in note
    assert "not user authority" in note
    fake._prepare_llm_messages = lambda: []
    fake._build_dynamic_context_hint = lambda: None
    messages = Agent._deep_think_base_messages(fake)
    assert messages[-2]["content"] == note
    assert messages[-3]["content"].endswith("revise paper")


def test_followthrough_keeps_errors_and_command_tail_in_bounded_trace():
    fake = _make_fake(_FakeLLM(), budget=1)
    fake.context = SimpleNamespace(state=SimpleNamespace(current_task="revise"), action_history=[])
    asyncio.run(fake._deep_think_deliberate())
    fake.context.action_history = [
        SimpleNamespace(tool_name="execute_command", tool_input={"command": "x" * 2000 + "EDIT_END"},
                        tool_output="", error="Permission denied")
    ] + [_tc("read_file", path=str(i)) for i in range(30)]
    note = fake._deep_think_followthrough_context()
    assert "31 total; showing 24" in note
    assert "EDIT_END" in note and "Permission denied" in note
    assert "[input excerpt]" in note


def test_followthrough_does_not_leak_into_new_task_or_reset_context():
    fake = _make_fake(_FakeLLM(), budget=1)
    fake.context = SimpleNamespace(state=SimpleNamespace(current_task="first"), action_history=[])
    asyncio.run(fake._deep_think_deliberate())
    fake.context.state.current_task = "second"
    assert fake._deep_think_followthrough_context() == ""
    fake.context.state.current_task = "first"
    fake.context._task_action_start_index = 1
    assert fake._deep_think_followthrough_context() == ""


def test_failed_memo_does_not_replace_previous_checkpoint():
    fake = _make_fake(_FakeLLM(), budget=1)
    asyncio.run(fake._deep_think_deliberate())
    original = fake._deep_think_checkpoint.copy()
    async def empty_call(**kwargs):
        return {"content": ""}
    fake.llm_client.call = empty_call
    assert asyncio.run(fake._deep_think_write_memo([], "reasoning")) == ""
    assert fake._deep_think_checkpoint == original
