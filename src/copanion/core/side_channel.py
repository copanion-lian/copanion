"""Ordered delivery for synchronous progress callbacks."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Awaitable, Callable
from typing import Any

from loguru import logger


class OrderedSideChannel:
    """Serialize sync callback events onto one async consumer."""

    def __init__(self, deliver: Callable[[dict[str, Any]], Awaitable[None]]) -> None:
        self._loop = asyncio.get_running_loop()
        self._deliver = deliver
        self._queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self._state_lock = threading.Lock()
        self._closed = False
        self._pending_puts: set = set()
        self._close_task: asyncio.Task | None = None
        self._worker = self._loop.create_task(self._run())

    def emit(self, event: dict[str, Any]) -> None:
        """Accept an event synchronously unless terminal closure has begun."""
        if not isinstance(event, dict):
            return
        payload = dict(event)
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None
        with self._state_lock:
            if self._closed:
                return
            if running_loop is self._loop:
                self._queue.put_nowait(payload)
                return
            delivery = asyncio.run_coroutine_threadsafe(
                self._queue.put(payload), self._loop
            )
            self._pending_puts.add(delivery)

        def discard_pending(done) -> None:
            with self._state_lock:
                self._pending_puts.discard(done)

        delivery.add_done_callback(discard_pending)
        try:
            delivery.result(timeout=1.0)
        except Exception:
            delivery.cancel()

    async def close(self) -> None:
        """Reject later events and deliver every event already accepted."""
        with self._state_lock:
            if self._close_task is None:
                self._closed = True
                pending = tuple(self._pending_puts)
                self._close_task = self._loop.create_task(
                    self._finish_close(pending)
                )
            close_task = self._close_task
        await asyncio.shield(close_task)

    async def _finish_close(self, pending: tuple) -> None:
        if pending:
            await asyncio.gather(
                *(asyncio.wrap_future(delivery) for delivery in pending),
                return_exceptions=True,
            )
        await self._queue.join()
        await self._queue.put(None)
        await self._worker

    async def _run(self) -> None:
        while True:
            event = await self._queue.get()
            try:
                if event is None:
                    return
                try:
                    await self._deliver(event)
                except Exception:
                    logger.debug(
                        "side-channel delivery failed; continuing",
                        exc_info=True,
                    )
            finally:
                self._queue.task_done()