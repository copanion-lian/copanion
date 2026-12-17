"""Atomic, session-scoped snapshots of the effective model conversation."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
from dataclasses import asdict, is_dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from loguru import logger

from copanion.core.context import Context
from copanion.core.session_runtime import sanitize_session_id, session_root


_SCHEMA_VERSION = 1
_BLOB_KEY = "__copanion_context_blob__"


class ContextSnapshotStore:
    """One latest snapshot and one previous snapshot per session.

    Inline media is stored once in content-addressed sidecars, rather than
    duplicated across messages and snapshot generations. No provider credentials,
    tool schemas, or process handles are added to the snapshot.
    """

    def __init__(self, base: str | Path, session_id: str):
        self.session_id = sanitize_session_id(session_id)
        self.root = session_root(base, self.session_id)
        self.path = self.root / "context.json"
        self.backup = self.root / "context.previous.json"
        self.media = self.root / "context_media"
        self._lock = threading.RLock()
        self._last_digest: str | None = None
        self._last_good_path: Path | None = None

    @staticmethod
    def _atomic_write(path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def _pack(self, value: Any) -> Any:
        if isinstance(value, str) and value.startswith("data:") and ";base64," in value:
            name = hashlib.sha256(value.encode()).hexdigest() + ".txt"
            target = self.media / name
            if not target.exists():
                self._atomic_write(target, value)
            return {_BLOB_KEY: name}
        if isinstance(value, list):
            return [self._pack(item) for item in value]
        if isinstance(value, dict):
            return {key: self._pack(item) for key, item in value.items()}
        if isinstance(value, (Path, datetime)):
            return str(value) if isinstance(value, Path) else value.isoformat()
        if isinstance(value, Enum):
            return value.value
        if is_dataclass(value) and not isinstance(value, type):
            return self._pack(asdict(value))
        if isinstance(value, (set, tuple)):
            return [self._pack(item) for item in value]
        return value

    def _unpack(self, value: Any, media_cache: dict[str, str]) -> Any:
        if isinstance(value, dict):
            if set(value) == {_BLOB_KEY}:
                name = value[_BLOB_KEY]
                if not isinstance(name, str) or not re.fullmatch(r"[0-9a-f]{64}\.txt", name):
                    raise ValueError("Invalid context media reference")
                if name in media_cache:
                    return media_cache[name]
                text = (self.media / name).read_text(encoding="utf-8")
                if hashlib.sha256(text.encode()).hexdigest() + ".txt" != name:
                    raise ValueError("Context media checksum mismatch")
                media_cache[name] = text
                return text
            return {key: self._unpack(item, media_cache) for key, item in value.items()}
        if isinstance(value, list):
            return [self._unpack(item, media_cache) for item in value]
        return value

    def load(self) -> Context | None:
        with self._lock:
            for path in (self.path, self.backup):
                try:
                    raw = path.read_text(encoding="utf-8")
                    envelope = json.loads(raw)
                    if (envelope["schema_version"] != _SCHEMA_VERSION
                            or envelope["session_id"] != self.session_id):
                        raise ValueError("Context schema/session mismatch")
                    context = Context.from_snapshot(self._unpack(envelope["context"], {}))
                    self._last_good_path = path
                    logger.info(f"Restored context for {self.session_id}: "
                                f"{len(context.conversation_history)} messages ({path.name})")
                    return context
                except FileNotFoundError:
                    continue
                except (OSError, ValueError, TypeError, KeyError, AttributeError):
                    logger.warning(f"Cannot restore context snapshot {path}; trying fallback")
            return None

    def save(self, context: Context) -> None:
        # A serialization failure must leave the previous valid snapshot intact.
        with self._lock:
            # Opening/switching away from an unused default session should not
            # create payload that prevents the existing empty-session cleanup.
            if (not self.path.exists() and not self.backup.exists()
                    and not context.conversation_history and not context.interaction_history
                    and not context._deferred_messages and not context.state.current_task
                    and not context.long_term_memory and not any(context.environment_state.values())):
                return
            packed = self._pack(context.to_snapshot())
            payload = json.dumps(packed, ensure_ascii=False, allow_nan=False)
            digest = hashlib.sha256(payload.encode()).hexdigest()
            if digest == self._last_digest:
                return
            envelope = json.dumps({
                "schema_version": _SCHEMA_VERSION,
                "session_id": self.session_id,
                "saved_at": datetime.now(timezone.utc).isoformat(),
                "context": packed,
            }, ensure_ascii=False, allow_nan=False)
            empty = not packed["conversation_history"] and not packed["interaction_history"]
            if self._last_good_path is not None and not empty:
                self._atomic_write(self.backup, self._last_good_path.read_text(encoding="utf-8"))
            self._atomic_write(self.path, envelope)
            if empty:
                self.backup.unlink(missing_ok=True)
            self._last_good_path = self.path
            self._last_digest = digest
            self._prune_media(packed)

    def _prune_media(self, latest: Any) -> None:
        """Keep only media reachable from the latest/backup generations."""
        referenced = set()
        def collect(value: Any) -> None:
            if isinstance(value, dict):
                if set(value) == {_BLOB_KEY}:
                    referenced.add(value[_BLOB_KEY])
                else:
                    for item in value.values():
                        collect(item)
            elif isinstance(value, list):
                for item in value:
                    collect(item)
        try:
            collect(latest)
            if self.backup.exists():
                collect(json.loads(self.backup.read_text(encoding="utf-8"))["context"])
            if self.media.exists():
                for path in self.media.iterdir():
                    if re.fullmatch(r"[0-9a-f]{64}\.txt", path.name) and path.name not in referenced:
                        path.unlink(missing_ok=True)
        except (OSError, ValueError, KeyError):
            logger.warning(f"Cannot prune unused context media for {self.session_id}")

    def attach(self, context: Context) -> None:
        context._checkpoint_callback = lambda: self.save(context)
