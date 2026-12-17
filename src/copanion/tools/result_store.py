"""Disk-backed storage for oversized tool outputs.

When a tool's output exceeds the configured inline conversation threshold,
the orchestrator writes the full text to
``<base>/sessions/<session_id>/tool_results/<tool_call_id>.txt``
atomically and replaces the in-conversation message with a short preview
plus the stored path. The LLM can still read the full content via
``read_file`` when it matters; most turns only need the preview.

This keeps long-session token usage linear in the number of *decisions*,
not linear in the size of every tool's output.
"""

from __future__ import annotations

import os
import hashlib
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

from loguru import logger


@dataclass(frozen=True)
class StoredToolResult:
    """Handle returned when a tool output is persisted to disk.

    Attributes:
        tool_call_id: The LLM-provided tool_use id (also the filename stem).
        path: Absolute path to the written file.
        preview: First ``preview_chars`` of the full output.
        full_size_chars: Total length of the full output in characters.
        sha256: Content digest for stable identification in compact prompts.
    """

    tool_call_id: str
    path: Path
    preview: str
    full_size_chars: int
    sha256: str

    def to_message_text(
        self,
        *,
        preview_chars: Optional[int] = None,
        projection_text: Optional[str] = None,
        projection_label: str = "Preview",
        retrieval_limit: int = 20_000,
    ) -> str:
        """Render the replacement message injected into conversation history.

        The format tells the LLM exactly how to retrieve the rest of the
        output: ``read_file`` supports ``offset`` / ``limit`` and will
        re-emit only the slice the model asks for, so a long persisted
        output can be walked across multiple turns without re-running the
        original (potentially expensive) tool.

            [Tool output saved to: /abs/path/<id>.txt]
            [Total size: <N> chars. sha256: <digest>. Showing first <P> chars below.]
            [To inspect exact content: read_file(path="/abs/path/<id>.txt", offset=<P>, limit=<chunk>)]
            === Preview (first <P> chars) ===
            <preview>
        """
        is_projection = projection_text is not None
        preview = self.preview if projection_text is None else projection_text
        if preview_chars is not None:
            preview = preview[: max(0, preview_chars)].rstrip()
        preview_len = len(preview)
        # Offset = shown length: safe because preview may be shorter than any
        # requested preview_chars (it's pre-truncated/stripped upstream), so
        # resuming at preview_len never skips content (may re-read a few
        # stripped whitespace chars at worst).
        if is_projection:
            retrieval_limit = max(1, int(retrieval_limit))
            header = (
                f"[Tool output saved to: {self.path}]\n"
                f"[Total size: {self.full_size_chars} chars. sha256: {self.sha256}. "
                f"Showing a {preview_len}-char bounded projection below.]\n"
                f"[To inspect exact content: read_file(path=\"{self.path}\", "
                f"offset=0, limit={retrieval_limit})]"
            )
        else:
            header = (
                f"[Tool output saved to: {self.path}]\n"
                f"[Total size: {self.full_size_chars} chars. "
                f"sha256: {self.sha256}. Showing first {preview_len} chars below.]\n"
                f"[To inspect exact content: read_file(path=\"{self.path}\", "
                f"offset={preview_len}, limit=20000)]"
            )
        if preview_len <= 0:
            return header
        if is_projection:
            title = f"{projection_label} ({preview_len} chars)"
        else:
            title = f"Preview (first {preview_len} chars)"
        return header + f"\n=== {title} ===\n{preview}"


class ToolResultStore:
    """Per-session disk cache for large tool outputs.

    Writes are atomic (tmp + rename). Cleanup is a best-effort rmtree of
    the session dir; evicted entries are replaced with ``.evicted``
    placeholders so subsequent reads return a meaningful error rather than
    silent None.

    Not thread-safe across processes, but fine under asyncio because we
    serialize the metadata list with a Lock and the filesystem handles
    concurrent writes to different filenames.
    """

    _PREVIEW_CHARS_DEFAULT = 500

    def __init__(self, base_dir: Path | str, session_id: str):
        self._session_id = session_id
        from copanion.core.session_runtime import session_subdir_path

        self._root = session_subdir_path(base_dir, session_id, "tool_results")
        # Ordered list of (path, size) for eviction policy (oldest first).
        self._entries: List[tuple[Path, int]] = []
        self._lock = threading.Lock()

    # ── Public API ──────────────────────────────────────────────────────

    def store(
        self,
        tool_call_id: str,
        tool_name: str,
        output: str,
        *,
        preview_chars: int = _PREVIEW_CHARS_DEFAULT,
    ) -> StoredToolResult:
        """Persist ``output`` to disk and return a handle.

        Atomic write: body is serialized to a ``.tmp`` sibling first, then
        renamed to the canonical path. Idempotent — re-storing the same
        tool_call_id overwrites.
        """
        safe_id = _sanitize_id(tool_call_id)
        target = self._root / f"{safe_id}.txt"
        tmp = self._root / f"{safe_id}.txt.tmp"

        body = output
        body_bytes = body.encode("utf-8")
        char_size = len(body)
        byte_size = len(body_bytes)
        digest = hashlib.sha256(body_bytes).hexdigest()

        # Defensive mkdir — the directory should already exist from __init__,
        # but parallel tools or workspace reuse across runs can race.
        self._root.mkdir(parents=True, exist_ok=True)
        tmp.write_text(body, encoding="utf-8")
        os.replace(tmp, target)

        # Preview is a prefix of the full text, truncated on a character
        # boundary and stripped of trailing whitespace for readability.
        preview = body[:preview_chars].rstrip()

        with self._lock:
            # Track for budget enforcement. If the id already exists,
            # update its size in place rather than duplicating.
            for i, (p, _sz) in enumerate(self._entries):
                if p == target:
                    self._entries[i] = (target, byte_size)
                    break
            else:
                self._entries.append((target, byte_size))

        logger.bind(subsystem="result_store", event="store").debug(
            f"stored tool_name={tool_name} id={tool_call_id} "
            f"chars={char_size} bytes={byte_size} path={target}"
        )

        return StoredToolResult(
            tool_call_id=tool_call_id,
            path=target,
            preview=preview,
            full_size_chars=char_size,
            sha256=digest,
        )

    def read(self, tool_call_id: str) -> Optional[str]:
        """Re-read a previously stored result. Returns None if missing."""
        path = self._root / f"{_sanitize_id(tool_call_id)}.txt"
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None

    def size_bytes(self) -> int:
        """Total bytes stored in this session."""
        with self._lock:
            return sum(sz for _p, sz in self._entries)

    def enforce_budget(self, max_bytes: int) -> int:
        """Evict oldest files until total usage ≤ max_bytes.

        Evicted entries are replaced with a ``<id>.txt.evicted`` marker file
        so future reads return a meaningful error. Returns the number of
        entries evicted.
        """
        evicted = 0
        with self._lock:
            while self._entries and sum(sz for _p, sz in self._entries) > max_bytes:
                path, _sz = self._entries.pop(0)
                try:
                    if path.exists():
                        path.unlink()
                    marker = path.with_suffix(".txt.evicted")
                    marker.write_text(
                        f"[Evicted under session budget {max_bytes} bytes]",
                        encoding="utf-8",
                    )
                except Exception:
                    logger.bind(subsystem="result_store", event="evict_error").exception(
                        f"failed to evict {path}"
                    )
                else:
                    evicted += 1
        if evicted:
            logger.bind(subsystem="result_store", event="evict").info(
                f"evicted {evicted} entries to stay under {max_bytes} bytes "
                f"(session={self._session_id})"
            )
        return evicted

    def cleanup_session(self) -> None:
        """Best-effort rmtree of the session's result dir.

        Does NOT raise on failure; logs at WARNING level.
        """
        import shutil

        try:
            shutil.rmtree(self._root, ignore_errors=True)
        except Exception:
            logger.bind(subsystem="result_store", event="cleanup_error").exception(
                f"failed to clean up {self._root}"
            )


def _sanitize_id(raw: str) -> str:
    """Make a tool_call_id filesystem-safe. LLM-provided ids are usually
    already safe (hex / alnum), but we defend against pathological inputs
    to prevent escape via ``..`` or ``/``.
    """
    safe = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in (raw or "unknown"))
    return safe or "unknown"
