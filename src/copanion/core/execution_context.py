"""Ambient runtime context threaded through tool execution and subsystems.

`ExecutionContext` is a lightweight dataclass carrying session-scoped runtime
state: abort signal, file-state cache, tool-result store, subagent-depth, etc.
It is distinct from `Context` (which owns conversation history) — this is the
*ambient* context each tool and subsystem sees, while `Context` is the
conversation model.

Phase A lands the skeleton with `abort_event` live. Phase B populates
`result_store`; Phase C populates `file_state`. Subsystems check for `None`.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from copanion.core.deadline import ExecutionDeadline
    from copanion.tools.file.state_cache import FileStateCache
    from copanion.tools.result_store import ToolResultStore
    from copanion.core.budget import BudgetMeter
    from copanion.core.time_awareness import TimeAwarenessService


@dataclass(frozen=True)
class UsageLedgerBinding:
    """Immutable root-task sink for provider usage receipts."""

    path: str
    logical_task_uuid: str
    task_id: str
    workspace_id: str


@dataclass
class ExecutionContext:
    """Runtime context passed to tools and subsystems.

    Attributes:
        session_id: Scopes file uploads, tool result storage, log paths.
        session_root: Session-local artifact root under FILE_BASE_PATH/sessions.
        task_id: Current concrete task id, if one has been allocated.
        task_slug: Human-readable slug paired with task_id.
        workspace_root: Authoritative task workspace root. Mutating tools should
            default here and subagents should nest under it.
        parent_task_id: For subagents, the task id of the spawning parent.
        parent_workspace_root: For subagents, the parent task workspace root.
        cwd: Working directory used for path resolution and UserContext hints.
        abort_event: Set by `Agent.abort()`. Parallel orchestrator and
            subagent loops poll / gather on this.
        file_state: Optional FileStateCache (Phase C). `None` disables
            staleness tracking.
        result_store: Optional ToolResultStore (Phase B). `None` disables
            disk persistence; tools then truncate in-line.
        subagent_depth: 0 for the main agent, incremented per spawn. Used
            to enforce `MAX_SUBAGENT_DEPTH` in `AgentTool`.
        parent_agent_id: For subagents, the session_id of the spawning agent.
        budget: Optional per-task cost meter (USD). Shared with subagents so
            orchestrator→worker fan-out accrues against one ceiling. `None`
            disables cost-budget enforcement.
        usage_ledger_binding: Immutable root-task receipt sink. Child workspace
            changes never replace or clear this binding.
        time_awareness: Optional advisory wall-clock service. Shared with
            subagents after explicit activation; `None` keeps the feature
            fully dormant.
        deadline: Optional enforceable operational deadline. Root runs create
            it from the configured agent timeout and share it with subagents.
        subprocess_env: Task-local environment values copied into shell
            subprocesses without mutating the agent process environment.
        on_tool_event: Forward-compat observer hook (unused in Phase A).
        metadata: Open-ended dict for per-session extensions.
    """

    session_id: str
    cwd: str
    session_root: Optional[str] = None
    task_id: Optional[str] = None
    task_slug: Optional[str] = None
    workspace_root: Optional[str] = None
    parent_task_id: Optional[str] = None
    parent_workspace_root: Optional[str] = None
    abort_event: asyncio.Event = field(default_factory=asyncio.Event)
    file_state: Optional["FileStateCache"] = None
    result_store: Optional["ToolResultStore"] = None
    subagent_depth: int = 0
    parent_agent_id: Optional[str] = None
    on_tool_event: Optional[Callable[[Dict[str, Any]], None]] = None
    budget: Optional["BudgetMeter"] = None
    usage_ledger_binding: Optional[UsageLedgerBinding] = None
    time_awareness: Optional["TimeAwarenessService"] = None
    deadline: Optional["ExecutionDeadline"] = None
    subprocess_env: Dict[str, str] = field(default_factory=dict)
    metadata: Dict[str, Any] = field(default_factory=dict)
    # Screenshots / runtime visual observations captured this turn that are
    # eligible to be attached to the next model request as native image input
    # (Phase 2). Drained by the tool runner per the screenshot-attach policy.
    # Intentionally NOT propagated to subagent children (each gets its own).
    pending_visual_observations: List[Any] = field(default_factory=list)

    def is_aborted(self) -> bool:
        """Mirrors `Agent.is_aborted()` for subsystems that only see the ctx."""
        return self.abort_event.is_set()

    def child(
        self,
        *,
        session_id: str,
        file_state: Optional["FileStateCache"] = None,
        result_store: Optional["ToolResultStore"] = None,
    ) -> "ExecutionContext":
        """Build a child context for a spawned subagent.

        Shares the abort event (parent abort cascades to subagents) but forks
        session_id and (optionally) file_state / result_store.
        """
        return ExecutionContext(
            session_id=session_id,
            cwd=self.cwd,
            session_root=self.session_root,
            task_id=self.task_id,
            task_slug=self.task_slug,
            workspace_root=self.workspace_root,
            parent_task_id=self.task_id,
            parent_workspace_root=self.workspace_root,
            abort_event=self.abort_event,
            file_state=file_state if file_state is not None else self.file_state,
            result_store=result_store if result_store is not None else self.result_store,
            subagent_depth=self.subagent_depth + 1,
            parent_agent_id=self.session_id,
            on_tool_event=self.on_tool_event,
            budget=self.budget,
            usage_ledger_binding=self.usage_ledger_binding,
            time_awareness=self.time_awareness,
            deadline=self.deadline,
            subprocess_env=dict(self.subprocess_env),
            metadata=dict(self.metadata),
        )


class AbortRequested(Exception):
    """A wait was given up because ``abort_event`` fired (the user pressed Stop)."""


async def run_unless_aborted(
    abort_event: Optional[asyncio.Event],
    operation: Callable[[], Awaitable[Any]],
) -> Any:
    """Await ``operation()`` but give up as soon as ``abort_event`` is set.

    Model calls can run for a long time. Without this race a Stop pressed
    mid-call is only noticed once the reply has arrived, i.e. after the answer
    the user no longer wants has been produced. This is the model-call
    counterpart of ``copanion.tools.orchestrator._run_with_abort``.

    When the event fires, the pending operation is cancelled *and awaited*
    before ``AbortRequested`` is raised, so no provider retry loop or open
    stream keeps running behind the caller. A reply that lands together with
    the Stop is dropped as well. Cancellation of the caller passes through
    unchanged, and so does any error raised by the operation itself.
    """
    if abort_event is None:
        return await operation()
    if abort_event.is_set():
        raise AbortRequested

    async def start_unless_aborted() -> Any:
        # This task gets its first slice one event-loop turn after it was
        # created. A Stop handled in that gap must not start the operation.
        if abort_event.is_set():
            raise AbortRequested
        return await operation()

    run_task = asyncio.ensure_future(start_unless_aborted())
    abort_wait = asyncio.ensure_future(abort_event.wait())
    try:
        done, _pending = await asyncio.wait(
            {run_task, abort_wait}, return_when=asyncio.FIRST_COMPLETED
        )
        if abort_wait in done and abort_wait.exception() is None:
            run_task.cancel()
            await asyncio.gather(run_task, return_exceptions=True)
            raise AbortRequested
        # The operation finished first. If waiting on the event itself failed
        # (e.g. an agent reused on a second event loop) there is nothing to
        # race against, so fall back to a plain wait instead of aborting.
        return await run_task
    except asyncio.CancelledError:
        run_task.cancel()
        await asyncio.gather(run_task, return_exceptions=True)
        raise
    finally:
        abort_wait.cancel()
