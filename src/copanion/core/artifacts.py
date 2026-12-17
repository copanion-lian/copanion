"""Workspace artifact registry with checksum-based staleness tracking."""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

ArtifactKind = Literal[
    "checkpoint",
    "metrics",
    "report",
    "figure",
    "dataset",
    "log",
    "selection",
    "directory",
    "other",
]
ArtifactStatus = Literal["current", "stale", "missing"]


@dataclass
class ArtifactRecord:
    id: str
    path: str
    kind: ArtifactKind
    producer: str
    inputs: list[str] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    sha256: str | None = None
    status: ArtifactStatus = "current"
    metadata: dict[str, Any] = field(default_factory=dict)
    input_shas: dict[str, str | None] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ArtifactRecord":
        return cls(
            id=str(data["id"]),
            path=str(data["path"]),
            kind=data.get("kind", "other"),
            producer=str(data.get("producer") or ""),
            inputs=list(data.get("inputs") or []),
            created_at=float(data.get("created_at") or time.time()),
            sha256=data.get("sha256"),
            status=data.get("status", "current"),
            metadata=dict(data.get("metadata") or {}),
            input_shas=dict(data.get("input_shas") or {}),
        )


def _sha_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def checksum_path(path: str | Path) -> str | None:
    p = Path(path)
    if not p.exists():
        return None
    if p.is_file():
        return _sha_file(p)
    if p.is_dir():
        h = hashlib.sha256()
        for child in sorted(c for c in p.rglob("*") if c.is_file()):
            rel = child.relative_to(p).as_posix()
            st = child.stat()
            h.update(rel.encode("utf-8", errors="surrogateescape"))
            h.update(str(st.st_size).encode())
            h.update(_sha_file(child).encode())
        return h.hexdigest()
    return None


class ArtifactRegistry:
    def __init__(self, workspace: str | Path):
        self.workspace = Path(workspace)
        self.registry_path = self.workspace / ".copanion" / "artifacts.json"
        self._records: dict[str, ArtifactRecord] = {}
        self._load()

    def _abs_path(self, path: str | Path) -> str:
        """Resolve artifact refs relative to the registry workspace.

        Tools usually run inside a task workspace, so a relative path like
        ``deliverables/report.md`` should mean ``<workspace>/deliverables``,
        not the Python process's current working directory.
        """
        p = Path(path).expanduser()
        if not p.is_absolute():
            p = self.workspace / p
        return str(p.resolve())

    def _load(self) -> None:
        try:
            data = json.loads(self.registry_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            self._records = {}
            return
        self._records = {
            str(item["id"]): ArtifactRecord.from_dict(item)
            for item in data.get("artifacts", [])
            if isinstance(item, dict) and item.get("id")
        }

    def _save(self) -> None:
        self.registry_path.parent.mkdir(parents=True, exist_ok=True)
        data = {"artifacts": [asdict(r) for r in self._records.values()]}
        self.registry_path.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")

    def _resolve_ref(self, ref: str) -> str:
        if ref in self._records:
            return self._records[ref].path
        return self._abs_path(ref)

    def register(
        self,
        path: str,
        kind: str,
        producer: str,
        inputs: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> ArtifactRecord:
        abs_path = self._abs_path(path)
        inputs = list(inputs or [])
        record = ArtifactRecord(
            id=metadata.get("id") if metadata and metadata.get("id") else abs_path,
            path=abs_path,
            kind=kind if kind in ArtifactKind.__args__ else "other",  # type: ignore[attr-defined]
            producer=producer,
            inputs=inputs,
            sha256=checksum_path(abs_path),
            status="current" if os.path.exists(abs_path) else "missing",
            metadata=dict(metadata or {}),
            input_shas={ref: checksum_path(self._resolve_ref(ref)) for ref in inputs},
        )
        self._records[record.id] = record
        self._save()
        return record

    def validate(self) -> list[ArtifactRecord]:
        for record in self._records.values():
            current_sha = checksum_path(record.path)
            if current_sha is None:
                record.status = "missing"
                continue
            if record.sha256 and current_sha != record.sha256:
                record.status = "stale"
                continue
            for ref in record.inputs:
                if checksum_path(self._resolve_ref(ref)) != record.input_shas.get(ref):
                    record.status = "stale"
                    break
            else:
                record.status = "current"
        self._save()
        return list(self._records.values())

    def mark_dependents_stale(self, input_path: str) -> list[ArtifactRecord]:
        changed = []
        abs_input = self._abs_path(input_path)
        for record in self._records.values():
            resolved_inputs = {str(Path(self._resolve_ref(ref)).expanduser().resolve()) for ref in record.inputs}
            if abs_input in resolved_inputs or input_path in record.inputs:
                record.status = "stale"
                changed.append(record)
        if changed:
            self._save()
        return changed

    def list(self, kind: str | None = None, status: str | None = None) -> list[ArtifactRecord]:
        records = self.validate()
        if kind:
            records = [r for r in records if r.kind == kind]
        if status:
            records = [r for r in records if r.status == status]
        return records
