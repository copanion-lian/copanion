"""Tests for two fixes:

1. The repetitive-action detector must not flag SUCCESSFUL `deactivate_skill`
   stage transitions (input is always ``{}``) as a stuck loop; it should only
   fire when stage exits are actually validation-blocked, keyed on the specific
   blocked stage so distinct stages never conflate.
2. A single provider call that trips the hard deadline gets one fresh-connection
   retry before the error is surfaced (so a transient stall doesn't truncate a
   long task).
"""

from __future__ import annotations

import asyncio

import pytest

from copanion.core.agent import Agent


class _NoopLLM:
    def validate_config(self) -> bool:
        return True


class _StubExecutor:
    """Minimal stand-in exposing the stage-block signal the detector reads."""

    def __init__(self):
        self._last_stage_block = None


@pytest.fixture(autouse=True)
def _isolated_settings(monkeypatch, tmp_path):
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    monkeypatch.setenv("AGENT_CACHE_POLICY_ENABLED", "false")
    from copanion.utils.config import get_settings

    settings = get_settings()
    settings.file_base_path = str(tmp_path)
    yield settings


def _deactivate_calls(agent, n, *, stage_block):
    """Feed `n` single-call deactivate_skill steps; return last detector output."""
    result = None
    for _ in range(n):
        agent.skill_executor._last_stage_block = stage_block
        result = agent._detect_repetitive_actions([{"name": "deactivate_skill", "input": {}}])
    return result


# ----------------------------------------------------------------------
# 1. Repetitive-action detector vs deactivate_skill
# ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_successful_deactivations_do_not_trip_detector():
    agent = Agent(_NoopLLM(), tools=[], debug=False)
    agent.skill_executor = _StubExecutor()

    # Three SUCCESSFUL stage exits (no active stage block) — healthy progress.
    out = _deactivate_calls(agent, 3, stage_block=None)
    assert out is None
    assert agent._recent_tool_calls == []  # nothing tracked


@pytest.mark.asyncio
async def test_repeated_blocked_deactivations_same_stage_trip_detector():
    agent = Agent(_NoopLLM(), tools=[], debug=False)
    agent.skill_executor = _StubExecutor()
    agent._last_validation_hard_block_msg = "HARD BLOCK: write paper/draft.md first"

    block = {"stage": "research-paper-draft", "message": "HARD BLOCK: x", "hard": True}
    out = _deactivate_calls(agent, 3, stage_block=block)
    assert out is not None
    assert "Skill Validation Loop Detected" in out


@pytest.mark.asyncio
async def test_blocked_deactivations_on_distinct_stages_do_not_conflate():
    agent = Agent(_NoopLLM(), tools=[], debug=False)
    agent.skill_executor = _StubExecutor()

    out = None
    for stage in ("stage-a", "stage-b", "stage-c"):
        agent.skill_executor._last_stage_block = {"stage": stage, "hard": True, "message": "HARD BLOCK"}
        out = agent._detect_repetitive_actions([{"name": "deactivate_skill", "input": {}}])
    # Three DIFFERENT blocked stages -> no single bucket reaches the threshold.
    assert out is None


# ----------------------------------------------------------------------
# 2. Hard-deadline retry
# ----------------------------------------------------------------------


def _build_client(monkeypatch, max_retries=3):
    from copanion.llm.openai_client import OpenAIClient

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-dummy")
    return OpenAIClient(
        api_key="sk-test-dummy",
        model="gpt-4o-mini",
        base_url="https://api.openai.com/v1",
        timeout=5,
        max_retries=max_retries,
    )


def test_hard_deadline_attempt_limit_defaults_to_two(monkeypatch):
    client = _build_client(monkeypatch, max_retries=3)
    assert client._hard_deadline_attempt_limit() == 2

    # Bounded by max_retries.
    client_one = _build_client(monkeypatch, max_retries=1)
    assert client_one._hard_deadline_attempt_limit() == 1


@pytest.mark.asyncio
async def test_call_with_retry_retries_once_on_hard_deadline(monkeypatch):
    client = _build_client(monkeypatch, max_retries=3)

    async def _instant_sleep(*a, **k):
        return None

    monkeypatch.setattr(asyncio, "sleep", _instant_sleep)

    calls = {"n": 0}

    async def _coro():
        calls["n"] += 1
        if calls["n"] == 1:
            raise asyncio.TimeoutError()  # first attempt stalls past the deadline
        return "ok"

    def _factory():
        return _coro()  # fresh awaitable each attempt

    result = await client._call_with_retry(_factory, label="test")

    assert result == "ok"
    assert calls["n"] == 2  # one fresh retry happened


@pytest.mark.asyncio
async def test_call_with_retry_surfaces_after_attempts_exhausted(monkeypatch):
    import httpx

    client = _build_client(monkeypatch, max_retries=3)

    async def _instant_sleep(*a, **k):
        return None

    monkeypatch.setattr(asyncio, "sleep", _instant_sleep)

    calls = {"n": 0}

    async def _coro():
        calls["n"] += 1
        raise asyncio.TimeoutError()  # always stalls

    with pytest.raises(httpx.ReadTimeout):
        await client._call_with_retry(lambda: _coro(), label="test")

    # Tried exactly the hard-deadline attempt limit (2), not all max_retries.
    assert calls["n"] == 2


@pytest.mark.asyncio
async def test_call_with_retry_total_deadline_covers_all_attempts(monkeypatch):
    import httpx

    client = _build_client(monkeypatch, max_retries=3)
    monkeypatch.setattr(client, "_hard_deadline_seconds", lambda: 0.01)
    calls = {"n": 0}

    async def _never_returns():
        calls["n"] += 1
        await asyncio.Event().wait()

    with pytest.raises(httpx.ReadTimeout, match="0s total"):
        await client._call_with_retry(lambda: _never_returns(), label="test")

    assert calls["n"] == 1
