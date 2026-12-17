"""Freeze stage-authored progress without reinterpreting its contents."""

from __future__ import annotations

import copy
import hashlib
import json
import re
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_CURRENT_PROGRESS_MAX_BYTES = 512 * 1024
_SNAPSHOT_TEXT_MAX_BYTES = 2 * 1024 * 1024
_SNAPSHOT_TEXT_SUFFIXES = {
    ".bib", ".cfg", ".conf", ".css", ".csv", ".html", ".ini", ".js",
    ".json", ".jsonl", ".log", ".md", ".py", ".rst", ".sh", ".tex",
    ".toml", ".ts", ".tsv", ".tsx", ".txt", ".xml", ".yaml", ".yml",
}


def _format_duration(seconds: float) -> str:
    seconds = int(max(0, seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes, remaining_seconds = divmod(remainder, 60)
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {remaining_seconds}s"
    return f"{remaining_seconds}s"


def _slugify_task(text: str, max_len: int = 48) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").strip().lower()).strip("-")
    return slug[:max_len].rstrip("-") or "task"


class ResearchProgressSnapshotBuilder:
    """Freeze ``progress/current.json`` with only host-owned runtime metadata."""

    def __init__(self, agent: Any) -> None:
        self._agent = agent

    def active_stage(self) -> str:
        try:
            executor = getattr(self._agent, "skill_executor", None)
            skill = executor.get_active_skill() if executor is not None else None
            active_name = str(getattr(skill, "name", "") or "")
            if active_name.startswith("research-"):
                return active_name
            workflow = self.workflow_status()
            for item in workflow.get("steps", []):
                stage = str(item.get("skill") or "")
                if item.get("status") == "doing" and stage.startswith("research-"):
                    return stage
            next_step = workflow.get("next_step")
            if isinstance(next_step, dict):
                next_stage = str(next_step.get("skill") or "")
                if next_stage.startswith("research-"):
                    return next_stage
            return active_name
        except Exception:
            return ""

    @staticmethod
    def stage_family(active_stage: str) -> str:
        families = {
            "framing": {
                "research-topic-init", "research-problem-formulation",
                "research-direction-formulation",
            },
            "evidence": {
                "research-literature-search",
                "research-direction-literature-review",
                "research-novelty-check",
                "research-solution-survey",
            },
            "readiness": {
                "research-method-design",
                "research-experiment-design",
                "research-code-generation",
                "research-readiness-check",
                "research-evaluation-setup",
            },
            "experiment": {
                "research-experiment-run", "research-result-analysis",
                "research-method-optimization", "research-analysis-experiment",
                "research-experimental-review",
            },
            "manuscript": {
                "research-paper-draft",
                "research-manuscript-review",
                "research-presentation-review",
                "research-latex-export",
                "research-paper-plan",
                "research-paper-review",
                "research-paper-export",
            },
        }
        return next(
            (family for family, stages in families.items() if active_stage in stages),
            "workflow",
        )

    def workflow_status(self) -> dict[str, Any]:
        try:
            executor = getattr(self._agent, "skill_executor", None)
            getter = getattr(executor, "get_active_workflow_status", None)
            status = getter() if callable(getter) else {}
            return status if isinstance(status, dict) else {}
        except Exception:
            return {}

    def workspace_root(self) -> Path | None:
        try:
            exec_ctx = getattr(self._agent, "_exec_ctx", None)
            raw = getattr(exec_ctx, "workspace_root", None)
            path = Path(str(raw)).resolve() if raw else None
            return path if path and path.is_dir() else None
        except Exception:
            return None

    @staticmethod
    def safe_relative_ref(value: Any) -> str | None:
        text = str(value or "").strip()
        if not text or Path(text).is_absolute() or ".." in Path(text).parts:
            return None
        return text[:500]

    def load_current_progress(self) -> dict[str, Any] | None:
        root = self.workspace_root()
        if root is None:
            return None
        path = root / "progress" / "current.json"
        try:
            if not path.is_file() or path.stat().st_size > _CURRENT_PROGRESS_MAX_BYTES:
                return None
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            return None
        return copy.deepcopy(value) if isinstance(value, dict) else None

    def evidence_manifest(self, current: dict[str, Any]) -> list[str]:
        """Collect workspace-relative paths explicitly present in the snapshot."""
        root = self.workspace_root()
        if root is None:
            return []
        refs: set[str] = set()

        def visit(value: Any) -> None:
            if isinstance(value, dict):
                for child in value.values():
                    visit(child)
            elif isinstance(value, list):
                for child in value:
                    visit(child)
            elif isinstance(value, str):
                ref = self.safe_relative_ref(value)
                if ref is None:
                    return
                try:
                    candidate = (root / ref).resolve()
                    candidate.relative_to(root)
                    exists = candidate.exists()
                    is_symlink = candidate.is_symlink()
                except (OSError, ValueError):
                    # Descriptions are also visited: they need not be valid
                    # filesystem names (e.g. a component longer than NAME_MAX).
                    return
                relative = Path(ref)
                if (
                    exists
                    and not is_symlink
                    and relative.parts
                    and relative.parts[0] not in {"reports", ".copanion"}
                ):
                    refs.add(relative.as_posix())

        visit(current)
        # Keep declared but unavailable paths so the manifest can explain skips.
        for field in ("milestone", "barriers"):
            section = current.get(field)
            if not isinstance(section, dict):
                continue
            paths = section.get("evidence_paths")
            if isinstance(paths, list):
                for value in paths:
                    if not isinstance(value, str):
                        continue
                    ref = self.safe_relative_ref(value)
                    if ref and Path(ref).parts and Path(ref).parts[0] not in {"reports", ".copanion"}:
                        refs.add(ref)
        return sorted(refs)

    def _reports_root(self) -> Path | None:
        root = self.workspace_root()
        return root / ".copanion" / "progress-reports" if root is not None else None

    def _snapshot_directory(self, snapshot_id: str) -> Path | None:
        reports_root = self._reports_root()
        if reports_root is None or not snapshot_id:
            return None
        name = hashlib.sha256(snapshot_id.encode("utf-8")).hexdigest()
        return reports_root / "snapshots" / name

    def snapshot_artifact_root(self, snapshot_id: str) -> Path | None:
        directory = self._snapshot_directory(snapshot_id)
        if directory is None or not (directory / "snapshot.json").is_file():
            return None
        return directory / "artifacts"

    @staticmethod
    def _file_sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def _freeze_artifacts(
        self,
        refs: list[str],
        destination: Path,
    ) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
        root = self.workspace_root()
        if root is None:
            raise OSError("workspace is unavailable")
        records: list[dict[str, Any]] = []
        skipped: list[dict[str, str]] = []
        copied: set[str] = set()

        def copy_file(source: Path, relative: Path) -> None:
            normalized = relative.as_posix()
            if normalized in copied:
                return
            if source.suffix.lower() not in _SNAPSHOT_TEXT_SUFFIXES:
                skipped.append({"path": normalized, "reason": "non_text_file_type"})
                return
            if source.stat().st_size > _SNAPSHOT_TEXT_MAX_BYTES:
                skipped.append({"path": normalized, "reason": "file_too_large"})
                return
            try:
                with source.open("rb") as stream:
                    content = stream.read(_SNAPSHOT_TEXT_MAX_BYTES + 1)
                if len(content) > _SNAPSHOT_TEXT_MAX_BYTES:
                    skipped.append({"path": normalized, "reason": "file_too_large"})
                    return
                content.decode("utf-8")
            except (OSError, UnicodeError):
                skipped.append({"path": normalized, "reason": "non_utf8_text"})
                return
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
            copied.add(normalized)
            records.append({
                "path": normalized,
                "type": "file",
                "size_bytes": target.stat().st_size,
                "sha256": self._file_sha256(target),
            })

        for ref in refs:
            relative = Path(ref)
            if self.safe_relative_ref(ref) is None:
                skipped.append({"path": ref, "reason": "unsafe_path"})
                continue
            source = root / relative
            if any(part.is_symlink() for part in [source, *source.parents] if part != root):
                skipped.append({"path": ref, "reason": "symlink_not_frozen"})
                continue
            try:
                source.resolve().relative_to(root)
            except (OSError, ValueError):
                skipped.append({"path": ref, "reason": "unsafe_path"})
                continue
            if source.is_file():
                copy_file(source, relative)
                continue
            if source.is_dir() and not source.is_symlink():
                skipped.append({
                    "path": relative.as_posix(),
                    "reason": "directory_not_frozen",
                })
            else:
                skipped.append({"path": relative.as_posix(), "reason": "missing_file"})
        return records, skipped

    def _read_index(self) -> dict[str, Any]:
        reports_root = self._reports_root()
        if reports_root is None:
            return {"schema_version": "1.0", "reports": []}
        try:
            value = json.loads(
                (reports_root / "index.json").read_text(encoding="utf-8")
            )
        except (OSError, UnicodeError, json.JSONDecodeError):
            return {"schema_version": "1.0", "reports": []}
        if not isinstance(value, dict) or not isinstance(value.get("reports"), list):
            return {"schema_version": "1.0", "reports": []}
        return value

    def _write_index(self, entry: dict[str, Any]) -> None:
        reports_root = self._reports_root()
        if reports_root is None:
            raise OSError("workspace is unavailable")
        reports_root.mkdir(parents=True, exist_ok=True)
        index = self._read_index()
        reports = [
            item for item in index["reports"]
            if isinstance(item, dict) and item.get("snapshot_id") != entry["snapshot_id"]
        ]
        reports.append(entry)
        index = {"schema_version": "1.0", "reports": reports}
        temporary = reports_root / "index.json.tmp"
        temporary.write_text(
            json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        temporary.replace(reports_root / "index.json")

    def save_snapshot(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        snapshot_id = str(snapshot.get("snapshot_id") or "")
        directory = self._snapshot_directory(snapshot_id)
        reports_root = self._reports_root()
        if directory is None or reports_root is None:
            raise OSError("workspace is unavailable")
        existing = self.load_snapshot(snapshot_id)
        if existing is not None:
            return existing

        snapshots_root = directory.parent
        snapshots_root.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=".snapshot-", dir=snapshots_root))
        published = False
        try:
            refs = [str(item) for item in snapshot.get("evidence_manifest") or []]
            artifacts, skipped = self._freeze_artifacts(
                refs, staging / "artifacts"
            )
            available_refs = sorted({item["path"] for item in artifacts})
            persisted = copy.deepcopy(snapshot)
            persisted["evidence_manifest"] = available_refs
            created_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            persisted["created_at"] = created_at
            relative_directory = directory.relative_to(self.workspace_root()).as_posix()
            persisted["snapshot_storage"] = {
                "snapshot_path": f"{relative_directory}/snapshot.json",
                "current_path": f"{relative_directory}/current.json",
                "manifest_path": f"{relative_directory}/manifest.json",
                "artifacts_path": f"{relative_directory}/artifacts",
            }
            (staging / "current.json").write_text(
                json.dumps(persisted["current"], ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            manifest = {
                "schema_version": "1.0",
                "snapshot_id": snapshot_id,
                "created_at": created_at,
                "declared_refs": refs,
                "artifacts": artifacts,
                "skipped_artifacts": skipped,
                "freeze_policy": {
                    "text_suffixes": sorted(_SNAPSHOT_TEXT_SUFFIXES),
                    "max_file_size_bytes": _SNAPSHOT_TEXT_MAX_BYTES,
                },
            }
            (staging / "manifest.json").write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            (staging / "snapshot.json").write_text(
                json.dumps(persisted, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            staging.replace(directory)
            published = True
            self._write_index({
                "snapshot_id": snapshot_id,
                "revision": int(persisted.get("revision") or 0),
                "created_at": created_at,
                "stage": str(persisted.get("active_stage") or ""),
                **persisted["snapshot_storage"],
                "artifact_count": sum(
                    item.get("type") == "file" for item in artifacts
                ),
            })
            return persisted
        except Exception:
            if staging.exists():
                shutil.rmtree(staging)
            if published and directory.exists():
                shutil.rmtree(directory)
            raise

    def load_snapshot(self, snapshot_id: str) -> dict[str, Any] | None:
        reports_root = self._reports_root()
        if reports_root is None:
            return None
        entry = next(
            (
                item for item in self._read_index().get("reports", [])
                if isinstance(item, dict) and item.get("snapshot_id") == snapshot_id
            ),
            None,
        )
        if entry is None:
            return None
        relative = self.safe_relative_ref(entry.get("snapshot_path"))
        if relative is None:
            return None
        root = self.workspace_root()
        if root is None:
            return None
        path = root / relative
        try:
            path.resolve().relative_to(reports_root.resolve())
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError, json.JSONDecodeError):
            return None
        if not isinstance(value, dict) or value.get("snapshot_id") != snapshot_id:
            return None
        return value

    def spent_usd(self) -> float | None:
        try:
            exec_ctx = getattr(self._agent, "_exec_ctx", None)
            budget = getattr(exec_ctx, "budget", None) if exec_ctx is not None else None
            value = getattr(budget, "spent_usd", None) if budget is not None else None
            return float(value) if value is not None else None
        except Exception:
            return None

    def build(
        self,
        *,
        task: str,
        step: int | None,
        elapsed: float,
        milestone: str,
        revision: int,
    ) -> dict[str, Any]:
        del milestone  # current.json is the sole semantic report source.
        current = self.load_current_progress()
        if current is None:
            raise ValueError("progress/current.json is unavailable or invalid")
        reported_stage = str(current.get("stage") or "")
        if not reported_stage.startswith("research-"):
            raise ValueError("progress/current.json does not declare a research stage")

        workflow = self.workflow_status()
        session_id = str(
            getattr(self._agent, "_session_id", "")
            or getattr(self._agent, "session_id", "")
            or "default"
        )
        exec_ctx = getattr(self._agent, "_exec_ctx", None)
        task_id = str(getattr(exec_ctx, "task_id", "") or _slugify_task(task))
        widget_id = f"progress:{session_id}:{task_id}:{revision}"
        snapshot = {
            "intent": "operator_awareness",
            "read_only_sidecar": True,
            "session_id": session_id,
            "task_id": task_id,
            "snapshot_id": widget_id,
            "widget_id": widget_id,
            "revision": revision,
            "active_stage": reported_stage,
            "framework_active_stage": self.active_stage(),
            "stage_family": self.stage_family(reported_stage),
            "elapsed": _format_duration(elapsed),
            "elapsed_seconds": int(max(0, elapsed)),
            "step": step,
            "cost_usd": self.spent_usd(),
            "workflow_progress": copy.deepcopy(workflow.get("progress") or {}),
            "current": current,
            "evidence_manifest": self.evidence_manifest(current),
        }
        return self.save_snapshot(snapshot)
