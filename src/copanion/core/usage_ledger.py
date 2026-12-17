"""Generic per-task model-usage receipts, independent of research workflows."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
from typing import Any, Iterator
import uuid


@contextmanager
def _exclusive_lock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(descriptor, "a+b") as handle:
        if os.name == "nt":  # pragma: no cover - exercised on Windows
            import msvcrt

            handle.seek(0, 2)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _canonical(value: dict[str, Any]) -> bytes:
    return json.dumps(
        value, sort_keys=True, ensure_ascii=True, separators=(",", ":")
    ).encode("utf-8")


def append_usage_event(path: str | Path, event: dict[str, Any]) -> dict[str, Any]:
    """Append one immutable generic usage event under an exclusive file lock."""
    output = Path(path).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    payload = dict(event)
    payload.setdefault("schema_version", 1)
    payload.setdefault("event_id", uuid.uuid4().hex)
    payload.setdefault("recorded_at", datetime.now(timezone.utc).isoformat())
    payload["event_sha256"] = hashlib.sha256(_canonical({
        key: value for key, value in payload.items() if key != "event_sha256"
    })).hexdigest()
    with _exclusive_lock(output.parent / ".lock"):
        if output.is_file():
            for line in output.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                existing = json.loads(line)
                if existing.get("event_id") != payload["event_id"]:
                    continue
                if existing.get("event_sha256") != payload["event_sha256"]:
                    raise ValueError(
                        f"usage event_id {payload['event_id']} has conflicting payloads"
                    )
                return existing
        with output.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, sort_keys=True, ensure_ascii=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
    return payload


def read_usage_events(path: str | Path) -> list[dict[str, Any]]:
    """Read and verify all immutable events from a generic usage ledger."""
    source = Path(path).resolve()
    if not source.is_file():
        return []
    rows: list[dict[str, Any]] = []
    with _exclusive_lock(source.parent / ".lock"):
        lines = source.read_text(encoding="utf-8").splitlines()
    for line in lines:
        if not line.strip():
            continue
        value = json.loads(line)
        if not isinstance(value, dict):
            raise ValueError("usage ledger contains a non-object event")
        expected = hashlib.sha256(_canonical({
            key: item for key, item in value.items() if key != "event_sha256"
        })).hexdigest()
        if value.get("event_sha256") != expected:
            raise ValueError("usage ledger event hash is invalid")
        rows.append(value)
    return rows
