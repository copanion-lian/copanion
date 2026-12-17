"""Benchmark: two-tier compaction under simulated long-session load.

Simulates a 30-turn conversation with large tool outputs and verifies:
1. The agent's history stays bounded even without the retired in-call
   compression pipeline.
2. Compaction overhead per turn is reasonable (< 100ms on the hot path
   before the LLM-driven microcompact fires).
3. Tool-use / tool-result pairs survive every compaction boundary.
4. Memory and Plan-Status hint blocks are never elided.

Synthetic benchmark — no live LLM — so it runs in CI and catches
regressions when either the compaction thresholds drift or the token
estimator becomes inaccurate.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime
from typing import Any, Dict, List

import pytest

from copanion.core.compaction import apply_compaction
from copanion.core.context import Context, Message, MessageRole


pytestmark = pytest.mark.asyncio


class _CompressorLLM:
    """Stub for microcompact's per-output LLM calls."""

    async def call(self, **kwargs: Any) -> Dict[str, Any]:
        return {
            "content": "summary: key_finding=ok",
            "tool_calls": None,
            "usage": {},
        }

    async def call_with_vision(self, **_: Any) -> Dict[str, Any]:  # pragma: no cover
        return {"content": "", "tool_calls": None, "usage": {}}

    def validate_config(self) -> bool:
        return True

    def estimate_tokens(self, text: str) -> int:
        return len(text) // 3


class _FakeAgent:
    """Minimal agent surrogate the compaction runner understands."""

    def __init__(self, max_context_tokens: int = 32_000) -> None:
        self.context = Context()
        self.llm_client = _CompressorLLM()
        self.llm_client.max_context_tokens = max_context_tokens  # type: ignore[attr-defined]
        self._exec_ctx = None
        self.max_steps = 100


def _user(content: str) -> Message:
    return Message(role=MessageRole.USER, content=content, timestamp=datetime.now(), metadata={})


def _assistant_with_tool_call(tool_call_id: str, tool_name: str) -> Message:
    return Message(
        role=MessageRole.ASSISTANT,
        content="",
        timestamp=datetime.now(),
        metadata={"tool_calls": [{"id": tool_call_id, "name": tool_name, "input": {}}]},
    )


def _tool_result(tool_call_id: str, tool_name: str, content: str) -> Message:
    return Message(
        role=MessageRole.TOOL,
        content=content,
        timestamp=datetime.now(),
        metadata={"tool_call_id": tool_call_id, "tool_name": tool_name},
    )


def _memory_block() -> Message:
    return _user("[[AGENT_HINT: Memory]]\nuser prefers concise answers\n[[/AGENT_HINT]]")


def _plan_block() -> Message:
    return _user("[[AGENT_HINT: Plan Status]]\n1. gather 2. synthesise\n[[/AGENT_HINT]]")


async def _simulate_turn(agent: _FakeAgent, turn: int, *, tool_output_chars: int) -> float:
    """Append one full turn (assistant+tool_call+tool_result), then run compaction.

    Returns the compaction wall-clock in milliseconds.
    """
    tc_id = f"tc_{turn}"
    tool_body = "X" * tool_output_chars + f"\n[turn {turn} data]"
    agent.context.conversation_history.extend([
        _user(f"follow-up query {turn}"),
        _assistant_with_tool_call(tc_id, "big_read"),
        _tool_result(tc_id, "big_read", tool_body),
    ])
    t0 = time.perf_counter()
    await apply_compaction(agent)
    return (time.perf_counter() - t0) * 1000


async def test_long_session_stays_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    """30-turn session with 5k-char tool outputs each; total context must
    stay well below max_context_tokens."""

    # Tight max_context so autocompact fires reasonably quickly. The
    # emergency-fallback threshold is left at its default so we verify
    # the normal-path tier (not the aggressive fallback) keeps the
    # context bounded.
    monkeypatch.setenv("LLM_MAX_CONTEXT_TOKENS", "32000")

    agent = _FakeAgent(max_context_tokens=32_000)
    # Seed the session with the original user task + memory + plan hints.
    agent.context.conversation_history.extend([
        _user("original research task"),
        _memory_block(),
        _plan_block(),
    ])

    per_turn_ms: List[float] = []
    for turn in range(30):
        ms = await _simulate_turn(agent, turn, tool_output_chars=5_000)
        per_turn_ms.append(ms)

    total_chars = sum(len(m.content or "") for m in agent.context.conversation_history)
    est_tokens = total_chars // 3

    # Invariant 1: context does not grow without bound.
    assert est_tokens < 32_000, f"context blew past limit: ~{est_tokens} tokens"

    # Invariant 2: memory + plan hints survive every compaction.
    assert any(
        "[[AGENT_HINT: Memory]]" in m.content for m in agent.context.conversation_history
    ), "memory hint was elided"
    assert any(
        "[[AGENT_HINT: Plan Status]]" in m.content for m in agent.context.conversation_history
    ), "plan-status hint was elided"

    # Invariant 3: every tool-result message has a preceding assistant with
    # a matching tool_call_id (no orphans).
    pending: set = set()
    for m in agent.context.conversation_history:
        if m.role.value == "assistant":
            for tc in m.metadata.get("tool_calls", []) or []:
                pending.add(tc.get("id"))
        elif m.role.value == "tool":
            tcid = m.metadata.get("tool_call_id")
            assert tcid in pending, f"orphaned tool_result id={tcid}"

    # Invariant 4: per-turn compaction overhead is tolerable. The median
    # turn shouldn't exceed 200ms on the non-LLM path (autocompact is
    # O(n); microcompact with the stub is O(n * stub-call-time) ≈ 0).
    median = sorted(per_turn_ms)[len(per_turn_ms) // 2]
    assert median < 200, f"median compaction turn took {median:.1f}ms"


async def test_no_compaction_when_small(monkeypatch: pytest.MonkeyPatch) -> None:
    """Below threshold: compaction should be a no-op (no mutations)."""

    monkeypatch.setenv("LLM_MAX_CONTEXT_TOKENS", "128000")
    agent = _FakeAgent(max_context_tokens=128_000)
    agent.context.conversation_history.extend([
        _user("hello"),
        Message(role=MessageRole.ASSISTANT, content="hi there", timestamp=datetime.now(), metadata={}),
    ])
    before = list(agent.context.conversation_history)
    report = await apply_compaction(agent)
    assert report.any_applied is False
    assert agent.context.conversation_history == before


async def test_compaction_triggers_once_over_threshold(monkeypatch: pytest.MonkeyPatch) -> None:
    """Engineered history that tips past the 60% autocompact threshold."""

    monkeypatch.setenv("LLM_MAX_CONTEXT_TOKENS", "10000")
    monkeypatch.setenv("AGENT_COMPACTION_EMERGENCY_HEADROOM", "9000")
    # The test seeds ~6700 tokens, intentionally landing in the 60–85%
    # band of a 10 000-token context. The default entry ratio was
    # tightened from 0.60 to 0.85 (so we don't summarise prematurely on
    # real runs); pin the entry ratio here so the seeded history still
    # crosses it and the autocompact tier actually fires, matching the
    # docstring's "60% threshold" intent.
    monkeypatch.setenv("AGENT_COMPACTION_ENTRY_RATIO", "0.60")

    agent = _FakeAgent(max_context_tokens=10_000)
    # Seed 20 message pairs at ~1000 chars each → ~6600 tokens total.
    agent.context.conversation_history.append(_user("task"))
    for i in range(20):
        agent.context.conversation_history.append(
            Message(
                role=MessageRole.USER,
                content="Q" * 500 + f"[{i}]",
                timestamp=datetime.now(),
                metadata={},
            )
        )
        agent.context.conversation_history.append(
            Message(
                role=MessageRole.ASSISTANT,
                content="A" * 500 + f"[{i}]",
                timestamp=datetime.now(),
                metadata={},
            )
        )

    before_len = len(agent.context.conversation_history)
    report = await apply_compaction(agent)
    after_len = len(agent.context.conversation_history)

    assert report.autocompacted is True, "autocompact should have fired past the 60% threshold"
    assert after_len < before_len, f"history not shrunk: {before_len} -> {after_len}"


async def test_replay_cost_trigger_runs_below_token_exit_threshold() -> None:
    agent = _FakeAgent(max_context_tokens=1_000_000)
    agent.llm_client.model = "anthropic/claude-opus-4.6"  # type: ignore[attr-defined]
    agent.context.conversation_history.extend([
        _user("task"),
        _assistant_with_tool_call("tc_expensive", "big_read"),
        _tool_result("tc_expensive", "big_read", "X" * 220_000),
    ])

    report = await apply_compaction(agent)

    assert report.tokens_before < 180_000
    assert report.microcompacted is True
    assert report.tokens_after < report.tokens_before
