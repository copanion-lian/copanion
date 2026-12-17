"""Durable background job records for detached shell commands."""

from __future__ import annotations

import json
import logging
import math
import os
import re
import signal
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

from copanion.core.failure_classifier import classify_failure
from copanion.core.job_health import assess_job_health, normalize_health_policy

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None

logger = logging.getLogger(__name__)

JobStatus = Literal["running", "completed", "failed", "stalled", "cancelled", "unknown"]
JobKind = Literal["batch", "service"]
JobRetention = Literal["task", "persistent"]


@dataclass
class JobRecord:
    job_id: str
    session_id: str
    task_id: str | None
    parent_task_id: str | None
    workspace_root: str | None
    pid: int
    pid_start_time: int | None
    command: str
    working_dir: str
    log_file: str
    progress_file: str | None
    metrics_file: str | None
    supervisor_file: str | None
    job_kind: JobKind
    retention: JobRetention
    preserve_on_cancel: bool
    stop_on_completion: bool
    expected_seconds: float | None
    max_runtime_seconds: float | None
    health_policy: dict[str, Any]
    status: JobStatus
    started_at: float
    updated_at: float
    last_progress_sig: str | None = None
    last_log_sig: str | None = None
    exit_code: int | None = None
    failure_class: str | None = None
    summary: str | None = None
    last_health: dict[str, Any] | None = None

    @classmethod
    def from_dict(cls, data: dict) -> "JobRecord":
        return cls(
            job_id=str(data["job_id"]),
            session_id=str(data.get("session_id") or "default"),
            task_id=data.get("task_id"),
            parent_task_id=data.get("parent_task_id"),
            workspace_root=data.get("workspace_root"),
            pid=int(data.get("pid") or 0),
            pid_start_time=(
                int(data["pid_start_time"])
                if _finite_number(data.get("pid_start_time"))
                else None
            ),
            command=str(data.get("command") or ""),
            working_dir=str(data.get("working_dir") or ""),
            log_file=str(data.get("log_file") or ""),
            progress_file=data.get("progress_file"),
            metrics_file=data.get("metrics_file"),
            supervisor_file=data.get("supervisor_file"),
            job_kind=(
                data.get("job_kind")
                if data.get("job_kind") in {"batch", "service"}
                else "batch"
            ),
            retention=(
                data.get("retention")
                if data.get("retention") in {"task", "persistent"}
                else "task"
            ),
            preserve_on_cancel=bool(data.get("preserve_on_cancel", False)),
            stop_on_completion=bool(data.get("stop_on_completion", True)),
            expected_seconds=(
                float(data["expected_seconds"])
                if _finite_number(data.get("expected_seconds"))
                else None
            ),
            max_runtime_seconds=(
                float(data["max_runtime_seconds"])
                if _finite_number(data.get("max_runtime_seconds"))
                else None
            ),
            health_policy=normalize_health_policy(data.get("health_policy")),
            status=data.get("status", "unknown"),
            started_at=float(data.get("started_at") or time.time()),
            updated_at=float(data.get("updated_at") or time.time()),
            last_progress_sig=data.get("last_progress_sig"),
            last_log_sig=data.get("last_log_sig"),
            exit_code=data.get("exit_code"),
            failure_class=data.get("failure_class"),
            summary=data.get("summary"),
            last_health=(
                dict(data["last_health"])
                if isinstance(data.get("last_health"), dict)
                else None
            ),
        )


def _pid_alive(pid: int) -> bool:
    # ``kill(pid, 0)`` reports zombies as alive. Containers without an init
    # process can retain zombies indefinitely, so check Linux process state
    # before falling back to the portable signal probe.
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        suffix = stat.rsplit(")", 1)[1].strip().split()
        if suffix and suffix[0] == "Z":
            return False
    except (IndexError, OSError):
        pass
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _pid_start_time(pid: int) -> int | None:
    """Return Linux process start ticks, or None when unavailable."""

    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        fields = stat.rsplit(")", 1)[1].strip().split()
        # fields[0] is proc field 3 (state); starttime is proc field 22.
        return int(fields[19])
    except (IndexError, OSError, ValueError):
        return None


def _record_process_alive(record: JobRecord) -> bool:
    if not _pid_alive(record.pid):
        return False
    if record.pid_start_time is None:
        return True
    return _pid_start_time(record.pid) == record.pid_start_time


def _file_sig(path: str | None, tail_bytes: int | None = None) -> str | None:
    if not path:
        return None
    try:
        p = Path(path)
        st = p.stat()
        if tail_bytes and p.is_file():
            with p.open("rb") as f:
                f.seek(max(0, st.st_size - tail_bytes))
                return f"{st.st_mtime_ns}:{st.st_size}:{hash(f.read())}"
        return f"{st.st_mtime_ns}:{st.st_size}"
    except OSError:
        return None


def progress_completion_state(path: str | None) -> dict[str, object]:
    """Return best-effort completion information for a progress.json file.

    Long-running background jobs often expose liveness through a small JSON
    object such as ``{"done": 3, "total": 10}``.  A detached shell process can
    be killed externally, and without inspecting that progress file the
    framework may mistake a non-empty log for successful completion.  This
    helper intentionally stays conservative: only numeric ``done``/``total``
    fields produce a completion verdict.
    """
    if not path:
        return {"available": False, "incomplete": None}
    try:
        raw = Path(path).read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, json.JSONDecodeError):
        return {"available": False, "incomplete": None}
    if not isinstance(data, dict):
        return {"available": True, "incomplete": None}
    raw_status = str(data.get("status") or "").strip().lower()
    artifact_committed = data.get("artifact_committed") is True
    validation_passed = data.get("validation_passed")
    completion_claimed = (
        artifact_committed
        and raw_status in {"complete", "completed", "success", "succeeded"}
        and validation_passed is True
    )
    raw_artifacts = data.get("artifacts")
    artifacts = (
        [str(item) for item in raw_artifacts if isinstance(item, str)]
        if isinstance(raw_artifacts, list)
        else []
    )
    completion = {
        "status": raw_status or None,
        "artifact_committed": artifact_committed,
        "validation_passed": validation_passed if isinstance(validation_passed, bool) else None,
        "completion_committed": False,
        "artifacts": artifacts,
    }

    def _finalize(result: dict[str, object]) -> dict[str, object]:
        base = Path(path).parent
        artifact_paths = [
            candidate if candidate.is_absolute() else base / candidate
            for candidate in (Path(item).expanduser() for item in artifacts)
        ]
        artifacts_exist = bool(artifact_paths) and all(
            candidate.is_file() for candidate in artifact_paths
        )
        result.update(completion)
        result["completion_committed"] = bool(
            completion_claimed
            and result.get("incomplete") is not True
            and result.get("has_failures") is not True
            and artifacts_exist
        )
        return result
    done = data.get("done")
    total = data.get("total")
    success = data.get("completed_success", data.get("success"))
    failed = data.get("completed_failed", data.get("failed"))
    pending = data.get("pending")
    active = data.get("active")
    if _finite_number(success) or _finite_number(failed):
        success_n = float(success) if _finite_number(success) else 0.0
        failed_n = float(failed) if _finite_number(failed) else 0.0
        pending_n = float(pending) if _finite_number(pending) else 0.0
        active_n = float(active) if _finite_number(active) else 0.0
        completed = success_n + failed_n
        if _finite_number(total):
            total_n = float(total)
        else:
            total_n = completed + pending_n + active_n
        return _finalize({
            "available": True,
            "done": completed,
            "total": total_n,
            "completed_success": success_n,
            "completed_failed": failed_n,
            "pending": pending_n,
            "active": active_n,
            "incomplete": completed < total_n if total_n > 0 else None,
            "has_failures": failed_n > 0,
        })
    if (
        not _finite_number(done)
        or not _finite_number(total)
    ):
        return _finalize({"available": True, "incomplete": None})
    if total <= 0:
        return _finalize({
            "available": True,
            "done": done,
            "total": total,
            "incomplete": None,
        })
    return _finalize({
        "available": True,
        "done": done,
        "total": total,
        "incomplete": done < total,
    })


def read_supervisor_status(path: str | None) -> dict[str, object] | None:
    """Read the atomic exit record written by a background-job supervisor."""

    if not path:
        return None
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    exit_code = data.get("exit_code")
    finished_at = data.get("finished_at")
    supervisor_pid = data.get("supervisor_pid")
    supervisor_start_time = data.get("supervisor_start_time")
    if (
        not isinstance(exit_code, int)
        or isinstance(exit_code, bool)
        or not _finite_number(finished_at)
    ):
        return None
    if (
        _finite_number(supervisor_pid)
        and int(supervisor_pid) > 0
        and _finite_number(supervisor_start_time)
        and _pid_alive(int(supervisor_pid))
        and _pid_start_time(int(supervisor_pid))
        == int(supervisor_start_time)
    ):
        return None
    return {"exit_code": exit_code, "finished_at": float(finished_at)}


def _finite_number(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def read_log_tail(path: str, max_bytes: int = 4096) -> str:
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            return f.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


class JobManager:
    def __init__(self, file_base_path: str | Path = "/tmp", session_id: str = "default"):
        self.file_base_path = Path(file_base_path)
        self.session_id = session_id or "default"
        self.dir = self.file_base_path / "agent-jobs" / self.session_id
        self.index_path = self.dir / "jobs.json"
        self.log_path = self.dir / "jobs.jsonl"
        self.lock_path = self.dir / "jobs.lock"
        self._jobs: dict[str, JobRecord] = {}
        self._load()

    @contextmanager
    def _index_lock(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        with self.lock_path.open("a+", encoding="utf-8") as lock_file:
            if fcntl is not None:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                if fcntl is not None:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def _read_index_unlocked(self) -> dict[str, JobRecord]:
        try:
            data = json.loads(self.index_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        records: dict[str, JobRecord] = {}
        items = data.get("jobs", []) if isinstance(data, dict) else []
        for item in items:
            if not isinstance(item, dict) or not item.get("job_id"):
                continue
            try:
                record = JobRecord.from_dict(item)
            except (KeyError, TypeError, ValueError) as exc:
                logger.warning(
                    "ignoring malformed background job record %r: %s",
                    item.get("job_id"),
                    exc,
                )
                continue
            records[record.job_id] = record
        return records

    def _load(self) -> None:
        self._jobs = self._read_index_unlocked()

    def _save(self, record: JobRecord | None = None) -> None:
        with self._index_lock():
            merged = self._read_index_unlocked()
            if record is not None:
                merged[record.job_id] = record
            else:
                merged.update(self._jobs)
            self._jobs = merged
            payload = json.dumps(
                {"jobs": [asdict(j) for j in self._jobs.values()]},
                indent=2,
                sort_keys=True,
            )
            temporary = self.index_path.with_suffix(".json.tmp")
            with temporary.open("w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.index_path)
            if record is not None:
                with self.log_path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(asdict(record), sort_keys=True) + "\n")

    def register_start(
        self,
        *,
        pid: int,
        command: str,
        working_dir: str,
        log_file: str,
        progress_file: str | None = None,
        metrics_file: str | None = None,
        supervisor_file: str | None = None,
        job_kind: JobKind = "batch",
        retention: JobRetention = "task",
        preserve_on_cancel: bool = False,
        stop_on_completion: bool = True,
        expected_seconds: float | None = None,
        max_runtime_seconds: float | None = None,
        health_policy: dict[str, Any] | None = None,
        job_id: str | None = None,
        task_id: str | None = None,
        parent_task_id: str | None = None,
        workspace_root: str | None = None,
    ) -> JobRecord:
        # A manager can remain alive while another invocation adds a job to
        # the same session. Reload before conflict checks so sequential starts
        # cannot overlook a target registered by a previously stale manager.
        self._load()
        conflicts = self.find_conflicts(
            working_dir=working_dir,
            log_file=log_file,
            progress_file=progress_file,
            metrics_file=metrics_file,
            command=command,
        )
        if conflicts:
            ids = ", ".join(c.job_id for c in conflicts[:3])
            raise RuntimeError(
                "A background job is already running against the same "
                f"workspace/output target: {ids}. Reattach to the existing "
                "job or wait for it before launching another command that "
                "writes the same artifacts. Only stop a running job when it "
                "is stalled, obsolete because its script/input changed, or "
                "the user explicitly asked you to abort it; otherwise choose "
                "a distinct output path for an intentional concurrent run."
            )
        completed_conflicts = self.find_completed_conflicts(
            working_dir=working_dir,
            log_file=log_file,
            progress_file=progress_file,
            metrics_file=metrics_file,
            command=command,
        )
        if completed_conflicts:
            ids = ", ".join(c.job_id for c in completed_conflicts[:3])
            raise RuntimeError(
                "A background job already completed against the same "
                f"workspace/output target: {ids}. Do not relaunch into the "
                "same log/progress/output path; reattach to the completed job "
                "or choose a distinct output path for an intentional rerun."
            )
        now = time.time()
        if job_kind not in {"batch", "service"}:
            raise ValueError("job_kind must be 'batch' or 'service'")
        if retention not in {"task", "persistent"}:
            raise ValueError("retention must be 'task' or 'persistent'")
        if preserve_on_cancel and job_kind != "service":
            raise ValueError("only service jobs may be preserved on cancellation")
        normalized_policy = normalize_health_policy(health_policy)
        normalized_max_runtime = (
            float(max_runtime_seconds)
            if _finite_number(max_runtime_seconds)
            else None
        )
        if max_runtime_seconds is not None and (
            normalized_max_runtime is None or normalized_max_runtime <= 0
        ):
            raise ValueError("max_runtime_seconds must be positive")
        record = JobRecord(
            job_id=job_id or f"job_{uuid.uuid4().hex[:12]}",
            session_id=self.session_id,
            task_id=task_id,
            parent_task_id=parent_task_id,
            workspace_root=workspace_root,
            pid=int(pid),
            pid_start_time=_pid_start_time(int(pid)),
            command=command,
            working_dir=working_dir,
            log_file=log_file,
            progress_file=progress_file,
            metrics_file=metrics_file,
            supervisor_file=supervisor_file,
            job_kind=job_kind,
            retention=retention,
            preserve_on_cancel=bool(preserve_on_cancel),
            stop_on_completion=bool(stop_on_completion),
            expected_seconds=(
                float(expected_seconds) if _finite_number(expected_seconds) else None
            ),
            max_runtime_seconds=normalized_max_runtime,
            health_policy=normalized_policy,
            status="running",
            started_at=now,
            updated_at=now,
            last_progress_sig=_file_sig(progress_file),
            last_log_sig=_file_sig(log_file, tail_bytes=4096),
        )
        self._jobs[record.job_id] = record
        self._save(record)
        return record

    def get(self, job_id: str) -> JobRecord | None:
        return self._jobs.get(job_id)

    def recent_jobs(self, limit: int = 5) -> list[JobRecord]:
        """Return recent records without refreshing them."""
        return sorted(self._jobs.values(), key=lambda r: r.started_at, reverse=True)[:limit]

    def find_conflicts(
        self,
        *,
        working_dir: str,
        log_file: str,
        progress_file: str | None = None,
        metrics_file: str | None = None,
        command: str = "",
    ) -> list[JobRecord]:
        """Find live jobs that appear to own the same output target.

        Multiple background jobs may share a broad workspace when they
        write to clearly distinct logs/output dirs. We block only when
        durable targets overlap: same log, same progress file, or the
        same explicit output path mentioned in command flags.
        """
        wanted = _job_targets(
            working_dir,
            log_file,
            progress_file,
            metrics_file,
            command,
        )
        conflicts: list[JobRecord] = []
        for record in list(self._jobs.values()):
            try:
                record = self.refresh(record.job_id)
            except Exception:
                pass
            if record.status != "running":
                continue
            if _norm(record.working_dir) != _norm(working_dir):
                continue
            existing = _job_targets(
                record.working_dir,
                record.log_file,
                record.progress_file,
                record.metrics_file,
                record.command,
            )
            if wanted & existing:
                conflicts.append(record)
        return conflicts

    def find_completed_conflicts(
        self,
        *,
        working_dir: str,
        log_file: str,
        progress_file: str | None = None,
        metrics_file: str | None = None,
        command: str = "",
    ) -> list[JobRecord]:
        """Find completed jobs that already own the same durable target.

        A common failure mode for long-running agent tasks is stale plan
        replay: after a job has completed, an older queued instruction tries to
        launch the same pipeline again into the same workspace/log/progress
        files.  Running-job conflict checks do not catch that because the
        original process is gone.  Blocking completed-target reuse by default
        preserves the completed artifact namespace; intentional reruns should
        use a new output path or clear/rename the old job artifacts first.
        """
        wanted_outputs = _command_output_paths(command, working_dir)
        wanted_progress = _norm(progress_file) if progress_file else ""
        wanted_metrics = _norm(metrics_file) if metrics_file else ""
        wanted_command = _normalize_command(command)
        conflicts: list[JobRecord] = []
        for record in list(self._jobs.values()):
            try:
                record = self.refresh(record.job_id)
            except Exception:
                pass
            if record.status != "completed":
                continue
            if _norm(record.working_dir) != _norm(working_dir):
                continue
            existing_outputs = _command_output_paths(record.command, record.working_dir)
            existing_progress = _norm(record.progress_file) if record.progress_file else ""
            existing_metrics = _norm(record.metrics_file) if record.metrics_file else ""
            progress_is_same_command = (
                wanted_progress
                and wanted_progress == existing_progress
                and wanted_command == _normalize_command(record.command)
            )
            output_overlap = wanted_outputs & existing_outputs
            existing_completed_outputs = {p for p in output_overlap if Path(p).exists()}
            metric_is_same_command = (
                wanted_metrics
                and wanted_metrics == existing_metrics
                and wanted_command == _normalize_command(record.command)
            )
            if existing_completed_outputs or progress_is_same_command or metric_is_same_command:
                conflicts.append(record)
        return conflicts

    def refresh(self, job_id: str) -> JobRecord:
        record = self._jobs[job_id]
        if record.status == "cancelled":
            return record
        supervisor = read_supervisor_status(record.supervisor_file)
        if (
            record.status in {"completed", "failed"}
            and not _record_process_alive(record)
            and record.last_progress_sig == _file_sig(record.progress_file)
            and record.last_log_sig == _file_sig(record.log_file, tail_bytes=4096)
            and (
                supervisor is None
                or int(supervisor["exit_code"]) == record.exit_code
            )
        ):
            return record
        tail = read_log_tail(record.log_file)
        if supervisor is None and _record_process_alive(record):
            record.status = "running"
            record.exit_code = None
        else:
            supervised_exit = (
                int(supervisor["exit_code"])
                if supervisor is not None
                else None
            )
            classified = classify_failure(
                tool_name="background_job",
                error_text=tail,
                stderr=tail,
                exit_code=supervised_exit,
                command=record.command,
            )
            if supervised_exit not in {None, 0}:
                record.status = "failed"
                record.exit_code = supervised_exit
                record.failure_class = (
                    classified.failure_class
                    if classified.failure_class != "unknown"
                    else "nonzero_exit"
                )
                record.summary = _last_line(tail) or classified.evidence
                record.updated_at = time.time()
                record.last_progress_sig = _file_sig(record.progress_file)
                record.last_log_sig = _file_sig(record.log_file, tail_bytes=4096)
                self._save(record)
                return record
            if supervisor is None and classified.failure_class != "unknown":
                record.status = "failed"
                record.exit_code = 1
                record.failure_class = classified.failure_class
                record.summary = _last_line(tail) or classified.evidence
                record.updated_at = time.time()
                record.last_progress_sig = _file_sig(record.progress_file)
                record.last_log_sig = _file_sig(record.log_file, tail_bytes=4096)
                self._save(record)
                return record
            progress_state = progress_completion_state(record.progress_file)
            if progress_state.get("incomplete") is True:
                record.status = "failed"
                record.exit_code = supervised_exit if supervised_exit is not None else 1
                record.failure_class = "incomplete_progress"
                record.summary = (
                    "process exited before progress completed "
                    f"({progress_state.get('done')}/{progress_state.get('total')})"
                )
                record.updated_at = time.time()
                record.last_progress_sig = _file_sig(record.progress_file)
                record.last_log_sig = _file_sig(record.log_file, tail_bytes=4096)
                self._save(record)
                return record
            if progress_state.get("incomplete") is False:
                if progress_state.get("has_failures"):
                    record.status = "failed"
                    record.exit_code = supervised_exit if supervised_exit is not None else 1
                    record.failure_class = "partial_progress_failures"
                else:
                    record.status = "completed"
                    record.exit_code = 0
                    record.failure_class = None
                done = progress_state.get("done")
                total = progress_state.get("total")
                failed = progress_state.get("completed_failed")
                if failed:
                    record.summary = (
                        f"completed progress ({done}/{total}) with "
                        f"{failed} failed item(s)"
                    )
                else:
                    record.summary = f"completed progress ({done}/{total})"
                record.updated_at = time.time()
                record.last_progress_sig = _file_sig(record.progress_file)
                record.last_log_sig = _file_sig(record.log_file, tail_bytes=4096)
                self._save(record)
                return record
            if supervised_exit == 0:
                record.status = "completed"
                record.exit_code = 0
                record.failure_class = None
            elif classified.failure_class != "unknown":
                record.status = "failed"
                record.exit_code = 1
                record.failure_class = classified.failure_class
            elif tail:
                record.status = "completed"
                record.exit_code = 0
                record.failure_class = None
            elif classified.failure_class == "unknown":
                record.status = "unknown"
            else:
                record.status = "failed"
                record.exit_code = 1
                record.failure_class = classified.failure_class
        record.updated_at = time.time()
        record.last_progress_sig = _file_sig(record.progress_file)
        record.last_log_sig = _file_sig(record.log_file, tail_bytes=4096)
        record.summary = _last_line(tail) or record.summary
        self._save(record)
        return record

    def list_jobs(self, status: str | None = None, workspace: str | None = None) -> list[JobRecord]:
        for job_id in list(self._jobs):
            try:
                self.refresh(job_id)
            except Exception:
                pass
        records = list(self._jobs.values())
        if status:
            records = [r for r in records if r.status == status]
        if workspace:
            w = str(Path(workspace).expanduser().resolve())
            records = [r for r in records if str(Path(r.working_dir).expanduser().resolve()) == w]
        return sorted(records, key=lambda r: r.started_at, reverse=True)

    def mark_cancelled(self, job_id: str) -> JobRecord:
        record = self._jobs[job_id]
        record.status = "cancelled"
        record.updated_at = time.time()
        self._save(record)
        return record

    def mark_completed(self, job_id: str, summary: str | None = None) -> JobRecord:
        record = self._jobs[job_id]
        record.status = "completed"
        record.exit_code = 0
        record.failure_class = None
        record.summary = summary or record.summary
        record.updated_at = time.time()
        self._save(record)
        return record

    def reattach(self, job_id: str) -> JobRecord:
        return self.refresh(job_id)

    def process_alive(self, job_id: str) -> bool:
        """Check both PID liveness and durable process identity."""

        return _record_process_alive(self._jobs[job_id])

    def assess_health(
        self,
        job_id: str,
        *,
        default_stall_seconds: float = 600.0,
        now: float | None = None,
        persist: bool = False,
    ) -> dict[str, Any]:
        """Return and persist an advisory health snapshot for a job."""

        record = self.refresh(job_id)
        assessment = assess_job_health(
            process_alive=_record_process_alive(record),
            status=record.status,
            log_file=record.log_file,
            progress_file=record.progress_file,
            metrics_file=record.metrics_file,
            health_policy=record.health_policy,
            default_stall_seconds=default_stall_seconds,
            now=now,
        ).to_dict()
        if persist:
            self.record_health(job_id, assessment)
        return assessment

    def record_health(
        self,
        job_id: str,
        assessment: dict[str, Any],
    ) -> JobRecord:
        """Persist health only when decision-relevant evidence changes."""

        record = self._jobs[job_id]
        previous = record.last_health or {}
        record.last_health = assessment
        # Persist decision transitions, not every new training sample. The
        # live assessment always reads current metrics; writing the full job
        # index at step frequency would create needless churn on multi-day runs.
        def _decision_key(snapshot: dict[str, Any]) -> tuple[object, ...]:
            return (
                snapshot.get("state"),
                tuple(snapshot.get("reasons") or ()),
            )

        old_key = _decision_key(previous)
        new_key = _decision_key(assessment)
        if old_key != new_key:
            self._save(record)
        return record


def _last_line(text: str) -> str | None:
    for line in reversed(text.splitlines()):
        s = line.strip()
        if s and s not in {"{", "}", "[", "]", "},", "],"}:
            return s[:500]
    return None


def _norm(path: str | None) -> str:
    if not path:
        return ""
    try:
        return str(Path(path).expanduser().resolve())
    except Exception:
        return os.path.abspath(os.path.expanduser(str(path)))


def _command_output_paths(command: str, working_dir: str) -> set[str]:
    """Best-effort extraction of explicit output paths from shell text."""
    if not command:
        return set()
    paths: set[str] = set()
    patterns = [
        r"(?:--(?:output|output_json|audit_md|output_dir|out|save_dir|result|results|log_file|progress_file)|-o)\s+([^\s;&|]+)",
        r">\s*([^\s;&|]+)",
        r"([A-Za-z0-9_./-]*(?:results|progress|metrics|checkpoint|model|run_log)[A-Za-z0-9_./-]*\.(?:jsonl|json|md|txt|pt|pth|csv|log))",
    ]
    for pat in patterns:
        for match in re.finditer(pat, command):
            raw = match.group(1).strip("'\"")
            if not raw:
                continue
            p = Path(raw).expanduser()
            if not p.is_absolute():
                p = Path(working_dir) / p
            paths.add(_norm(str(p)))
    return paths


def _normalize_command(command: str) -> str:
    return " ".join((command or "").split())


def _job_targets(
    working_dir: str,
    log_file: str,
    progress_file: str | None,
    metrics_file: str | None,
    command: str,
) -> set[str]:
    targets = {_norm(log_file)}
    if progress_file:
        targets.add(_norm(progress_file))
    if metrics_file:
        targets.add(_norm(metrics_file))
    targets.update(_command_output_paths(command, working_dir))
    return {t for t in targets if t}


# ── Session-scoped reaping ────────────────────────────────────────────────
#
# Background jobs are registered per-session under
# ``<file_base_path>/agent-jobs/<session_id>/jobs.json``. When an agent
# task finishes (success, failure, abort, or timeout), any background
# process it launched directly — or that a subagent it spawned launched —
# is orphaned unless something explicitly terminates it. Orphaned jobs
# keep consuming compute and can hold resources (GPU memory, ports,
# locks) that the next task needs.
#
# ``reap_session_bg_jobs`` provides the safety net: at task finalize
# time we enumerate the finishing session plus any descendant subagent
# sessions, signal their still-``running`` jobs' process groups, and
# mark the records cancelled in the durable index so subsequent
# inspections reflect the new state.

# Native subagents now share their root's session; only that root invokes
# session-wide cleanup. Also retain cleanup of legacy ``.sub<token>`` indexes.
_SUBSESSION_SEPARATOR = ".sub"


def _session_is_descendant(candidate: str, ancestor: str) -> bool:
    """True if ``candidate`` is ``ancestor`` or a subagent descendant of it.

    Legacy subagent session ids used ``<parent>.sub<token>``; deeper spawns
    extended it further. ``startswith(ancestor + ".sub")`` therefore
    matches every descendant at any depth while excluding sibling
    sessions whose prefix merely overlaps (e.g. ``default-2`` vs
    ``default``).
    """
    if not candidate or not ancestor:
        return False
    if candidate == ancestor:
        return True
    return candidate.startswith(ancestor + _SUBSESSION_SEPARATOR)


def _enumerate_session_ids(file_base_path: str | Path) -> list[str]:
    """Return all session ids that have a job index on disk."""
    root = Path(file_base_path) / "agent-jobs"
    if not root.is_dir():
        return []
    sessions: list[str] = []
    try:
        for entry in root.iterdir():
            if entry.is_dir() and (entry / "jobs.json").exists():
                sessions.append(entry.name)
    except OSError:
        return []
    return sessions


def _terminate_pid_group(pid: int, signum: int) -> bool:
    """Send ``signum`` to the process group led by ``pid``.

    Falls back to signalling the lone pid if the process is not a group
    leader (or the lookup fails). Returns True iff at least one signal
    was delivered without error.
    """
    if pid <= 0:
        return False
    try:
        pgid = os.getpgid(pid)
    except (ProcessLookupError, PermissionError, OSError):
        pgid = pid
    delivered = False
    try:
        os.killpg(pgid, signum)
        delivered = True
    except (ProcessLookupError, PermissionError, OSError):
        try:
            os.kill(pid, signum)
            delivered = True
        except (ProcessLookupError, PermissionError, OSError):
            pass
    return delivered


def _process_descendants(pid: int) -> list[int]:
    """Return visible descendants before their supervisor can be terminated."""

    if pid <= 0 or not Path("/proc").is_dir():
        return []
    children: dict[int, list[int]] = {}
    try:
        entries = [entry for entry in os.listdir("/proc") if entry.isdigit()]
    except OSError:
        return []
    for entry in entries:
        try:
            stat = Path(f"/proc/{entry}/stat").read_text(
                encoding="utf-8",
                errors="replace",
            )
            fields = stat.rsplit(")", 1)[1].strip().split()
            parent = int(fields[1])
            children.setdefault(parent, []).append(int(entry))
        except (IndexError, OSError, ValueError):
            continue
    descendants: list[int] = []
    pending = list(children.get(pid, []))
    while pending:
        child = pending.pop()
        if child in descendants:
            continue
        descendants.append(child)
        pending.extend(children.get(child, []))
    return descendants


def _process_identity_matches(pid: int, start_time: int | None) -> bool:
    """Return whether a PID still identifies the process captured earlier."""

    if not _pid_alive(pid):
        return False
    return start_time is None or _pid_start_time(pid) == start_time


def _terminate_job_tree(
    pid: int,
    signum: int,
) -> tuple[bool, list[tuple[int, int | None]]]:
    """Signal detached worker groups before signalling their supervisor."""

    descendants = [
        (target, _pid_start_time(target))
        for target in _process_descendants(pid)
    ]
    delivered = False
    for target, start_time in reversed(descendants):
        if _process_identity_matches(target, start_time):
            delivered = _terminate_pid_group(target, signum) or delivered
    delivered = _terminate_pid_group(pid, signum) or delivered
    return delivered, descendants


def reap_session_bg_jobs(
    file_base_path: str | Path,
    session_id: str,
    *,
    include_subagent_sessions: bool = True,
    grace_seconds: float = 5.0,
    preserve_requested_services: bool = False,
    preserve_persistent_jobs: bool = False,
) -> dict:
    """Terminate any still-running background jobs owned by a session.

    Intended as an idempotent safety net invoked when an agent task
    finalizes. The reaper:

    1. Enumerates the finishing session, plus (by default) every
       descendant subagent session that shares its id prefix.
    2. For each session, loads the durable ``JobManager`` index and
       refreshes records so liveness reflects the current state.
    3. Sends SIGTERM to the process group of every record still marked
       ``running``; after ``grace_seconds`` it sends SIGKILL to any
       process group that is still alive, and marks the record
       ``cancelled`` in the index.

    Explicitly persistent jobs can be preserved across task boundaries.
    ``preserve_requested_services`` remains the compatibility switch for
    cancellation-preserved service jobs.

    All errors are caught and logged; the helper never raises so it can
    be called unconditionally from cleanup paths.
    """
    if not session_id:
        return {"reaped": [], "skipped": [], "errors": []}
    try:
        base = Path(file_base_path) if file_base_path else Path("/tmp")
    except Exception:
        base = Path("/tmp")

    candidates = _enumerate_session_ids(base) or [session_id]
    if include_subagent_sessions:
        target_sessions = [
            s for s in candidates if _session_is_descendant(s, session_id)
        ]
    else:
        target_sessions = [s for s in candidates if s == session_id]
    if session_id not in target_sessions:
        target_sessions.append(session_id)

    reaped: list[dict] = []
    skipped: list[dict] = []
    errors: list[str] = []
    records_to_check: list[
        tuple[JobRecord, str, list[tuple[int, int | None]]]
    ] = []

    for sess in sorted(set(target_sessions)):
        try:
            manager = JobManager(file_base_path=base, session_id=sess)
        except Exception as exc:
            errors.append(f"session={sess}: JobManager init failed: {exc}")
            continue
        try:
            records = manager.list_jobs(status="running")
        except Exception as exc:
            errors.append(f"session={sess}: list_jobs failed: {exc}")
            continue
        for record in records:
            if preserve_persistent_jobs and record.retention == "persistent":
                skipped.append({
                    "job_id": record.job_id,
                    "reason": "persistent job",
                    "session": sess,
                })
                continue
            if preserve_requested_services and record.preserve_on_cancel:
                skipped.append({
                    "job_id": record.job_id,
                    "reason": "explicitly preserved service",
                    "session": sess,
                })
                continue
            pid = int(record.pid or 0)
            if pid <= 0:
                skipped.append({"job_id": record.job_id, "reason": "no pid", "session": sess})
                continue
            if not _record_process_alive(record):
                # Race: the job exited between refresh and our check;
                # treat it as already-gone so we don't double-mark.
                skipped.append({
                    "job_id": record.job_id,
                    "reason": "already exited",
                    "session": sess,
                })
                continue
            delivered, descendants = _terminate_job_tree(pid, signal.SIGTERM)
            try:
                manager.mark_cancelled(record.job_id)
            except Exception as exc:
                errors.append(
                    f"session={sess} job={record.job_id}: mark_cancelled failed: {exc}"
                )
            reaped.append({
                "job_id": record.job_id,
                "session": sess,
                "pid": pid,
                "signal": "SIGTERM",
                "delivered": delivered,
                "command": (record.command or "")[:200],
            })
            records_to_check.append((record, record.job_id, descendants))

    if records_to_check:
        # After the optional grace period, immediately escalate survivors.
        # Supervisor-managed jobs get a short bounded handoff even when callers
        # request zero grace. This lets the portable supervisor forward TERM,
        # escalate its detached worker, and reap it on hosts without ``/proc``.
        handoff_seconds = max(
            max(
                1.25 if record.supervisor_file else 0.0
                for record, _job_id, _descendants in records_to_check
            ),
            max(0.0, float(grace_seconds)),
        )
        if handoff_seconds > 0:
            time.sleep(min(handoff_seconds, 30.0))
        for record, job_id, descendants in records_to_check:
            for target, start_time in descendants:
                if _process_identity_matches(target, start_time):
                    _terminate_pid_group(target, signal.SIGKILL)
            if _record_process_alive(record):
                _terminate_pid_group(record.pid, signal.SIGKILL)

    if reaped or errors:
        logger.info(
            "reaped %d background job(s) for session=%s (descendants=%s); errors=%d",
            len(reaped),
            session_id,
            include_subagent_sessions,
            len(errors),
        )
    return {"reaped": reaped, "skipped": skipped, "errors": errors}
