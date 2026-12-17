"""Partition and execute tool calls with concurrency-safety awareness.

The LLM may issue multiple tool calls per turn. Today's agent runs them
strictly serially. This module partitions them into *batches* where each
batch is either:

- All concurrency-safe (parallel via ``asyncio.gather`` with a semaphore), or
- A single unsafe call (serial).

Before partitioning, time/skill control calls are stable-partitioned ahead of
ordinary work so the same model batch observes their state. Relative order is
preserved within the control group and within ordinary calls. Adjacent safe
calls then merge into one batch; an unsafe call starts a serial singleton.

Example::

    [Read, Read, Write, Read, Read] → [{Read,Read}, {Write}, {Read,Read}]
    (3 phases instead of 5)

Exceptions per tool do NOT abort the batch. Aborts propagate via the shared
``asyncio.Event``; outstanding calls emit a synthetic aborted ``tool_error``
event so the LLM sees exactly one tool_result per tool_use block.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional

from loguru import logger

from copanion.core.tool_events import ToolEvent


RunOne = Callable[[Dict[str, Any]], Awaitable[ToolEvent]]

@dataclass
class ToolBatch:
    """A batch of tool calls to execute together."""

    calls: List[Dict[str, Any]] = field(default_factory=list)
    is_safe: bool = True  # True => can run in parallel

    def __len__(self) -> int:
        return len(self.calls)


def _extract_name(call: Dict[str, Any]) -> str:
    return call.get("name") or call.get("function", {}).get("name") or ""


def partition_by_concurrency(
    tool_calls: List[Dict[str, Any]],
    tools: Mapping[str, Any],
) -> List[ToolBatch]:
    """Split tool calls into ordered batches by concurrency safety.

    Args:
        tool_calls: Raw tool_call dicts from the LLM response.
        tools: Mapping tool_name → tool instance. Unknown tools are treated
            as unsafe (single-element batch) so they fail deterministically
            one at a time.

    Returns:
        Ordered list of ``ToolBatch``es. Empty input returns ``[]``.
    """
    if not tool_calls:
        return []

    batches: List[ToolBatch] = []
    current = ToolBatch(is_safe=True)

    for call in tool_calls:
        name = _extract_name(call)
        tool = tools.get(name)
        # Unknown tool: treat as unsafe, isolated, single-element batch.
        # Raises deterministically inside run_one with ToolNotFoundError.
        safe = False
        if tool is not None:
            input_for_safety = call.get("input") or call.get("function", {}).get("arguments", {})
            safety_check = getattr(tool, "is_concurrency_safe_for", None)
            if callable(safety_check):
                safe = bool(safety_check(input_for_safety if isinstance(input_for_safety, dict) else {}))
            else:
                safe = bool(getattr(tool, "is_concurrency_safe", False))

        if safe:
            if not current.is_safe and current.calls:
                batches.append(current)
                current = ToolBatch(is_safe=True)
            current.calls.append(call)
        else:
            if current.calls:
                batches.append(current)
            # Unsafe call forms its own batch, then we reset.
            batches.append(ToolBatch(calls=[call], is_safe=False))
            current = ToolBatch(is_safe=True)

    if current.calls:
        batches.append(current)

    return batches


async def execute_batch(
    batch: ToolBatch,
    run_one: RunOne,
    *,
    max_concurrency: int,
    abort_event: Optional[asyncio.Event] = None,
) -> List[ToolEvent]:
    """Execute a batch of tool calls.

    Safe batches run concurrently under a semaphore. Unsafe batches run
    serially. Per-call exceptions are caught and converted to ``tool_error``
    events without aborting the batch. If ``abort_event`` fires, pending
    calls receive synthetic aborted events so the LLM still sees one
    tool_result per tool_use.

    Invariant: the returned list is in ``batch.calls`` index order (not
    completion order).
    """
    if not batch.calls:
        return []

    abort_event = abort_event or asyncio.Event()

    async def _guarded(call: Dict[str, Any], sem: Optional[asyncio.Semaphore]) -> ToolEvent:
        # Short-circuit if already aborted.
        if abort_event.is_set():
            return _abort_event_for(call)
        acq = sem.acquire() if sem is not None else None
        if acq is not None:
            await acq
        try:
            if abort_event.is_set():
                return _abort_event_for(call)
            return await _run_with_abort(run_one, call, abort_event)
        except Exception as exc:  # defense in depth; run_one should catch
            logger.exception(f"orchestrator: unhandled error in {_extract_name(call)}")
            return ToolEvent(
                type="tool_error",
                tool_call_id=call.get("id"),
                tool_name=_extract_name(call),
                tool_input={},
                success=False,
                error_text=f"Unhandled orchestrator error: {exc}",
            )
        finally:
            if sem is not None:
                sem.release()

    if batch.is_safe and len(batch.calls) > 1:
        sem = asyncio.Semaphore(max(1, max_concurrency))
        coros = [_guarded(c, sem) for c in batch.calls]
        results = await asyncio.gather(*coros, return_exceptions=False)
        return list(results)

    # Serial path: single unsafe call, or safe singleton (still routed
    # through the orchestrator for uniform event shape).
    results: List[ToolEvent] = []
    for c in batch.calls:
        results.append(await _guarded(c, None))
    return results


async def _run_with_abort(
    run_one: RunOne,
    call: Dict[str, Any],
    abort_event: asyncio.Event,
) -> ToolEvent:
    """Race ``run_one(call)`` against ``abort_event``.

    If abort fires, cancels the tool task and returns an aborted event.
    """
    run_task = asyncio.create_task(run_one(call))
    abort_wait = asyncio.create_task(abort_event.wait())
    try:
        done, _pending = await asyncio.wait(
            {run_task, abort_wait}, return_when=asyncio.FIRST_COMPLETED
        )
        if run_task in done:
            abort_wait.cancel()
            return run_task.result()
        # Abort fired first.
        run_task.cancel()
        try:
            await run_task
        except (asyncio.CancelledError, BaseException):
            pass
        return _abort_event_for(call)
    except asyncio.CancelledError:
        run_task.cancel()
        abort_wait.cancel()
        await asyncio.gather(run_task, abort_wait, return_exceptions=True)
        raise
    finally:
        if not abort_wait.done():
            abort_wait.cancel()


def _abort_event_for(call: Dict[str, Any]) -> ToolEvent:
    name = _extract_name(call)
    return ToolEvent(
        type="tool_error",
        tool_call_id=call.get("id"),
        tool_name=name,
        tool_input={},
        success=False,
        error_text="aborted",
        aborted=True,
    )
