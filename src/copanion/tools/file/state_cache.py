"""LRU file-stat cache for staleness detection.

The agent reads files repeatedly during long sessions. Without tracking,
we can't tell when the user (or another process) has edited a file since
the last read. ``FileStateCache`` records ``(mtime_ns, size_bytes)`` per
path and lets the read tool detect stale entries on subsequent reads.

Thread model: the parallel tool orchestrator may fire concurrent reads of
different files, so all public methods are ``async`` and guard the LRU
with an ``asyncio.Lock``. The lock is held only for dict mutation, not
across I/O.
"""

from __future__ import annotations

import asyncio
import os
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional


@dataclass(frozen=True)
class FileFingerprint:
    """Snapshot of file identity at a given observation time."""

    mtime_ns: int
    size_bytes: int


class FileStateCache:
    """LRU cache of per-path fingerprints with staleness queries.

    ``maxsize`` bounds memory; oldest entries drop out when it's reached.
    Paths are normalised via ``Path.resolve()`` + ``os.path.normcase`` so
    symlinks and case differences collapse to a single key.
    """

    def __init__(self, maxsize: int = 256) -> None:
        self._lru: "OrderedDict[str, FileFingerprint]" = OrderedDict()
        self._maxsize = max(1, int(maxsize))
        self._lock = asyncio.Lock()

    # ── Public API ─────────────────────────────────────────────────────

    async def record_read(self, abs_path: str) -> Optional[FileFingerprint]:
        """Stat ``abs_path`` and cache its fingerprint.

        Returns the recorded fingerprint, or ``None`` if the file doesn't
        exist (we don't cache misses — next call will try again).
        """
        key = _normalize(abs_path)
        fp = _stat_fingerprint(abs_path)
        if fp is None:
            return None
        async with self._lock:
            self._lru[key] = fp
            self._lru.move_to_end(key)
            while len(self._lru) > self._maxsize:
                self._lru.popitem(last=False)
        return fp

    async def is_stale(self, abs_path: str) -> Optional[bool]:
        """Check whether the cached fingerprint matches reality.

        Returns:
            ``True`` — cached and the file has changed since.
            ``False`` — cached and unchanged.
            ``None`` — never tracked (or the file has been deleted and
            we had no record of it).
        """
        key = _normalize(abs_path)
        async with self._lock:
            cached = self._lru.get(key)
        if cached is None:
            return None
        current = _stat_fingerprint(abs_path)
        if current is None:
            return True # file deleted since we last saw it
        return (current.mtime_ns, current.size_bytes) != (cached.mtime_ns, cached.size_bytes)

    async def invalidate(self, abs_path: str) -> None:
        """Drop the cached fingerprint for ``abs_path`` (call after write/delete)."""
        key = _normalize(abs_path)
        async with self._lock:
            self._lru.pop(key, None)

    def snapshot(self) -> Dict[str, FileFingerprint]:
        """Immutable copy of the current cache — used when forking
        subagents so the parent's cache is not leaked/mutated by children."""
        return dict(self._lru)

    @classmethod
    def from_snapshot(cls, snap: Dict[str, FileFingerprint], *, maxsize: int = 256) -> "FileStateCache":
        """Build a new cache pre-populated from ``snap``.

        Insertion preserves ``snap`` order; oldest entries evict if
        ``maxsize`` is smaller than ``len(snap)``.
        """
        inst = cls(maxsize=maxsize)
        for k, v in snap.items():
            inst._lru[k] = v
            inst._lru.move_to_end(k)
        while len(inst._lru) > inst._maxsize:
            inst._lru.popitem(last=False)
        return inst


# ── Helpers ────────────────────────────────────────────────────────────


def _normalize(path: str) -> str:
    """Canonical key for a filesystem path.

    ``Path.resolve()`` collapses ``..``, ``.``, and symlinks.
    ``os.path.normcase`` handles case-insensitive filesystems (Windows,
    macOS default) so ``/tmp/A.txt`` and ``/tmp/a.txt`` share one entry.
    """
    try:
        resolved = str(Path(path).resolve())
    except OSError:
        resolved = os.path.abspath(path)
    return os.path.normcase(resolved)


def _stat_fingerprint(abs_path: str) -> Optional[FileFingerprint]:
    try:
        st = os.stat(abs_path)
    except (FileNotFoundError, OSError):
        return None
    # ``st_mtime_ns`` is the high-resolution mtime; comparing nanoseconds
    # catches rapid in-session edits that a coarse ``st_mtime`` (seconds)
    # would miss.
    return FileFingerprint(mtime_ns=st.st_mtime_ns, size_bytes=st.st_size)
