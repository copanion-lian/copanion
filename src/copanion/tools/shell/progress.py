"""Background-job progress.json heartbeat helpers for the shell tool package."""

import asyncio
import hashlib
import json
import os
import re
import time
from typing import Any, Callable, Dict, Optional

from loguru import logger

from copanion.core.jobs import progress_completion_state
from copanion.tools.shell._context import _on_tool_event_var

_PROGRESS_FILENAME = "progress.json"
_PROGRESS_LABEL_PREFIX_RE = re.compile(
    r"^(?:running|completed?|done|failed|finished|cancelled|canceled)\s+"
    r"(?:\d+\s*/\s*\d+\s+)?",
    re.IGNORECASE,
)


def _progress_terminal_status(progress_state: dict[str, object]) -> str:
    """Map best-effort completion facts to the shared terminal vocabulary."""
    if progress_state.get("has_failures") is True:
        return "failed"
    if progress_state.get("incomplete") is False:
        return "done"
    if progress_state.get("incomplete") is True:
        return "failed"
    return "finished"


def _progress_item_key(record: dict[str, Any], index: int) -> str:
    """Prefer producer IDs; otherwise normalize stateful label prefixes."""
    explicit = str(record.get("id") or "").strip()
    if explicit:
        return explicit
    label = " ".join(str(record.get("label") or "").split())
    normalized = _PROGRESS_LABEL_PREFIX_RE.sub("", label).strip()
    return normalized or label or str(index)


def _progress_event_id(source: str, record: dict[str, Any], index: int) -> str:
    source_key = os.path.abspath(source)
    item_key = _progress_item_key(record, index)
    return hashlib.sha256(f"{source_key}\0{item_key}".encode("utf-8")).hexdigest()[:16]


def _read_progress_records(progress_path: str) -> list:
    """Return a list of progress dicts parsed from ``progress_path``.

    Returns ``[]`` on any error (file missing, partial write, bad JSON,
    unexpected shape). The heartbeat is best-effort — we never want a
    malformed progress file to interrupt the actual command.
    """
    try:
        with open(progress_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return []
    if isinstance(data, dict):
        records = [data]
    elif isinstance(data, list):
        records = [r for r in data if isinstance(r, dict)]
    else:
        return []
    # Keep only records that carry the minimum fields the frontend renders.
    out = []
    for r in records:
        if "label" in r and ("done" in r or "total" in r):
            out.append(r)
    return out


def _emit_progress_heartbeat(
    run_cwd: Optional[str],
    last_signature: Optional[str],
    seen_ids: Optional[set[str]] = None,
    active_ids: Optional[set[str]] = None,
) -> Optional[str]:
    """Read ``<run_cwd>/progress.json`` and, when its contents have
    changed since the previous tick, push a ``map_progress`` event per
    record through the ContextVar-bound emitter.

    Returns the new fingerprint so the caller can pass it back on the
    next tick (skip-when-unchanged). When ``run_cwd`` is missing, no
    emitter is bound, or the file doesn't exist, this is a no-op.
    """
    if not run_cwd:
        return last_signature
    emit = _on_tool_event_var.get()
    if emit is None:
        return last_signature
    progress_path = os.path.join(run_cwd, _PROGRESS_FILENAME)
    try:
        st = os.stat(progress_path)
    except OSError:
        return last_signature
    # Cheap change detector: (mtime_ns, size). Avoids re-reading the
    # file when the orchestrator hasn't touched it since last tick.
    signature = f"{st.st_mtime_ns}:{st.st_size}"
    if signature == last_signature:
        return last_signature
    records = _read_progress_records(progress_path)
    if not records:
        return signature  # update fingerprint so we don't re-read bad JSON
    current_ids: set[str] = set()
    _emit_progress_records(
        records,
        emit,
        source=progress_path,
        seen_ids=seen_ids,
        active_ids=current_ids,
    )
    if active_ids is not None:
        _emit_progress_cleanup(active_ids - current_ids, emit)
        active_ids.clear()
        active_ids.update(current_ids)
    return signature


def _emit_progress_records(
    records: list[dict[str, Any]],
    emit: Callable[[Dict[str, Any]], None],
    *,
    status: Optional[str] = None,
    note: Optional[str] = None,
    source: Optional[str] = None,
    seen_ids: Optional[set[str]] = None,
    active_ids: Optional[set[str]] = None,
) -> int:
    """Emit normalized ``map_progress`` records.

    The shell tools have several progress paths: foreground commands,
    detached background heartbeats, and wait-time final snapshots. Keeping
    payload construction here avoids small schema drifts that make the UI
    miss a final 100% update.
    """
    emitted = 0
    for index, rec in enumerate(records):
        event: Dict[str, Any] = {
            "type": "map_progress",
            "label": str(rec.get("label", "progress")),
            "done": rec.get("done", 0),
            "total": rec.get("total", 0),
        }
        if source:
            event["progress_id"] = _progress_event_id(source, rec, index)
            if seen_ids is not None:
                seen_ids.add(event["progress_id"])
            if active_ids is not None:
                active_ids.add(event["progress_id"])
        if "eta_s" in rec:
            event["eta_s"] = rec["eta_s"]
        if status:
            event["status"] = status
        if note:
            event["note"] = note
        try:
            emit(event)
            emitted += 1
        except Exception:
            # Emitter failures are non-fatal — the command keeps running.
            logger.debug("on_tool_event emitter raised; ignoring", exc_info=True)
    return emitted


def _emit_progress_cleanup(
    progress_ids: set[str],
    emit: Callable[[Dict[str, Any]], None],
    *,
    status: str = "finished",
) -> int:
    """Terminalize every progress item previously emitted by one process."""
    emitted = 0
    for progress_id in sorted(progress_ids):
        try:
            emit({
                "type": "map_progress",
                "progress_id": progress_id,
                "label": "progress",
                "done": 0,
                "total": 0,
                "status": status,
            })
            emitted += 1
        except Exception:
            logger.debug("on_tool_event cleanup emitter raised; ignoring", exc_info=True)
    return emitted


def _emit_progress_file_snapshot(
    progress_file: Optional[str],
    *,
    status: Optional[str] = None,
    note: Optional[str] = None,
) -> int:
    """Emit the current progress-file contents once, if available."""
    if not progress_file:
        return 0
    emit = _on_tool_event_var.get()
    if emit is None:
        return 0
    records = _read_progress_records(progress_file)
    if not records:
        return 0
    return _emit_progress_records(
        records,
        emit,
        status=status,
        note=note,
        source=progress_file,
    )


# Hard safety cap on the lifetime of a single background-job progress
# poller. Real batch jobs finish well under this; the cap exists so a
# hung PID cannot keep a poller alive forever.
_BG_PROGRESS_MAX_LIFETIME_S = 24 * 3600


def _spawn_bg_progress_heartbeat(
    pid: int,
    working_dir: Optional[str],
) -> Optional[asyncio.Task]:
    """Spawn a background asyncio task that emits ``map_progress``
    events to the WebUI for as long as ``pid`` is alive.

    ``start_background_command`` launches the orchestrator and returns
    control to the agent immediately — without this poller, the only
    way the orchestrator's ``progress.json`` reaches the UI is via
    the agent's manual ``read_file`` polls (which render as text
    steps, not a progress bar) and only as often as the agent's stage-
    03 watchdog cadence (~60 s). This poller mirrors the behaviour of
    ``ExecuteCommandTool``'s in-loop heartbeat: read
    ``<working_dir>/progress.json`` every ~10 s, emit a
    ``map_progress`` event when the file's mtime/size changes, exit
    when the process dies.

    The poller intentionally keeps emitting even when the agent's
    turn has ended — the spawned task captures the current async
    context (which holds the WebSocket-bound emitter), so events
    continue to broadcast and the server-side per-session buffer
    keeps populating for any future reconnect.

    Returns the spawned ``asyncio.Task`` (None when no emitter is
    bound or ``working_dir`` is missing).
    """
    emit = _on_tool_event_var.get()
    if emit is None or not working_dir:
        return None
    progress_path = os.path.join(working_dir, _PROGRESS_FILENAME)

    try:
        from copanion.utils.config import get_settings
        interval = max(1, int(get_settings().execute_command_heartbeat_interval))
    except Exception:
        interval = 10

    logger.info(
        f"Background progress heartbeat spawned: pid={pid} "
        f"progress_file={progress_path} interval={interval}s"
    )

    async def _poll() -> None:
        last_sig: Optional[str] = None
        seen_ids: set[str] = set()
        active_ids: set[str] = set()
        emit_count = 0
        deadline = time.time() + _BG_PROGRESS_MAX_LIFETIME_S
        try:
            while time.time() < deadline:
                # Process-alive check.
                try:
                    os.kill(pid, 0)
                except (ProcessLookupError, PermissionError):
                    # ProcessLookupError = process gone (normal exit).
                    # PermissionError shouldn't happen for our own jobs;
                    # if it does, stop polling rather than busy-loop.
                    progress_state = progress_completion_state(progress_path)
                    final_status = _progress_terminal_status(progress_state)
                    emit_count += _emit_progress_records(
                        _read_progress_records(progress_path),
                        emit,
                        status=final_status,
                        source=progress_path,
                        seen_ids=seen_ids,
                        active_ids=active_ids,
                    )
                    emit_count += _emit_progress_cleanup(
                        seen_ids,
                        emit,
                        status=final_status,
                    )
                    logger.info(
                        f"Background progress heartbeat: pid={pid} "
                        f"exited after {emit_count} progress update(s)"
                    )
                    break
                try:
                    st = os.stat(progress_path)
                    signature = f"{st.st_mtime_ns}:{st.st_size}"
                except OSError:
                    signature = None
                if signature and signature != last_sig:
                    last_sig = signature
                    records = _read_progress_records(progress_path)
                    current_ids: set[str] = set()
                    emit_count += _emit_progress_records(
                        records,
                        emit,
                        source=progress_path,
                        seen_ids=seen_ids,
                        active_ids=current_ids,
                    )
                    emit_count += _emit_progress_cleanup(
                        active_ids - current_ids,
                        emit,
                    )
                    active_ids = current_ids
                await asyncio.sleep(interval)
        except asyncio.CancelledError:
            # Process exit / agent shutdown — exit cleanly.
            return

    return asyncio.create_task(_poll())
