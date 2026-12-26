"""Session and task workspace path authority.

This module owns the filesystem layout described in
``docs/session-workspace-maintenance-spec.md``.  The rest of the runtime should
ask it for session-local paths instead of rebuilding ``FILE_BASE_PATH`` paths by
hand.
"""

from __future__ import annotations

import json
import hashlib
import math
import os
import re
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable


SESSION_PREFIX = "session_"
CURRENT_SESSION_FILE = "current_session.json"
TASK_PLAN_FILE = "plan.json"
SESSION_DIRS = (
    "cmd_output",
    "tool_results",
    "user-files",
    "scripts",
    "workspaces",
)
EMPTY_SESSION_GRACE_SECONDS = 24 * 60 * 60
_PROCESS_LOCKS: dict[str, threading.RLock] = {}
_PROCESS_LOCKS_GUARD = threading.Lock()
_HELD_FILE_LOCKS = threading.local()

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback uses process lock only
    fcntl = None  # type: ignore[assignment]


@dataclass
class SessionPointer:
    current_active_session_id: str
    updated_at: str
    updated_by: str = "runtime"
    reason: str = ""


@dataclass
class TaskWorkspace:
    task_id: str
    slug: str
    title: str
    workspace_root: str
    parent_task_id: str | None = None


def new_session_id() -> str:
    return f"{SESSION_PREFIX}{int(time.time() * 1000)}_{uuid.uuid4().hex[:8]}"


def sanitize_session_id(session_id: str | None) -> str:
    raw = (session_id or "").strip()
    if not raw:
        return new_session_id()
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw).strip("._-")
    return safe or new_session_id()


def session_root(file_base_path: str | Path, session_id: str) -> Path:
    return Path(file_base_path) / "sessions" / sanitize_session_id(session_id)


def _session_lock_path(file_base_path: str | Path, session_id: str) -> Path:
    return Path(file_base_path) / ".session-locks" / f"{sanitize_session_id(session_id)}.lock"


def _ensure_session_unlocked(file_base_path: str | Path, session_id: str) -> Path:
    """Create a session layout without recording task activity."""
    root = session_root(file_base_path, session_id)
    root.mkdir(parents=True, exist_ok=True)
    for name in SESSION_DIRS:
        (root / name).mkdir(parents=True, exist_ok=True)
    status = root / "status.json"
    now = _now_iso()
    changed = False
    if status.exists():
        try:
            data = json.loads(status.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                data = {}
                changed = True
        except (OSError, json.JSONDecodeError):
            data = {}
            changed = True
    else:
        data = {}
        changed = True
    defaults = {
        "session_id": sanitize_session_id(session_id),
        "created_at": now,
        "last_run_datetime": now,
        "active_task_id": None,
        "task_workspaces": {},
        "active_jobs": [],
    }
    for key, value in defaults.items():
        if key not in data:
            data[key] = value
            changed = True
    if changed:
        _write_json_atomic(status, data)
    return root


def ensure_session(file_base_path: str | Path, session_id: str) -> Path:
    with _file_lock(_session_lock_path(file_base_path, session_id)):
        return _ensure_session_unlocked(file_base_path, session_id)


def touch_session(file_base_path: str | Path, session_id: str) -> Path:
    """Record real activity for a session and return its root."""
    def update(data: dict[str, Any]) -> None:
        data["last_run_datetime"] = _now_iso()

    return _mutate_session_status(file_base_path, session_id, update)


def get_current_session_id(file_base_path: str | Path) -> str | None:
    path = Path(file_base_path) / CURRENT_SESSION_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    sid = data.get("current_active_session_id") or data.get("session_id")
    return sanitize_session_id(str(sid)) if sid else None


def set_current_session_id(
    file_base_path: str | Path,
    session_id: str,
    *,
    updated_by: str = "runtime",
    reason: str = "",
) -> str:
    sid = sanitize_session_id(session_id)
    base = Path(file_base_path)
    with _file_lock(base / ".current_session.lock"):
        ensure_session(base, sid)
        pointer = SessionPointer(
            current_active_session_id=sid,
            updated_at=_now_iso(),
            updated_by=updated_by,
            reason=reason,
        )
        _write_json_atomic(base / CURRENT_SESSION_FILE, asdict(pointer))
    return sid


def set_current_session_id_if_missing(
    file_base_path: str | Path,
    session_id: str,
    *,
    updated_by: str = "runtime",
    reason: str = "",
) -> str:
    """Publish ``session_id`` only when no current pointer exists."""
    base = Path(file_base_path)
    sid = sanitize_session_id(session_id)
    with _file_lock(base / ".current_session.lock"):
        existing = get_current_session_id(base)
        if existing:
            return existing
        ensure_session(base, sid)
        pointer = SessionPointer(
            current_active_session_id=sid,
            updated_at=_now_iso(),
            updated_by=updated_by,
            reason=reason,
        )
        _write_json_atomic(base / CURRENT_SESSION_FILE, asdict(pointer))
        return sid


def get_or_create_current_session_id(
    file_base_path: str | Path,
    *,
    set_current: bool = True,
    updated_by: str = "runtime",
) -> str:
    sid = get_current_session_id(file_base_path)
    if sid:
        ensure_session(file_base_path, sid)
        return sid
    sid = new_session_id()
    if set_current:
        set_current_session_id(file_base_path, sid, updated_by=updated_by, reason="created")
    else:
        ensure_session(file_base_path, sid)
    return sid


def session_subdir(file_base_path: str | Path, session_id: str, name: str) -> Path:
    root = ensure_session(file_base_path, session_id)
    path = root / name
    path.mkdir(parents=True, exist_ok=True)
    return path


def session_subdir_path(
    file_base_path: str | Path,
    session_id: str,
    name: str,
) -> Path:
    """Return a session subdirectory path without creating it."""
    if name not in SESSION_DIRS:
        raise ValueError(f"Unknown session subdirectory: {name}")
    return session_root(file_base_path, session_id) / name


def cmd_output_dir(file_base_path: str | Path, session_id: str) -> Path:
    return session_subdir(file_base_path, session_id, "cmd_output")


def tool_results_dir(file_base_path: str | Path, session_id: str) -> Path:
    return session_subdir(file_base_path, session_id, "tool_results")


def user_files_dir(file_base_path: str | Path, session_id: str) -> Path:
    return session_subdir(file_base_path, session_id, "user-files")


def user_files_path(file_base_path: str | Path, session_id: str) -> Path:
    return session_subdir_path(file_base_path, session_id, "user-files")


def scripts_dir(file_base_path: str | Path, session_id: str) -> Path:
    return session_subdir(file_base_path, session_id, "scripts")


def workspaces_dir(file_base_path: str | Path, session_id: str) -> Path:
    return session_subdir(file_base_path, session_id, "workspaces")


def prune_empty_sessions(
    file_base_path: str | Path,
    *,
    older_than_seconds: float = EMPTY_SESSION_GRACE_SECONDS,
    current_session_id: str | None = None,
    now: float | None = None,
) -> list[str]:
    """Remove old session scaffolds that never acquired task or file data."""
    base = Path(file_base_path)
    sessions = base / "sessions"
    if not sessions.is_dir():
        return []
    cutoff = (time.time() if now is None else now) - max(0.0, older_than_seconds)
    removed: list[str] = []

    try:
        roots = sorted(path for path in sessions.iterdir() if path.is_dir())
    except OSError:
        return []
    for root in roots:
        with _file_lock(base / ".current_session.lock"):
            current = (
                sanitize_session_id(current_session_id)
                if current_session_id
                else get_current_session_id(base)
            )
            if root.name == current or not root.exists():
                continue
            with _file_lock(_session_lock_path(base, root.name)):
                status = root / "status.json"
                try:
                    data = json.loads(status.read_text(encoding="utf-8"))
                    if not isinstance(data, dict) or status.stat().st_mtime > cutoff:
                        continue
                except (OSError, json.JSONDecodeError):
                    continue
                if data.get("active_task_id") or data.get("active_jobs") or data.get("task_workspaces"):
                    continue
                jobs = _load_session_jobs(base, root.name)
                if jobs is None:
                    continue
                if any(
                    isinstance(job, dict) and job.get("status") == "running"
                    for job in jobs
                ):
                    continue
                legacy_files = base / "user-files" / root.name
                try:
                    if legacy_files.is_dir() and any(legacy_files.iterdir()):
                        continue
                    has_payload = False
                    for child in root.iterdir():
                        if child == status:
                            continue
                        if child.is_file() or child.is_symlink():
                            has_payload = True
                            break
                        if child.is_dir() and any(
                            item.is_file() or item.is_symlink()
                            for item in child.rglob("*")
                        ):
                            has_payload = True
                            break
                except OSError:
                    continue
                if has_payload:
                    continue
                import shutil

                shutil.rmtree(root, ignore_errors=True)
                if not root.exists():
                    removed.append(root.name)
    return removed


# Files written by ``reserve_task_workspace`` purely for bookkeeping. A
# workspace that contains nothing beyond these has not been used to produce any
# real output.
_TASK_BOOKKEEPING_FILES = frozenset({"task.json", "turns.jsonl"})


def task_workspace_is_unused(workspace_root: str | Path) -> bool:
    """Return ``True`` when a task workspace holds only bookkeeping files.

    A workspace is "unused" when it exists but contains nothing beyond the
    initial ``task.json`` / ``turns.jsonl`` records written at allocation time — i.e.
    the task produced no deliverables, plan, scripts, or sub-directories. A
    missing directory also counts as unused.
    """
    workspace = Path(workspace_root)
    try:
        if not workspace.is_dir():
            return True
        for child in workspace.iterdir():
            if child.is_dir():
                return False
            if child.name not in _TASK_BOOKKEEPING_FILES:
                return False
        turns = workspace / "turns.jsonl"
        if turns.is_file() and sum(1 for line in turns.read_text(encoding="utf-8").splitlines() if line.strip()) > 1:
            return False
    except OSError:
        return False
    return True


def _workspace_has_running_job(
    file_base_path: str | Path,
    session_id: str,
    workspace: Path,
) -> bool:
    jobs = _load_session_jobs(file_base_path, session_id)
    if jobs is None:
        return True
    target = workspace.resolve()
    for job in jobs:
        if not isinstance(job, dict) or job.get("status") != "running":
            continue
        for key in ("workspace_root", "working_dir"):
            raw = job.get(key)
            if not raw:
                continue
            try:
                path = Path(str(raw)).expanduser().resolve()
                if path == target or target in path.parents:
                    return True
            except OSError:
                continue
    return False


def _load_session_jobs(
    file_base_path: str | Path,
    session_id: str,
) -> list[dict[str, Any]] | None:
    """Return jobs, or ``None`` when an existing index is untrustworthy."""
    index = Path(file_base_path) / "agent-jobs" / session_id / "jobs.json"
    try:
        raw = json.loads(index.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict) or "jobs" not in raw or not isinstance(raw["jobs"], list):
        return None
    jobs = raw["jobs"]
    if any(
        not isinstance(job, dict)
        or not isinstance(job.get("job_id"), str)
        or not isinstance(job.get("status"), str)
        for job in jobs
    ):
        return None
    return jobs


def drop_task_workspace(
    file_base_path: str | Path,
    session_id: str,
    workspace_root: str | Path,
    *,
    task_id: str | None = None,
) -> bool:
    """Delete an unused task workspace and its manifest entry atomically."""
    with _file_lock(_session_lock_path(file_base_path, session_id)):
        return _drop_task_workspace_locked(
            file_base_path,
            session_id,
            workspace_root,
            task_id=task_id,
        )


def _drop_task_workspace_locked(
    file_base_path: str | Path,
    session_id: str,
    workspace_root: str | Path,
    *,
    task_id: str | None = None,
) -> bool:
    """Delete a task workspace directory and its session-manifest entry.

    Removes the ``<workspace>`` directory tree and clears the matching entry
    from ``status.json`` (plus the active-task pointers when this was the
    active workspace). Used to reap a freshly-allocated workspace that a
    chat/Q&A turn never used. Returns ``True`` when the directory was removed.
    """
    import shutil

    sid = sanitize_session_id(session_id)
    workspace = Path(workspace_root)
    workspace_str = str(workspace)
    if not task_workspace_is_unused(workspace):
        return False
    if _workspace_has_running_job(file_base_path, sid, workspace):
        return False
    removed = False
    existed = workspace.exists()
    try:
        if workspace.is_dir():
            shutil.rmtree(workspace, ignore_errors=True)
            removed = not workspace.exists()
    except OSError:
        removed = False
    if existed and workspace.exists():
        return False

    def update(data: dict[str, Any]) -> None:
        tasks = data.get("task_workspaces")
        if isinstance(tasks, dict):
            drop_keys = [
                key
                for key, raw in tasks.items()
                if isinstance(raw, dict)
                and str(raw.get("workspace_root") or "") == workspace_str
            ]
            for key in drop_keys:
                tasks.pop(key, None)

        if str(data.get("active_workspace_root") or "") == workspace_str:
            fallback = _latest_top_level_workspace(tasks) if isinstance(tasks, dict) else None
            if fallback is not None:
                data["active_workspace_root"] = str(fallback.get("workspace_root") or "") or None
                data["active_task_id"] = fallback.get("task_id") or _task_id_from_workspace(fallback)
            else:
                data["active_workspace_root"] = None
                data["active_task_id"] = None
        if str(data.get("current_workspace_root") or "") == workspace_str:
            data.pop("current_workspace_root", None)
        data["last_run_datetime"] = _now_iso()

    _mutate_session_status(file_base_path, sid, update)
    return removed


def forget_task_workspaces_since(
    file_base_path: str | Path,
    session_id: str,
    since: float,
) -> None:
    """Stop offering the workspaces made at or after ``since`` (epoch seconds).

    Used when a conversation goes back to an earlier message: the next task
    must not take up the work of the turns that were dropped. Only the
    session's list changes; the folders and their files stay.
    """
    def made_since(raw: Any) -> bool:
        try:
            task = json.loads(
                (Path(raw["workspace_root"]) / "task.json").read_text(encoding="utf-8")
            )
            created = datetime.strptime(task["created_at"], "%Y-%m-%dT%H:%M:%S%z")
        except (OSError, ValueError, TypeError, KeyError):
            return False
        return created.timestamp() >= int(since)    # written in whole seconds

    def update(data: dict[str, Any]) -> None:
        tasks = data.get("task_workspaces")
        if not isinstance(tasks, dict):
            return
        dropped = [key for key, raw in tasks.items() if made_since(raw)]
        roots = {str(tasks.pop(key).get("workspace_root") or "") for key in dropped}
        if str(data.get("active_workspace_root") or "") in roots:
            latest = _latest_top_level_workspace(tasks) or {}
            data["active_workspace_root"] = latest.get("workspace_root")
            data["active_task_id"] = latest.get("task_id")
        if str(data.get("current_workspace_root") or "") in roots:
            data.pop("current_workspace_root", None)

    sid = sanitize_session_id(session_id)
    if (session_root(file_base_path, sid) / "status.json").exists():
        _mutate_session_status(file_base_path, sid, update)


def reserve_task_workspace(
    file_base_path: str | Path,
    session_id: str,
    task_text: str,
    *,
    parent_task_id: str | None = None,
    parent_workspace_root: str | None = None,
    task_id: str | None = None,
    slug: str | None = None,
    display_text: str | None = None,
) -> TaskWorkspace:
    """Create or reuse a task workspace under the session.

    When ``parent_workspace_root`` is supplied this creates a subagent
    workspace under ``<parent>/subagents``.  Otherwise it creates a top-level
    task workspace under ``sessions/<session_id>/workspaces``.
    """
    sid = sanitize_session_id(session_id)
    with _file_lock(_session_lock_path(file_base_path, sid)):
        root = _ensure_session_unlocked(file_base_path, sid)
        canonical_text = canonical_task_text(display_text or task_text)
        manifest_title = _title_from_task(canonical_text)
        manifest_slug = _safe_slug(slug or manifest_title or "task")
        if parent_workspace_root:
            root_base = Path(parent_workspace_root) / "subagents"
            prefix = "SA"
        else:
            root_base = root / "workspaces"
            prefix = "T"
        root_base.mkdir(parents=True, exist_ok=True)
        tid = task_id or _next_task_id(root_base, prefix)
        dirname = f"{tid}__{manifest_slug}"
        workspace = _dedupe_path(root_base / dirname)
        workspace.mkdir(parents=True, exist_ok=False)
        _append_jsonl(workspace / "turns.jsonl", {
            "timestamp": _now_iso(),
            "task_id": tid,
            "request": task_text,
            "display_request": canonical_text,
        })
        record = TaskWorkspace(
            task_id=tid,
            slug=manifest_slug,
            title=manifest_title,
            workspace_root=str(workspace),
            parent_task_id=parent_task_id,
        )
        payload: dict[str, Any] = asdict(record)
        payload.update({
            "session_id": sid,
            "logical_task_uuid": uuid.uuid4().hex,
            "created_at": _now_iso(),
            "updated_at": _now_iso(),
            "status": "active",
            "initial_request": task_text,
            "latest_request": task_text,
            "display_request": canonical_text,
        })
        _write_json_atomic(workspace / "task.json", payload)
        _update_status_for_task(file_base_path, sid, record)
        return record


def set_task_time_ledger_reference(
    workspace_root: str | Path,
    *,
    ledger_id: str,
    activation_payload: dict[str, Any],
) -> dict[str, Any]:
    """Persist a provenance-bearing reference after typed LLM activation."""

    task_json = Path(workspace_root) / "task.json"
    with _file_lock(_task_metadata_lock_path(workspace_root)):
        data = json.loads(task_json.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("invalid task metadata")
        logical_task_uuid = str(data.get("logical_task_uuid") or uuid.uuid4().hex)
        data["logical_task_uuid"] = logical_task_uuid
        canonical = json.dumps(
            activation_payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        reference = {
            "ledger_id": ledger_id,
            "logical_task_uuid": logical_task_uuid,
            "activation_payload_hash": hashlib.sha256(
                canonical.encode("utf-8")
            ).hexdigest(),
            "typed_time_activation": activation_payload,
        }
        data["time_awareness"] = reference
        data["updated_at"] = _now_iso()
        _write_json_atomic(task_json, data)
    return reference


def set_task_cost_budget(
    workspace_root: str | Path,
    activation: dict[str, Any],
) -> None:
    """Persist the resolved root-task cost ceiling for downstream workflows."""

    task_json = Path(workspace_root) / "task.json"
    payload = {
        key: value for key, value in activation.items()
        if key != "activation_payload_hash"
    }
    canonical = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    payload["activation_payload_hash"] = hashlib.sha256(
        canonical.encode("utf-8")
    ).hexdigest()
    with _file_lock(_task_metadata_lock_path(workspace_root)):
        data = json.loads(task_json.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("invalid task metadata")
        data["cost_budget_policy_version"] = 1
        data["cost_budget"] = payload
        data["updated_at"] = _now_iso()
        _write_json_atomic(task_json, data)


def get_task_cost_budget(
    workspace_root: str | Path,
) -> dict[str, Any] | None:
    """Load and validate the resolved root-task cost ceiling, when present."""

    task_json = Path(workspace_root) / "task.json"
    with _file_lock(_task_metadata_lock_path(workspace_root)):
        try:
            data = json.loads(task_json.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        if not isinstance(data, dict):
            raise ValueError("invalid task metadata")
        activation = data.get("cost_budget")
        if activation is None:
            if int(data.get("cost_budget_policy_version") or 0) >= 1:
                raise ValueError("versioned task cost budget is missing")
            return None
        if not isinstance(activation, dict):
            raise ValueError("invalid task cost budget")
        stored_payload_hash = str(activation.get("activation_payload_hash") or "")
        payload = {
            key: value for key, value in activation.items()
            if key != "activation_payload_hash"
        }
        canonical = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        if stored_payload_hash != hashlib.sha256(
            canonical.encode("utf-8")
        ).hexdigest():
            raise ValueError("task cost budget payload hash is invalid")
        try:
            ceiling = float(activation.get("ceiling_usd"))
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("invalid task cost budget ceiling") from exc
        if not math.isfinite(ceiling) or ceiling < 0:
            raise ValueError("invalid task cost budget ceiling")
        if str(activation.get("currency") or "") != "USD":
            raise ValueError("task cost budget currency must be USD")
        if str(activation.get("scope") or "") not in {
            "this_task", "all_future_tasks",
        }:
            raise ValueError("invalid task cost budget scope")
        request_hash = str(activation.get("request_sha256") or "")
        trusted_hashes = {
            hashlib.sha256(str(data.get(key) or "").encode("utf-8")).hexdigest()
            for key in ("initial_request", "latest_request")
            if data.get(key) is not None
        }
        if request_hash not in trusted_hashes:
            turns_path = Path(workspace_root) / "turns.jsonl"
            if turns_path.is_file():
                for line in turns_path.read_text(encoding="utf-8").splitlines():
                    if not line.strip():
                        continue
                    try:
                        turn = json.loads(line)
                    except json.JSONDecodeError as exc:
                        raise ValueError("invalid task turn history") from exc
                    if isinstance(turn, dict) and turn.get("request") is not None:
                        trusted_hashes.add(hashlib.sha256(
                            str(turn["request"]).encode("utf-8")
                        ).hexdigest())
        if request_hash not in trusted_hashes:
            raise ValueError("task cost budget request provenance is invalid")
        result = dict(activation)
        result["ceiling_usd"] = ceiling
        return result


def get_task_time_ledger_reference(
    workspace_root: str | Path,
) -> dict[str, Any] | None:
    """Load a validated trusted ledger reference from task metadata."""

    try:
        data = json.loads(
            (Path(workspace_root) / "task.json").read_text(encoding="utf-8")
        )
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    reference = data.get("time_awareness")
    if not isinstance(reference, dict):
        return None
    ledger_id = str(reference.get("ledger_id") or "")
    logical_task_uuid = str(reference.get("logical_task_uuid") or "")
    activation_hash = str(reference.get("activation_payload_hash") or "")
    activation_payload = reference.get("typed_time_activation")
    if not isinstance(activation_payload, dict):
        return None
    canonical = json.dumps(
        activation_payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    computed_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    if (
        re.fullmatch(r"[0-9a-f]{32}", ledger_id) is None
        or re.fullmatch(r"[0-9a-f]{32}", logical_task_uuid) is None
        or re.fullmatch(r"[0-9a-f]{64}", activation_hash) is None
        or activation_hash != computed_hash
        or logical_task_uuid != str(data.get("logical_task_uuid") or "")
    ):
        return None
    return {
        "ledger_id": ledger_id,
        "logical_task_uuid": logical_task_uuid,
        "activation_payload_hash": activation_hash,
        "typed_time_activation": activation_payload,
    }


def clear_task_time_ledger_reference(workspace_root: str | Path) -> None:
    """Remove a completed or explicitly disabled ledger reference."""

    task_json = Path(workspace_root) / "task.json"
    with _file_lock(_task_metadata_lock_path(workspace_root)):
        try:
            data = json.loads(task_json.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(data, dict) or "time_awareness" not in data:
            return
        data.pop("time_awareness", None)
        data["updated_at"] = _now_iso()
        _write_json_atomic(task_json, data)


def get_active_task_workspace(
    file_base_path: str | Path,
    session_id: str,
) -> TaskWorkspace | None:
    """Return the active top-level task workspace recorded in this session."""
    sid = sanitize_session_id(session_id)
    status = session_root(file_base_path, sid) / "status.json"
    try:
        data = json.loads(status.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    tasks = data.get("task_workspaces")
    if not isinstance(tasks, dict):
        return None

    task_id = data.get("active_task_id")
    active_workspace_root = str(data.get("active_workspace_root") or "")
    raw = None
    if active_workspace_root:
        active_path = str(Path(active_workspace_root).resolve())
        path_matches = [
            candidate
            for candidate in tasks.values()
            if isinstance(candidate, dict)
            and str(
                Path(str(candidate.get("workspace_root") or "")).resolve()
            )
            == active_path
        ]
        if len(path_matches) == 1:
            raw = path_matches[0]
            task_id = raw.get("task_id") or task_id
    if raw is None:
        raw = tasks.get(str(task_id)) if task_id else None
    if not _is_reusable_top_level_workspace(raw):
        raw = _latest_top_level_workspace(tasks)
        if raw is None:
            return None
        task_id = raw.get("task_id") or _task_id_from_workspace(raw)

    workspace_root = raw.get("workspace_root")
    return TaskWorkspace(
        task_id=str(task_id),
        slug=str(raw.get("slug") or _safe_slug(Path(str(workspace_root)).name)),
        title=str(raw.get("title") or "Task"),
        workspace_root=str(workspace_root),
        parent_task_id=(
            str(raw["parent_task_id"])
            if raw.get("parent_task_id") is not None
            else None
        ),
    )


def list_recent_task_workspaces(
    file_base_path: str | Path,
    session_id: str,
    *,
    limit: int = 5,
    exclude_workspace_root: str | Path | None = None,
) -> list[TaskWorkspace]:
    """Return up to ``limit`` reusable top-level task workspaces for this
    session, most-recently-updated first.

    Used to offer a continuation decision a *set* of prior workspaces rather
    than only the single active pointer, so a follow-up request can be matched
    to the relevant prior task even when the active pointer drifted to an
    unrelated turn. Subagent workspaces and entries whose directory no longer
    exists are skipped (they cannot be continued). ``exclude_workspace_root``
    drops one path from the result (e.g. a just-allocated empty scaffold).
    """
    sid = sanitize_session_id(session_id)
    status = session_root(file_base_path, sid) / "status.json"
    try:
        data = json.loads(status.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    tasks = data.get("task_workspaces")
    if not isinstance(tasks, dict):
        return []
    excluded = (
        os.path.abspath(os.path.expanduser(str(exclude_workspace_root)))
        if exclude_workspace_root
        else None
    )
    candidates = [
        raw for raw in tasks.values() if _is_reusable_top_level_workspace(raw)
    ]
    candidates.sort(
        key=lambda raw: (
            str(raw.get("updated_at") or ""),
            str(raw.get("workspace_root") or ""),
        ),
        reverse=True,
    )
    out: list[TaskWorkspace] = []
    for raw in candidates:
        workspace_root = str(raw.get("workspace_root") or "")
        if not workspace_root:
            continue
        if excluded and os.path.abspath(os.path.expanduser(workspace_root)) == excluded:
            continue
        task_id = raw.get("task_id") or _task_id_from_workspace(raw)
        out.append(
            TaskWorkspace(
                task_id=str(task_id) if task_id else "",
                slug=str(raw.get("slug") or _safe_slug(Path(workspace_root).name)),
                title=str(raw.get("title") or "Task"),
                workspace_root=workspace_root,
                parent_task_id=None,
            )
        )
        if len(out) >= max(1, limit):
            break
    return out


def record_task_workspace_turn(
    file_base_path: str | Path,
    session_id: str,
    workspace_root: str | Path,
    task_text: str,
    *,
    display_text: str | None = None,
) -> TaskWorkspace | None:
    """Record a follow-up turn on an existing task workspace."""
    sid = sanitize_session_id(session_id)
    with _file_lock(_session_lock_path(file_base_path, sid)):
        workspace = Path(workspace_root)
        task_json = workspace / "task.json"
        with _file_lock(_task_metadata_lock_path(workspace)):
            try:
                data = json.loads(task_json.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    return None
            except (OSError, json.JSONDecodeError):
                return None

            task_id = str(data.get("task_id") or "")
            if not task_id:
                return None
            canonical_text = canonical_task_text(display_text or task_text)
            _append_jsonl(workspace / "turns.jsonl", {
                "timestamp": _now_iso(),
                "task_id": task_id,
                "request": task_text,
                "display_request": canonical_text,
            })

            data["latest_request"] = task_text
            data["display_request"] = canonical_text
            data["updated_at"] = _now_iso()
            data["status"] = "active"
            data["logical_task_uuid"] = data.get("logical_task_uuid") or uuid.uuid4().hex
            _write_json_atomic(task_json, data)

        record = TaskWorkspace(
            task_id=task_id,
            slug=str(data.get("slug") or _safe_slug(workspace.name)),
            title=str(data.get("title") or _title_from_task(canonical_text)),
            workspace_root=str(workspace),
            parent_task_id=(
                str(data["parent_task_id"])
                if data.get("parent_task_id") is not None
                else None
            ),
        )
        _update_status_for_task(file_base_path, sid, record)
        return record


def rebind_active_task_workspace(
    file_base_path: str | Path,
    session_id: str,
    workspace_root: str | Path,
    *,
    task_id: str | None = None,
    parent_task_id: str | None = None,
    previous_workspace_root: str | Path | None = None,
    task_text: str | None = None,
) -> TaskWorkspace:
    """Point the current active task at ``workspace_root`` atomically."""
    with _file_lock(_session_lock_path(file_base_path, session_id)):
        return _rebind_active_task_workspace_locked(
            file_base_path,
            session_id,
            workspace_root,
            task_id=task_id,
            parent_task_id=parent_task_id,
            previous_workspace_root=previous_workspace_root,
            task_text=task_text,
        )


def _rebind_active_task_workspace_locked(
    file_base_path: str | Path,
    session_id: str,
    workspace_root: str | Path,
    *,
    task_id: str | None = None,
    parent_task_id: str | None = None,
    previous_workspace_root: str | Path | None = None,
    task_text: str | None = None,
) -> TaskWorkspace:
    """Point the current active task at ``workspace_root``.

    ``set_current_workspace`` is a runtime rebind: after it runs, tools,
    validators, session status, and durable plan state should agree on the
    same workspace.  This helper keeps the session manifest in sync without
    assuming that the target directory was originally created by
    :func:`reserve_task_workspace`.
    """
    sid = sanitize_session_id(session_id)
    workspace = Path(workspace_root)
    workspace.mkdir(parents=True, exist_ok=True)
    updated: dict[str, Any] = {}

    def update(data: dict[str, Any]) -> None:
        tasks = data.setdefault("task_workspaces", {})
        target_task_json: dict[str, Any] = {}
        with _file_lock(_task_metadata_lock_path(workspace)):
            try:
                loaded = json.loads(
                    (workspace / "task.json").read_text(encoding="utf-8")
                )
                if isinstance(loaded, dict):
                    target_task_json = loaded
            except (OSError, json.JSONDecodeError):
                pass
        target_task_id = str(target_task_json.get("task_id") or "")
        active_task_id = str(
            target_task_id or task_id or data.get("active_task_id") or ""
        )
        if not active_task_id:
            active_task_id = _task_id_from_workspace({"workspace_root": str(workspace)}) or "T001"

        status_key = active_task_id
        existing = None
        target = str(workspace.resolve())
        target_matches = [
            (key, raw)
            for key, raw in tasks.items()
            if isinstance(raw, dict)
            and str(Path(str(raw.get("workspace_root") or "")).resolve())
            == target
        ]
        if len(target_matches) == 1:
            status_key, existing = target_matches[0]
        if target_task_id and not isinstance(existing, dict):
            colliding = tasks.get(active_task_id)
            if (
                isinstance(colliding, dict)
                and str(Path(str(colliding.get("workspace_root") or "")).resolve())
                != target
            ):
                path_digest = hashlib.sha256(target.encode("utf-8")).hexdigest()[:12]
                status_key = f"{active_task_id}/{workspace.name}-{path_digest}"
        if (
            not isinstance(existing, dict)
            and not target_task_id
            and previous_workspace_root
        ):
            previous = str(Path(previous_workspace_root).resolve())
            exact_matches = [
                (key, raw)
                for key, raw in tasks.items()
                if isinstance(raw, dict)
                and str(Path(str(raw.get("workspace_root") or "")).resolve())
                == previous
            ]
            if len(exact_matches) == 1:
                status_key, existing = exact_matches[0]
        if not isinstance(existing, dict) and not target_task_id:
            candidate = tasks.get(status_key)
            if isinstance(candidate, dict) and (
                candidate.get("parent_task_id") is None
                if parent_task_id is None
                else str(candidate.get("parent_task_id") or "")
                == str(parent_task_id)
            ):
                existing = candidate
        if not isinstance(existing, dict) and not target_task_id:
            matches = [
                (key, raw)
                for key, raw in tasks.items()
                if isinstance(raw, dict)
                and str(raw.get("task_id") or "") == active_task_id
                and (
                    parent_task_id is None
                    or str(raw.get("parent_task_id") or "") == parent_task_id
                )
            ]
            if len(matches) == 1:
                status_key, existing = matches[0]
        if not isinstance(existing, dict):
            existing = {}
        old_workspace = str(
            (workspace if target_task_id else None)
            or existing.get("workspace_root")
            or previous_workspace_root
            or (data.get("active_workspace_root") if parent_task_id is None else "")
            or ""
        )
        old_task_json: dict[str, Any] = {}
        if old_workspace:
            try:
                loaded = json.loads((Path(old_workspace) / "task.json").read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    old_task_json = loaded
            except (OSError, json.JSONDecodeError):
                old_task_json = {}

        canonical_text = canonical_task_text(task_text or old_task_json.get("latest_request") or "")
        title = str(
            existing.get("title")
            or old_task_json.get("title")
            or _title_from_task(canonical_text)
            or "Task"
        )
        slug = str(existing.get("slug") or old_task_json.get("slug") or _safe_slug(workspace.name))
        resolved_parent_task_id = parent_task_id
        if resolved_parent_task_id is None:
            resolved_parent_task_id = existing.get(
                "parent_task_id", old_task_json.get("parent_task_id")
            )
        if resolved_parent_task_id is not None:
            resolved_parent_task_id = str(resolved_parent_task_id)
        record = TaskWorkspace(
            task_id=active_task_id,
            slug=slug,
            title=title,
            workspace_root=str(workspace),
            parent_task_id=resolved_parent_task_id,
        )
        if (
            (not isinstance(existing, dict) or not existing)
            and status_key == active_task_id
        ):
            status_key = _status_key_for_task(record)

        now = _now_iso()
        task_payload: dict[str, Any] = dict(old_task_json)
        task_payload.update(asdict(record))
        task_payload.setdefault("session_id", sid)
        task_payload.setdefault("created_at", now)
        task_payload["updated_at"] = now
        task_payload["status"] = "active"
        if task_text is not None:
            task_payload.setdefault("initial_request", task_text)
            task_payload["latest_request"] = task_text
            task_payload["display_request"] = canonical_text
        else:
            task_payload.setdefault("initial_request", old_task_json.get("initial_request") or "")
            task_payload.setdefault("latest_request", old_task_json.get("latest_request") or "")
            task_payload.setdefault("display_request", canonical_text)
        task_json = workspace / "task.json"
        with _file_lock(_task_metadata_lock_path(workspace)):
            try:
                current_task = json.loads(task_json.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                current_task = {}
            if isinstance(current_task, dict):
                for key in (
                    "cost_budget",
                    "cost_budget_policy_version",
                    "time_awareness",
                    "logical_task_uuid",
                ):
                    if key in current_task:
                        task_payload[key] = current_task[key]
            # Usage identity must exist before optional time-budget activation.
            task_payload["logical_task_uuid"] = (
                task_payload.get("logical_task_uuid") or uuid.uuid4().hex
            )
            _write_json_atomic(task_json, task_payload)

        tasks[status_key] = {
            "task_id": active_task_id,
            "slug": slug,
            "title": title,
            "workspace_root": str(workspace),
            "parent_task_id": resolved_parent_task_id,
            "updated_at": now,
        }
        if resolved_parent_task_id is None:
            data["active_task_id"] = active_task_id
            data["active_workspace_root"] = str(workspace)
            data["current_workspace_root"] = str(workspace)
        data["last_run_datetime"] = now
        updated["record"] = record
        updated["active_plan_path"] = (
            None if target_task_id else data.get("active_plan_path")
        )
        updated["target_had_identity"] = bool(target_task_id)

    _mutate_session_status(file_base_path, sid, update)
    record = updated["record"]
    active_plan_path = Path(str(updated.get("active_plan_path") or ""))
    if (
        not updated.get("target_had_identity")
        and str(active_plan_path) != "."
        and active_plan_path.exists()
    ):
        try:
            plan_doc = json.loads(active_plan_path.read_text(encoding="utf-8"))
            raw_plan = plan_doc.get("plan") if isinstance(plan_doc, dict) else None
            if isinstance(raw_plan, dict):
                save_task_plan_payload(
                    file_base_path,
                    sid,
                    workspace,
                    raw_plan,
                    task_id=record.task_id,
                    task_slug=record.slug,
                )
        except (OSError, json.JSONDecodeError):
            pass
    elif updated.get("target_had_identity"):
        target_plan_path = task_plan_path(workspace)
        target_plan_doc = load_task_plan_payload(workspace)
        target_plan = (
            target_plan_doc.get("plan")
            if isinstance(target_plan_doc, dict)
            and isinstance(target_plan_doc.get("plan"), dict)
            else target_plan_doc
        )
        _update_status_for_plan(
            file_base_path,
            sid,
            workspace,
            plan_path=target_plan_path if target_plan is not None else None,
            plan_payload=target_plan,
            task_id=record.task_id,
        )

    return record


def task_plan_path(workspace_root: str | Path) -> Path:
    """Return the canonical durable plan path for a task workspace."""
    return Path(workspace_root) / TASK_PLAN_FILE


def load_task_plan_payload(workspace_root: str | Path) -> dict[str, Any] | None:
    """Load a task workspace's persisted plan payload, if present."""
    path = task_plan_path(workspace_root)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def save_task_plan_payload(
    file_base_path: str | Path,
    session_id: str,
    workspace_root: str | Path,
    plan_payload: dict[str, Any],
    *,
    task_id: str | None = None,
    task_slug: str | None = None,
) -> Path:
    """Persist a task plan beside ``task.json`` and update session status.

    The workspace file is the authoritative copy. ``status.json`` receives only
    lightweight active-plan pointers and progress fields for dashboards and
    recovery.
    """
    with _file_lock(_session_lock_path(file_base_path, session_id)):
        workspace = Path(workspace_root)
        path = task_plan_path(workspace)
        payload = {
            "schema_version": 1,
            "kind": "copanion_task_plan",
            "session_id": sanitize_session_id(session_id),
            "task_id": task_id,
            "task_slug": task_slug,
            "workspace_root": str(workspace),
            "updated_at": _now_iso(),
            "plan": plan_payload,
        }
        _write_json_atomic(path, payload)
        _update_status_for_plan(
            file_base_path,
            session_id,
            workspace,
            plan_path=path,
            plan_payload=plan_payload,
            task_id=task_id,
        )
        return path


def refresh_task_plan_status(
    file_base_path: str | Path,
    session_id: str,
    workspace_root: str | Path,
    plan_payload: dict[str, Any],
    *,
    task_id: str | None = None,
) -> None:
    """Refresh session status for an existing workspace plan without rewriting it."""
    _update_status_for_plan(
        file_base_path,
        session_id,
        Path(workspace_root),
        plan_path=task_plan_path(workspace_root),
        plan_payload=plan_payload,
        task_id=task_id,
    )


def delete_task_plan_payload(
    file_base_path: str | Path,
    session_id: str,
    workspace_root: str | Path,
    *,
    task_id: str | None = None,
) -> None:
    """Delete the active task's durable plan and clear status pointers."""
    with _file_lock(_session_lock_path(file_base_path, session_id)):
        workspace = Path(workspace_root)
        try:
            task_plan_path(workspace).unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass
        _update_status_for_plan(
            file_base_path,
            session_id,
            workspace,
            plan_path=None,
            plan_payload=None,
            task_id=task_id,
        )


def clear_session_active_plan(
    file_base_path: str | Path,
    session_id: str,
) -> None:
    """Clear only session-level active-plan dashboard fields.

    This is used at a new task boundary. It intentionally does not delete any
    existing task workspace's ``plan.json`` because old plans are task records.
    """
    def update(data: dict[str, Any]) -> None:
        for key in (
            "active_plan_path",
            "active_plan_goal",
            "active_plan_progress",
            "active_plan_updated_at",
        ):
            data.pop(key, None)
        data["last_run_datetime"] = _now_iso()

    _mutate_session_status(file_base_path, session_id, update)


def legacy_user_files_dirs(file_base_path: str | Path, session_id: str) -> Iterable[Path]:
    yield user_files_path(file_base_path, session_id)
    yield Path(file_base_path) / "user-files" / sanitize_session_id(session_id)


def canonical_task_text(task_text: str | None) -> str:
    """Return the user-visible task embedded in an orchestration prompt.

    Batch runners and debug harnesses often prepend operational instructions
    before the real task. Workspace names should describe the user's objective,
    while full prompts remain preserved in ``task.json`` / ``turns.jsonl``.
    """
    text = (task_text or "").strip()
    if not text:
        return ""

    # Common machine-readable and markdown labels. Prefer the final labelled
    # task block so a runner can include setup instructions above it.
    label_patterns = (
        r"(?ims)^#+\s*(?:task|user task|original task|prompt)\s*:?\s*$\s*(.+)$",
        r"(?ims)^\s*(?:Task|User task|Original task|Prompt)\s+[A-Za-z0-9_.-]+\s*:\s*$\s*(.+)$",
        r"(?ims)^\s*(?:Task|User task|Original task|Prompt)\s*:\s*$\s*(.+)$",
    )
    for pattern in label_patterns:
        matches = list(re.finditer(pattern, text))
        if matches:
            candidate = matches[-1].group(1).strip()
            if candidate:
                return _trim_harness_trailer(candidate)

    # Skill-routed tasks often begin with an explicit bracket tag, e.g.
    # "[deep research]" or "[data analysis]". If a debug/batch harness adds
    # operational preface text above the tag, prefer the tagged user objective
    # for workspace titles/slugs while preserving the full request elsewhere.
    tag_match = re.search(r"(?im)^\s*\[[^\]\n]{2,80}\]", text)
    if tag_match and tag_match.start() > 0:
        candidate = text[tag_match.start() :].strip()
        if candidate:
            return _trim_harness_trailer(candidate)

    # If a short harness paragraph is separated from the user prompt by a blank
    # line, use the last paragraph when it carries clear task intent.
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    if len(paragraphs) > 1:
        last = paragraphs[-1]
        lower_prefix = paragraphs[0].lower()
        runnerish = any(
            token in lower_prefix
            for token in (
                "task execution",
                "debugging",
                "complete the user task",
                "do not modify",
                "preserve the task",
                "use the active",
            )
        )
        if runnerish and len(last) >= 4:
            return _trim_harness_trailer(last)

    return _trim_harness_trailer(text)


def _trim_harness_trailer(text: str) -> str:
    text = text.strip()
    # Drop trailing parenthetical runtime annotations such as "(stream=True)"
    # that are logged by launchers, not provided by the user.
    text = re.sub(r"\s*\((?:stream|debug|json_events?)\s*=\s*(?:True|False)\)\s*$", "", text)
    return text.strip()


def _update_status_for_task(
    file_base_path: str | Path,
    session_id: str,
    task: TaskWorkspace,
) -> None:
    def update(data: dict[str, Any]) -> None:
        tasks = data.setdefault("task_workspaces", {})
        status_key = _status_key_for_task(task)
        tasks[status_key] = {
            "task_id": task.task_id,
            "slug": task.slug,
            "title": task.title,
            "workspace_root": task.workspace_root,
            "parent_task_id": task.parent_task_id,
            "updated_at": _now_iso(),
        }
        if task.parent_task_id is None:
            data["active_task_id"] = task.task_id
            data["active_workspace_root"] = task.workspace_root
            data["current_workspace_root"] = task.workspace_root
        data["last_run_datetime"] = _now_iso()

    _mutate_session_status(file_base_path, session_id, update)


def _update_status_for_plan(
    file_base_path: str | Path,
    session_id: str,
    workspace_root: str | Path,
    *,
    plan_path: Path | None,
    plan_payload: dict[str, Any] | None,
    task_id: str | None = None,
) -> None:
    def update(data: dict[str, Any]) -> None:
        tasks = data.setdefault("task_workspaces", {})
        workspace_str = str(workspace_root)
        matched_key = None
        if task_id and str(task_id) in tasks:
            candidate = tasks[str(task_id)]
            if (
                isinstance(candidate, dict)
                and str(candidate.get("workspace_root") or "") == workspace_str
            ):
                matched_key = str(task_id)
        if matched_key is None:
            for key, raw in tasks.items():
                if isinstance(raw, dict) and str(raw.get("workspace_root") or "") == workspace_str:
                    matched_key = str(key)
                    break
        active_workspace = str(data.get("active_workspace_root") or "")
        is_active_top_level_plan = (
            (active_workspace and active_workspace == workspace_str)
            or (not active_workspace and matched_key is not None and "/" not in matched_key)
        )

        if plan_payload is not None and plan_path is not None:
            goal = str(plan_payload.get("goal") or "Task plan")
            progress = _plan_progress_summary(plan_payload)
            plan_info = {
                "plan_path": str(plan_path),
                "plan_goal": goal,
                "plan_progress": progress,
                "plan_updated_at": _now_iso(),
            }
            if matched_key is not None and isinstance(tasks.get(matched_key), dict):
                tasks[matched_key].update(plan_info)
            if is_active_top_level_plan:
                data["active_plan_path"] = str(plan_path)
                data["active_plan_goal"] = goal
                data["active_plan_progress"] = progress
                data["active_plan_updated_at"] = plan_info["plan_updated_at"]
        else:
            if matched_key is not None and isinstance(tasks.get(matched_key), dict):
                for key in ("plan_path", "plan_goal", "plan_progress", "plan_updated_at"):
                    tasks[matched_key].pop(key, None)
            active_plan_path = str(data.get("active_plan_path") or "")
            this_plan_path = str(task_plan_path(workspace_root))
            if (
                is_active_top_level_plan
                or not active_plan_path
                or active_plan_path == this_plan_path
            ):
                for key in (
                    "active_plan_path",
                    "active_plan_goal",
                    "active_plan_progress",
                    "active_plan_updated_at",
                ):
                    data.pop(key, None)

        data["last_run_datetime"] = _now_iso()

    _mutate_session_status(file_base_path, session_id, update)


def _plan_progress_summary(plan_payload: dict[str, Any]) -> str:
    steps = plan_payload.get("steps") or []
    if not isinstance(steps, list):
        return "0/0 done"
    done = 0
    total = 0
    for raw in steps:
        if not isinstance(raw, dict):
            continue
        total += 1
        if raw.get("status") in {"done", "skipped"}:
            done += 1
    return f"{done}/{total} done"


def _status_key_for_task(task: TaskWorkspace) -> str:
    if task.parent_task_id:
        return f"{task.parent_task_id}/{task.task_id}/{Path(task.workspace_root).name}"
    return task.task_id


def _is_reusable_top_level_workspace(raw: Any) -> bool:
    if not isinstance(raw, dict):
        return False
    if raw.get("parent_task_id") is not None:
        return False
    workspace_root = raw.get("workspace_root")
    return bool(workspace_root and Path(str(workspace_root)).is_dir())


def _task_id_from_workspace(raw: dict[str, Any]) -> str | None:
    task_id = raw.get("task_id")
    if task_id:
        return str(task_id)
    workspace_root = raw.get("workspace_root")
    if not workspace_root:
        return None
    match = re.match(r"^([A-Z]+\d+)(?:__|$)", Path(str(workspace_root)).name)
    return match.group(1) if match else None


def _latest_top_level_workspace(tasks: dict[str, Any]) -> dict[str, Any] | None:
    candidates = [
        raw for raw in tasks.values()
        if _is_reusable_top_level_workspace(raw)
    ]
    if not candidates:
        return None

    def _sort_key(raw: dict[str, Any]) -> tuple[str, str]:
        updated = str(raw.get("updated_at") or "")
        workspace_root = str(raw.get("workspace_root") or "")
        return updated, workspace_root

    return max(candidates, key=_sort_key)


def _next_task_id(root_base: Path, prefix: str) -> str:
    highest = 0
    pattern = re.compile(rf"^{re.escape(prefix)}(\d+)(?:__|$)")
    for child in root_base.iterdir() if root_base.exists() else []:
        m = pattern.match(child.name)
        if m:
            highest = max(highest, int(m.group(1)))
    return f"{prefix}{highest + 1:03d}"


def _safe_slug(raw: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9]+", "-", raw.lower()).strip("-")
    return slug[:60].strip("-") or "task"


def _title_from_task(task_text: str) -> str:
    text = re.sub(r"\s+", " ", (task_text or "").strip())
    return text[:100] or "Task"


def _dedupe_path(path: Path) -> Path:
    if not path.exists():
        return path
    stem = path.name
    for idx in range(2, 10_000):
        candidate = path.parent / f"{stem}-{idx}"
        if not candidate.exists():
            return candidate
    raise RuntimeError(f"could not allocate unique workspace under {path.parent}")


def _append_jsonl(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n")


def _task_metadata_lock_path(workspace_root: str | Path) -> Path:
    return Path(workspace_root) / ".copanion" / "task-metadata.lock"


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    try:
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def _mutate_session_status(
    file_base_path: str | Path,
    session_id: str,
    update: Callable[[dict[str, Any]], None],
) -> Path:
    with _file_lock(_session_lock_path(file_base_path, session_id)):
        root = _ensure_session_unlocked(file_base_path, session_id)
        status = root / "status.json"
        try:
            data = json.loads(status.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                data = {"session_id": sanitize_session_id(session_id)}
        except (OSError, json.JSONDecodeError):
            data = {"session_id": sanitize_session_id(session_id)}
        update(data)
        _write_json_atomic(status, data)
    return root


def _process_lock_for(path: Path) -> threading.RLock:
    key = str(path.resolve())
    with _PROCESS_LOCKS_GUARD:
        return _PROCESS_LOCKS.setdefault(key, threading.RLock())


@contextmanager
def _file_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    process_lock = _process_lock_for(path)
    key = str(path.resolve())
    with process_lock:
        held = getattr(_HELD_FILE_LOCKS, "paths", set())
        if key in held:
            yield
            return
        with path.open("a+b") as handle:
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            _HELD_FILE_LOCKS.paths = {*held, key}
            try:
                yield
            finally:
                _HELD_FILE_LOCKS.paths = held
                if fcntl is not None:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")
