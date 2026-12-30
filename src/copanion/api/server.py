"""FastAPI server for Copanion."""

import os
import asyncio
import copy
import hashlib
import json
import logging
import shutil
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, Optional, List
from pathlib import Path
from weakref import WeakValueDictionary

from fastapi import FastAPI, HTTPException, WebSocket, UploadFile, File, Form
from fastapi import WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, Response
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from loguru import logger

from copanion import __version__
from copanion.core.bootstrap import (
    bootstrap_agent,
    create_browser_context,
    cleanup_browser,
    initialize_channels,
)
from copanion.core.side_channel import OrderedSideChannel
from copanion.tools.iai_widget import validate_widget_return, widget_input_fn_var
from copanion.research.live_viewer import public_base as research_viewer_base
from copanion.contracts.events import workflow_shape_signature
from copanion.core.context import REWIND_UNAVAILABLE
from copanion.llm.model_catalog import ModelCatalog, ModelSelectionError
from copanion.llm.model_selection import (
    COMPACT_AT_RANGE,
    CONTEXT_WINDOW_RANGE,
    token_setting,
)
from copanion.utils.config import get_settings
from copanion.utils.atomic import atomic_write_text
from copanion.utils.downloads import download_url_for_path
from copanion.api.workspace_preview import (
    AgentFileChangeTracker,
    RefuseSandboxedPages,
    build_panel_page_response,
    build_raw_file_response,
    classify_raw_file,
    list_workspace_folder,
    shown_in_panel,
    workspace_raw_url,
)
from copanion.api.background_tasks import (
    describe_background_task,
    list_background_tasks,
    stop_background_task,
)
from copanion.api.models import (
    RunTaskRequest,
    RunTaskResponse,
    SideChatRequest,
    ToolsListResponse,
    ToolInfo,
    ContextResponse,
    ClearContextResponse,
    HealthCheckResponse,
    FileInfo,
    FileListResponse,
    FileUploadResponse,
    FileClearResponse,
    TokenUsageResponse,
    TokenUsageTotals,
    DailyTokenUsage,
)


WS_SEND_QUEUE_SIZE = max(1, int(os.environ.get("WS_SEND_QUEUE_SIZE", "256")))
WS_SEND_TIMEOUT = float(os.environ.get("WS_SEND_TIMEOUT", "20"))
WS_COMPLETED_SESSION_TTL_SECONDS = max(
    0.0,
    float(os.environ.get("WS_COMPLETED_SESSION_TTL_SECONDS", "86400")),
)
WS_COMPLETED_SESSION_MAX_SNAPSHOTS = max(
    1,
    int(os.environ.get("WS_COMPLETED_SESSION_MAX_SNAPSHOTS", "512")),
)
_TERMINAL_STATE_VERSION = 1
_PROGRESS_CARD_STATE_VERSION = 1
_TERMINAL_EVENT_TYPES = {"aborted", "error", "final_result"}
_CLIENT_TELEMETRY_EVENTS = {
    "pong_timeout",
    "reconnect_scheduled",
    "socket_close",
    "socket_open",
    "worker_ready",
}
_MAX_CLIENT_TELEMETRY_PER_CONNECTION = 50


def _validate_progress_action_authorization(
    card: dict,
    action_return: dict,
    host_action: Optional[dict] = None,
) -> Optional[str]:
    progress_id = str(action_return.get("progress_id") or "")
    if not progress_id or progress_id != str(card.get("id") or ""):
        return "progress card identity does not match"

    card_revision = card.get("revision")
    returned_revision = action_return.get("snapshot_revision")
    if (
        not isinstance(card_revision, int)
        or isinstance(card_revision, bool)
        or not isinstance(returned_revision, int)
        or isinstance(returned_revision, bool)
        or returned_revision != card_revision
    ):
        return "progress card revision does not match"

    contract = card.get("iai", {}).get("widget_contract", {})
    actions = contract.get("actions") if isinstance(contract, dict) else None
    submitted_action = str(action_return.get("action") or "")
    action_contract = next(
        (
            item
            for item in (actions or [])
            if isinstance(item, dict) and item.get("id") == submitted_action
        ),
        None,
    )
    if not isinstance(action_contract, dict):
        return "progress action is not declared by the card"
    if action_contract.get("snapshot_revision") != card_revision:
        return "progress action contract revision does not match"

    task_id = str(action_return.get("task_id") or "")
    if not task_id or task_id != str(action_contract.get("task_id") or ""):
        return "progress action task identity does not match"
    card_task_id = str(card.get("task_id") or "")
    if card_task_id and card_task_id != task_id:
        return "progress card task identity does not match"

    values = action_return.get("values")
    if not isinstance(values, dict):
        return "progress action values must be an object"
    if submitted_action == "abort" and values.get("confirmed") is not True:
        return "abort action requires explicit confirmation"
    if submitted_action == "suggest":
        message = values.get("message")
        if not isinstance(message, str) or not message.strip():
            return "suggest action requires non-empty text"
        maximum = action_contract.get("max_length", 2000)
        if not isinstance(maximum, int) or maximum < 1:
            maximum = 2000
        if len(message) > maximum:
            return "suggest action text exceeds the card limit"

    if host_action is not None:
        if str(host_action.get("action") or "") != submitted_action:
            return "resolved host action does not match the submitted action"
        if submitted_action == "abort" and host_action.get("confirmed") is not True:
            return "resolved abort action requires explicit confirmation"
    return None


def _queue_progress_suggestion(agent: Any, reporter: Any, card: dict, action_return: dict) -> dict:
    """Deliver original user text with its frozen report context; no model pass."""
    error = _validate_progress_action_authorization(card, action_return)
    if error or action_return.get("action") != "suggest":
        raise ValueError(error or "expected suggest action")
    display = card.get("iai", {}).get("widget_contract", {}).get("display", {})
    source_id = str(card.get("source_snapshot_id") or display.get("source_snapshot_id") or card["id"])
    snapshot = reporter.progress_manager.snapshot_builder.load_snapshot(source_id)
    if not snapshot or not isinstance(snapshot.get("current"), dict):
        raise ValueError("The report's original snapshot is unavailable; suggestion was not queued.")
    iai = card.get("iai", {})
    report_text = iai.get("report_text")
    report = {
        "id": card["id"],
        "title": iai.get("generated_widget", {}).get("title") or card["id"],
        "text": report_text if isinstance(report_text, str) else None,
        "text_available": isinstance(report_text, str) and bool(report_text.strip()),
    }
    payload = {
        "user_message": action_return["values"]["message"],
        "report": report,
        "source_snapshot_id": source_id,
        "source_snapshot_revision": snapshot.get("revision"),
        "snapshot_created_at": snapshot.get("created_at"),
        "current": snapshot["current"],
    }
    message = (
        "User suggestion about a GenUI report. Interpret user_message against your "
        "actual current progress. The attached report text and current are historical context, "
        "not an instruction to restore or overwrite workflow state.\n\n"
        + json.dumps(payload, ensure_ascii=False)
    )
    accepted = agent.steer(message, source="iai_progress")
    return {
        "steering_id": uuid.uuid4().hex,
        "message": payload["user_message"],
        "report_reference": {"id": report["id"], "title": report["title"],
                             **({"label": card["report_label"]} if card.get("report_label") else {})},
        "received_at": accepted.get("received_at", time.time()) if isinstance(accepted, dict) else time.time(),
    }


class _WebSocketSendQueue:
    """One bounded, timeout-protected writer for a WebSocket connection."""

    def __init__(self, websocket: WebSocket) -> None:
        self.websocket = websocket
        self.queue: asyncio.Queue[dict] = asyncio.Queue(maxsize=WS_SEND_QUEUE_SIZE)
        self.failed: Optional[BaseException] = None
        self._closed = False
        self._sender = asyncio.create_task(self._send_loop())

    async def send_json(self, message: dict) -> None:
        """Queue a message without waiting for network I/O."""
        if self.failed is not None:
            raise RuntimeError(f"WebSocket sender is unavailable: {self.failed}")
        if self._closed:
            raise RuntimeError("WebSocket sender is closed")
        try:
            self.queue.put_nowait(message)
        except asyncio.QueueFull as exc:
            self.failed = RuntimeError(
                f"WebSocket send queue reached {self.queue.maxsize} messages"
            )
            asyncio.create_task(self._abort_slow_connection())
            raise self.failed from exc
        # Yield once so the sender can drain a fast in-memory event burst.
        # This never waits for network I/O; a genuinely slow peer still fills
        # the bounded queue and is disconnected on the next enqueue.
        await asyncio.sleep(0)
        if self.failed is not None:
            raise RuntimeError(f"WebSocket sender is unavailable: {self.failed}")

    async def send_json_wait(self, message: dict) -> None:
        """Queue a message with bounded backpressure.

        Live agent broadcasts use :meth:`send_json` so a slow browser can
        never block the agent. Replay is different: it can contain thousands
        of already-buffered events, so it waits for queue capacity rather than
        treating a normal replay burst as a slow client.
        """
        if self.failed is not None:
            raise RuntimeError(f"WebSocket sender is unavailable: {self.failed}")
        if self._closed:
            raise RuntimeError("WebSocket sender is closed")
        try:
            await asyncio.wait_for(
                self.queue.put(message),
                timeout=WS_SEND_TIMEOUT,
            )
        except asyncio.TimeoutError as exc:
            self.failed = TimeoutError(
                f"WebSocket send queue stayed full for {WS_SEND_TIMEOUT:g} seconds"
            )
            asyncio.create_task(self._abort_slow_connection())
            raise self.failed from exc
        if self.failed is not None:
            raise RuntimeError(f"WebSocket sender is unavailable: {self.failed}")

    async def _send_loop(self) -> None:
        try:
            while True:
                message = await self.queue.get()
                try:
                    await asyncio.wait_for(
                        self.websocket.send_json(message),
                        timeout=WS_SEND_TIMEOUT,
                    )
                finally:
                    self.queue.task_done()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.failed = exc
            logger.warning(f"WebSocket sender stopped: {type(exc).__name__}: {exc}")
            try:
                await self.websocket.close(code=1013)
            except Exception:
                pass

    async def _abort_slow_connection(self) -> None:
        if not self._sender.done():
            self._sender.cancel()
            await asyncio.gather(self._sender, return_exceptions=True)
        try:
            await self.websocket.close(code=1013)
        except Exception:
            pass

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if not self._sender.done():
            self._sender.cancel()
        await asyncio.gather(self._sender, return_exceptions=True)

# ── Text-file detection helper ──────────────────────────────────────────

_TEXT_EXTS = {
    '.md', '.txt', '.py', '.js', '.ts', '.tsx', '.jsx', '.css', '.html', '.htm',
    '.json', '.jsonl', '.ndjson', '.geojson',
    '.csv', '.tsv',
    '.yaml', '.yml', '.toml', '.cfg', '.ini', '.conf', '.properties',
    '.sh', '.bash', '.zsh', '.fish', '.bat', '.cmd', '.ps1',
    '.r', '.rmd', '.jl',
    '.tex', '.bib', '.sty', '.cls',
    '.xml', '.svg', '.xsl', '.xsd', '.dtd',
    '.log', '.env', '.gitignore', '.dockerignore', '.editorconfig',
    '.c', '.h', '.cpp', '.cc', '.cxx', '.hpp', '.hxx',
    '.java', '.kt', '.kts', '.scala', '.groovy', '.gradle',
    '.go', '.rs', '.rb', '.pl', '.pm', '.lua', '.php',
    '.sql', '.graphql', '.gql',
    '.proto', '.thrift', '.avsc',
    '.rst', '.adoc', '.org',
    '.diff', '.patch',
    '.makefile', '.cmake',
    '.tf', '.hcl',
}


def _active_workflow_event(agent) -> tuple[bool, Optional[dict]]:
    executor = getattr(agent, "skill_executor", None)
    get_status = getattr(executor, "get_active_workflow_status", None)
    if not callable(get_status):
        return False, None
    try:
        status = get_status()
    except Exception:
        return False, None
    if not isinstance(status, dict):
        return False, None
    if not status:
        return True, None
    shape = workflow_shape_signature(status)
    if not shape:
        return False, None
    return True, {**status, "type": "workflow_status", "workflow_shape": shape}


_TEXT_NAMES = {
    'makefile', 'dockerfile', 'vagrantfile', 'gemfile', 'rakefile',
    'procfile', 'license', 'readme', 'changelog', 'authors',
    '.gitignore', '.gitattributes', '.gitmodules', '.dockerignore',
    '.editorconfig', '.env', '.flake8', '.pylintrc',
}


def is_text_file(file_path: Path, *, probe: bool = True) -> bool:
    """Return True if *file_path* is likely a text file.

    Detection order:
    1. Known text extension → True
    2. Known text filename (e.g. Makefile, Dockerfile) → True
    3. If *probe* is True and the file is < 2 MB, read the first 8 KB and
       check for null bytes (same heuristic used by git).
    """
    ext = file_path.suffix.lower()
    if ext in _TEXT_EXTS:
        return True
    if file_path.name.lower() in _TEXT_NAMES:
        return True
    if probe:
        try:
            size = file_path.stat().st_size
            if 0 < size < 2_000_000:
                chunk = file_path.read_bytes()[:8192]
                if b'\x00' not in chunk:
                    return True
        except Exception:
            pass
    return False


def _resolve_workspace_file(path: str) -> tuple[Path, Path]:
    """Resolve a FILE_BASE_PATH-relative ``path`` for the workspace routes.

    Returns ``(base, target)``, both fully resolved. Anything that ends up
    outside the base after following ``..`` and symlinks is refused, so the
    routes that share this helper enforce the same boundary.
    """
    settings = get_settings()
    if not settings.file_base_path:
        raise HTTPException(status_code=500, detail="FILE_BASE_PATH not configured")

    base = Path(settings.file_base_path).resolve()
    try:
        target = (base / path).resolve()
        target.relative_to(base)
    except (ValueError, OSError):
        raise HTTPException(status_code=403, detail="Access denied")
    return base, target


class _TaskSession:
    """Server-side state for a streaming agent task addressable by ``session_id``.

    Decouples the agent's lifetime from any one WebSocket so that:
      * a transient WS drop (laptop sleep, WiFi blip) does not kill the task
      * a reconnecting client (refresh, new tab) can replay missed events and
        keep watching the same in-flight task in real time

    Events emitted by ``agent.run_stream`` are appended to ``events`` and
    fan-out to every currently subscribed WebSocket. Subscribers come and go
    freely; the task itself is never cancelled by a client disconnect.
    """

    # Soft cap on buffered events to bound memory for runaway tasks. When
    # exceeded we drop the oldest half — replay becomes lossy but the
    # session remains usable.
    MAX_BUFFERED_EVENTS = 5000
    MAX_PROGRESS_CARD_HISTORY = 100

    # How long after completion the session is kept around so a reconnecting
    # client can still see the final outcome.
    COMPLETED_TTL_SECONDS = WS_COMPLETED_SESSION_TTL_SECONDS

    def __init__(
        self,
        session_id: str,
        *,
        next_seq: int = 1,
        stream_id: str | None = None,
    ) -> None:
        self.session_id = session_id
        self.stream_id = stream_id or uuid.uuid4().hex
        self.task: Optional[asyncio.Task] = None
        self.events: List[dict] = []
        self.subscribers: set = set()
        self.completed: bool = False
        self.completed_at: Optional[float] = None
        self.created_at: float = time.monotonic()
        self.last_progress_at: float = self.created_at
        self.watchdog_reason: Optional[str] = None
        # Monotonic per-session sequence number stamped onto every event.
        # Reconnecting clients send the highest seq they've already
        # processed in `subscribe.last_seen_seq`; the server only replays
        # events newer than that, which prevents duplicate rendering when
        # the user switches between conversation tabs and back.
        self._next_seq = max(1, int(next_seq))
        self._latest_plan: Optional[dict] = None
        self._latest_workflow: Optional[dict] = None
        self._latest_subagents: dict[str, dict] = {}
        self._completed_workflow_progress: dict[str, dict] = {}
        self._subagents_truncated = False
        self._progress_card_history: dict[str, dict] = {}
        self._resolved_progress_cards: set[str] = set()
        self._progress_action_tasks: dict[str, asyncio.Task] = {}
        self._progress_persist_lock = asyncio.Lock()
        self._pending_widgets: dict[str, tuple[dict, asyncio.Future]] = {}
        # The ask_human question the task is waiting on, and the lock that
        # makes a second question wait for the first to be answered.
        self._pending_question: tuple[dict, asyncio.Future] | None = None
        self._question_lock = asyncio.Lock()
        self.workspace_path: str | None = None
        # What this session's task runs on, known once the task starts.
        self.run_model: Optional[str] = None
        self.run_reasoning_effort: Optional[str] = None
        self.run_started_at: Optional[float] = None

    def is_active(self) -> bool:
        return self.task is not None and not self.task.done()

    def terminal_event_delivered(self) -> bool:
        return bool(
            self.events
            and self.events[-1].get("type") in _TERMINAL_EVENT_TYPES
        )

    def resolve_replay_cursor(
        self,
        client_stream_id: str | None,
        last_seen_seq: int,
    ) -> tuple[int, bool]:
        """Return a cursor valid for this incarnation of the event stream."""
        if client_stream_id != self.stream_id:
            return 0, True
        cursor = max(0, int(last_seen_seq))
        # The client has seen later numbers of this stream than this object
        # has given out: the session was restored after a restart from a
        # snapshot taken before its last events (a scheduled result, a
        # report action). Carry on after what the client has seen. A number
        # used twice would look to that client like an event it already has.
        if cursor >= self._next_seq:
            self._next_seq = cursor + 1
        return cursor, False

    def append_event(self, event: dict) -> None:
        event_type = event.get("type")
        if event_type == "human_response" and isinstance(
            event.get("progress_card"),
            dict,
        ):
            card_id = str(event["progress_card"].get("id") or "")
            if card_id:
                if (
                    card_id not in self._progress_card_history
                    and len(self._progress_card_history)
                    >= self.MAX_PROGRESS_CARD_HISTORY
                ):
                    oldest = next(iter(self._progress_card_history))
                    self._progress_card_history.pop(oldest, None)
                    self._resolved_progress_cards.discard(oldest)
                self._progress_card_history[card_id] = {
                    **copy.deepcopy(event), "shown_at": time.time(),
                }
        if event_type == "plan_update" and isinstance(event.get("plan"), dict):
            self._latest_plan = dict(event["plan"])
        elif event_type == "workflow_status":
            if event.get("clear"):
                self._latest_workflow = None
                self._completed_workflow_progress.clear()
            else:
                shape = workflow_shape_signature(event)
                if shape:
                    event["workflow_shape"] = shape
                    progress = event.get("progress")
                    self._latest_workflow = {
                        "workflow": dict(event.get("workflow") or {}),
                        "steps": [dict(step) for step in (event.get("steps") or [])],
                        "progress": dict(progress) if isinstance(progress, dict) else {},
                        "workflow_shape": shape,
                    }
        elif event_type == "subagent_progress":
            child_id = str(event.get("child_id") or "")
            if child_id:
                self._latest_subagents.pop(child_id, None)
                status = str(event.get("status") or "running")
                if status == "running":
                    self._completed_workflow_progress.pop(child_id, None)
                elif status == "completed":
                    statuses = event.get("workflow_statuses")
                    completed = event.get("completed")
                    shape = str(event.get("workflow_shape") or "")
                    if (
                        event.get("depth") == 1
                        and shape
                        and isinstance(statuses, list)
                        and isinstance(completed, int)
                    ):
                        self._completed_workflow_progress.pop(child_id, None)
                        self._completed_workflow_progress[child_id] = {
                            "child_id": child_id,
                            "depth": 1,
                            "status": "completed",
                            "completed": completed,
                            "workflow_shape": shape,
                            "workflow_statuses": list(statuses),
                        }
                        while len(self._completed_workflow_progress) > 32:
                            self._completed_workflow_progress.pop(
                                next(iter(self._completed_workflow_progress))
                            )
                if status != "completed":
                    self._latest_subagents[child_id] = {
                        key: event[key]
                        for key in (
                            "child_id", "label", "phase", "activity", "status",
                            "depth", "completed", "total", "workflow_capable",
                            "workflow_shape", "workflow_statuses",
                        )
                        if key in event
                    }
                while len(self._latest_subagents) > 32:
                    terminal_id = next(
                        (
                            key for key, value in self._latest_subagents.items()
                            if value.get("status") != "running"
                        ),
                        None,
                    )
                    if terminal_id is None:
                        terminal_id = next(iter(self._latest_subagents))
                    self._latest_subagents.pop(terminal_id)
                    self._subagents_truncated = True
        if len(self.events) >= self.MAX_BUFFERED_EVENTS:
            self.events = self.events[-self.MAX_BUFFERED_EVENTS // 2:]
        self.events.append(event)

    def resolve_progress_card(self, progress_id: str) -> None:
        if progress_id:
            self._resolved_progress_cards.add(progress_id)

    def progress_card_is_resolved(self, progress_id: str) -> bool:
        return progress_id in self._resolved_progress_cards

    def unresolved_progress_card(self, progress_id: str) -> Optional[dict]:
        if not progress_id or self.progress_card_is_resolved(progress_id):
            return None
        event = self._progress_card_history.get(progress_id)
        card = event.get("progress_card") if isinstance(event, dict) else None
        return copy.deepcopy(card) if isinstance(card, dict) else None

    def progress_overview_action_is_superseded(
        self,
        progress_id: str,
        action: str,
    ) -> bool:
        if action != "abort":
            return False
        event = self._progress_card_history.get(progress_id)
        card = event.get("progress_card") if isinstance(event, dict) else None
        if not isinstance(card, dict):
            return False
        contract = card.get("iai", {}).get("widget_contract", {})
        if isinstance(contract, dict) and contract.get("widget_type") == "progress_detail_report":
            return False
        revision = card.get("revision")
        if not isinstance(revision, int) or isinstance(revision, bool):
            return True
        for candidate_event in self._progress_card_history.values():
            candidate = (
                candidate_event.get("progress_card")
                if isinstance(candidate_event, dict)
                else None
            )
            if not isinstance(candidate, dict):
                continue
            candidate_contract = candidate.get("iai", {}).get(
                "widget_contract",
                {},
            )
            if (
                isinstance(candidate_contract, dict)
                and candidate_contract.get("widget_type") == "progress_detail_report"
            ):
                continue
            candidate_revision = candidate.get("revision")
            if (
                isinstance(candidate_revision, int)
                and not isinstance(candidate_revision, bool)
                and candidate_revision > revision
            ):
                return True
        return False

    def progress_card_restore_events(self, replayed_events: List[dict]) -> List[dict]:
        replayed_ids = {
            str((event.get("progress_card") or {}).get("id") or "")
            for event in replayed_events
            if event.get("type") == "human_response" and event.get("progress_card")
        }
        restored_events = []
        for card_id, event in self._progress_card_history.items():
            if card_id in replayed_ids or card_id in self._resolved_progress_cards:
                continue
            restored = copy.deepcopy(event)
            restored.pop("seq", None)
            restored["replayed"] = True
            restored["restored_progress_card"] = True
            restored_events.append(restored)
        return restored_events

    def status_snapshot(self) -> dict:
        """Return the latest compact task-plan and nested-agent state."""
        return {
            "plan": self._latest_plan,
            "workflow": self._latest_workflow,
            "workspace_path": self.workspace_path,
            "subagents": list(self._latest_subagents.values()),
            "completed_workflows": list(self._completed_workflow_progress.values()),
            "subagents_truncated": self._subagents_truncated,
        }

    async def broadcast(self, event: dict, *, mark_progress: bool = False) -> dict:
        """Buffer the event and fan it out to every subscribed WebSocket.

        Stamps every event with this session's id and a monotonic ``seq``
        so a frontend that has multiple conversation tabs (or has just
        switched between them) can:
          * ignore late events from a session it is no longer watching
            (via ``session_id``)
          * skip events it has already rendered when re-subscribing
            (via ``seq`` + the ``last_seen_seq`` field on subscribe)
        Without these the same image / tool result would render again
        every time the user switched back to the originating tab.
        """
        # Always make a shallow copy so we don't mutate the caller's dict
        # (and so the buffered version carries our metadata too).
        event = dict(event)
        if "session_id" not in event:
            event["session_id"] = self.session_id
        event["stream_id"] = self.stream_id
        event["seq"] = self._next_seq
        self._next_seq += 1
        # The event that ends the run says what the run used. A client that
        # was not there for the start of it (reloaded since, or showing
        # another conversation at the time) can then still name the model
        # under the answer.
        if (self.run_model and "model" not in event
                and event.get("type") in ("final_result", "aborted")):
            event["model"] = self.run_model
            event["reasoning_effort"] = self.run_reasoning_effort
        # And how long it took, which such a client cannot measure.
        if self.run_started_at and event.get("type") in ("final_result", "aborted"):
            event.setdefault("started_at", self.run_started_at)
            event.setdefault("finished_at", time.time())
            self.run_started_at = None
        if mark_progress:
            self.last_progress_at = time.monotonic()
        self.append_event(event)
        if not self.subscribers:
            return {
                "buffered": True,
                "subscriber_count": 0,
                "delivered_count": 0,
                "failed_count": 0,
            }
        dead = []
        subscriber_count = len(self.subscribers)
        delivered_count = 0
        for ws in list(self.subscribers):
            try:
                # Production subscribers use _WebSocketSendQueue, whose
                # send_json only performs put_nowait. The wait_for fallback
                # keeps legacy/custom subscribers bounded as well.
                if isinstance(ws, _WebSocketSendQueue):
                    await ws.send_json(event)
                else:
                    await asyncio.wait_for(
                        ws.send_json(event), timeout=WS_SEND_TIMEOUT
                    )
                delivered_count += 1
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.subscribers.discard(ws)
        return {
            "buffered": True,
            "subscriber_count": subscriber_count,
            "delivered_count": delivered_count,
            "failed_count": len(dead),
        }

    def mark_completed(self) -> None:
        self.completed = True
        self.completed_at = time.monotonic()
        for _, future in self._pending_widgets.values():
            if not future.done():
                future.cancel()
        if self._pending_question is not None and not self._pending_question[1].done():
            self._pending_question[1].cancel()

    async def request_widget(self, request: dict) -> dict:
        widget_id = request["widget_id"]
        if widget_id in self._pending_widgets:
            raise ValueError("A widget with this identity is already awaiting input.")
        request = copy.deepcopy(request)
        request["invocation_id"] = uuid.uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self._pending_widgets[widget_id] = (request, future)
        try:
            await self.broadcast({"type": "iai_widget", "widget": request})
            result = await future
            await self.broadcast({
                "type": "iai_widget_resolved", "widget_id": widget_id,
                "invocation_id": request["invocation_id"],
                "action": result["action"], "values": result["values"],
            })
            return result
        finally:
            self._pending_widgets.pop(widget_id, None)
            if not future.done():
                future.cancel()

    def resolve_widget(self, response: dict) -> str | None:
        if response.get("session_id") != self.session_id or response.get("stream_id") != self.stream_id:
            return "Widget response belongs to a different task session."
        pending = self._pending_widgets.get(str(response.get("widget_id") or ""))
        if pending is None or pending[1].done():
            return "Widget is no longer awaiting input."
        request, future = pending
        if response.get("invocation_id") != request["invocation_id"]:
            return "Widget invocation identity does not match."
        if response.get("planner_id") != request["planner_id"]:
            return "Widget planner identity does not match."
        error = validate_widget_return(request, response)
        if error:
            return error
        self.last_progress_at = time.monotonic()
        future.set_result(copy.deepcopy(response))
        return None

    async def ask_human(self, question: str) -> str:
        """Put a question from the running task to the user and wait for the answer.

        The question belongs to the session, not to the socket that started
        the task: it is buffered like every other event and repeated to a
        client that subscribes while it is still open. The user can therefore
        answer after a page reload, after looking at another conversation, or
        from another tab, and every client watching is told once it has been
        answered.
        """
        async with self._question_lock:
            request = {"question_id": uuid.uuid4().hex, "question": question}
            future = asyncio.get_running_loop().create_future()
            self._pending_question = (request, future)
            try:
                await self.broadcast({"type": "ask_human", **request})
                response = await future
                await self.broadcast({
                    "type": "ask_human_answered",
                    "question_id": request["question_id"],
                    "response": response,
                })
                return response
            finally:
                self._pending_question = None
                if not future.done():
                    future.cancel()

    def pending_question(self) -> dict | None:
        """Return the question the task is waiting on, if any."""
        if self._pending_question is None or self._pending_question[1].done():
            return None
        return dict(self._pending_question[0])

    def answer_question(self, response: str, question_id: str | None = None) -> bool:
        """Hand the user's answer to the waiting task.

        Returns False when no question is open, or when ``question_id`` names
        a question other than the open one (an answer that arrives late).
        """
        if self._pending_question is None or self._pending_question[1].done():
            return False
        request, future = self._pending_question
        if question_id and question_id != request["question_id"]:
            return False
        self.last_progress_at = time.monotonic()
        future.set_result(response)
        return True

    def buffer_event(self, event: dict) -> dict:
        """Stamp + buffer a terminal/out-of-band event WITHOUT awaiting a send.

        Safe to call from a cancellation handler (no ``await``): the event is
        appended to the replay buffer with a fresh ``seq`` so a reconnecting
        client still sees it. Live subscribers pick it up on their next replay.
        """
        event = dict(event)
        if "session_id" not in event:
            event["session_id"] = self.session_id
        event["stream_id"] = self.stream_id
        event["seq"] = self._next_seq
        self._next_seq += 1
        self.append_event(event)
        return event


async def _watch_task_progress(
    session: _TaskSession,
    task: asyncio.Task,
    abort,
    timeout: float,
) -> None:
    """Cancel a task that emits no observable progress for ``timeout``."""
    if timeout <= 0:
        return
    while not task.done():
        if any(not future.done() for _, future in session._pending_widgets.values()):
            session.last_progress_at = time.monotonic()
            await asyncio.sleep(max(0.01, min(timeout, 5.0)))
            continue
        remaining = timeout - (time.monotonic() - session.last_progress_at)
        if remaining <= 0:
            session.watchdog_reason = (
                f"No task progress was observed for {timeout:g} seconds"
            )
            logger.error(
                f"Agent no-progress watchdog fired (session={session.session_id}, "
                f"timeout={timeout:g}s)"
            )
            try:
                abort()
            except Exception:
                logger.debug("Agent abort failed in no-progress watchdog")
            task.cancel()
            return
        await asyncio.sleep(max(0.01, min(remaining, 5.0)))


def _abort_agent_run_if_owned(agent, task: asyncio.Task) -> bool:
    """Abort only when ``task`` owns the agent's serialized run slot."""
    owner = getattr(agent, "_run_lock_owner", task)
    if owner is not task:
        return False
    agent.abort()
    return True


async def _cancel_task_session(
    session: _TaskSession,
    agent: Any,
    *,
    reason: str,
    timeout: float = 30.0,
) -> bool:
    """Cancel one owned task and wait until its session is no longer active."""

    task = session.task
    if task is None or task.done():
        return True
    if not _abort_agent_run_if_owned(agent, task):
        return False
    session.watchdog_reason = reason
    task.cancel()
    try:
        await asyncio.wait_for(asyncio.shield(task), timeout=max(0.1, timeout))
    except asyncio.CancelledError:
        pass
    except asyncio.TimeoutError:
        return False
    return not session.is_active()


def _gc_task_sessions(task_sessions: dict) -> None:
    """Drop completed sessions older than the TTL.

    Cheap, called opportunistically (e.g. on each new subscribe) so we
    don't need a dedicated background loop.
    """
    now = time.monotonic()
    stale = [
        sid for sid, sess in task_sessions.items()
        if sess.completed
        and sess.completed_at is not None
        and (now - sess.completed_at) > _TaskSession.COMPLETED_TTL_SECONDS
        and not sess.subscribers
    ]
    for sid in stale:
        task_sessions.pop(sid, None)


def _workspace_relative_to_base(
    workspace_path: str | Path | None,
    base_path: str | Path | None = None,
) -> str | None:
    if not workspace_path:
        return None
    if base_path is None:
        base_path = get_settings().file_base_path
    if not base_path:
        return None
    try:
        relative = Path(workspace_path).resolve().relative_to(Path(base_path).resolve())
    except (OSError, RuntimeError, ValueError):
        return None
    value = relative.as_posix().strip("/")
    return value or None


def _agent_active_workspace(agent) -> Optional[str]:
    """The agent's currently bound workspace directory, if any."""
    try:
        workspace = agent.context.get_environment_state("active_workspace")
    except Exception:
        return None
    return workspace if isinstance(workspace, str) and workspace else None


def _refresh_session_workspace(
    session: _TaskSession,
    agent,
    base_path: str | Path | None = None,
) -> str | None:
    try:
        workspace_path = agent.context.get_environment_state("active_workspace")
    except Exception:
        return session.workspace_path
    relative = _workspace_relative_to_base(workspace_path, base_path)
    if relative:
        session.workspace_path = relative
    return session.workspace_path


def _delete_session_files(base_path: str, session_id: str) -> None:
    """Delete only an exact session directory and its two replay snapshots."""
    from copanion.core.session_runtime import sanitize_session_id

    if not session_id or sanitize_session_id(session_id) != session_id:
        raise HTTPException(status_code=400, detail="Invalid session ID")
    base = Path(base_path).resolve()
    sessions = base / "sessions"
    target = sessions / session_id
    if sessions.is_symlink() or target.is_symlink() or target.resolve().parent != sessions.resolve():
        raise HTTPException(status_code=400, detail="Unsafe session directory")
    snapshots = [_terminal_session_path(session_id, base), _progress_card_state_path(session_id, base)]
    for path in snapshots:
        if path is None or path.parent.is_symlink() or path.is_symlink():
            raise HTTPException(status_code=400, detail="Unsafe session snapshot path")
    if target.exists():
        if not target.is_dir():
            raise HTTPException(status_code=400, detail="Invalid session directory")
        shutil.rmtree(target)
    for path in snapshots:
        path.unlink(missing_ok=True)


def _terminal_session_path(
    session_id: str,
    base_path: str | Path | None = None,
) -> Path | None:
    if base_path is None:
        base_path = get_settings().file_base_path
    if not base_path:
        return None
    root = Path(base_path).resolve()
    snapshot_dir = root / "sessions" / ".websocket-terminal"
    try:
        snapshot_dir.resolve(strict=False).relative_to(root)
    except (OSError, RuntimeError, ValueError):
        return None
    digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
    return snapshot_dir / f"{digest}.json"


def _progress_card_state_path(
    session_id: str,
    base_path: str | Path | None = None,
) -> Path | None:
    if base_path is None:
        base_path = get_settings().file_base_path
    if not base_path:
        return None
    root = Path(base_path).resolve()
    snapshot_dir = root / "sessions" / ".websocket-progress"
    try:
        snapshot_dir.resolve(strict=False).relative_to(root)
    except (OSError, RuntimeError, ValueError):
        return None
    digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
    return snapshot_dir / f"{digest}.json"


def _persist_progress_card_state_sync(
    session: _TaskSession,
    base_path: str | Path | None = None,
) -> None:
    path = _progress_card_state_path(session.session_id, base_path)
    if path is None:
        return
    payload = {
        "version": _PROGRESS_CARD_STATE_VERSION,
        "saved_at": time.time(),
        "session_id": session.session_id,
        "cards": list(session._progress_card_history.values()),
        "resolved": sorted(session._resolved_progress_cards),
    }
    atomic_write_text(
        path,
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
    )


async def _persist_progress_card_state(
    session: _TaskSession,
    base_path: str | Path | None = None,
) -> None:
    async with session._progress_persist_lock:
        await asyncio.to_thread(
            _persist_progress_card_state_sync,
            session,
            base_path,
        )


def _load_progress_card_state_sync(
    session: _TaskSession,
    base_path: str | Path | None = None,
) -> int:
    path = _progress_card_state_path(session.session_id, base_path)
    if path is None or not path.is_file():
        return 0
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if payload.get("version") != _PROGRESS_CARD_STATE_VERSION:
            raise ValueError("unsupported progress-card state version")
        if payload.get("session_id") != session.session_id:
            raise ValueError("progress-card state session mismatch")
        saved_at = float(payload["saved_at"])
        if max(0.0, time.time() - saved_at) > session.COMPLETED_TTL_SECONDS:
            path.unlink(missing_ok=True)
            return 0
        cards = payload.get("cards")
        resolved = payload.get("resolved") or []
        if not isinstance(cards, list) or not isinstance(resolved, list):
            raise ValueError("invalid progress-card state payload")
    except Exception as exc:
        logger.warning(
            f"Ignoring invalid WebSocket progress-card state "
            f"session={session.session_id}: {type(exc).__name__}: {exc}"
        )
        return 0

    loaded = 0
    for event in cards[-session.MAX_PROGRESS_CARD_HISTORY:]:
        if not isinstance(event, dict) or event.get("type") != "human_response":
            continue
        card = event.get("progress_card")
        card_id = str(card.get("id") or "") if isinstance(card, dict) else ""
        if not card_id:
            continue
        restored = copy.deepcopy(event)
        restored.pop("seq", None)
        restored.pop("stream_id", None)
        restored["session_id"] = session.session_id
        session._progress_card_history[card_id] = restored
        loaded += 1
    session._resolved_progress_cards.update(
        str(progress_id) for progress_id in resolved if progress_id
    )
    return loaded


def _drop_progress_cards_since_sync(session_id: str, since: float) -> None:
    """Forget the saved cards of turns that a conversation went back over."""
    saved = _TaskSession(session_id)
    if not _load_progress_card_state_sync(saved):
        return
    saved._progress_card_history = {
        card_id: event for card_id, event in saved._progress_card_history.items()
        if (event.get("shown_at") or since) < since
    }
    _persist_progress_card_state_sync(saved)


def _prune_terminal_sessions_sync(
    base_path: str | Path | None = None,
    *,
    max_snapshots: int = WS_COMPLETED_SESSION_MAX_SNAPSHOTS,
) -> int:
    probe = _terminal_session_path("prune-probe", base_path)
    if probe is None or not probe.parent.is_dir():
        return 0
    cutoff = time.time() - _TaskSession.COMPLETED_TTL_SECONDS
    retained: list[tuple[float, Path]] = []
    removed = 0
    for path in probe.parent.glob("*.json"):
        try:
            modified = path.stat().st_mtime
        except OSError:
            continue
        if modified < cutoff:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                continue
            removed += 1
        else:
            retained.append((modified, path))
    retained.sort(key=lambda item: item[0], reverse=True)
    for _, path in retained[max(1, int(max_snapshots)):]:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            continue
        removed += 1
    return removed


def _persist_terminal_session_sync(
    session: _TaskSession,
    terminal_event: dict,
    base_path: str | Path | None = None,
) -> None:
    path = _terminal_session_path(session.session_id, base_path)
    if path is None:
        return
    payload = {
        "version": _TERMINAL_STATE_VERSION,
        "saved_at": time.time(),
        "session_id": session.session_id,
        "stream_id": session.stream_id,
        "next_seq": session._next_seq,
        "workspace_path": session.workspace_path,
        "terminal_event": terminal_event,
    }
    atomic_write_text(
        path,
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
    )
    _prune_terminal_sessions_sync(base_path)


async def _persist_terminal_session(
    session: _TaskSession,
    terminal_event: dict,
) -> None:
    try:
        await asyncio.to_thread(
            _persist_terminal_session_sync,
            session,
            terminal_event,
        )
    except Exception as exc:
        logger.warning(
            f"Failed to persist WebSocket terminal state "
            f"session={session.session_id}: {type(exc).__name__}: {exc}"
        )


def _load_terminal_session_sync(
    session_id: str,
    base_path: str | Path | None = None,
) -> _TaskSession | None:
    path = _terminal_session_path(session_id, base_path)
    if path is None or not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        saved_at = float(payload["saved_at"])
        stream_id = str(payload["stream_id"])
        event = payload["terminal_event"]
        if payload.get("version") != _TERMINAL_STATE_VERSION:
            raise ValueError("unsupported terminal-state version")
        if payload.get("session_id") != session_id:
            raise ValueError("terminal-state session mismatch")
        if not stream_id or not isinstance(event, dict):
            raise ValueError("invalid terminal-state payload")
        if event.get("type") not in _TERMINAL_EVENT_TYPES:
            raise ValueError("terminal-state event is not terminal")
        if event.get("stream_id") != stream_id:
            raise ValueError("terminal-state stream mismatch")
        event_seq = int(event.get("seq") or 0)
        if event_seq <= 0:
            raise ValueError("terminal-state sequence is invalid")
        age = max(0.0, time.time() - saved_at)
        if age > _TaskSession.COMPLETED_TTL_SECONDS:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            return None
        next_seq = max(event_seq + 1, int(payload.get("next_seq") or 1))
        workspace_path = payload.get("workspace_path")
        if workspace_path is not None:
            workspace_path = str(workspace_path).strip("/") or None
            if workspace_path and (
                Path(workspace_path).is_absolute()
                or ".." in Path(workspace_path).parts
            ):
                raise ValueError("terminal-state workspace path is invalid")
    except Exception as exc:
        logger.warning(
            f"Ignoring invalid WebSocket terminal state "
            f"session={session_id}: {type(exc).__name__}: {exc}"
        )
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return None

    session = _TaskSession(session_id, next_seq=next_seq, stream_id=stream_id)
    session.workspace_path = workspace_path
    session.append_event(dict(event))
    session.mark_completed()
    session.completed_at = time.monotonic() - age
    return session


async def _load_terminal_session(session_id: str) -> _TaskSession | None:
    return await asyncio.to_thread(_load_terminal_session_sync, session_id)


def _clear_terminal_session_sync(
    session_id: str,
    base_path: str | Path | None = None,
) -> None:
    path = _terminal_session_path(session_id, base_path)
    if path is not None:
        path.unlink(missing_ok=True)


async def _clear_terminal_session(session_id: str) -> None:
    try:
        await asyncio.to_thread(_clear_terminal_session_sync, session_id)
    except Exception as exc:
        logger.warning(
            f"Failed to clear WebSocket terminal state "
            f"session={session_id}: {type(exc).__name__}: {exc}"
        )


async def _finish_task_session(
    session: _TaskSession,
    side_channel: OrderedSideChannel | None,
    terminal_event: dict,
    *,
    persist_terminal: bool = True,
) -> None:
    """Close progress delivery, persist one terminal event, then complete."""
    try:
        if side_channel is not None:
            await side_channel.close()
        await session.broadcast(terminal_event)
        if persist_terminal:
            await _persist_terminal_session(session, session.events[-1])
    finally:
        session.mark_completed()


def _set_active_webui_session(
    shared_state: dict,
    session_id: str,
    websocket: Optional[WebSocket],
) -> None:
    """Record the WebUI chat tab that most recently became visible."""
    if not session_id:
        return
    shared_state["active_webui_session_id"] = session_id
    shared_state["active_webui_websocket"] = websocket


def _clear_active_webui_session(
    shared_state: dict,
    websocket: Optional[WebSocket],
) -> None:
    """Clear active-tab routing when the WebSocket that owned it closes."""
    if websocket is not None and shared_state.get("active_webui_websocket") is not websocket:
        return
    shared_state["active_webui_session_id"] = None
    shared_state["active_webui_websocket"] = None


def _scheduled_delivery_target_session_id(
    shared_state: dict,
    fallback_session_id: Optional[str],
    *,
    prefer_active_session: bool = True,
) -> Optional[str]:
    """Choose where a WebUI scheduled-result event should appear."""
    if prefer_active_session:
        active_session_id = shared_state.get("active_webui_session_id")
        if active_session_id:
            return active_session_id
    return fallback_session_id or None


# ── WebUI step-stream noise filter ─────────────────────────────────────
# The batch-judgment skill's watchdog loop (stage 03) calls a small set
# of tools repeatedly to monitor a long-running orchestrator:
# ``check_background_command`` every ~60s, ``read_file`` on
# ``progress.json`` / ``orchestrator.log`` / ``.watchdog_state.json``,
# and occasional ``list_directory`` on ``per_item/`` to count finished
# items. For a 200-item batch this can produce hundreds of near-
# duplicate "tool_call / tool_result" steps in the WebUI's agent-steps
# panel, drowning out the actual progress bar (which arrives as a
# separate ``map_progress`` event) and overwhelming the user.
#
# We strip these specific events from the broadcast stream BEFORE the
# WebSocket sees them. The agent itself still calls the tools and the
# loguru log still records them — only the WebUI's step ticker is
# de-noised. Everything informative (skill activation, file writes,
# orchestrator start/stop, final result, errors, AND the
# ``map_progress`` heartbeat) flows through untouched.
#
# Implementation note: we reuse the SAME bucket-classifier the
# compactor's tier-1a poll-collapse uses (``classify_noise_poll``).
# This keeps the two surfaces in lockstep — anything dropped from the
# WebUI step ticker is also a candidate for poll-collapse in the
# agent's conversation history, and vice versa. When you add a new
# polling tool, you only have to update one predicate.
from copanion.core.compaction.poll_collapse import classify_noise_poll


def _is_watchdog_noise_event(event: dict) -> bool:
    """Return True when an event should be suppressed from the WebUI
    agent-steps stream because it's part of the batch-judgment
    watchdog polling loop. Other event types and all non-watchdog
    tool calls pass through.
    """
    ev_type = event.get("type")
    if ev_type not in ("tool_call", "tool_result"):
        return False
    tool_name = event.get("tool_name") or ""
    if not tool_name:
        return False
    tool_input = event.get("tool_input") or {}
    return classify_noise_poll(tool_name, tool_input) is not None



async def _initialize_api_browser(settings):
    if not settings.browser_enabled:
        logger.info("Browser tools disabled; skipping Playwright initialization")
        return None, None, None
    return await create_browser_context(
        headless=settings.browser_headless,
        viewport_width=settings.browser_viewport_width,
        viewport_height=settings.browser_viewport_height,
    )


def _loggable_request(record: logging.LogRecord) -> bool:
    """False for the page's own look at the background tasks every few seconds,
    which would bury the requests worth reading."""
    args = record.args
    return not (
        isinstance(args, tuple)
        and len(args) == 5
        and args[1] == "GET"
        and str(args[2]).startswith("/background-tasks")
        and args[4] == 200
    )


logging.getLogger("uvicorn.access").addFilter(_loggable_request)


def create_app(
    max_steps: Optional[int] = None,
    timeout: Optional[int] = None,
    debug: bool = False,
) -> FastAPI:
    """Create FastAPI application.

    Args:
        max_steps: Maximum steps for agent (uses settings if None)
        timeout: Agent timeout in seconds (uses settings if None)
        debug: Enable debug mode

    Returns:
        FastAPI application
    """
    # Held while a conversation's run is being replaced (see the task request in
    # the WebSocket handler). Weak: a lock lives as long as someone holds it.
    run_start_locks: "WeakValueDictionary[str, asyncio.Lock]" = WeakValueDictionary()

    # Shared state for the app
    shared_state = {
        'playwright': None,
        'browser': None,
        'browser_context': None,
        'components': None,  # AgentComponents instance
        'ws_connections': set(),  # Active WebSocket connections (for scheduler delivery)
        # Most recently visible WebUI conversation tab. Scheduled task
        # deliverables should show where the user is looking now, while
        # reconnect mailbox flushes can still opt into originating-session
        # delivery.
        'active_webui_session_id': None,
        'active_webui_websocket': None,
        # Per-browser-session task registry. Maps session_id → _TaskSession.
        # Lets a reconnecting client (refresh, new tab) re-attach to its
        # in-flight task and replay missed events.
        'task_sessions': {},
    }

    async def broadcast_scheduled_result_to_session(
        session_id: str,
        message: dict,
        *,
        prefer_active_session: bool = True,
    ) -> bool:
        """Route a scheduler delivery through the WebUI session buffer.

        New scheduled-task results are routed to the currently visible WebUI
        chat tab when one is known, so the user sees them immediately. Older
        mailbox flushes can pass ``prefer_active_session=False`` to keep those
        replayed items attached to their originating session instead.
        """
        target_session_id = _scheduled_delivery_target_session_id(
            shared_state,
            session_id,
            prefer_active_session=prefer_active_session,
        )
        if not target_session_id:
            return False
        sessions = shared_state["task_sessions"]
        _gc_task_sessions(sessions)
        sess = sessions.get(target_session_id)
        if sess is None:
            sess = _TaskSession(target_session_id)
            sessions[target_session_id] = sess
        # Let _TaskSession stamp the actual target session id. The scheduler's
        # stored delivery_session_id is only a fallback now, not UI metadata.
        event = dict(message)
        event.pop("session_id", None)
        await sess.broadcast(event)
        if not sess.is_active():
            sess.mark_completed()
        return True

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        """Manage application lifespan - startup and shutdown."""
        # Startup
        try:
            logger.info("Starting API server initialization...")
            settings = get_settings()
            await asyncio.to_thread(
                _prune_terminal_sessions_sync,
                settings.file_base_path,
            )
            
            playwright, browser, browser_context = await _initialize_api_browser(
                settings
            )
            shared_state['playwright'] = playwright
            shared_state['browser'] = browser
            shared_state['browser_context'] = browser_context
            
            if browser_context is not None:
                logger.info("Browser context initialized successfully")

            # Bootstrap agent with all components using shared logic
            # Override settings if provided
            if max_steps is not None:
                settings.agent_max_steps = max_steps
            if timeout is not None:
                settings.agent_timeout = timeout
            
            components = await bootstrap_agent(
                browser_context=browser_context,
                settings=settings,
                debug=debug,
                include_search_tools=True,
                validate_llm=True,
            )
            shared_state['components'] = components
            
            if components.agent:
                logger.info(f"Agent initialized with {len(components.tools)} tools, memory={'enabled' if components.memory_manager else 'disabled'}")
            else:
                logger.warning("Agent not initialized - check LLM configuration")
            
            # Start scheduler if enabled
            if components.scheduler:
                components.scheduler.delivery.ws_connections = shared_state['ws_connections']
                components.scheduler.delivery.web_session_broadcaster = (
                    broadcast_scheduled_result_to_session
                )
                await components.scheduler.start()
                logger.info("Scheduler started")

            # Start messaging channels (Feishu, Teams, etc.)
            if components.agent:
                channel_manager = await initialize_channels(
                    agent=components.agent,
                    settings=settings,
                )
                shared_state['channel_manager'] = channel_manager
                if channel_manager:
                    logger.info("Channel manager started")
                    # Wire channel_manager into scheduler delivery so scheduled
                    # results can be pushed back to Feishu / Teams
                    if components.scheduler:
                        components.scheduler.delivery.channel_manager = channel_manager
        except Exception as e:
            logger.error(f"Failed to initialize API server: {str(e)}")
            raise

        yield

        # Shutdown
        logger.info("Shutting down API server...")
        # Stop channels
        if shared_state.get('channel_manager'):
            await shared_state['channel_manager'].stop_all()
            logger.info("Channel manager stopped")
        # Stop scheduler
        components = shared_state.get('components')
        if components and components.scheduler:
            await components.scheduler.stop()
            logger.info("Scheduler stopped")
        # Drain any in-flight background work spawned by the agent (e.g. the
        # post-finalize experience batch updater). Bound configurable via
        # ``BACKGROUND_DRAIN_TIMEOUT_SECONDS`` (default 300s); set to 0
        # for unbounded wait. The default is generous enough to absorb
        # heavy extractions; an interactive server may want to lower it.
        if components and components.agent:
            try:
                drain_timeout = get_settings().background_drain_timeout_seconds
                await components.agent.wait_for_background_tasks(
                    timeout=drain_timeout if drain_timeout > 0 else None
                )
            except Exception as e:
                logger.debug(f"Background task drain on shutdown failed: {e}")
        # Cancel any agent tasks that survived a WebSocket disconnect — at
        # actual server shutdown we no longer need to keep them alive.
        sessions = shared_state.get('task_sessions') or {}
        pending_tasks = [
            sess.task for sess in sessions.values()
            if sess.task and not sess.task.done()
        ]
        for t in pending_tasks:
            t.cancel()
        if pending_tasks:
            try:
                await asyncio.gather(*pending_tasks, return_exceptions=True)
            except Exception:
                pass
        if components and components.mcp_manager:
            try:
                await components.mcp_manager.shutdown()
                logger.info("MCP manager stopped")
            except Exception as e:
                logger.debug(f"MCP manager shutdown in API cleanup: {e}")
        await cleanup_browser(
            shared_state['playwright'],
            shared_state['browser'],
            shared_state['browser_context'],
        )
        logger.info("API server shutdown complete")

    app = FastAPI(
        title="Copanion API",
        description="API for generalist AI agent",
        version=__version__,
        lifespan=lifespan,
    )

    # Mount ACP (Agent Communication Protocol) endpoints
    from copanion.api.acp_routes import create_acp_router
    app.include_router(create_acp_router())

    # Add CORS middleware
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.add_middleware(RefuseSandboxedPages)

    # Disable browser caching for frontend static assets (JS/CSS/HTML)
    class NoCacheStaticMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request: Request, call_next):
            response = await call_next(request)
            if (
                request.url.path.startswith("/chat-static")
                or request.url.path in {"/", "/chat"}
            ):
                response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
                response.headers["Pragma"] = "no-cache"
                response.headers["Expires"] = "0"
            return response

    app.add_middleware(NoCacheStaticMiddleware)

    # Store shared state in app
    app.state.shared = shared_state

    # Static files - original simple UI
    static_dir = Path(__file__).parent / "static"
    if static_dir.exists():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    # Chat frontend - conversational UI
    frontend_dir = Path(__file__).parent.parent.parent.parent / "frontend"
    if frontend_dir.exists():
        app.mount("/chat-static", StaticFiles(directory=str(frontend_dir)), name="chat-static")

    # Serve agent's tmp directory for screenshots and other files
    settings = get_settings()
    if settings.file_base_path:
        agent_tmp_dir = Path(settings.file_base_path) / "tmp"
        # Create the tmp directory if it doesn't exist
        agent_tmp_dir.mkdir(parents=True, exist_ok=True)
        app.mount("/agent-files", StaticFiles(directory=str(agent_tmp_dir)), name="agent-files")
        logger.info(f"Serving agent files from {agent_tmp_dir} at /agent-files")
        
        # Serve user-uploaded files directory
        user_files_dir = Path(settings.file_base_path) / "user-files"
        user_files_dir.mkdir(parents=True, exist_ok=True)
        app.mount("/user-files", StaticFiles(directory=str(user_files_dir)), name="user-files")
        logger.info(f"Serving user files from {user_files_dir} at /user-files")

    # Routes
    
    @app.get("/")
    async def root():
        """Serve the chat UI page (default)."""
        # Try chat UI first
        chat_file = frontend_dir / "index.html" if frontend_dir.exists() else None
        if chat_file and chat_file.exists():
            return FileResponse(str(chat_file))
        # Fallback to simple UI
        static_file = static_dir / "index.html"
        if static_file.exists():
            return FileResponse(str(static_file))
        else:
            # Fallback to JSON response if no UI file
            return {
                "message": "Copanion API",
                "version": __version__,
                "description": "API for generalist AI agent",
                "endpoints": {
                    "health": "/health - Health check endpoint",
                    "tools": "/tools - List available tools", 
                    "run": "/run - Run a task (POST)",
                    "context": "/context - Get current context",
                    "clear_context": "/context/clear - Clear context (POST)",
                    "websocket": "/ws - WebSocket endpoint for streaming",
                    "chat": "/chat - Conversational chat UI",
                    "simple": "/simple - Simple task UI"
                },
                "documentation": "/docs - Swagger UI",
                "openapi": "/openapi.json - OpenAPI specification"
            }

    @app.get("/chat")
    async def chat_ui():
        """Serve the conversational chat UI."""
        chat_file = frontend_dir / "index.html" if frontend_dir.exists() else None
        if chat_file and chat_file.exists():
            return FileResponse(str(chat_file))
        raise HTTPException(status_code=404, detail="Chat UI not found")

    @app.get("/simple")
    async def simple_ui():
        """Serve the simple task UI."""
        static_file = static_dir / "index.html"
        if static_file.exists():
            return FileResponse(str(static_file))
        raise HTTPException(status_code=404, detail="Simple UI not found")

    @app.get("/health", response_model=HealthCheckResponse)
    async def health_check():
        """Health check endpoint."""
        components = shared_state.get('components')
        agent = components.agent if components else None
        active_sessions = [
            session
            for session in shared_state["task_sessions"].values()
            if session.is_active()
        ]
        progress_ages = [
            max(0.0, time.monotonic() - session.last_progress_at)
            for session in active_sessions
        ]
        no_progress_timeout = float(
            getattr(get_settings(), "agent_no_progress_timeout", 1800) or 0
        )
        stalled_tasks = sum(
            1
            for age in progress_ages
            if no_progress_timeout > 0 and age >= no_progress_timeout
        )
        return HealthCheckResponse(
            status="degraded" if stalled_tasks else "healthy",
            version=__version__,
            tools_count=len(agent.tools) if agent else 0,
            llm_configured=components.llm_client is not None if components else False,
            active_tasks=len(active_sessions),
            stalled_tasks=stalled_tasks,
            oldest_progress_age_seconds=(
                round(max(progress_ages), 1) if progress_ages else 0.0
            ),
        )

    @app.delete("/sessions/{session_id}")
    async def delete_session(session_id: str, confirmed: bool = False):
        """Permanently remove an idle session after explicit UI confirmation."""
        if not confirmed:
            raise HTTPException(status_code=400, detail="Permanent deletion requires confirmation")
        session = shared_state["task_sessions"].get(session_id)
        if session and (session.is_active() or any(
            not task.done() for task in session._progress_action_tasks.values()
        )):
            raise HTTPException(status_code=409, detail="Stop this session's running tasks before deleting it")
        components = shared_state.get("components")
        agent = getattr(components, "agent", None)
        if agent and getattr(agent, "_session_id", None) == session_id:
            reporter = getattr(agent, "_progress_reporter", None)
            manager = getattr(reporter, "progress_manager", None)
            if getattr(manager, "publication_pending", False) or any(
                not task.done() for task in getattr(agent, "_bg_tasks", ())
            ):
                raise HTTPException(status_code=409, detail="Session background work is still running; try again when it finishes")
        base = get_settings().file_base_path
        if not base:
            raise HTTPException(status_code=503, detail="FILE_BASE_PATH not configured")
        # No await between the idle check and deletion: new work cannot interleave
        # on this server's event loop while the directory is removed.
        try:
            _delete_session_files(base, session_id)
        except OSError as exc:
            logger.warning(f"Session deletion failed for {session_id}: {exc}")
            raise HTTPException(status_code=500, detail="Session files could not be fully deleted; please retry") from exc
        shared_state["task_sessions"].pop(session_id, None)
        return {"session_id": session_id, "deleted": True}

    @app.get("/sessions/running")
    async def running_sessions():
        """The conversations with a task under way: running, queued or asking."""
        agent = getattr(shared_state.get("components"), "agent", None)
        is_running = getattr(agent, "is_running", lambda run_task: True)
        running = {}
        for session_id, session in shared_state["task_sessions"].items():
            if not session.is_active() or session.terminal_event_delivered():
                continue
            if session.pending_question() is not None:
                running[session_id] = "question"
            else:
                running[session_id] = "running" if is_running(session.task) else "queued"
        return {"running": running}

    @app.get("/sessions/{session_id}/turns")
    async def session_turns(session_id: str):
        """The messages this conversation can go back to, oldest first."""
        agent = getattr(shared_state.get("components"), "agent", None)
        if agent is None:
            raise HTTPException(status_code=503, detail="Agent not initialized")
        return {"turns": agent.session_turns(session_id)}

    @app.post("/sessions/{session_id}/side-chat")
    async def side_chat(session_id: str, request: SideChatRequest):
        """Answer a question about a conversation without adding to it.

        Works while its task runs, or another one's: this is not a run.
        """
        agent = getattr(shared_state.get("components"), "agent", None)
        if agent is None:
            raise HTTPException(status_code=503, detail="Agent not initialized")
        try:
            choice = await _model_catalog().resolve(request.model, request.reasoning_effort)
        except ModelSelectionError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        try:
            answer = await agent.side_chat(
                request.question,
                [message.model_dump() for message in request.earlier],
                session_id=session_id,
                model=choice.model,
                reasoning_effort=choice.reasoning_effort,
            )
        except Exception as exc:
            logger.warning(f"Side chat failed for {session_id}: {exc}")
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return {"answer": answer}

    @app.post("/sessions/{session_id}/abort")
    async def abort_session(session_id: str):
        """Cancel a specific active task and wait for its terminal cleanup."""

        components = shared_state.get("components")
        agent = components.agent if components else None
        session = shared_state["task_sessions"].get(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="Session not found")
        if not session.is_active():
            return {
                "session_id": session_id,
                "stopped": True,
                "terminal_event_delivered": session.terminal_event_delivered(),
            }
        if agent is None:
            raise HTTPException(status_code=503, detail="Agent not initialized")
        stopped = await _cancel_task_session(
            session,
            agent,
            reason="Task was aborted by the client",
        )
        if not stopped:
            raise HTTPException(
                status_code=409,
                detail="Session task is not owned by the active agent run",
            )
        return {
            "session_id": session_id,
            "stopped": True,
            "terminal_event_delivered": session.terminal_event_delivered(),
        }

    def _model_catalog() -> Optional[ModelCatalog]:
        """Model list for the picker, bound to the agent's LLM client."""
        components = shared_state.get('components')
        agent = components.agent if components else None
        if not agent:
            return None
        llm_client = getattr(components, 'llm_client', None)
        if llm_client is None:
            llm_client = getattr(agent, 'llm_client', None)
        catalog = shared_state.get('model_catalog')
        if catalog is None or catalog.llm_client is not llm_client:
            catalog = ModelCatalog(llm_client)
            shared_state['model_catalog'] = catalog
        return catalog

    @app.get("/api/models")
    async def list_models(refresh: bool = False):
        """Models and reasoning efforts a run can select (WebUI picker)."""
        catalog = _model_catalog()
        if catalog is None:
            raise HTTPException(status_code=500, detail="Agent not initialized")
        return await catalog.get(refresh=refresh)

    @app.get("/background-tasks")
    async def background_tasks(session_id: str = ""):
        """Commands and subagents running beside a conversation."""
        base = get_settings().file_base_path or "/tmp"
        return await asyncio.to_thread(list_background_tasks, base, session_id)

    @app.get("/background-tasks/{task_id}")
    async def background_task(task_id: str):
        """One background task, with its input and the end of its output."""
        base = get_settings().file_base_path or "/tmp"
        task = await asyncio.to_thread(describe_background_task, base, task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="Background task not found")
        return task

    @app.post("/background-tasks/{task_id}/stop")
    async def stop_task_in_background(task_id: str):
        """Stop one background task; the conversation goes on."""
        base = get_settings().file_base_path or "/tmp"
        task = await asyncio.to_thread(stop_background_task, base, task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="Background task not found")
        return task

    @app.get("/api/userinfo")
    async def local_userinfo():
        """Gateway-compatible user info for standalone ``copanion serve``."""
        return {
            "user_id": "local",
            "display_name": None,
            "status": "local",
            "raw_user_id": "local",
        }

    @app.get("/tools", response_model=ToolsListResponse)
    async def list_tools():
        """List available tools."""
        components = shared_state.get('components')
        agent = components.agent if components else None
        if not agent:
            raise HTTPException(status_code=500, detail="Agent not initialized")

        tools_info = [
            ToolInfo(
                name=tool.name,
                description=tool.description,
                input_schema=tool.input_schema,
            )
            for tool in agent.tools.values()
        ]

        return ToolsListResponse(
            tools=tools_info,
            total=len(tools_info),
        )

    @app.get("/research-view/{view_id}/{resource:path}")
    async def research_view(view_id: str, resource: str, request: Request):
        components = shared_state.get("components")
        views = getattr(getattr(components, "agent", None), "_research_views", None)
        if views is None:
            raise HTTPException(status_code=404, detail="Research viewer unavailable")
        path = "/" + resource
        if request.url.query:
            path += "?" + request.url.query
        status, content, headers = await asyncio.to_thread(
            views.resource, view_id, path, request.headers.get("if-none-match"))
        return Response(content, status_code=status, headers=headers)

    @app.post("/run", response_model=RunTaskResponse)
    async def run_task(request: RunTaskRequest, http_request: Request):
        """Run a task."""
        components = shared_state.get('components')
        agent = components.agent if components else None
        if not agent:
            raise HTTPException(status_code=500, detail="Agent not initialized")

        try:
            run_choice = await _model_catalog().resolve(
                request.model, request.reasoning_effort
            )
        except ModelSelectionError as e:
            raise HTTPException(status_code=400, detail=str(e))

        viewer_token = research_viewer_base.set(str(http_request.base_url))
        try:
            logger.info(f"Running task: {request.task}")

            # Update agent parameters if provided
            if request.max_steps:
                agent.max_steps = request.max_steps
            if request.timeout:
                agent.timeout = request.timeout
            if request.temperature is not None:
                agent.temperature = request.temperature
            # Run task (forward any native image attachments)
            run_kwargs = {"images": request.images}
            if request.session_id:
                run_kwargs["session_id"] = request.session_id
            # Per-run model / reasoning effort; absent keeps the defaults.
            if run_choice.model:
                run_kwargs["model"] = run_choice.model
            if run_choice.reasoning_effort:
                run_kwargs["reasoning_effort"] = run_choice.reasoning_effort
            result = await agent.run(request.task, **run_kwargs)

            return RunTaskResponse(
                result=result,
                context=agent.context.to_dict(),
                success=True,
            )

        except Exception as e:
            logger.error(f"Task execution failed: {str(e)}")
            return RunTaskResponse(
                result="",
                context=agent.context.to_dict() if agent else {},
                success=False,
                error=str(e),
            )
        finally:
            research_viewer_base.reset(viewer_token)

    @app.get("/context", response_model=ContextResponse)
    async def get_context():
        """Get current context."""
        components = shared_state.get('components')
        agent = components.agent if components else None
        if not agent:
            raise HTTPException(status_code=500, detail="Agent not initialized")

        return ContextResponse(
            context=agent.context.to_dict(),
        )

    @app.post("/context/clear", response_model=ClearContextResponse)
    async def clear_context():
        """Clear the context of the session the agent is bound to.

        Refused while a task is running: the task is working in that context,
        and emptying it mid-run makes the agent lose what it has done so far.
        """
        components = shared_state.get('components')
        agent = components.agent if components else None
        if not agent:
            raise HTTPException(status_code=500, detail="Agent not initialized")
        if any(
            session.is_active()
            for session in shared_state["task_sessions"].values()
        ):
            raise HTTPException(
                status_code=409,
                detail="A task is running; stop it before clearing the context",
            )

        agent.clear_context()

        return ClearContextResponse(
            success=True,
            message="Context cleared successfully",
        )

    # ==================== Token Usage Endpoint ====================

    @app.get("/token-usage", response_model=TokenUsageResponse)
    async def get_token_usage(days: int = 30):
        """Get token consumption statistics."""
        components = shared_state.get('components')
        if not components or not components.token_tracker:
            raise HTTPException(status_code=500, detail="Token tracker not initialized")

        daily_stats = components.token_tracker.get_daily_stats(days=days)
        total_stats = components.token_tracker.get_total_stats()

        return TokenUsageResponse(
            daily=[DailyTokenUsage(**d) for d in daily_stats],
            total=TokenUsageTotals(**total_stats),
        )

    # ==================== File Upload Endpoints ====================
    
    def get_user_files_dir(session_id: str = "default", *, create: bool = True) -> Path:
        """Get the user files directory for a session."""
        from copanion.core.session_runtime import user_files_dir, user_files_path

        settings = get_settings()
        base_path = Path(settings.file_base_path) if settings.file_base_path else Path("/tmp")
        return (
            user_files_dir(base_path, session_id)
            if create
            else user_files_path(base_path, session_id)
        )

    def get_legacy_user_files_dir(session_id: str = "default") -> Path:
        from copanion.core.session_runtime import sanitize_session_id

        settings = get_settings()
        base_path = Path(settings.file_base_path) if settings.file_base_path else Path("/tmp")
        legacy_root = (base_path / "user-files").resolve()
        path = (legacy_root / sanitize_session_id(session_id)).resolve()
        if path.parent != legacy_root:
            raise HTTPException(status_code=400, detail="Invalid session ID")
        return path
    
    @app.get("/files", response_model=FileListResponse)
    async def list_files(session_id: str = "default"):
        """List all uploaded files for a session."""
        try:
            def _list_uploaded_files() -> list[FileInfo]:
                user_files_dir = get_user_files_dir(session_id, create=False)
                files = []
                seen = set()
                for candidate_dir in (
                    user_files_dir,
                    get_legacy_user_files_dir(session_id),
                ):
                    if not candidate_dir.exists():
                        continue
                    for file_path in candidate_dir.iterdir():
                        if file_path.name in seen:
                            continue
                        seen.add(file_path.name)
                        if file_path.is_file():
                            stat = file_path.stat()
                            files.append(FileInfo(
                                name=file_path.name,
                                size=stat.st_size,
                                path=str(file_path),
                                uploaded_at=datetime.fromtimestamp(
                                    stat.st_mtime
                                ).isoformat(),
                            ))
                return files

            files = await asyncio.to_thread(_list_uploaded_files)
            
            return FileListResponse(
                files=files,
                total=len(files),
                session_id=session_id,
            )
        except Exception as e:
            logger.error(f"Failed to list files: {e}")
            raise HTTPException(status_code=500, detail=str(e))
    
    @app.post("/files/upload", response_model=FileUploadResponse)
    async def upload_file(
        file: UploadFile = File(...),
        session_id: str = Form(default="default"),
    ):
        """Upload a file for the agent to access."""
        try:
            from copanion.core.session_runtime import touch_session

            await asyncio.to_thread(
                touch_session,
                get_settings().file_base_path or "/tmp",
                session_id,
            )
            user_files_dir = await asyncio.to_thread(get_user_files_dir, session_id)
            
            # Sanitize filename
            safe_name = "".join(c if c.isalnum() or c in "._- " else "_" for c in file.filename)
            file_path = user_files_dir / safe_name
            
            # Save the file
            content = await file.read()
            await asyncio.to_thread(file_path.write_bytes, content)
            
            stat = await asyncio.to_thread(file_path.stat)
            file_info = FileInfo(
                name=safe_name,
                size=stat.st_size,
                path=str(file_path),
                uploaded_at=datetime.now().isoformat(),
            )
            
            logger.info(f"File uploaded: {file_path} ({stat.st_size} bytes)")
            
            return FileUploadResponse(
                success=True,
                message=f"File '{safe_name}' uploaded successfully",
                file=file_info,
            )
        except Exception as e:
            logger.error(f"Failed to upload file: {e}")
            return FileUploadResponse(
                success=False,
                message=str(e),
                file=None,
            )
    
    @app.delete("/files/{filename}")
    async def delete_file(filename: str, session_id: str = "default"):
        """Delete a specific uploaded file."""
        try:
            user_files_dir = get_user_files_dir(session_id, create=False)
            candidates = (
                user_files_dir / filename,
                get_legacy_user_files_dir(session_id) / filename,
            )
            matching = await asyncio.to_thread(
                lambda: [path for path in candidates if path.is_file()]
            )
            if not matching:
                raise HTTPException(status_code=404, detail=f"File '{filename}' not found")
            
            await asyncio.gather(
                *(asyncio.to_thread(file_path.unlink) for file_path in matching)
            )
            from copanion.core.session_runtime import touch_session

            await asyncio.to_thread(
                touch_session,
                get_settings().file_base_path or "/tmp",
                session_id,
            )
            logger.info(f"File deleted from {len(matching)} location(s): {filename}")
            
            return {"success": True, "message": f"File '{filename}' deleted"}
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Failed to delete file: {e}")
            raise HTTPException(status_code=500, detail=str(e))
    
    @app.post("/files/clear", response_model=FileClearResponse)
    async def clear_files(session_id: str = "default"):
        """Clear all uploaded files for a session."""
        try:
            user_files_dir = get_user_files_dir(session_id, create=False)
            directories = (user_files_dir, get_legacy_user_files_dir(session_id))
            def _clear_directories() -> tuple[int, bool]:
                files = {
                    path.resolve()
                    for directory in directories
                    if directory.is_dir()
                    for path in directory.iterdir()
                    if path.is_file()
                }
                changed = False
                for directory in directories:
                    if directory.exists():
                        shutil.rmtree(directory)
                        changed = True
                return len(files), changed

            file_count, changed = await asyncio.to_thread(_clear_directories)
            if changed:
                from copanion.core.session_runtime import touch_session

                await asyncio.to_thread(
                    touch_session,
                    get_settings().file_base_path or "/tmp",
                    session_id,
                )
            
            logger.info(f"Cleared {file_count} files for session '{session_id}'")
            
            return FileClearResponse(
                success=True,
                message=f"Cleared {file_count} files",
                deleted_count=file_count,
            )
        except Exception as e:
            logger.error(f"Failed to clear files: {e}")
            return FileClearResponse(
                success=False,
                message=str(e),
                deleted_count=0,
            )

    @app.get("/download")
    async def download_file(path: str, inline: int = 0):
        """Download or view a file from the workspace.

        Security: only files under FILE_BASE_PATH are served.
        Path can be either absolute or relative (relative paths are resolved against FILE_BASE_PATH).
        When inline=1 and the file is an image, serve it with the correct
        media type so browsers can display it in <img> tags.
        """
        settings = get_settings()
        if not settings.file_base_path:
            raise HTTPException(status_code=500, detail="FILE_BASE_PATH not configured")

        allowed_root = Path(settings.file_base_path).resolve()
        
        # If path is relative, resolve it against the base path
        # If path is absolute, use it as-is
        path_obj = Path(path)
        if path_obj.is_absolute():
            file_path = path_obj.resolve()
        else:
            file_path = (allowed_root / path).resolve()

        # Prevent path traversal — file must be under FILE_BASE_PATH
        try:
            file_path.relative_to(allowed_root)
        except ValueError:
            raise HTTPException(status_code=403, detail="Access denied")

        if not file_path.is_file():
            raise HTTPException(status_code=404, detail="File not found")

        # Inline mode: serve images with correct MIME type for <img> display
        if inline:
            import mimetypes
            mime, _ = mimetypes.guess_type(str(file_path))
            if mime and mime.startswith("image/"):
                return FileResponse(str(file_path), media_type=mime)

        return FileResponse(
            str(file_path),
            filename=file_path.name,
            media_type="application/octet-stream",
        )

    @app.get("/workspace/files")
    async def list_workspace_files(path: str = ""):
        """List files in a workspace directory under FILE_BASE_PATH.

        Returns a recursive file tree.  Only serves directories under
        FILE_BASE_PATH to prevent path traversal.

        The tree stops a few levels down; a folder below that comes without
        its children, marked ``truncated``. See ``list_workspace_folder``.

        Args:
            path: Relative path under FILE_BASE_PATH (e.g., "research/deepsearch20260420v2/workspace")
        """
        settings = get_settings()
        if not settings.file_base_path:
            raise HTTPException(status_code=500, detail="FILE_BASE_PATH not configured")

        base = Path(settings.file_base_path).resolve()
        target = (base / path).resolve() if path else base

        # Prevent path traversal
        try:
            target.relative_to(base)
        except ValueError:
            raise HTTPException(status_code=403, detail="Access denied")

        if not await asyncio.to_thread(target.is_dir):
            logger.debug(
                f"workspace/files requested missing directory: {path!r}"
            )
            return {
                "root": str(target),
                "relative": path,
                "files": [],
                "missing": True,
            }

        return {
            "root": str(target),
            "relative": str(target.relative_to(base)),
            "files": await asyncio.to_thread(list_workspace_folder, base, target),
        }

    @app.get("/sessions/{session_id}/progress/{report_id}/evidence")
    async def read_report_evidence(session_id: str, report_id: str, path: str, offset: int = 0):
        """Read declared evidence from a server-bound historical report snapshot."""
        from types import SimpleNamespace
        from copanion.core.session_runtime import session_root, sanitize_session_id
        from copanion.tools.progress.context import ResearchProgressSnapshotBuilder
        from copanion.tools.progress.evidence import ReadProgressArtifactTool

        base = get_settings().file_base_path
        if not base:
            raise HTTPException(status_code=404, detail="Report unavailable")
        try:
            if sanitize_session_id(session_id) != session_id:
                raise ValueError("Invalid session")
            root = session_root(base, session_id).resolve()
            if root != Path(base).resolve() / "sessions" / session_id:
                raise ValueError("Invalid session")
            root.relative_to((Path(base).resolve() / "sessions"))
        except (ValueError, OSError):
            raise HTTPException(status_code=400, detail="Invalid session")
        sess = shared_state["task_sessions"].get(session_id)
        if sess is None:
            sess = _TaskSession(session_id)
            await asyncio.to_thread(_load_progress_card_state_sync, sess, base)
        event = sess._progress_card_history.get(report_id, {})
        card = event.get("progress_card") or {}
        if not card:
            raise HTTPException(status_code=404, detail="Report unavailable")
        display = card.get("iai", {}).get("widget_contract", {}).get("display", {})
        source_id = str(card.get("source_snapshot_id") or display.get("source_snapshot_id") or card.get("id") or "")

        def read():
            for workspace in (root / "workspaces").glob("*"):
                if not workspace.is_dir() or not workspace.resolve().is_relative_to(root):
                    continue
                builder = ResearchProgressSnapshotBuilder(SimpleNamespace(_exec_ctx=SimpleNamespace(workspace_root=workspace)))
                snapshot = builder.load_snapshot(source_id)
                if snapshot is None:
                    continue
                artifact_root = builder.snapshot_artifact_root(source_id)
                if artifact_root is None or not artifact_root.resolve().is_relative_to(workspace.resolve()):
                    raise ValueError("Snapshot unavailable")
                tool = ReadProgressArtifactTool(artifact_root, snapshot.get("evidence_manifest") or [])
                return tool.read_page(path, offset, 20000)
            raise ValueError("The report's frozen snapshot is unavailable.")
        try:
            return await asyncio.to_thread(read)
        except (ValueError, OSError):
            raise HTTPException(status_code=404, detail="Evidence is unavailable or not declared in this report's snapshot.")

    @app.get("/workspace/content")
    async def read_workspace_file(path: str):
        """Read a file's content from the workspace.

        Returns the raw text content for text files, or metadata for binary files.
        Only serves files under FILE_BASE_PATH. Every response carries
        ``raw_url``, the inline-view URL served by ``/workspace/raw/...``.
        """
        base, file_path = _resolve_workspace_file(path)

        if not await asyncio.to_thread(file_path.is_file):
            raise HTTPException(status_code=404, detail="File not found")

        stat = await asyncio.to_thread(file_path.stat)
        ext = file_path.suffix.lower()
        rel = file_path.relative_to(base)
        raw_url = workspace_raw_url(rel)

        if await asyncio.to_thread(is_text_file, file_path):
            try:
                content = await asyncio.to_thread(
                    file_path.read_text,
                    encoding='utf-8',
                    errors='replace',
                )
                # Cap at 500KB to prevent huge responses
                if len(content) > 512_000:
                    content = content[:512_000] + "\n\n... (truncated at 500KB)"
                return {
                    "name": file_path.name,
                    "path": str(rel),
                    "type": "text",
                    "extension": ext,
                    "size": stat.st_size,
                    "modified": datetime.fromtimestamp(stat.st_mtime).isoformat(),
                    "content": content,
                    "raw_url": raw_url,
                }
            except Exception as e:
                raise HTTPException(status_code=500, detail=f"Failed to read file: {e}")
        else:
            # Determine if this is a viewable file type (image or PDF)
            image_exts = {'.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp', '.ico', '.svg'}
            file_type = "binary"
            if ext in image_exts:
                file_type = "image"
            elif ext == '.pdf':
                file_type = "pdf"

            return {
                "name": file_path.name,
                "path": str(rel),
                "type": file_type,
                "extension": ext,
                "size": stat.st_size,
                "modified": datetime.fromtimestamp(stat.st_mtime).isoformat(),
                # Percent-encoded so names with spaces, '#', '?' or '&' survive.
                "download_url": download_url_for_path(file_path),
                "raw_url": raw_url,
            }

    @app.head("/workspace/raw/{path:path}", include_in_schema=False)
    @app.get("/workspace/raw/{path:path}")
    async def read_workspace_raw(path: str, request: Request):
        """Serve one workspace file inline with a media type browsers render.

        Backs the preview panel: HTML/SVG are sandboxed into an opaque
        origin, PDFs/images/media keep their real type, other text is
        ``text/plain`` and everything else downloads. Honours Range and
        conditional requests, so an open preview can be revalidated with a
        cheap ``HEAD`` or ``If-None-Match``.
        """
        _base, file_path = _resolve_workspace_file(path)

        if await asyncio.to_thread(file_path.is_dir):
            raise HTTPException(status_code=400, detail="Path is a directory")
        if not await asyncio.to_thread(file_path.is_file):
            raise HTTPException(status_code=404, detail="File not found")

        stat_result = await asyncio.to_thread(file_path.stat)
        kind = await asyncio.to_thread(classify_raw_file, file_path, is_text_file)
        if request.method == "GET" and shown_in_panel(request.query_params, request.headers):
            page = await asyncio.to_thread(build_panel_page_response, file_path, kind)
            if page is not None:
                return page
        return build_raw_file_response(file_path, stat_result, kind, request.headers)

    @app.get("/workspace/resolve")
    async def resolve_workspace_path(path: str):
        """Resolve an arbitrary path and check if it is accessible under FILE_BASE_PATH.

        Used by the frontend to validate paths before opening them in Canvas.
        Accepts absolute or relative paths; relative paths are resolved against
        FILE_BASE_PATH.

        Returns:
            {
              "accessible": bool,   # True iff path is under FILE_BASE_PATH
              "relative": str,      # relative path from FILE_BASE_PATH (empty if not accessible)
              "is_dir": bool,
              "exists": bool,
            }
        """
        settings = get_settings()
        if not settings.file_base_path:
            raise HTTPException(status_code=500, detail="FILE_BASE_PATH not configured")

        base = Path(settings.file_base_path).resolve()
        path_obj = Path(path)
        target = path_obj.resolve() if path_obj.is_absolute() else (base / path).resolve()

        try:
            relative = str(target.relative_to(base))
            accessible = True
        except ValueError:
            return {"accessible": False, "relative": "", "is_dir": False, "exists": False}

        exists = target.exists()
        is_dir = target.is_dir() if exists else False

        # If a file was given, return its parent directory
        if exists and not is_dir:
            parent = target.parent
            try:
                relative = str(parent.relative_to(base))
                is_dir = True
            except ValueError:
                pass

        return {
            "accessible": accessible,
            "relative": relative,
            "is_dir": is_dir,
            "exists": exists,
        }

    # ── Helper: broadcast file_changed to all connected WebSocket clients ──

    async def broadcast_file_changed(rel_path: str, mtime: float, size: int, by: str = "user"):
        """Notify all connected WebSocket clients that a file changed."""
        msg = {
            "type": "file_changed",
            "path": rel_path,
            "mtime": mtime,
            "size": size,
            "by": by,
        }
        dead: list[WebSocket] = []
        for ws in shared_state['ws_connections']:
            try:
                await ws.send_json(msg)
            except Exception:
                dead.append(ws)
        for ws in dead:
            shared_state['ws_connections'].discard(ws)

    @app.post("/workspace/save")
    async def save_workspace_file(body: dict):
        """Save content to a workspace file with optimistic conflict detection.

        Request body:
            path: relative path under FILE_BASE_PATH
            content: text content to write
            base_mtime: mtime (ISO string) when the user opened the file;
                        used to detect concurrent modifications

        Returns:
            status "saved" or "conflict"
        """
        settings = get_settings()
        if not settings.file_base_path:
            raise HTTPException(status_code=500, detail="FILE_BASE_PATH not configured")

        rel_path = body.get("path", "")
        content = body.get("content")
        base_mtime = body.get("base_mtime", "")

        if not rel_path or content is None:
            raise HTTPException(status_code=400, detail="path and content are required")

        base = Path(settings.file_base_path).resolve()
        file_path = (base / rel_path).resolve()

        # Path traversal guard
        try:
            file_path.relative_to(base)
        except ValueError:
            raise HTTPException(status_code=403, detail="Access denied")

        # Only allow saving text files
        if not is_text_file(file_path, probe=False):
            ext = file_path.suffix.lower()
            raise HTTPException(status_code=400, detail=f"Unsupported file type: {ext}")

        # Max 2 MB
        if len(content.encode('utf-8')) > 2 * 1024 * 1024:
            raise HTTPException(status_code=400, detail="Content exceeds 2 MB limit")

        # Conflict detection — if the file was modified since user opened it
        if file_path.is_file() and base_mtime:
            current_mtime = datetime.fromtimestamp(file_path.stat().st_mtime).isoformat()
            if current_mtime != base_mtime:
                # File was modified — return conflict with server's version
                try:
                    server_content = await asyncio.to_thread(
                        file_path.read_text,
                        encoding='utf-8',
                        errors='replace',
                    )
                    if len(server_content) > 512_000:
                        server_content = server_content[:512_000] + "\n\n... (truncated)"
                except Exception:
                    server_content = ""
                return {
                    "status": "conflict",
                    "server_mtime": current_mtime,
                    "server_content": server_content,
                    "message": "File was modified since you opened it",
                }

        # Write the file
        try:
            await asyncio.to_thread(
                file_path.parent.mkdir, parents=True, exist_ok=True
            )
            await asyncio.to_thread(file_path.write_text, content, encoding='utf-8')
            stat = await asyncio.to_thread(file_path.stat)
            new_mtime = datetime.fromtimestamp(stat.st_mtime).isoformat()

            # Broadcast to all WS clients
            await broadcast_file_changed(rel_path, stat.st_mtime, stat.st_size, by="user")

            return {
                "status": "saved",
                "mtime": new_mtime,
                "size": stat.st_size,
            }
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Failed to save: {e}")

    @app.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket):
        """WebSocket endpoint for streaming agent execution."""
        await websocket.accept()
        proxy_connection_id = websocket.query_params.get("proxy_connection_id", "")
        connection_id = (
            proxy_connection_id
            if 1 <= len(proxy_connection_id) <= 64
            and all(char in "0123456789abcdefABCDEF" for char in proxy_connection_id)
            else uuid.uuid4().hex[:12]
        )
        logger.info(f"WebSocket accepted connection_id={connection_id}")
        sender = _WebSocketSendQueue(websocket)
        client_telemetry_count = 0

        # Track this connection for scheduler delivery
        shared_state['ws_connections'].add(sender)

        components = shared_state.get('components')
        agent = components.agent if components else None

        # The session this WebSocket is currently subscribed to (if any).
        # Set when the client sends `{type:"subscribe", session_id}` or when
        # it starts a task; cleared on disconnect.
        active_session: Optional[_TaskSession] = None

        def watched_session() -> Optional[_TaskSession]:
            """The session this socket watches, as it stands now.

            A task started from another socket on the same conversation (a
            second tab, another device) replaces the session object under the
            same id and takes its watchers along, this socket included. What
            the client sends next (Stop, a widget reply, an answer) is meant
            for that run, not for the finished object this socket still holds.
            """
            nonlocal active_session
            if active_session is not None:
                current = shared_state['task_sessions'].get(active_session.session_id)
                if current is not None and sender in current.subscribers:
                    active_session = current
            return active_session

        # ask_human questions go through the task session (see
        # ``_TaskSession.ask_human``). Import the ContextVar so we can set it
        # per-task.
        from copanion.tools.human_ai_coo.ask_human import ask_human_input_fn_var

        # Flush any pending scheduler deliveries on connect
        if components and components.scheduler:
            try:
                await components.scheduler.delivery.on_client_connect()
            except Exception as e:
                logger.warning(f"Failed to flush pending deliveries: {e}")

        async def run_agent_task(
            session: _TaskSession,
            task_content: str,
            images=None,
            run_choice=None,
            context_choice=None,
            turn_id=None,
        ):
            """Run the agent task and broadcast each event through the session.

            The agent task is intentionally decoupled from the lifetime of any
            single WebSocket: events go through ``session.broadcast`` so they
            reach all currently-attached subscribers, and a copy is buffered
            so that a reconnecting client can replay them.

            ``images`` carries optional native image attachments for the user
            turn (paths / URLs / objects), forwarded to the model backbone.
            ``run_choice`` carries the model / reasoning effort selected for
            this run only, ``context_choice`` its context settings.
            ``turn_id`` names the message, so that it can be gone back to.
            """
            side_channel = None
            terminal_cleanup = None
            watchdog_task = None
            base_url = websocket.base_url.replace(scheme="https" if websocket.url.scheme == "wss" else "http")
            viewer_token = research_viewer_base.set(str(base_url))
            try:
                no_progress_timeout = float(
                    getattr(get_settings(), "agent_no_progress_timeout", 1800) or 0
                )
                current_task = asyncio.current_task()
                if current_task is not None and no_progress_timeout > 0:
                    watchdog_task = asyncio.create_task(
                        _watch_task_progress(
                            session,
                            current_task,
                            lambda: _abort_agent_run_if_owned(agent, current_task),
                            no_progress_timeout,
                        )
                    )

                # Wire a sync emitter that schedules broadcasts on the
                # current event loop. Used by tools that produce
                # intermediate events while still executing (e.g.
                # ``execute_command``'s progress.json heartbeat) so the
                # WebUI keeps updating during long-running children.
                def _record_report_delivery(event: dict, outcome: dict) -> None:
                    if not event.get("report_id"):
                        return
                    reporter = getattr(agent, "_progress_reporter", None)
                    if reporter is None:
                        return
                    subscribers = int(outcome.get("subscriber_count", 0) or 0)
                    delivered = int(outcome.get("delivered_count", 0) or 0)
                    failed = int(outcome.get("failed_count", 0) or 0)
                    if subscribers == 0:
                        status = "buffered_no_subscribers"
                    elif delivered == subscribers:
                        status = "broadcast_live"
                    elif delivered > 0:
                        status = "broadcast_partial"
                    else:
                        status = "broadcast_failed"
                    reporter.record_delivery(
                        event,
                        status=status,
                        details={
                            "subscriber_count": subscribers,
                            "delivered_count": delivered,
                            "failed_count": failed,
                        },
                    )

                async def _deliver_side_event(event: dict) -> None:
                    _refresh_session_workspace(session, agent)
                    outcome = await session.broadcast(event, mark_progress=True)
                    if isinstance(event.get("progress_card"), dict):
                        await _persist_progress_card_state(session)
                    _record_report_delivery(event, outcome)

                side_channel = OrderedSideChannel(_deliver_side_event)
                file_changes = AgentFileChangeTracker()
                announced_workspace: str | None = None

                selection_kwargs = {}
                if run_choice is not None and run_choice.model:
                    selection_kwargs["model"] = run_choice.model
                if run_choice is not None and run_choice.reasoning_effort:
                    selection_kwargs["reasoning_effort"] = run_choice.reasoning_effort
                selection_kwargs.update(
                    {name: value for name, value in (context_choice or {}).items() if value}
                )
                if turn_id:
                    selection_kwargs["turn_id"] = turn_id

                async for event in agent.run_stream(
                    task_content,
                    images=images,
                    session_id=session.session_id,
                    publish_current_session=True,
                    on_tool_event=side_channel.emit,
                    **selection_kwargs,
                ):
                    logger.debug(f"Sending WebSocket event: {event.get('type')}")
                    # A run stopped while it was queued behind another
                    # conversation's run never held the agent, whose active
                    # workspace then belongs to that other conversation.
                    if getattr(agent, "_run_lock_owner", current_task) is current_task:
                        workspace_now = _refresh_session_workspace(session, agent)
                        # Name the folder this task works in, so the page can list
                        # what the task makes there whichever way it is written
                        # (the file tools report their writes; shell commands do not).
                        if workspace_now and workspace_now != announced_workspace:
                            announced_workspace = workspace_now
                            await session.broadcast({"type": "workspace", "path": workspace_now})
                    # Suppress watchdog-poll noise from the WebUI step
                    # stream to keep the agent-steps panel readable on
                    # long batch-judgment runs (the progress bar
                    # arrives via a separate map_progress event path).
                    # See _is_watchdog_noise_event for the rules.
                    _drop_event = _is_watchdog_noise_event(event)
                    if not _drop_event:
                        if event.get("type") in ("aborted", "final_result", "error"):
                            await side_channel.close()
                        outcome = await session.broadcast(event, mark_progress=True)
                        _record_report_delivery(event, outcome)
                        if event.get("type") in _TERMINAL_EVENT_TYPES:
                            await _persist_terminal_session(session, session.events[-1])

                    refresh_workflow = (
                        event.get("type") == "plan_update"
                        or (
                            event.get("type") == "tool_result"
                            and event.get("tool_name") != "plan_task"
                        )
                    )
                    if refresh_workflow:
                        workflow_available, workflow_event = _active_workflow_event(agent)
                        latest = session._latest_workflow or {}
                        if workflow_event and (
                            latest.get("workflow_shape") != workflow_event["workflow_shape"]
                            or latest.get("steps") != workflow_event.get("steps")
                        ):
                            outcome = await session.broadcast(
                                workflow_event,
                                mark_progress=True,
                            )
                            _record_report_delivery(workflow_event, outcome)
                        elif workflow_available and workflow_event is None and latest:
                            clear_event = {"type": "workflow_status", "clear": True}
                            outcome = await session.broadcast(
                                clear_event,
                                mark_progress=True,
                            )
                            _record_report_delivery(clear_event, outcome)

                    # Tell open previews when the agent changes a workspace
                    # file. tool_result events do not repeat the tool input,
                    # so it is remembered from tool_start and paired here.
                    _event_type = event.get("type")
                    if _event_type == "tool_start":
                        file_changes.note_start(event)
                    elif _event_type in ("tool_result", "tool_error"):
                        try:
                            _changes = await asyncio.to_thread(
                                file_changes.changes_for_result,
                                event,
                                base_path=get_settings().file_base_path,
                                active_workspace=_agent_active_workspace(agent),
                            )
                            for _change in _changes:
                                # To the pages of this conversation only: the
                                # page follows these to the task's folder, and
                                # another conversation must not be moved by it.
                                await session.broadcast(_change)
                        except Exception as exc:
                            logger.debug(f"file_changed detection failed: {exc}")

                    # Check if aborted or final
                    if event.get("type") in ("aborted", "final_result"):
                        logger.info(
                            f"Task ended with event type: {event.get('type')} "
                            f"(session={session.session_id}, subscribers={len(session.subscribers)})"
                        )
            except asyncio.CancelledError:
                logger.info(f"Agent task was cancelled (session={session.session_id})")
                # Buffer a terminal notice so a reconnecting client sees closure
                # instead of a task that silently stops mid-stream. The agent
                # loop writes its own partial agent-logs snapshot on cancel.
                terminal_cleanup = asyncio.create_task(
                    _finish_task_session(session, side_channel, {
                        "type": "aborted",
                        "message": (
                            f"⚠️ {session.watchdog_reason}. The task was stopped "
                            "to prevent a permanent hang; partial work and progress "
                            "reports were saved."
                            if session.watchdog_reason
                            else
                            "⚠️ This task was interrupted before it finished "
                            "(server restart or cancellation). Any partial work and "
                            "progress reports were saved."
                        ),
                    })
                )
                try:
                    await asyncio.shield(terminal_cleanup)
                except asyncio.CancelledError:
                    pass
            except Exception as e:
                logger.error(f"Agent task error (session={session.session_id}): {str(e)}")
                terminal_cleanup = asyncio.create_task(
                    _finish_task_session(session, side_channel, {
                    "type": "error",
                    "message": str(e),
                    })
                )
                await asyncio.shield(terminal_cleanup)
            finally:
                research_viewer_base.reset(viewer_token)
                if watchdog_task is not None and not watchdog_task.done():
                    watchdog_task.cancel()
                    await asyncio.gather(watchdog_task, return_exceptions=True)
                if terminal_cleanup is None:
                    if side_channel is not None:
                        await side_channel.close()
                    session.mark_completed()

        async def resolve_progress_action(
            sess: _TaskSession,
            reporter: Any,
            card: dict,
            action_return: dict,
            action_key: str,
        ) -> None:
            try:
                if action_return.get("action") == "suggest":
                    if not agent or not sess.is_active():
                        await sess.broadcast({"type": "info", "message": "No active task is available to steer"})
                        return
                    try:
                        steering = _queue_progress_suggestion(agent, reporter, card, action_return)
                    except ValueError as exc:
                        await sess.broadcast({"type": "error", "message": str(exc)})
                        return
                    await sess.broadcast({
                        "type": "progress_action_received",
                        "action": "suggest",
                        "progress_id": action_return["progress_id"],
                        **steering,
                    })
                    return
                action_result = await reporter.progress_manager.resolve_action(
                    card,
                    action_return,
                )
                host_action = (
                    action_result.get("host_action")
                    if isinstance(action_result, dict)
                    else None
                )
                if not isinstance(host_action, dict):
                    await sess.broadcast({
                        "type": "error",
                        "message": "Progress action was not resolved",
                    })
                    return
                authorization_error = _validate_progress_action_authorization(
                    card,
                    action_return,
                    host_action,
                )
                if authorization_error:
                    logger.warning(
                        "Rejected resolved progress action: {}",
                        authorization_error,
                    )
                    await sess.broadcast({
                        "type": "error",
                        "message": "Progress action authorization failed",
                    })
                    return
                action = str(action_return.get("action") or "")
                action_ack = {}
                if action == "abort":
                    if not agent or not sess.is_active():
                        await sess.broadcast({
                            "type": "info",
                            "message": "No task is currently running",
                        })
                        return
                    # Aimed at this conversation's run, like the Stop button.
                    agent.abort(run_task=getattr(sess, "task", None))
                    sess.resolve_progress_card(action_return["progress_id"])
                    await _persist_progress_card_state(sess)
                elif action == "request_details":
                    async def emit_detail(event: dict) -> None:
                        target = shared_state["task_sessions"].get(
                            sess.session_id,
                            sess,
                        )
                        await target.broadcast(event, mark_progress=True)
                        if isinstance(event.get("progress_card"), dict):
                            await _persist_progress_card_state(target)

                    detail_progress_id = reporter.progress_manager.schedule_details(
                        host_action,
                        card=card,
                        progress_id=action_return["progress_id"],
                        revision=action_return["snapshot_revision"],
                        emit=emit_detail,
                    )
                    if detail_progress_id is None:
                        await sess.broadcast({
                            "type": "info",
                            "message": "No progress details are available yet",
                        })
                        return
                    action_ack["detail_progress_id"] = detail_progress_id
                else:
                    await sess.broadcast({
                        "type": "error",
                        "message": "Unsupported progress action",
                    })
                    return
                await sess.broadcast({
                    "type": "progress_action_received",
                    "action": action,
                    "progress_id": action_return["progress_id"],
                    **action_ack,
                })
            except Exception:
                logger.debug("IAI progress action subagent failed", exc_info=True)
                await sess.broadcast({
                    "type": "error",
                    "message": "Progress action failed",
                })
            finally:
                sess._progress_action_tasks.pop(action_key, None)

        try:
            while True:
                # Receive message from client
                data = await websocket.receive_json()
                msg_type = data.get("type", "task")
                watched_session()

                # Handle keepalive ping — frontend pings periodically to
                # detect silently-dropped connections (proxy idle timeouts).
                if msg_type == "ping":
                    try:
                        await sender.send_json({"type": "pong"})
                    except Exception:
                        break
                    continue

                if msg_type == "client_telemetry":
                    telemetry_event = str(data.get("event") or "unknown")[:64]
                    if (
                        telemetry_event not in _CLIENT_TELEMETRY_EVENTS
                        or client_telemetry_count
                        >= _MAX_CLIENT_TELEMETRY_PER_CONNECTION
                    ):
                        continue
                    client_telemetry_count += 1
                    details = data.get("details")
                    if not isinstance(details, dict):
                        details = {}
                    details_json = json.dumps(
                        details,
                        ensure_ascii=True,
                        separators=(",", ":"),
                    )[:1000]
                    recorded_at = str(data.get("recorded_at") or "")[:64]
                    logger.info(
                        f"WebSocket client telemetry connection_id={connection_id} "
                        f"event={telemetry_event!r} recorded_at={recorded_at!r} "
                        f"details={details_json}"
                    )
                    continue

                # Handle subscribe — re-attach to an existing in-flight task
                # for this browser session (sent by the frontend on every
                # WS open, including after a refresh / reconnect).
                if msg_type == "subscribe":
                    session_id = data.get("session_id") or "default"
                    _set_active_webui_session(shared_state, session_id, sender)
                    # Highest event seq the client has already rendered for
                    # this session (per-tab in sessionStorage). Defaults
                    # to 0 → replay everything for first-time subscribers.
                    try:
                        last_seen_seq = int(data.get("last_seen_seq") or 0)
                    except (TypeError, ValueError):
                        last_seen_seq = 0
                    client_stream_id = data.get("stream_id")
                    if client_stream_id is not None:
                        client_stream_id = str(client_stream_id)
                    sessions = shared_state['task_sessions']
                    _gc_task_sessions(sessions)
                    sess = sessions.get(session_id)
                    if sess is None:
                        sess = await _load_terminal_session(session_id)
                    if sess is None:
                        sess = _TaskSession(session_id)
                        sess.mark_completed()
                        sessions[session_id] = sess
                    else:
                        sessions[session_id] = sess
                    if not sess._progress_card_history:
                        await asyncio.to_thread(
                            _load_progress_card_state_sync,
                            sess,
                        )
                    # ALWAYS detach from the prior session first. Otherwise
                    # the user's WS keeps receiving events from a session it
                    # is no longer watching, wasting bandwidth and leaving
                    # those events to be dropped by the frontend guard.
                    if active_session is not None and active_session is not sess:
                        active_session.subscribers.discard(sender)
                        active_session = None
                    active_session = sess
                    replay_after, cursor_reset = sess.resolve_replay_cursor(
                        client_stream_id,
                        last_seen_seq,
                    )
                    # Only events the client has not yet seen. Prevents
                    # duplicate rendering when the user switches between
                    # conversation tabs and back to a completed task.
                    pending = [
                        ev for ev in sess.events
                        if ev.get("seq", 0) > replay_after
                    ]
                    progress_restores = sess.progress_card_restore_events(pending)
                    widget_restores = [
                        {
                            "type": "iai_widget", "widget": request,
                            "session_id": sess.session_id, "stream_id": sess.stream_id,
                            "replayed": True, "pending": True,
                        }
                        for request, future in sess._pending_widgets.values()
                        if not future.done()
                    ]
                    # A question the task is still waiting on. The client may
                    # have seen it before (a reload, a look at another
                    # conversation), in which case it is not part of the
                    # replay: say again that it is open.
                    open_question = sess.pending_question()
                    question_restores = [
                        {
                            "type": "ask_human", **open_question,
                            "session_id": sess.session_id, "stream_id": sess.stream_id,
                            "replayed": True, "pending": True,
                        }
                    ] if open_question is not None and not any(
                        ev.get("type") == "ask_human"
                        and ev.get("question_id") == open_question["question_id"]
                        for ev in pending
                    ) else []
                    logger.info(
                        f"WS subscribed connection_id={connection_id} "
                        f"session={session_id} "
                        f"active={sess.is_active()} buffered={len(sess.events)} "
                        f"last_seen_seq={last_seen_seq} cursor_reset={cursor_reset} "
                        f"replay={len(pending)} "
                        f"progress_restores={len(progress_restores)}"
                    )
                    await sender.send_json_wait({
                        "type": "subscribed",
                        "active": sess.is_active(),
                        "started_at": sess.run_started_at,
                        "replay_count": (
                            len(pending) + len(progress_restores)
                            + len(widget_restores) + len(question_restores)
                        ),
                        "session_id": session_id,
                        "stream_id": sess.stream_id,
                        "cursor_reset": cursor_reset,
                        "status_snapshot": sess.status_snapshot(),
                    })
                    overtaken = False
                    while True:
                        pending = [
                            ev for ev in sess.events
                            if ev.get("seq", 0) > replay_after
                        ]
                        for ev in pending:
                            replay_ev = dict(ev)
                            if not overtaken:
                                replay_ev["replayed"] = True
                            await sender.send_json_wait(replay_ev)
                            replay_after = max(
                                replay_after,
                                int(replay_ev.get("seq", 0) or 0),
                            )
                            if replay_ev.get("report_id"):
                                reporter = getattr(agent, "_progress_reporter", None)
                                if reporter is not None:
                                    reporter.record_delivery(
                                        replay_ev,
                                        status="replayed_live",
                                        details={"seq": replay_ev.get("seq")},
                                    )
                        # No await between the final catch-up check and adding
                        # the subscriber, so a live event cannot slip through
                        # that gap on this event loop.
                        if not any(
                            ev.get("seq", 0) > replay_after for ev in sess.events
                        ):
                            for restored in progress_restores:
                                await sender.send_json_wait(restored)
                            for restored in widget_restores:
                                widget_id = restored["widget"]["widget_id"]
                                waiting = sess._pending_widgets.get(widget_id)
                                if (waiting is not None and not waiting[1].done()
                                        and waiting[0]["invocation_id"] == restored["widget"]["invocation_id"]):
                                    await sender.send_json_wait(restored)
                            for restored in question_restores:
                                waiting = sess.pending_question()
                                if (waiting is not None
                                        and waiting["question_id"] == restored["question_id"]):
                                    await sender.send_json_wait(restored)
                            progress_restores = []
                            widget_restores = []
                            question_restores = []
                            if any(
                                ev.get("seq", 0) > replay_after for ev in sess.events
                            ):
                                continue
                            current = sessions.get(session_id)
                            if (current is not None and current is not sess
                                    and current.subscribers is sess.subscribers):
                                # A task started from another socket replaced
                                # the session while this replay was being
                                # sent. Its events so far were broadcast before
                                # this socket was a watcher: send them now, as
                                # the live events they are for this client
                                # (the numbering carries on across the two).
                                sess = current
                                active_session = sess
                                overtaken = True
                                continue
                            sess.subscribers.add(sender)
                            break
                    continue

                if msg_type == "progress_action_response":
                    session_id = data.get("session_id") or (
                        active_session.session_id if active_session else "default"
                    )
                    sess = shared_state["task_sessions"].get(session_id)
                    reporter = getattr(agent, "_progress_reporter", None) if agent else None
                    action_return = {
                        "return_type": "progress_action_return",
                        "source": "iai-l4-research-progress-renderer",
                        "return_to": "iai-l1-core-module",
                        "progress_id": str(data.get("progress_id") or ""),
                        "task_id": str(data.get("task_id") or ""),
                        "snapshot_revision": data.get("snapshot_revision"),
                        "action": str(data.get("action") or ""),
                        "values": data.get("values")
                        if isinstance(data.get("values"), dict)
                        else {},
                    }
                    card = (
                        sess.unresolved_progress_card(action_return["progress_id"])
                        if sess is not None
                        else None
                    )
                    if reporter is None or card is None:
                        await sender.send_json(
                            {"type": "error", "message": "Progress action is stale"}
                        )
                        continue
                    if sess.progress_overview_action_is_superseded(
                        action_return["progress_id"],
                        action_return["action"],
                    ):
                        await sender.send_json(
                            {"type": "error", "message": "Progress action is stale"}
                        )
                        continue
                    authorization_error = _validate_progress_action_authorization(
                        card,
                        action_return,
                    )
                    if authorization_error:
                        logger.warning(
                            "Rejected submitted progress action: {}",
                            authorization_error,
                        )
                        await sender.send_json({
                            "type": "error",
                            "message": "Progress action is stale or invalid",
                        })
                        continue
                    action_key = json.dumps(
                        {
                            "progress_id": action_return["progress_id"],
                            "revision": action_return["snapshot_revision"],
                            "action": action_return["action"],
                            "values": action_return["values"],
                        },
                        sort_keys=True,
                    )
                    if action_key not in sess._progress_action_tasks:
                        task = asyncio.create_task(resolve_progress_action(
                            sess,
                            reporter,
                            card,
                            action_return,
                            action_key,
                        ))
                        sess._progress_action_tasks[action_key] = task
                    continue

                # Handle abort request
                if msg_type == "abort":
                    sess = active_session
                    if agent and sess and sess.is_active():
                        # Aimed at this session's task. One agent serves every
                        # conversation, so a plain abort() would stop whichever
                        # run is in progress (another conversation's when this
                        # one is queued behind it), and would be cleared at run
                        # start when it is handled before this task's first
                        # slice (a Stop sent right behind the message).
                        agent.abort(run_task=sess.task)
                        logger.info("Abort request received from client")
                        await sender.send_json({
                            "type": "abort_received",
                            "message": "Abort signal sent, stopping at next checkpoint...",
                        })
                    else:
                        await sender.send_json({
                            "type": "info",
                            "message": "No task is currently running",
                        })
                    continue

                # Handle live steering for an already-running task. This
                # differs from starting a new task: the message is queued on
                # the active agent run and consumed at the next safe loop
                # checkpoint so the LLM can update its plan/actions.
                if msg_type == "steer":
                    session_id = data.get("session_id") or (
                        active_session.session_id if active_session else "default"
                    )
                    sess = shared_state["task_sessions"].get(session_id)
                    message = (data.get("message") or data.get("task") or "").strip()
                    if not message:
                        await sender.send_json({
                            "type": "error",
                            "message": "Steer message is required",
                        })
                        continue
                    if not agent or not sess or not sess.is_active():
                        await sender.send_json({
                            "type": "info",
                            "message": "No active task is available to steer",
                        })
                        continue
                    try:
                        accepted = agent.steer(message, source="webui")
                    except Exception as exc:
                        await sender.send_json({
                            "type": "error",
                            "message": str(exc),
                        })
                        continue
                    logger.info(
                        f"Steer request queued from client "
                        f"(session={session_id}, chars={len(message)})"
                    )
                    await sess.broadcast({
                        "type": "steer_received",
                        "message": message,
                        "received_at": accepted.get("received_at", time.time()),
                    })
                    continue

                if msg_type == "widget_response":
                    if active_session is None or data.get("session_id") != active_session.session_id:
                        error = "Subscribe to the widget's task session before replying."
                    else:
                        error = active_session.resolve_widget(data)
                    if error:
                        logger.warning("Rejected widget response: {}", error)
                        await sender.send_json({
                            "type": "iai_widget_error", "widget_id": data.get("widget_id"),
                            "invocation_id": data.get("invocation_id"),
                            "stream_id": data.get("stream_id"),
                            "message": error,
                        })
                    continue

                # Handle ask_human response from frontend. The answer goes
                # to the session this socket is watching, whichever socket
                # the task was started from.
                if msg_type == "ask_human_response":
                    response_text = data.get("response", "")
                    sess = active_session
                    delivered = (
                        sess is not None
                        and (data.get("session_id") or sess.session_id) == sess.session_id
                        and sess.answer_question(response_text, data.get("question_id"))
                    )
                    if delivered:
                        logger.info(
                            f"Received ask_human response from frontend "
                            f"(session={sess.session_id}, {len(response_text)} chars)"
                        )
                    else:
                        logger.warning(
                            "Dropped an ask_human response: no question is open "
                            f"(session={sess.session_id if sess else None})"
                        )
                        await sender.send_json({
                            "type": "info",
                            "message": "Copanion is not waiting for an answer; the reply was not used.",
                        })
                    continue

                # Handle regular task
                task = data.get("task")
                task_images = data.get("images")

                if not task:
                    await sender.send_json({
                        "type": "error",
                        "message": "Task is required",
                    })
                    continue

                if not agent:
                    await sender.send_json({
                        "type": "error",
                        "message": "Agent not initialized",
                    })
                    continue

                # Per-run model / reasoning effort. Checked before the session
                # is touched, so a rejected request never aborts a running task.
                try:
                    run_choice = await _model_catalog().resolve(
                        data.get("model"), data.get("reasoning_effort")
                    )
                    context_choice = {
                        "context_window": token_setting(
                            "context_window", data.get("context_window"), CONTEXT_WINDOW_RANGE
                        ),
                        "compact_at": token_setting(
                            "compact_at", data.get("compact_at"), COMPACT_AT_RANGE
                        ),
                    }
                except (ModelSelectionError, ValueError) as e:
                    await sender.send_json({
                        "type": "error",
                        "message": str(e),
                    })
                    continue

                # Get session ID from request (for file uploads / resume)
                session_id = data.get("session_id", "default")
                _set_active_webui_session(shared_state, session_id, sender)
                # One start at a time per conversation: two tabs may both send
                # while a run is still being stopped, and each would then start
                # its own run, of which only the later one could be stopped.
                async with run_start_locks.setdefault(session_id, asyncio.Lock()):
                    sessions = shared_state['task_sessions']
                    _gc_task_sessions(sessions)

                    # If there's already a running task for this session, abort it
                    # so the new task can take over.
                    existing = sessions.get(session_id)
                    # An edited message: the conversation goes back to it.
                    # Refused before anything is touched when it cannot.
                    rewind_turn = None
                    if data.get("rewind_to"):
                        refused = None
                        if (existing and existing.is_active()
                                or not await agent.session_at_rest(session_id)):
                            refused = "Stop the running task before editing a message."
                        else:
                            # Done here and not in the run, which may wait for
                            # another conversation's and be stopped before it
                            # begins: the pages are about to cut their threads.
                            rewind_turn = agent.rewind(data["rewind_to"], session_id)
                            if rewind_turn is None:
                                refused = REWIND_UNAVAILABLE
                        if refused:
                            await sender.send_json({"type": "rewind_refused", "message": refused})
                            continue
                        await asyncio.to_thread(
                            _drop_progress_cards_since_sync, session_id, rewind_turn["sent_at"],
                        )
                    if existing and existing.is_active():
                        # ``run_task``: only this session's own run is replaced.
                        # It may be queued behind another conversation's run, or
                        # may not have started yet (two messages back to back).
                        agent.abort(run_task=existing.task)
                        try:
                            await existing.task
                        except Exception:
                            pass

                    # Clear the prior terminal snapshot before publishing the
                    # replacement session. A crash after this point cannot revive
                    # the previous task's result as if it belonged to the new run.
                    await _clear_terminal_session(session_id)

                    # Fresh session for this task — replaces any prior buffer
                    sess = _TaskSession(
                        session_id,
                        next_seq=(existing._next_seq if existing is not None else 1),
                        stream_id=(existing.stream_id if existing is not None else None),
                    )
                    if existing is not None:
                        # Everyone watching this conversation keeps watching it:
                        # a second tab or another device must see the run that
                        # this socket starts, or it keeps an out-of-date thread
                        # and later saves it over this one. The set itself is
                        # handed over, so a socket that still holds the replaced
                        # object leaves the right set when it goes.
                        sess.subscribers = existing.subscribers
                    sessions[session_id] = sess
                    # Detach this WS from any prior session it was watching
                    if active_session and active_session is not sess:
                        active_session.subscribers.discard(sender)
                    active_session = sess
                    sess.subscribers.add(sender)

                    # Echo the user's prompt as the very first buffered event
                    # so a reconnecting client (refresh, sleep+resume, new
                    # device) can rebuild the user-side bubble from replay.
                    # Without this, only assistant-side events are buffered
                    # and a refresh after a long task that completed offline
                    # leaves nothing in the chat history list.
                    # What this run really uses (the request's choice, else the
                    # server defaults).
                    sess.run_model = run_choice.effective_model
                    sess.run_reasoning_effort = run_choice.effective_reasoning_effort
                    sess.run_started_at = time.time()
                    turn_id = uuid.uuid4().hex
                    await sess.broadcast({
                        "type": "task_started",
                        "task": task,
                        "turn_id": turn_id,
                        "started_at": sess.run_started_at,
                        "model": sess.run_model,
                        "reasoning_effort": sess.run_reasoning_effort,
                        # Every page that shows the conversation cuts it there.
                        **({"rewound": {
                            **rewind_turn, "message_at": data.get("message_at"),
                        }} if rewind_turn else {}),
                    })

                    # Send status (also seeds the buffer so a reconnecting client
                    # gets the same 'task started' indicator)
                    await sess.broadcast({
                        "type": "status",
                        "message": "Starting task execution",
                    })
                    # Set the ContextVars so the ask_human tool and widgets reach
                    # the user through the task session. asyncio.create_task
                    # copies the current context, so the spawned task inherits
                    # these values without polluting other tasks / channels.
                    # Run task in background so we can still receive messages
                    ask_human_token = ask_human_input_fn_var.set(sess.ask_human)
                    widget_token = widget_input_fn_var.set(sess.request_widget)
                    try:
                        sess.task = asyncio.create_task(
                            run_agent_task(
                                sess, task, task_images, run_choice, context_choice,
                                turn_id,
                            )
                        )
                    finally:
                        widget_input_fn_var.reset(widget_token)
                        ask_human_input_fn_var.reset(ask_human_token)

        except Exception as e:
            # Distinguish "client just closed the connection" (normal:
            # tab close, page refresh, sleep, network blip) from "real
            # server-side error". Logging every refresh at ERROR
            # generates persistent noise that buries actionable
            # failures. The starlette WebSocketDisconnect wraps
            # underlying websockets.ConnectionClosed*, both of which
            # surface a CloseCode — including the very common
            # ABNORMAL_CLOSURE (1006) for refresh/tab-close. Anything
            # else is a genuine error and stays at ERROR.
            _is_normal_disconnect = isinstance(e, WebSocketDisconnect)
            if not _is_normal_disconnect:
                _exc_name = type(e).__name__
                if _exc_name in {
                    "ConnectionClosed", "ConnectionClosedOK",
                    "ConnectionClosedError",
                }:
                    _is_normal_disconnect = True
            if _is_normal_disconnect:
                logger.info(
                    f"WebSocket transport disconnected "
                    f"connection_id={connection_id}: {e}"
                )
            else:
                logger.error(
                    f"WebSocket error connection_id={connection_id}: {str(e)}"
                )
        finally:
            # Detach from the session but DO NOT cancel the task — a refreshed
            # tab or a re-opened laptop should be able to call back in via
            # `subscribe` and pick up exactly where it left off.
            watched_session()
            if active_session is not None:
                active_session.subscribers.discard(sender)
                if active_session.is_active():
                    if active_session.terminal_event_delivered():
                        logger.info(
                            f"WebSocket disconnected (connection_id={connection_id}, "
                            f"session={active_session.session_id}) "
                            f"— result delivered; post-finalization continues server-side"
                        )
                    else:
                        logger.info(
                            f"WebSocket disconnected (connection_id={connection_id}, "
                            f"session={active_session.session_id}) "
                            f"— task continues server-side, awaiting reconnect"
                        )
            # Remove from WebSocket tracking
            shared_state['ws_connections'].discard(sender)
            _clear_active_webui_session(shared_state, sender)
            await sender.close()

    # ==================== Scheduler Endpoints ====================

    @app.get("/schedules")
    async def list_schedules(enabled_only: bool = False):
        """List all scheduled tasks."""
        components = shared_state.get('components')
        if not components or not components.scheduler:
            raise HTTPException(status_code=404, detail="Scheduler not enabled")
        tasks = components.scheduler.list_tasks(enabled_only=enabled_only)
        return {"tasks": [t.to_dict() for t in tasks], "total": len(tasks)}

    @app.post("/schedules")
    async def create_schedule(body: dict):
        """Create a new scheduled task."""
        components = shared_state.get('components')
        if not components or not components.scheduler:
            raise HTTPException(status_code=404, detail="Scheduler not enabled")
        try:
            task = components.scheduler.create_task(
                name=body["name"],
                prompt=body["prompt"],
                schedule=body["schedule"],
                schedule_type=body.get("schedule_type", "cron"),
                timezone_str=body.get("timezone", ""),
                description=body.get("description"),
                tags=body.get("tags"),
                timing_mode=body.get("timing_mode"),
                delivery_webhook=body.get("delivery_webhook"),
                delivery_session_id=body.get("delivery_session_id") or body.get("session_id"),
                timeout=body.get("timeout"),
                max_retries=body.get("max_retries", 0),
            )
            return {"status": "created", "task": task.to_dict()}
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    @app.get("/schedules/{task_id}")
    async def get_schedule(task_id: str):
        """Get a specific scheduled task."""
        components = shared_state.get('components')
        if not components or not components.scheduler:
            raise HTTPException(status_code=404, detail="Scheduler not enabled")
        task = components.scheduler.get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="Task not found")
        return task.to_dict()

    @app.put("/schedules/{task_id}")
    async def update_schedule(task_id: str, body: dict):
        """Update a scheduled task."""
        components = shared_state.get('components')
        if not components or not components.scheduler:
            raise HTTPException(status_code=404, detail="Scheduler not enabled")
        task = components.scheduler.update_task(task_id, **body)
        if not task:
            raise HTTPException(status_code=404, detail="Task not found")
        return {"status": "updated", "task": task.to_dict()}

    @app.delete("/schedules/{task_id}")
    async def delete_schedule(task_id: str):
        """Delete a scheduled task."""
        components = shared_state.get('components')
        if not components or not components.scheduler:
            raise HTTPException(status_code=404, detail="Scheduler not enabled")
        deleted = components.scheduler.delete_task(task_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Task not found")
        return {"status": "deleted", "task_id": task_id}

    @app.post("/schedules/{task_id}/toggle")
    async def toggle_schedule(task_id: str):
        """Enable/disable a scheduled task."""
        components = shared_state.get('components')
        if not components or not components.scheduler:
            raise HTTPException(status_code=404, detail="Scheduler not enabled")
        task = components.scheduler.toggle_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="Task not found")
        return {"status": "enabled" if task.enabled else "disabled", "task": task.to_dict()}

    @app.get("/schedules/{task_id}/history")
    async def get_schedule_history(task_id: str, limit: int = 20):
        """Get execution history for a scheduled task."""
        components = shared_state.get('components')
        if not components or not components.scheduler:
            raise HTTPException(status_code=404, detail="Scheduler not enabled")
        records = components.scheduler.get_history(task_id, limit=limit)
        return {"task_id": task_id, "records": [r.to_dict() for r in records], "total": len(records)}

    @app.post("/schedules/{task_id}/run")
    async def run_schedule_now(task_id: str):
        """Manually trigger a scheduled task."""
        components = shared_state.get('components')
        if not components or not components.scheduler:
            raise HTTPException(status_code=404, detail="Scheduler not enabled")
        record = await components.scheduler.run_now(task_id)
        if not record:
            raise HTTPException(status_code=404, detail="Task not found")
        return {"status": record.status, "record": record.to_dict()}

    @app.get("/notifications")
    async def get_notifications():
        """Get undelivered scheduled task results (mailbox)."""
        components = shared_state.get('components')
        if not components or not components.scheduler:
            raise HTTPException(status_code=404, detail="Scheduler not enabled")
        pending = components.scheduler.delivery.get_undelivered()
        return {"notifications": [p.to_dict() for p in pending], "total": len(pending)}

    @app.post("/notifications/{delivery_id}/ack")
    async def acknowledge_notification(delivery_id: str):
        """Acknowledge (mark as delivered) a notification."""
        components = shared_state.get('components')
        if not components or not components.scheduler:
            raise HTTPException(status_code=404, detail="Scheduler not enabled")
        acked = components.scheduler.delivery.acknowledge(delivery_id)
        if not acked:
            raise HTTPException(status_code=404, detail="Notification not found")
        return {"status": "acknowledged", "delivery_id": delivery_id}

    return app


def run_server(
    host: str = "0.0.0.0",
    port: int = 8000,
    workers: int = 1,
    reload: bool = False,
):
    """Run the server.

    Args:
        host: Server host
        port: Server port
        workers: Number of workers
        reload: Enable auto-reload
    """
    import uvicorn

    # Initialise the loguru file sink so the WebUI deployment writes
    # logs to ``$FILE_BASE_PATH/logs/copanion.log`` like the CLI does.
    # Without this, only stderr-bound logs are visible — the on-disk
    # log file simply never gets created.
    from copanion.utils.config import get_settings as _get_settings
    from copanion.utils.logger import setup_logging as _setup_logging

    _settings = _get_settings()
    _setup_logging(
        level=_settings.log_level,
        format_type=_settings.log_format,
        log_file=_settings.log_file,
    )

    app = create_app(debug=reload)

    uvicorn.run(
        app,
        host=host,
        port=port,
        workers=workers,
        reload=reload,
    )


if __name__ == "__main__":
    run_server()
