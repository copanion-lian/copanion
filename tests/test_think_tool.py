"""Tests for the `deep_think` tool (Selective Deep Thinking as an Action).

Covers the tool contract, the deliberation-callback wiring, the memo cleaner,
the per-step rate limit (``deep_think_step_window``), and the ACP rendering of
deep_think events.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from copanion.tools.thinking import DeepThinkTool


# ── Tool contract ──────────────────────────────────────────────────────


async def _noop_deliberate(focus: str) -> str:
    return f"memo(focus={focus!r})"


def test_deep_think_tool_basic_contract() -> None:
    tool = DeepThinkTool(deliberate=_noop_deliberate)
    assert tool.name == "deep_think"
    # No file/state side effects, but never parallelized (sequencing barrier).
    assert tool.is_read_only is True
    assert tool.is_concurrency_safe is False
    assert tool.is_destructive is False

    schema = tool.input_schema
    assert schema["type"] == "object"
    # `focus` is optional; the tool takes no required input.
    assert schema.get("required", []) == []
    assert "focus" in schema["properties"]


async def test_deep_think_tool_invokes_deliberate_callback() -> None:
    seen = {}

    async def _deliberate(focus: str) -> str:
        seen["focus"] = focus
        return "MEMO: do X next."

    tool = DeepThinkTool(deliberate=_deliberate)
    out = await tool.execute_with_context(None, focus="why stuck")
    assert out == "MEMO: do X next."
    assert seen["focus"] == "why stuck"


async def test_deep_think_tool_execute_defaults_focus_empty() -> None:
    tool = DeepThinkTool(deliberate=_noop_deliberate)
    out = await tool.execute()
    assert out == "memo(focus='')"


# ── Memo cleaner ───────────────────────────────────────────────────────


def test_clean_memo_strips_leading_label() -> None:
    from copanion.core.agent import Agent

    # The memo phase asks for the note directly, but a single LEADING
    # Response:/Memo:/Note-to-self: label is tolerated and stripped.
    assert (
        Agent._clean_deep_think_memo(
            "Response: Go to desk 2 next; the cd is not on desk 1."
        )
        == "Go to desk 2 next; the cd is not on desk 1."
    )
    assert Agent._clean_deep_think_memo("Memo: do X.") == "do X."
    assert Agent._clean_deep_think_memo("Note-to-self: do Y.") == "do Y."


def test_clean_memo_keeps_text_without_leading_label() -> None:
    from copanion.core.agent import Agent

    # No leading label -> returned as-is (only surrounding whitespace trimmed).
    assert (
        Agent._clean_deep_think_memo("  Go to desk 2 next.  ")
        == "Go to desk 2 next."
    )


def test_clean_memo_does_not_truncate_midtext_response_word() -> None:
    from copanion.core.agent import Agent

    # Regression guard: the old combined-format parser searched for a
    # 'Response:' marker MID-TEXT and truncated everything before it. The new
    # cleaner strips only a leading label, so a memo that merely MENTIONS
    # 'response' must be returned intact.
    content = "Drop the assumption that the API response is cached; verify it."
    assert Agent._clean_deep_think_memo(content) == content


def test_clean_memo_empty() -> None:
    from copanion.core.agent import Agent

    assert Agent._clean_deep_think_memo("") == ""
    assert Agent._clean_deep_think_memo("   ") == ""


# ── Per-step rate limit (deep_think_step_window) ───────────────────────


class _FakeState:
    def __init__(self, step: int) -> None:
        self.current_step = step


class _FakeContext:
    def __init__(self, step: int, anchor: int = 0) -> None:
        self.state = _FakeState(step)
        self.tool_calls: list = []
        self._task_action_start_index = anchor

    def add_tool_call(self, tc) -> None:  # noqa: ANN001
        self.tool_calls.append(tc)


def _make_agent(step: int, last, anchor: int = 0):  # noqa: ANN001
    from copanion.core.agent import Agent

    agent = object.__new__(Agent)  # bypass heavy __init__
    agent.context = _FakeContext(step, anchor=anchor)
    agent._last_deep_think_step = last
    agent._last_deep_think_anchor = anchor
    return agent


def _patch_window(monkeypatch, window: int) -> None:
    monkeypatch.setattr(
        "copanion.core.agent.get_settings",
        lambda: SimpleNamespace(deep_think_step_window=window),
    )


def test_rate_limit_disabled_allows_every_call(monkeypatch) -> None:
    from copanion.core.agent import Agent

    _patch_window(monkeypatch, 0)
    agent = _make_agent(step=5, last=5)
    assert Agent._deep_think_rate_limit_skip(agent, {}) is None
    assert agent._last_deep_think_step == 5


def test_rate_limit_blocks_within_window(monkeypatch) -> None:
    from copanion.core.agent import Agent

    _patch_window(monkeypatch, 5)
    agent = _make_agent(step=8, last=5)  # gap 3 < 5 => blocked
    msg = Agent._deep_think_rate_limit_skip(agent, {})
    assert msg is not None
    assert "Rate-limited" in msg
    assert len(agent.context.tool_calls) == 1
    assert agent._last_deep_think_step == 5  # blocking call doesn't advance


def test_rate_limit_allows_at_window_boundary(monkeypatch) -> None:
    from copanion.core.agent import Agent

    _patch_window(monkeypatch, 5)
    agent = _make_agent(step=10, last=5)  # gap 5 == window => allowed
    assert Agent._deep_think_rate_limit_skip(agent, {}) is None
    assert agent._last_deep_think_step == 10


def test_rate_limit_first_action_of_task_allowed(monkeypatch) -> None:
    # Budget starts FULL at each task (marker None); first action may deep_think.
    from copanion.core.agent import Agent

    _patch_window(monkeypatch, 5)
    agent = _make_agent(step=1, last=None, anchor=0)
    assert Agent._deep_think_rate_limit_skip(agent, {}) is None
    assert agent._last_deep_think_step == 1


def test_rate_limit_resets_on_new_task(monkeypatch) -> None:
    from copanion.core.agent import Agent

    _patch_window(monkeypatch, 5)
    # New task: anchor advanced past the agent's stored anchor; stale marker (3)
    # remains. Even at a higher step, the first deliberation is allowed.
    agent = _make_agent(step=8, last=3, anchor=0)
    agent.context._task_action_start_index = 40  # new task boundary
    assert Agent._deep_think_rate_limit_skip(agent, {}) is None
    assert agent._last_deep_think_step == 8


# ── ACP trajectory rendering ───────────────────────────────────────────


def test_acp_deep_think_result_renders_memo_thought() -> None:
    from copanion.api.acp_routes import _agent_event_to_trajectory

    part = _agent_event_to_trajectory(
        {
            "type": "tool_result",
            "tool_name": "deep_think",
            "output": "Plan: store first item, then search for the second.",
            "success": True,
        }
    )
    assert part is not None
    assert part.metadata is not None
    assert part.metadata.thought is True
    assert part.metadata.message == "Plan: store first item, then search for the second."
    assert part.metadata.tool_name is None


def test_acp_deep_think_start_is_suppressed() -> None:
    from copanion.api.acp_routes import _agent_event_to_trajectory

    part = _agent_event_to_trajectory(
        {"type": "tool_start", "tool_name": "deep_think", "tool_input": {"focus": "x"}}
    )
    assert part is None


def test_acp_regular_tool_unaffected() -> None:
    from copanion.api.acp_routes import _agent_event_to_trajectory

    start = _agent_event_to_trajectory(
        {"type": "tool_start", "tool_name": "read_file", "tool_input": {"path": "/x"}}
    )
    assert start is not None
    assert start.metadata.tool_name == "read_file"
    assert getattr(start.metadata, "thought", None) is None

