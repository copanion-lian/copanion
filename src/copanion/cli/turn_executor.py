"""Turn executor — wraps ``agent.run_stream()`` with cancellation."""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING, Any, AsyncIterator

from copanion.core.side_channel import OrderedSideChannel

if TYPE_CHECKING:
    from copanion.core.agent import Agent


async def execute_turn(
    agent: Agent,
    user_input: str,
    cancel_event: asyncio.Event,
    *,
    reasoning_effort: str | None = None,
    context_settings: dict[str, int] | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Stream agent events for a single turn, supporting Ctrl-C cancellation.

    Yields each event dict from ``agent.run_stream()``.  If *cancel_event*
    is set (by the REPL's Ctrl-C handler), the agent is aborted and
    ``asyncio.CancelledError`` is raised. *reasoning_effort* applies to this
    turn only; ``None`` keeps the configured one. *context_settings* are the
    ``context_window`` / ``compact_at`` of this turn, those that were picked.
    """
    context = getattr(agent, "context", None)
    selection: dict[str, Any] = dict(context_settings or {})
    if reasoning_effort:
        selection["reasoning_effort"] = reasoning_effort
    events: asyncio.Queue[object] = asyncio.Queue()
    terminal = object()

    async def deliver_side_event(event: dict[str, Any]) -> None:
        await events.put(event)

    side_channel = OrderedSideChannel(deliver_side_event)

    async def pump_run_events() -> None:
        stream = (
            agent.run_stream(
                user_input,
                context=context,
                on_tool_event=side_channel.emit,
                **selection,
            )
            if context is not None
            else agent.run_stream(user_input, on_tool_event=side_channel.emit, **selection)
        )
        try:
            async for event in stream:
                if event.get("type") in {"final_result", "aborted", "error"}:
                    await side_channel.close()
                await events.put(event)
        finally:
            await side_channel.close()
            await events.put(terminal)

    pump = asyncio.create_task(pump_run_events())
    try:
        while True:
            event = await events.get()
            if event is terminal:
                await pump
                break
            if cancel_event.is_set():
                agent.abort()
                raise asyncio.CancelledError()
            yield event  # type: ignore[misc]
    finally:
        await side_channel.close()
        if not pump.done():
            pump.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await pump
