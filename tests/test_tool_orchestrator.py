"""Tests for the tool orchestrator.

Covers:
- partition_by_concurrency: safe/unsafe mixes, singletons, empty, unknown tools.
- execute_batch: parallel wall-clock vs serial, exception isolation,
  completion-order-vs-issue-order invariance, abort propagation.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, List

import pytest

from copanion.core.tool_events import ToolEvent
from copanion.tools.base import BaseTool
from copanion.tools.orchestrator import (
    ToolBatch,
    execute_batch,
    partition_by_concurrency,
)


# ── Test doubles ──────────────────────────────────────────────────────


class _FakeTool(BaseTool):
    def __init__(self, name: str, *, read_only: bool = False, safe: bool | None = None):
        self._name = name
        self._ro = read_only
        self._safe = safe if safe is not None else read_only

    @property
    def name(self) -> str: # noqa: D401
        return self._name

    @property
    def description(self) -> str:
        return f"fake {self._name}"

    @property
    def input_schema(self) -> Dict[str, Any]:
        return {"type": "object", "properties": {}}

    @property
    def is_read_only(self) -> bool: # type: ignore[override]
        return self._ro

    @property
    def is_concurrency_safe(self) -> bool: # type: ignore[override]
        return self._safe

    async def execute(self, **kwargs: Any) -> str:
        return f"ok:{self._name}"


def _call(tool_id: str, name: str) -> Dict[str, Any]:
    return {"id": tool_id, "name": name, "input": {}}


# ── partition_by_concurrency ──────────────────────────────────────────


def test_partition_empty() -> None:
    assert partition_by_concurrency([], {}) == []


def test_partition_all_safe_merges_into_single_batch() -> None:
    tools = {"r1": _FakeTool("r1", read_only=True), "r2": _FakeTool("r2", read_only=True)}
    calls = [_call("a", "r1"), _call("b", "r2"), _call("c", "r1")]
    batches = partition_by_concurrency(calls, tools)
    assert len(batches) == 1
    assert batches[0].is_safe is True
    assert [c["id"] for c in batches[0].calls] == ["a", "b", "c"]


def test_partition_unsafe_splits_batches() -> None:
    tools = {
        "r": _FakeTool("r", read_only=True),
        "w": _FakeTool("w", read_only=False),
    }
    calls = [
        _call("1", "r"),
        _call("2", "r"),
        _call("3", "w"),
        _call("4", "r"),
        _call("5", "r"),
    ]
    batches = partition_by_concurrency(calls, tools)
    assert [len(b) for b in batches] == [2, 1, 2]
    assert [b.is_safe for b in batches] == [True, False, True]


def test_partition_write_only() -> None:
    tools = {"w": _FakeTool("w", read_only=False)}
    batches = partition_by_concurrency([_call("x", "w")], tools)
    assert len(batches) == 1
    assert batches[0].is_safe is False


def test_partition_unknown_tool_is_unsafe() -> None:
    batches = partition_by_concurrency([_call("x", "nope")], {})
    assert len(batches) == 1
    assert batches[0].is_safe is False


def test_partition_preserves_issue_order_across_boundaries() -> None:
    tools = {
        "r": _FakeTool("r", read_only=True),
        "w": _FakeTool("w", read_only=False),
    }
    ids = ["1", "2", "3", "4"]
    batches = partition_by_concurrency(
        [_call("1", "r"), _call("2", "w"), _call("3", "w"), _call("4", "r")],
        tools,
    )
    flat = [c["id"] for b in batches for c in b.calls]
    assert flat == ids


# ── execute_batch ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_execute_batch_empty() -> None:
    result = await execute_batch(ToolBatch(calls=[], is_safe=True), run_one=_fail_run_one, max_concurrency=5)
    assert result == []


async def _fail_run_one(call: Dict[str, Any]) -> ToolEvent: # pragma: no cover
    raise AssertionError("should not be called")


@pytest.mark.asyncio
async def test_execute_batch_parallel_speedup() -> None:
    """Four 200ms calls in a safe batch should complete in < 500ms."""

    async def run_one(call: Dict[str, Any]) -> ToolEvent:
        await asyncio.sleep(0.2)
        return ToolEvent(
            type="tool_result",
            tool_call_id=call["id"],
            tool_name=call["name"],
            tool_input=call["input"],
            output=f"done:{call['id']}",
            success=True,
        )

    batch = ToolBatch(
        calls=[_call(str(i), "r") for i in range(4)],
        is_safe=True,
    )
    t0 = time.perf_counter()
    events = await execute_batch(batch, run_one=run_one, max_concurrency=10)
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.5, f"parallel batch took {elapsed:.2f}s, expected < 0.5s"
    assert [e.tool_call_id for e in events] == ["0", "1", "2", "3"]


@pytest.mark.asyncio
async def test_execute_batch_preserves_issue_order_despite_completion_order() -> None:
    """Safe batch must return events in call-index order even when later
    calls complete first."""

    delays = {"a": 0.3, "b": 0.05, "c": 0.15}

    async def run_one(call: Dict[str, Any]) -> ToolEvent:
        await asyncio.sleep(delays[call["id"]])
        return ToolEvent(
            type="tool_result",
            tool_call_id=call["id"],
            tool_name=call["name"],
            tool_input=call["input"],
            output=call["id"],
            success=True,
        )

    batch = ToolBatch(
        calls=[_call("a", "r"), _call("b", "r"), _call("c", "r")],
        is_safe=True,
    )
    events = await execute_batch(batch, run_one=run_one, max_concurrency=10)
    assert [e.tool_call_id for e in events] == ["a", "b", "c"]


@pytest.mark.asyncio
async def test_execute_batch_exception_isolated() -> None:
    """One tool raising inside run_one must not abort siblings."""

    async def run_one(call: Dict[str, Any]) -> ToolEvent:
        if call["id"] == "bad":
            raise RuntimeError("boom")
        return ToolEvent(
            type="tool_result",
            tool_call_id=call["id"],
            tool_name=call["name"],
            tool_input=call["input"],
            output="ok",
            success=True,
        )

    batch = ToolBatch(
        calls=[_call("good1", "r"), _call("bad", "r"), _call("good2", "r")],
        is_safe=True,
    )
    events = await execute_batch(batch, run_one=run_one, max_concurrency=5)
    assert [e.tool_call_id for e in events] == ["good1", "bad", "good2"]
    assert events[0].success is True
    assert events[1].success is False and events[1].type == "tool_error"
    assert events[2].success is True


@pytest.mark.asyncio
async def test_execute_batch_abort_emits_one_error_per_outstanding_call() -> None:
    """When abort_event fires mid-batch, every call must still produce one event."""

    abort = asyncio.Event()

    async def run_one(call: Dict[str, Any]) -> ToolEvent:
        await asyncio.sleep(0.2)
        return ToolEvent(
            type="tool_result",
            tool_call_id=call["id"],
            tool_name=call["name"],
            tool_input=call["input"],
            output="ok",
            success=True,
        )

    async def trigger_abort() -> None:
        await asyncio.sleep(0.05)
        abort.set()

    batch = ToolBatch(calls=[_call(str(i), "r") for i in range(5)], is_safe=True)

    asyncio.create_task(trigger_abort())
    events = await execute_batch(batch, run_one=run_one, max_concurrency=10, abort_event=abort)

    assert len(events) == 5
    # All should be aborted errors.
    for e in events:
        assert e.type == "tool_error"
        assert e.aborted is True
        assert e.error_text == "aborted"


@pytest.mark.asyncio
async def test_execute_batch_serial_single_unsafe() -> None:
    calls: List[Dict[str, Any]] = []

    async def run_one(call: Dict[str, Any]) -> ToolEvent:
        calls.append(call)
        return ToolEvent(
            type="tool_result",
            tool_call_id=call["id"],
            tool_name=call["name"],
            tool_input=call["input"],
            output="ok",
            success=True,
        )

    batch = ToolBatch(calls=[_call("1", "w")], is_safe=False)
    events = await execute_batch(batch, run_one=run_one, max_concurrency=10)
    assert len(events) == 1 and events[0].success
