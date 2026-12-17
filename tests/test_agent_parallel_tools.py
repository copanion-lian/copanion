"""Integration tests for Agent._process_tool_calls with parallel batching.

Uses lightweight fake tools and a null LLM client so we exercise the real
Agent code path end-to-end without touching an API.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, List

import pytest

from copanion.core.agent import Agent
from copanion.tools.base import BaseTool


pytestmark = pytest.mark.asyncio


class _StubLLMClient:
    """Minimal LLM client stub — never actually called by these tests."""

    async def call(self, **_: Any) -> Dict[str, Any]: # pragma: no cover
        return {"content": "", "tool_calls": None}

    async def call_with_vision(self, **_: Any) -> Dict[str, Any]: # pragma: no cover
        return {"content": "", "tool_calls": None}

    def validate_config(self) -> bool:
        return True


class _DelayedReadTool(BaseTool):
    """Concurrency-safe fake read tool that sleeps for ``delay`` seconds."""

    is_read_only = True

    def __init__(self, tool_name: str, delay: float):
        self._name = tool_name
        self._delay = delay

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return f"delayed read {self._name}"

    @property
    def input_schema(self) -> Dict[str, Any]:
        return {"type": "object", "properties": {}}

    async def execute(self, **kwargs: Any) -> str:
        await asyncio.sleep(self._delay)
        return f"{self._name}:done"


class _SerialWriteTool(BaseTool):
    """Unsafe mutating tool that records invocation order to a shared list."""

    is_read_only = False
    is_concurrency_safe = False

    def __init__(self, tool_name: str, log: List[str]):
        self._name = tool_name
        self._log = log

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return f"serial write {self._name}"

    @property
    def input_schema(self) -> Dict[str, Any]:
        return {"type": "object", "properties": {"tag": {"type": "string"}}}

    async def execute(self, tag: str = "", **kwargs: Any) -> str:
        self._log.append(f"start:{tag}")
        await asyncio.sleep(0.05)
        self._log.append(f"end:{tag}")
        return f"wrote:{tag}"


def _tc(tool_call_id: str, name: str, **args: Any) -> Dict[str, Any]:
    return {"id": tool_call_id, "name": name, "input": args}


async def _drain(agent: Agent, tool_calls: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    events: List[Dict[str, Any]] = []
    async for ev in agent._process_tool_calls(tool_calls):
        events.append(ev)
    return events


async def test_parallel_reads_speedup() -> None:
    """Four 200ms reads in one turn finish in ~200ms, not ~800ms."""
    tools = [_DelayedReadTool(f"read{i}", 0.2) for i in range(4)]
    agent = Agent(_StubLLMClient(), tools=tools, debug=False)

    calls = [_tc(str(i), f"read{i}") for i in range(4)]
    t0 = time.perf_counter()
    events = await _drain(agent, calls)
    elapsed = time.perf_counter() - t0

    assert elapsed < 0.5, f"parallel reads took {elapsed:.2f}s, expected < 0.5s"
    # 4 starts + 4 results.
    assert sum(1 for e in events if e["type"] == "tool_start") == 4
    assert sum(1 for e in events if e["type"] == "tool_result") == 4


async def test_mixed_read_write_preserves_issue_order_in_context() -> None:
    """Context messages for [R, W, R] must land in that order."""
    log: List[str] = []
    tools = [
        _DelayedReadTool("read_fast", 0.01),
        _SerialWriteTool("write", log),
        _DelayedReadTool("read_slow", 0.05),
    ]
    agent = Agent(_StubLLMClient(), tools=tools, debug=False)

    calls = [
        _tc("1", "read_fast"),
        _tc("2", "write", tag="A"),
        _tc("3", "read_slow"),
    ]
    await _drain(agent, calls)

    tool_msgs = [
        m for m in agent.context.conversation_history if m.role.value == "tool"
    ]
    assert [m.metadata.get("tool_call_id") for m in tool_msgs] == ["1", "2", "3"]
    # Write must fully complete (start+end) before any later work.
    assert log == ["start:A", "end:A"]


async def test_disable_parallel_tools_forces_serial() -> None:
    """AGENT_DISABLE_PARALLEL_TOOLS=True reverts to one-at-a-time execution."""
    tools = [_DelayedReadTool(f"read{i}", 0.2) for i in range(3)]
    agent = Agent(_StubLLMClient(), tools=tools, debug=False)
    agent._disable_parallel_tools = True

    calls = [_tc(str(i), f"read{i}") for i in range(3)]
    t0 = time.perf_counter()
    await _drain(agent, calls)
    elapsed = time.perf_counter() - t0

    # Serial: 3 × 200ms ≈ 0.6s (allow headroom).
    assert elapsed >= 0.55, f"serial should take ~0.6s, got {elapsed:.2f}s"


async def test_abort_mid_batch_yields_error_per_outstanding_call() -> None:
    """Calling abort() mid-batch yields exactly N tool_result/tool_error events."""
    tools = [_DelayedReadTool(f"read{i}", 0.5) for i in range(4)]
    agent = Agent(_StubLLMClient(), tools=tools, debug=False)

    calls = [_tc(str(i), f"read{i}") for i in range(4)]

    async def abort_soon() -> None:
        await asyncio.sleep(0.05)
        agent.abort()

    abort_task = asyncio.create_task(abort_soon())
    events = await _drain(agent, calls)
    await abort_task

    results = [e for e in events if e["type"] in ("tool_result", "tool_error")]
    assert len(results) == 4
    # Every call either failed with "aborted" or completed — abort fires
    # fast enough here that at least the first batch should be aborted.
    aborted = [e for e in results if e.get("aborted")]
    assert len(aborted) >= 1
