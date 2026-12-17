"""Tests for the forced deep_think trigger in the agent loop.

When ``agent_enable_deep_think`` is on and the agent has gone
``deep_think_force_trigger_window`` steps without a deliberation, the loop runs
one ``deep_think`` pass, injects its memo, and resets the step counter.
The deliberation + message injection are faked; no network.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import copanion.core.agent_loop as loop_mod
from copanion.core.agent_loop import ReActLoop


async def _drain(agen):
    out = []
    async for ev in agen:
        out.append(ev)
    return out


def _settings(*, enabled=True, window=30):
    return SimpleNamespace(
        agent_enable_deep_think=enabled,
        deep_think_force_trigger_window=window,
    )


def _make_fake(monkeypatch, *, settings, last_step, deliberate):
    monkeypatch.setattr(loop_mod, "get_settings", lambda: settings)
    injected = []
    agent = SimpleNamespace(
        _last_deep_think_step=last_step,
        _deep_think_deliberate=deliberate,
    )
    fake = SimpleNamespace(
        agent=agent,
        _add_user_message=lambda state, content: injected.append(content),
    )
    return fake, agent, injected


def test_forces_when_due(monkeypatch):
    calls = {"n": 0}

    async def _deliberate(focus=""):
        calls["n"] += 1
        return "forced memo insight"

    fake, agent, injected = _make_fake(
        monkeypatch, settings=_settings(window=30), last_step=None, deliberate=_deliberate
    )
    events = asyncio.run(_drain(ReActLoop._maybe_force_deep_think(fake, state=object(), step=30)))

    assert calls["n"] == 1
    assert agent._last_deep_think_step == 30  # counter reset
    assert any("forced memo insight" in c for c in injected)
    types = [e["type"] for e in events]
    assert types == ["tool_start", "tool_result"]
    assert events[-1]["tool_name"] == "deep_think" and events[-1]["output"] == "forced memo insight"


def test_not_due(monkeypatch):
    async def _deliberate(focus=""):
        raise AssertionError("should not deliberate")

    fake, agent, injected = _make_fake(
        monkeypatch, settings=_settings(window=30), last_step=20, deliberate=_deliberate
    )
    # 40 - 20 = 20 < 30 -> no force.
    events = asyncio.run(_drain(ReActLoop._maybe_force_deep_think(fake, state=object(), step=40)))
    assert events == []
    assert injected == []
    assert agent._last_deep_think_step == 20  # unchanged


def test_disabled_when_deep_think_off(monkeypatch):
    async def _deliberate(focus=""):
        raise AssertionError("should not deliberate")

    fake, _agent, injected = _make_fake(
        monkeypatch, settings=_settings(enabled=False, window=30),
        last_step=None, deliberate=_deliberate,
    )
    events = asyncio.run(_drain(ReActLoop._maybe_force_deep_think(fake, state=object(), step=100)))
    assert events == [] and injected == []


def test_window_zero_disables_forcing(monkeypatch):
    async def _deliberate(focus=""):
        raise AssertionError("should not deliberate")

    fake, _agent, injected = _make_fake(
        monkeypatch, settings=_settings(window=0), last_step=None, deliberate=_deliberate
    )
    events = asyncio.run(_drain(ReActLoop._maybe_force_deep_think(fake, state=object(), step=100)))
    assert events == [] and injected == []


def test_deliberation_failure_still_resets_counter(monkeypatch):
    async def _deliberate(focus=""):
        raise RuntimeError("boom")

    fake, agent, injected = _make_fake(
        monkeypatch, settings=_settings(window=30), last_step=0, deliberate=_deliberate
    )
    events = asyncio.run(_drain(ReActLoop._maybe_force_deep_think(fake, state=object(), step=35)))
    # tool_start emitted, then failure -> counter reset, no injection, no tool_result.
    assert [e["type"] for e in events] == ["tool_start"]
    assert agent._last_deep_think_step == 35
    assert injected == []


def test_empty_memo_resets_without_injection(monkeypatch):
    async def _deliberate(focus=""):
        return "   "

    fake, agent, injected = _make_fake(
        monkeypatch, settings=_settings(window=30), last_step=0, deliberate=_deliberate
    )
    events = asyncio.run(_drain(ReActLoop._maybe_force_deep_think(fake, state=object(), step=30)))
    assert agent._last_deep_think_step == 30
    assert injected == []
    assert [e["type"] for e in events] == ["tool_start"]


def test_force_passes_loop_focus_to_deliberate(monkeypatch):
    received = {}

    async def _deliberate(focus=""):
        received["focus"] = focus
        return "memo"

    fake, agent, _injected = _make_fake(
        monkeypatch, settings=_settings(window=30), last_step=None, deliberate=_deliberate
    )
    # Agent exposes the loop-detection focus builder -> the loop must pass it through.
    agent._forced_deep_think_focus = lambda: "FOCUS-SENTINEL with LOOP directive"
    events = asyncio.run(_drain(ReActLoop._maybe_force_deep_think(fake, state=object(), step=30)))

    assert received["focus"] == "FOCUS-SENTINEL with LOOP directive"
    # the tool_start event advertises the loop-watch intent
    start = next(e for e in events if e["type"] == "tool_start")
    assert start["tool_input"] == {"focus": "loop-watch", "forced": True}


def test_force_tolerates_focus_builder_error(monkeypatch):
    received = {}

    async def _deliberate(focus=""):
        received["focus"] = focus
        return "memo"

    fake, agent, _injected = _make_fake(
        monkeypatch, settings=_settings(window=30), last_step=None, deliberate=_deliberate
    )

    def _boom():
        raise RuntimeError("trace failed")

    agent._forced_deep_think_focus = _boom
    events = asyncio.run(_drain(ReActLoop._maybe_force_deep_think(fake, state=object(), step=30)))

    # focus builder raised -> falls back to empty focus, still deliberates.
    assert received["focus"] == ""
    assert events[-1]["type"] == "tool_result"
