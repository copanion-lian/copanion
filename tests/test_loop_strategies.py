"""Tests for Phase 5 — pluggable loop strategies.

Covers (offline, no LLM):
  * ``LoopStrategy`` conformance to the ``LoopRuntime`` contract,
  * the strategy registry / selection + unknown-name fallback,
  * ``AgentLoop`` dispatching to the selected strategy.
"""

import asyncio

import pytest

from copanion.contracts import LoopRuntime
from copanion.core.agent_loop import (
    AgentLoop,
    BoundedConversationLoop,
    FixedWorkflowLoop,
    LoopStrategy,
    ReActLoop,
    available_strategies,
    build_loop_strategy,
)


class _FakeAgent:
    """Minimal stand-in for an Agent when constructing a strategy.

    The real loop body lives in ``ReActLoop.run_events`` and calls back into a
    fully-wired Agent, so these offline tests never *drive* the real loop; they
    only need an object to hold as ``strategy.agent``.
    """

    def __init__(self, events=None):
        self._events = events or []
        self.calls = 0
        self.finalizations = []

    async def _finalize_task(
        self,
        task,
        outcome,
        step,
        tool_call_count,
        start_time,
        success=True,
    ):
        self.finalizations.append({
            "task": task,
            "outcome": outcome,
            "step": step,
            "tool_call_count": tool_call_count,
            "success": success,
        })


def _drain(strategy_or_loop, task="t"):
    async def _run():
        out = []
        async for ev in strategy_or_loop.run_events(task):
            out.append(ev)
        return out
    return asyncio.run(_run())


# ── Conformance ──────────────────────────────────────────────────────────

def test_strategy_conforms_to_loop_runtime():
    agent = _FakeAgent([])
    assert isinstance(ReActLoop(agent), LoopRuntime)


def test_react_is_the_registered_strategy():
    assert ReActLoop.name == "react"
    assert set(available_strategies()) == {
        "react",
        "bounded_conversation",
        "fixed_workflow",
    }


# ── Registry / selection ─────────────────────────────────────────────────

def test_build_loop_strategy_selects_by_name():
    agent = _FakeAgent([])
    assert isinstance(build_loop_strategy(agent, "react"), ReActLoop)
    assert isinstance(
        build_loop_strategy(agent, "bounded_conversation"),
        BoundedConversationLoop,
    )
    assert isinstance(build_loop_strategy(agent, "fixed_workflow"), FixedWorkflowLoop)
    # Case-insensitive + whitespace-tolerant.
    assert isinstance(build_loop_strategy(agent, "  ReAct "), ReActLoop)


def test_build_loop_strategy_unknown_falls_back_to_react():
    agent = _FakeAgent([])
    assert isinstance(build_loop_strategy(agent, "does-not-exist"), ReActLoop)
    assert isinstance(build_loop_strategy(agent, None), ReActLoop)
    assert isinstance(build_loop_strategy(agent, ""), ReActLoop)


# ── Dispatch ─────────────────────────────────────────────────────────────

class _FakeStrategy(LoopStrategy):
    """A loop strategy that just replays canned events.

    Used to test ``AgentLoop`` dispatch/forwarding without driving the real
    ``ReActLoop`` body (which would need a fully-wired Agent). The real loop
    now lives in ``ReActLoop.run_events`` itself, so dispatch is verified at
    the strategy seam, not by stubbing an agent method.
    """

    name = "fake"

    def __init__(self, agent, events):
        super().__init__(agent)
        self._events = events
        self.calls = 0

    async def run_events(self, task, context=None, *, images=None):
        self.calls += 1
        for ev in self._events:
            yield ev


def test_agent_loop_dispatches_to_selected_strategy():
    events = [{"type": "start", "task": "t"}, {"type": "final_result", "content": "x"}]
    agent = _FakeAgent(events)
    strat = _FakeStrategy(agent, events)
    loop = AgentLoop(agent, strategy=strat)
    assert loop.strategy_name == "fake"
    out = _drain(loop)
    assert [e["type"] for e in out] == ["start", "final_result"]
    assert strat.calls == 1
    assert agent.finalizations == [{
        "task": "t",
        "outcome": "x",
        "step": 0,
        "tool_call_count": 0,
        "success": True,
    }]


def test_agent_loop_explicit_strategy_override():
    agent = _FakeAgent([{"type": "final_result", "content": "y"}])
    strat = ReActLoop(agent)
    loop = AgentLoop(agent, strategy=strat)
    assert loop.strategy is strat
    assert loop.strategy_name == "react"


def test_agent_loop_defaults_to_react_from_settings():
    # Default settings → react (no AGENT_LOOP_STRATEGY override in env).
    agent = _FakeAgent([])
    loop = AgentLoop(agent)
    assert loop.strategy_name == "react"
