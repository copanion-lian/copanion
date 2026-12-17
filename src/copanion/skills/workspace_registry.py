"""Persistent registry of recently-used research workspaces.

A single shared ``.active_workspace`` JSON document at
``FILE_BASE_PATH`` root holds up to ``MAX_ENTRIES`` records. Each
record describes one workspace the agent has touched: the originating
task description, the on-disk path, the slug, and timestamps. The
registry is consulted by:

  * the ``lookup_workspaces`` tool (so the agent / LLM can decide
    whether to continue a prior workspace or create a new one), and
  * ``SkillExecutor._resolve_task_workspace`` (as the primary fast path
    when the agent has not yet picked a workspace).

Concurrency safety
==================

Multiple agent processes may share the same ``FILE_BASE_PATH``. The
registry uses an advisory ``fcntl.flock`` for the read-modify-write
critical section and ``os.replace`` for atomic publication of the
new file contents. Two concurrent ``record()`` calls serialise on
the lock; neither loses its update.

If ``fcntl`` is unavailable (non-POSIX), the lock degrades to a
best-effort no-op and the atomic rename alone is relied on. Two
concurrent writes can then race the read-side of the cycle, but the
worst observed outcome is one process's update being overwritten —
the file itself is never corrupted.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from loguru import logger

try:
    import fcntl

    _HAS_FLOCK = True
except ImportError:  # pragma: no cover — fcntl missing on Windows
    fcntl = None  # type: ignore[assignment]
    _HAS_FLOCK = False


# In-process lock keyed by registry-file path. ``fcntl.flock`` only
# serialises across distinct processes; threads within one process
# need a Python-level mutex to avoid racing the create-then-open
# sequence below. Keyed by absolute path so two registries pointing
# at the same file still share one critical section.
_PROCESS_LOCKS_LOCK = threading.Lock()
_PROCESS_LOCKS: Dict[str, threading.Lock] = {}


def _process_lock_for(path: Path) -> threading.Lock:
    key = str(path.resolve()) if path.exists() else str(path)
    with _PROCESS_LOCKS_LOCK:
        lock = _PROCESS_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PROCESS_LOCKS[key] = lock
        return lock


# Filename of the registry document at the FILE_BASE_PATH root. Kept
# the same as the legacy single-file name so an upgrade is in-place.
ACTIVE_WORKSPACE_FILE = ".active_workspace"

# Cap entries to avoid unbounded growth. LRU eviction keeps the file
# small while preserving recent history. 100 covers months of normal
# research-task usage at one new workspace per day.
MAX_ENTRIES = 100

# Truncate stored task descriptions so the file stays small even when
# users paste large multi-line prompts.
_DESC_PREVIEW_CHARS = 600


@dataclass
class WorkspaceEntry:
    """One row in the registry."""

    task_hash: str
    path: str
    slug: str = ""
    task_description: str = ""
    created_at: float = field(default_factory=time.time)
    last_used_at: float = field(default_factory=time.time)
    metadata: Dict[str, Any] = field(default_factory=dict)

    def touch(self) -> None:
        """Bump ``last_used_at`` to mark this entry as recently active."""
        self.last_used_at = time.time()


class WorkspaceRegistry:
    """Read/write the ``.active_workspace`` JSON document.

    Construction is cheap; instances are stateless beyond the file
    path. Each method opens, locks, reads, mutates, and atomically
    writes back. Callers don't need their own coordination.
    """

    def __init__(self, file_base_path: Optional[str] = None) -> None:
        base = file_base_path or os.environ.get("FILE_BASE_PATH", "")
        if not base:
            self._path: Optional[Path] = None
        else:
            self._path = Path(base) / ACTIVE_WORKSPACE_FILE

    # ── Public API ──────────────────────────────────────────────────

    @property
    def is_enabled(self) -> bool:
        """``False`` when ``FILE_BASE_PATH`` is unset — registry is a
        no-op in that case."""
        return self._path is not None

    def load(self) -> List[WorkspaceEntry]:
        """Return all entries, most-recently-used first."""
        if not self.is_enabled:
            return []
        with self._open_locked("r") as fh:
            entries = self._read_locked(fh)
        return sorted(entries, key=lambda e: e.last_used_at, reverse=True)

    def get_by_task_hash(self, task_hash: str) -> Optional[WorkspaceEntry]:
        """Return the entry matching ``task_hash`` (and confirm the
        path still exists on disk)."""
        for entry in self.load():
            if entry.task_hash == task_hash and os.path.isdir(entry.path):
                return entry
        return None

    def get_by_path(self, path: str) -> Optional[WorkspaceEntry]:
        for entry in self.load():
            if entry.path == path:
                return entry
        return None

    def is_owned_by_other_live_task(
        self, path: str, current_task_hash: str
    ) -> Optional[WorkspaceEntry]:
        """If ``path`` is recorded as owned by a *different* task whose
        recording process is still alive, return that owner entry.

        Returns ``None`` when the path is unowned, owned by the same
        task, or owned by a task whose process has exited (a completed
        task whose workspace can legitimately be resumed). Liveness is
        determined from ``metadata['owner_pid']`` stamped at ``record``
        time.

        This is the single source of truth for the "concurrent
        cross-task workspace collision" guard so the rule is the same
        whether the rebind comes from ``set_current_workspace`` (LLM
        tool) or from an internal executor path.
        """
        owner = self.get_by_path(path)
        if owner is None or not owner.task_hash:
            return None
        if owner.task_hash == current_task_hash:
            return None
        owner_pid = owner.metadata.get("owner_pid") if owner.metadata else None
        if not _is_pid_alive(owner_pid):
            return None
        return owner

    def record(
        self,
        *,
        task_hash: str,
        path: str,
        slug: str = "",
        task_description: str = "",
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Optional[WorkspaceEntry]:
        """Insert or update an entry under the lock.

        Existing entries with the same ``task_hash`` are updated in-
        place (path / metadata refreshed, ``last_used_at`` bumped).
        New entries are appended. The list is truncated to
        ``MAX_ENTRIES`` by evicting the least-recently-used row.

        Returns the persisted entry, or ``None`` when the registry is
        disabled or the I/O failed (the caller should treat that as
        non-fatal — workspace resolution still works without the
        registry).
        """
        if not self.is_enabled or not path or not task_hash:
            return None
        try:
            with self._open_locked("r+") as fh:
                entries = self._read_locked(fh)
                entry = self._upsert(
                    entries,
                    task_hash=task_hash,
                    path=path,
                    slug=slug,
                    task_description=task_description[:_DESC_PREVIEW_CHARS],
                    metadata=metadata or {},
                )
                self._write_locked(entries, fh)
                return entry
        except OSError as e:
            logger.debug(f"WorkspaceRegistry.record failed: {e}")
            return None

    def touch(self, task_hash: str) -> None:
        """Refresh ``last_used_at`` for an existing entry. Silent no-op
        when the entry is absent."""
        if not self.is_enabled:
            return
        try:
            with self._open_locked("r+") as fh:
                entries = self._read_locked(fh)
                for e in entries:
                    if e.task_hash == task_hash:
                        e.touch()
                        self._write_locked(entries, fh)
                        return
        except OSError as e:
            logger.debug(f"WorkspaceRegistry.touch failed: {e}")

    # ── Internal helpers ────────────────────────────────────────────

    def _upsert(
        self,
        entries: List[WorkspaceEntry],
        *,
        task_hash: str,
        path: str,
        slug: str,
        task_description: str,
        metadata: Dict[str, Any],
    ) -> WorkspaceEntry:
        """Insert or merge a row into ``entries`` (in place)."""
        # Always stamp the recording process's PID so a later rebind
        # attempt can tell whether the recorded owner is still alive
        # (concurrent collision) or has exited (legitimate resume).
        merged_metadata = dict(metadata)
        merged_metadata.setdefault("owner_pid", os.getpid())
        for existing in entries:
            if existing.task_hash == task_hash:
                existing.path = path
                if slug:
                    existing.slug = slug
                if task_description:
                    existing.task_description = task_description
                # Refresh owner_pid every time this task touches its
                # own entry: the current process is the live owner.
                merged = dict(existing.metadata)
                merged.update(merged_metadata)
                existing.metadata = merged
                existing.touch()
                return existing
        new_entry = WorkspaceEntry(
            task_hash=task_hash,
            path=path,
            slug=slug or _slug_from_path(path),
            task_description=task_description,
            metadata=merged_metadata,
        )
        entries.append(new_entry)
        # LRU eviction once we exceed the cap.
        if len(entries) > MAX_ENTRIES:
            entries.sort(key=lambda e: e.last_used_at, reverse=True)
            del entries[MAX_ENTRIES:]
        return new_entry

    def _open_locked(self, mode: str):
        """Open the registry file with an exclusive advisory lock.

        Acquires two locks in this order:
          1. Process-wide ``threading.Lock`` keyed by the registry
             path. Serialises threads within the same Python process
             — fcntl alone does not, because flock semantics treat
             same-process FDs as the same lock holder.
          2. ``fcntl.LOCK_EX`` on the open file descriptor. Serialises
             across distinct processes (the realistic deployment).

        Creates the file with an empty document if absent. The
        existence check is inside the threading-lock so two threads
        cannot both enter the truncating ``"w"`` branch.
        """
        assert self._path is not None
        proc_lock = _process_lock_for(self._path)
        proc_lock.acquire()
        try:
            # ``r+`` requires the file to exist; create it inside the
            # threading lock so we don't race ourselves.
            if not self._path.exists():
                try:
                    self._path.parent.mkdir(parents=True, exist_ok=True)
                    with self._path.open("w", encoding="utf-8") as init_fh:
                        json.dump({"version": 1, "entries": []}, init_fh)
                except FileExistsError:
                    pass  # raced with a peer process that just created it
            fh = self._path.open(mode, encoding="utf-8")
            if _HAS_FLOCK:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)  # type: ignore[union-attr]
                except OSError:
                    # Lock failed (e.g. NFS, exotic FS) — proceed without.
                    pass
        except Exception:
            proc_lock.release()
            raise
        return _LockedFile(fh, proc_lock)

    def _read_locked(self, fh: "_LockedFile") -> List[WorkspaceEntry]:
        """Parse the registry from an already-locked file handle."""
        fh.handle.seek(0)
        raw = fh.handle.read()
        if not raw.strip():
            return []
        try:
            doc = json.loads(raw)
        except json.JSONDecodeError as e:
            logger.warning(
                f"WorkspaceRegistry: malformed JSON at {self._path}: {e} — "
                f"resetting to empty"
            )
            return []
        if not isinstance(doc, dict):
            return []
        rows = doc.get("entries", [])
        if not isinstance(rows, list):
            return []
        out: List[WorkspaceEntry] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                out.append(WorkspaceEntry(
                    task_hash=str(row.get("task_hash", "")),
                    path=str(row.get("path", "")),
                    slug=str(row.get("slug", "")),
                    task_description=str(row.get("task_description", "")),
                    created_at=float(row.get("created_at", time.time())),
                    last_used_at=float(row.get("last_used_at", time.time())),
                    metadata=dict(row.get("metadata", {}) or {}),
                ))
            except (TypeError, ValueError):
                continue
        return out

    def _write_locked(self, entries: List[WorkspaceEntry], fh: Optional["_LockedFile"] = None) -> None:
        """Atomically replace the registry contents."""
        assert self._path is not None
        doc = {
            "version": 1,
            "entries": [asdict(e) for e in entries],
        }
        if not _HAS_FLOCK and fh is not None:
            # Windows cannot replace a file while this process still has it
            # open. The in-process lock above still serializes local threads,
            # so update the locked handle in place instead of failing with
            # WinError 5.
            fh.handle.seek(0)
            fh.handle.truncate()
            json.dump(doc, fh.handle, indent=2, sort_keys=False)
            fh.handle.flush()
            try:
                os.fsync(fh.handle.fileno())
            except OSError:
                pass
            return

        # Write to a temp file in the same directory so ``os.replace``
        # is atomic (works across all POSIX filesystems we care about).
        fd, tmp = tempfile.mkstemp(
            prefix=ACTIVE_WORKSPACE_FILE + ".",
            suffix=".tmp",
            dir=str(self._path.parent),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                json.dump(doc, out, indent=2, sort_keys=False)
            os.replace(tmp, self._path)
        except Exception:
            # Best-effort cleanup so we don't leak temp files.
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise


class _LockedFile:
    """Context manager that releases both the file lock (fcntl) and
    the in-process threading lock on exit."""

    def __init__(self, handle: Any, proc_lock: threading.Lock) -> None:
        self.handle = handle
        self._proc_lock = proc_lock

    def __enter__(self) -> "_LockedFile":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        try:
            if _HAS_FLOCK:
                try:
                    fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)  # type: ignore[union-attr]
                except OSError:
                    pass
            try:
                self.handle.close()
            except OSError:
                pass
        finally:
            self._proc_lock.release()


def _slug_from_path(path: str) -> str:
    """Best-effort slug extraction from a workspace path.

    For the standard layout ``research/<slug>/workspace`` this returns
    the project name; for other layouts it returns the leaf
    directory.
    """
    p = Path(path)
    if p.name == "workspace" and p.parent.name:
        return p.parent.name
    return p.name


def _is_pid_alive(pid: Any) -> bool:
    """Return ``True`` when ``pid`` corresponds to a process this user
    can observe on the local system.

    Used by the workspace-collision guard to distinguish a *concurrent*
    cross-task rebind (owner process still running — refuse) from a
    *resume* (owner process exited — allow). Returns ``False`` for
    ``None`` / non-int values, for our own PID (an entry stamped by
    this process can be re-recorded freely), and for any pid whose
    existence check raises ``ProcessLookupError``. ``PermissionError``
    is treated as alive — the process exists, we just can't signal it.
    """
    if pid is None:
        return False
    try:
        pid_int = int(pid)
    except (TypeError, ValueError):
        return False
    if pid_int <= 0:
        return False
    if pid_int == os.getpid():
        # The current process owns this entry; not a "foreign" owner.
        return False
    try:
        os.kill(pid_int, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # Process exists but we can't signal it — still alive.
        return True
    except OSError:
        # Unknown errno — fail open to avoid blocking legitimate work.
        return False
    return True


__all__ = [
    "ACTIVE_WORKSPACE_FILE",
    "MAX_ENTRIES",
    "WorkspaceEntry",
    "WorkspaceRegistry",
]
