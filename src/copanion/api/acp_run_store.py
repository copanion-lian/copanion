"""In-memory store for ACP run lifecycle management.

Tracks run state, events, and background tasks so that the ACP endpoints
can create / poll / cancel / stream runs without touching the agent core.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from uuid import UUID, uuid4

from copanion.api.acp_models import (
    ACPError,
    Message,
    Run,
    RunStatus,
)
class RunStore:
    """Asyncio-safe in-memory store for ACP runs.

    All mutating operations acquire ``_lock`` so that concurrent
    FastAPI handlers cannot interleave read-modify-write sequences.
    Read-only helpers (``is_cancelled``, ``get_task``) remain
    synchronous because ``asyncio.Event.is_set()`` is already safe
    and dict reads within a single event-loop tick are atomic.
    """

    def __init__(self, max_runs: int = 1000, ttl_seconds: int = 3600) -> None:
        self._runs: Dict[UUID, Run] = {}
        self._events: Dict[UUID, List[Dict[str, Any]]] = {}
        self._tasks: Dict[UUID, asyncio.Task] = {}
        self._cancel_flags: Dict[UUID, asyncio.Event] = {}
        self._max_runs = max_runs
        self._ttl_seconds = ttl_seconds
        self._lock = asyncio.Lock()

    # ── Create / Read ───────────────────────────────────────────────────

    async def create_run(
        self,
        agent_name: str,
        session_id: Optional[UUID] = None,
    ) -> Run:
        async with self._lock:
            self._evict_old_runs()
            run = Run(
                agent_name=agent_name,
                run_id=uuid4(),
                session_id=session_id,
                status=RunStatus.CREATED,
                created_at=datetime.now(timezone.utc),
            )
            self._runs[run.run_id] = run
            self._events[run.run_id] = []
            self._cancel_flags[run.run_id] = asyncio.Event()
            return run

    async def get_run(self, run_id: UUID) -> Optional[Run]:
        async with self._lock:
            return self._runs.get(run_id)

    async def get_events(self, run_id: UUID) -> List[Dict[str, Any]]:
        async with self._lock:
            return list(self._events.get(run_id, []))

    # ── Update ──────────────────────────────────────────────────────────

    async def update_status(
        self,
        run_id: UUID,
        status: RunStatus,
        output: Optional[List[Message]] = None,
        error: Optional[ACPError] = None,
    ) -> Optional[Run]:
        async with self._lock:
            run = self._runs.get(run_id)
            if run is None:
                return None
            run.status = status
            if output is not None:
                run.output = output
            if error is not None:
                run.error = error
            if status in (
                RunStatus.COMPLETED,
                RunStatus.FAILED,
                RunStatus.CANCELLED,
            ):
                run.finished_at = datetime.now(timezone.utc)
            return run

    async def add_event(self, run_id: UUID, event: Dict[str, Any]) -> None:
        async with self._lock:
            if run_id in self._events:
                self._events[run_id].append(event)

    # ── Cancel ──────────────────────────────────────────────────────────

    async def request_cancel(self, run_id: UUID) -> Optional[Run]:
        async with self._lock:
            run = self._runs.get(run_id)
            if run is None:
                return None
            if run.status in (
                RunStatus.COMPLETED,
                RunStatus.FAILED,
                RunStatus.CANCELLED,
            ):
                return run  # already terminal
            run.status = RunStatus.CANCELLING
            flag = self._cancel_flags.get(run_id)
            if flag:
                flag.set()
            return run

    def is_cancelled(self, run_id: UUID) -> bool:
        """Lock-free: asyncio.Event.is_set() is safe to call without holding the lock."""
        flag = self._cancel_flags.get(run_id)
        return flag.is_set() if flag else False

    # ── Background task tracking ────────────────────────────────────────

    async def set_task(self, run_id: UUID, task: asyncio.Task) -> None:
        async with self._lock:
            self._tasks[run_id] = task

    def get_task(self, run_id: UUID) -> Optional[asyncio.Task]:
        """Lock-free: single dict read is atomic within one event-loop tick."""
        return self._tasks.get(run_id)

    # ── Housekeeping ────────────────────────────────────────────────────

    def _evict_old_runs(self) -> None:
        if len(self._runs) < self._max_runs:
            return
        now = time.time()
        to_delete = []
        for rid, run in self._runs.items():
            age = now - run.created_at.timestamp()
            if age > self._ttl_seconds and run.status in (
                RunStatus.COMPLETED,
                RunStatus.FAILED,
                RunStatus.CANCELLED,
            ):
                to_delete.append(rid)
        for rid in to_delete:
            self._runs.pop(rid, None)
            self._events.pop(rid, None)
            self._tasks.pop(rid, None)
            self._cancel_flags.pop(rid, None)
