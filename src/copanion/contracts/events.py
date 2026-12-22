"""Spine: the agent event contract.

The agent loop streams progress as plain ``dict`` events from
``Agent.run_events()`` / ``Agent.run_stream()``. Every surface (CLI, API,
WebSocket, channels, scheduler) and the future auto-harness consume that one
stream. This module pins the **schema** of those events without changing how
they are produced — the loop keeps yielding dicts; ``Event`` is a typed,
optional convenience wrapper around the same shape.

There are two agent-produced event channels; this module names both:

1. **Run-event stream** (``AGENT_EVENT_TYPES``) — what ``run_events`` yields.
   Emitted by ``core/agent.py`` and ``core/tool_runner.py``, plus the
   ``human_response`` event that the ``respond_to_human`` tool publishes via
   the ``BaseTool.stream_events`` hook (the runner forwards those into the
   stream). An auto-harness consuming ``run_events()`` sees exactly this set.

2. **Side-channel** (``SIDE_CHANNEL_EVENT_TYPES``) — mid-execution progress a
   *still-running* tool pushes through ``ExecutionContext.on_tool_event`` so
   the WebUI updates before the tool returns (e.g. ``map_progress`` from a
   long shell command's heartbeat). These bypass the ``run_events`` generator
   and reach surfaces directly, so they are tracked separately.

Out of scope here: **transport / control-plane** events emitted by the API
server or gateway themselves (``steer_received``, ``info``, ``pong``,
``status``, ``task_started``, ``subscribed``, ``file_changed``,
``workspace``, ``dir``, ``ask_human``, ``ask_human_answered``,
``abort_received``, ``text``). Those
are WebSocket protocol messages, not agent-loop output, and a
``run_events()`` consumer never sees them.

Keeping these lists in one place lets consumers validate/dispatch without
hard-coding string literals, and lets us evolve the loop strategy
(ReAct → Planner-Executor) while preserving the contract surfaces depend on.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import Any, Dict, FrozenSet, Protocol, runtime_checkable

# ── Canonical run-event vocabulary ──────────────────────────────────────
# The exact ``type`` values yielded by ``Agent.run_events()``. Surfaces
# should branch on these rather than on ad-hoc string literals.
AGENT_EVENT_TYPES: FrozenSet[str] = frozenset(
    {
        "start",
        "step_start",
        "thinking",
        "tool_start",
        "tool_result",
        "tool_error",
        "human_response",       # respond_to_human tool, via stream_events hook
        "forcing_continuation",
        "plan_update",
        "workflow_status",
        "step_complete",
        "steer_applied",
        "budget",
        "aborted",
        "stopping",
        "final_result",
        "error",
    }
)

# ── Side-channel events ─────────────────────────────────────────────────
# Emitted by a still-executing tool through ``ExecutionContext.on_tool_event``
# (NOT through the run_events generator) so the WebUI can render progress
# before the tool call returns. Surfaces consume these alongside run events,
# but a plain ``run_events()`` consumer will not observe them.
SIDE_CHANNEL_EVENT_TYPES: FrozenSet[str] = frozenset(
    {
        "map_progress",         # shell background-command heartbeat progress
        "subagent_progress",    # compact nested-agent phase/status updates
    }
)

# Union of everything a streaming surface (WebUI/CLI renderer) may receive
# from the agent, across both channels. Does NOT include transport/control
# events emitted by the server itself.
ALL_AGENT_EVENT_TYPES: FrozenSet[str] = AGENT_EVENT_TYPES | SIDE_CHANNEL_EVENT_TYPES

# Events after which no further events are emitted for a run.
TERMINAL_EVENT_TYPES: FrozenSet[str] = frozenset(
    {"final_result", "error", "aborted"}
)


def workflow_shape_signature(status: Dict[str, Any]) -> str:
    """Return a stable identity for a structured workflow's ordered steps."""
    if not isinstance(status, dict):
        return ""
    workflow = status.get("workflow") or {}
    workflow_id = ""
    if isinstance(workflow, dict):
        workflow_id = str(workflow.get("id") or "")
    raw_steps = status.get("steps") or []
    if not isinstance(raw_steps, list) or not all(
        isinstance(step, dict) for step in raw_steps
    ):
        return ""
    step_ids = []
    for step in raw_steps:
        step_id = step.get("step_id") or step.get("skill") or step.get("id")
        if not step_id:
            return ""
        step_ids.append(str(step_id))
    if not workflow_id or not step_ids:
        return ""
    encoded = json.dumps(
        [workflow_id, step_ids],
        ensure_ascii=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def is_terminal_event(event: "Event | Dict[str, Any]") -> bool:
    """Return True if *event* ends the run (final_result / error / aborted)."""
    etype = event.type if isinstance(event, Event) else event.get("type")
    return etype in TERMINAL_EVENT_TYPES


@dataclass(frozen=True)
class Event:
    """Typed view of a single agent-loop event.

    The loop yields dicts; this is an optional wrapper for consumers that want
    structure. ``payload`` holds every key other than ``type`` (e.g.
    ``tool_name``, ``content``, ``output``, ``success``, ``step``).

    ``seq`` and ``ts`` are convenience metadata for tracing / replay and are
    not part of the wire dict unless a consumer chooses to add them.
    """

    type: str
    payload: Dict[str, Any] = field(default_factory=dict)
    seq: int = 0
    ts: float = field(default_factory=time.time)

    @classmethod
    def from_dict(cls, data: Dict[str, Any], *, seq: int = 0) -> "Event":
        """Build an ``Event`` from a raw loop dict (non-mutating)."""
        etype = data.get("type", "")
        payload = {k: v for k, v in data.items() if k != "type"}
        return cls(type=etype, payload=payload, seq=seq)

    def to_dict(self) -> Dict[str, Any]:
        """Flatten back to the raw loop dict shape (``type`` + payload keys)."""
        return {"type": self.type, **self.payload}

    @property
    def is_terminal(self) -> bool:
        return self.type in TERMINAL_EVENT_TYPES

    @property
    def is_known(self) -> bool:
        return self.type in ALL_AGENT_EVENT_TYPES


@runtime_checkable
class EventObserver(Protocol):
    """Spine hook for tracing / evaluation / replay.

    An observer receives every event the loop emits, as the raw dict. It is
    invoked *before* the event is handed to the stream consumer, so it always
    sees every event even if the consumer stops iterating early. Observers
    should treat the event as **read-only** — the same dict object is yielded
    to the caller, so mutating it would leak into the stream (this is by
    convention, not enforced, to avoid copying large tool-output events).

    Telemetry, cost meters, and the auto-harness attach here instead of
    reaching into the ``Agent`` class. Implementations must not raise; the
    agent swallows observer exceptions, but a well-behaved observer handles
    its own errors.
    """

    def on_event(self, event: Dict[str, Any]) -> None:
        """Handle one streamed agent event. Should not raise or mutate."""
        ...
