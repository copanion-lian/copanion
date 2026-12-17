from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from copanion.core.agent import _semantic_tool_failure
from copanion.core import jobs as jobs_module
from copanion.core.deadline import (
    ExecutionDeadline,
    closure_reserve_seconds,
    finalization_floor_seconds,
)
from copanion.core.execution_context import ExecutionContext
from copanion.core.jobs import (
    JobManager,
    progress_completion_state,
    read_supervisor_status,
    reap_session_bg_jobs,
)
from copanion.tools.shell import tools as shell_tools
from copanion.tools.shell.process import _pid_alive
from copanion.tools.shell.tools import (
    ExecuteCommandTool,
    StartBackgroundCommandTool,
    WaitForBackgroundCommandTool,
)


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_execution_deadline_scales_reserve_and_clamps_work() -> None:
    clock = FakeClock()
    deadline = ExecutionDeadline(
        total_seconds=900,
        closure_reserve_seconds=closure_reserve_seconds(900, 120),
        clock=clock,
    )

    assert deadline.snapshot().closure_reserve_seconds == 90
    assert deadline.snapshot().finalization_floor_seconds == 30
    assert deadline.limit_work_seconds(1800) == 810
    clock.now = 800
    assert deadline.limit_work_seconds(1800) == 10
    clock.now = 810
    assert deadline.limit_work_seconds(1800) == 0
    assert deadline.limit_foreground_seconds(1800) == 60
    assert deadline.snapshot().validation_remaining_seconds == 60
    assert deadline.snapshot().in_closure_reserve
    assert not deadline.snapshot().in_finalization_floor
    clock.now = 870
    assert deadline.limit_foreground_seconds(1800) == 0
    assert deadline.snapshot().in_finalization_floor
    assert finalization_floor_seconds(90) == 30
    assert "final-response floor" in deadline.render_hint()


def test_execution_deadline_preserves_initial_elapsed_time() -> None:
    clock = FakeClock()
    deadline = ExecutionDeadline(
        total_seconds=900,
        closure_reserve_seconds=90,
        initial_elapsed_seconds=800,
        clock=clock,
    )

    assert deadline.snapshot().elapsed_seconds == 800
    assert deadline.snapshot().remaining_seconds == 100
    assert deadline.limit_work_seconds(1800) == 10
    assert deadline.limit_foreground_seconds(1800) == 10


def test_execution_context_shares_operational_deadline() -> None:
    deadline = ExecutionDeadline(total_seconds=60, closure_reserve_seconds=10)
    parent = ExecutionContext(session_id="parent", cwd="/tmp", deadline=deadline)
    child = parent.child(session_id="child")

    assert child.deadline is deadline
    deadline.reset(
        total_seconds=30,
        closure_reserve_seconds=5,
        initial_elapsed_seconds=20,
    )
    assert child.deadline.snapshot().remaining_seconds == pytest.approx(10)


def test_progress_requires_explicit_committed_completion(tmp_path: Path) -> None:
    progress = tmp_path / "progress.json"
    (tmp_path / "model.pt").write_bytes(b"checkpoint")
    progress.write_text(
        json.dumps(
            {
                "status": "complete",
                "done": 4,
                "total": 4,
                "artifact_committed": True,
                "validation_passed": True,
                "artifacts": ["model.pt"],
            }
        ),
        encoding="utf-8",
    )

    state = progress_completion_state(str(progress))

    assert state["completion_committed"] is True
    assert state["artifacts"] == ["model.pt"]

    progress.write_text(
        json.dumps(
            {
                "status": "complete",
                "artifact_committed": True,
                "artifacts": ["unvalidated.bin"],
            }
        ),
        encoding="utf-8",
    )
    assert progress_completion_state(str(progress))["completion_committed"] is False

    progress.write_text(
        json.dumps(
            {
                "status": "complete",
                "done": 1,
                "total": 2,
                "artifact_committed": True,
                "validation_passed": True,
                "artifacts": ["model.pt"],
            }
        ),
        encoding="utf-8",
    )
    assert progress_completion_state(str(progress))["completion_committed"] is False


def test_job_manager_loads_records_from_before_job_policy_fields(
    tmp_path: Path,
) -> None:
    jobs_dir = tmp_path / "agent-jobs" / "s1"
    jobs_dir.mkdir(parents=True)
    (jobs_dir / "jobs.json").write_text(
        json.dumps(
            {
                "jobs": [
                    {
                        "job_id": "legacy-job",
                        "session_id": "s1",
                        "pid": 99999999,
                        "command": "echo done",
                        "working_dir": str(tmp_path),
                        "log_file": str(tmp_path / "legacy.log"),
                        "status": "unknown",
                        "started_at": 1,
                        "updated_at": 1,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    record = JobManager(tmp_path, session_id="s1").get("legacy-job")

    assert record is not None
    assert record.job_kind == "batch"
    assert record.preserve_on_cancel is False
    assert record.stop_on_completion is True
    assert record.supervisor_file is None


def test_supervisor_record_overrides_ambiguous_pid_liveness(tmp_path: Path) -> None:
    log = tmp_path / "job.log"
    supervisor = tmp_path / "supervisor.json"
    log.write_text("done\n", encoding="utf-8")
    supervisor.write_text(
        json.dumps({"exit_code": 0, "finished_at": time.time()}),
        encoding="utf-8",
    )
    manager = JobManager(tmp_path, session_id="s1")
    record = manager.register_start(
        pid=99999999,
        command="echo done",
        working_dir=str(tmp_path),
        log_file=str(log),
        supervisor_file=str(supervisor),
    )

    refreshed = manager.refresh(record.job_id)

    assert read_supervisor_status(str(supervisor))["exit_code"] == 0
    assert refreshed.status == "completed"
    assert refreshed.exit_code == 0


def test_supervisor_status_ignores_reused_pid_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    supervisor = tmp_path / "supervisor.json"
    supervisor.write_text(
        json.dumps({
            "exit_code": 0,
            "finished_at": time.time(),
            "supervisor_pid": 1234,
            "supervisor_start_time": 10,
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(jobs_module, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(jobs_module, "_pid_start_time", lambda pid: 20)

    status = read_supervisor_status(str(supervisor))

    assert status is not None
    assert status["exit_code"] == 0


def test_supervisor_status_without_start_identity_is_terminal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    supervisor = tmp_path / "supervisor.json"
    supervisor.write_text(
        json.dumps({
            "exit_code": 0,
            "finished_at": time.time(),
            "supervisor_pid": 1234,
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(jobs_module, "_pid_alive", lambda pid: True)

    assert read_supervisor_status(str(supervisor))["exit_code"] == 0


def test_descendant_identity_rejects_reused_pid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(jobs_module, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(jobs_module, "_pid_start_time", lambda pid: 20)

    assert not jobs_module._process_identity_matches(1234, 10)
    assert jobs_module._process_identity_matches(1234, 20)


@pytest.mark.asyncio
async def test_foreground_command_runs_in_validation_window(
    tmp_path: Path,
) -> None:
    clock = FakeClock()
    deadline = ExecutionDeadline(
        total_seconds=60,
        closure_reserve_seconds=10,
        clock=clock,
    )
    clock.now = 50
    context = ExecutionContext(
        session_id="s1",
        cwd=str(tmp_path),
        deadline=deadline,
    )

    result = await ExecuteCommandTool(safe_mode=False).execute_with_context(
        context,
        command=f"{sys.executable} -c \"open('validated', 'w').close()\"",
    )

    assert "Command executed successfully" in result
    assert (tmp_path / "validated").exists()


@pytest.mark.asyncio
async def test_foreground_command_is_declined_inside_finalization_floor(
    tmp_path: Path,
) -> None:
    clock = FakeClock()
    deadline = ExecutionDeadline(
        total_seconds=60,
        closure_reserve_seconds=10,
        clock=clock,
    )
    clock.now = 55
    context = ExecutionContext(
        session_id="s1",
        cwd=str(tmp_path),
        deadline=deadline,
    )

    result = await ExecuteCommandTool(safe_mode=False).execute_with_context(
        context,
        command=f"{sys.executable} -c \"open('should-not-exist', 'w').close()\"",
    )

    assert "Status: BUDGET_LIMIT" in result
    assert "Final-response floor: 5s" in result
    assert not (tmp_path / "should-not-exist").exists()


@pytest.mark.asyncio
async def test_cancelling_foreground_command_terminates_process_tree(
    tmp_path: Path,
) -> None:
    pid_file = tmp_path / "pid"
    context = ExecutionContext(session_id="s1", cwd=str(tmp_path))
    task = asyncio.create_task(
        ExecuteCommandTool(timeout=30, safe_mode=False).execute_with_context(
            context,
            command=f"echo $$ > {pid_file}; sleep 30",
        )
    )
    for _ in range(100):
        if pid_file.exists():
            break
        await asyncio.sleep(0.01)
    pid = int(pid_file.read_text(encoding="utf-8"))

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert not _pid_alive(pid)


@pytest.mark.asyncio
async def test_background_launch_uses_runtime_estimate(tmp_path: Path) -> None:
    deadline = ExecutionDeadline(total_seconds=100, closure_reserve_seconds=20)
    result = await StartBackgroundCommandTool(
        log_dir=str(tmp_path),
        safe_mode=False,
    ).execute(
        command="sleep 1",
        expected_seconds=90,
        _deadline=deadline,
    )

    assert "Status: BUDGET_LIMIT" in result
    assert "Job started: no" in result


@pytest.mark.asyncio
async def test_background_launch_ignores_disabled_shared_deadline(
    tmp_path: Path,
) -> None:
    deadline = ExecutionDeadline(total_seconds=60, closure_reserve_seconds=10)
    deadline.disable()
    result = await StartBackgroundCommandTool(
        log_dir=str(tmp_path),
        safe_mode=False,
    ).execute(
        command="sleep 0.1",
        _deadline=deadline,
    )
    pid = int(next(
        line.split(":", 1)[1].strip()
        for line in result.splitlines()
        if line.strip().startswith("PID:")
    ))
    meta = Path(next(
        line.split(":", 1)[1].strip()
        for line in result.splitlines()
        if line.strip().startswith("Meta:")
    ))

    try:
        assert "Background job started successfully" in result
        assert "max_runtime_seconds:" not in meta.read_text(encoding="utf-8")
    finally:
        for _ in range(50):
            if not _pid_alive(pid):
                break
            await asyncio.sleep(0.02)
        if _pid_alive(pid):
            shell_tools._terminate_process_tree(pid, force=True, grace_seconds=0.1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("job_kind", "retention"),
    [("batch", "task"), ("batch", "persistent"), ("service", "task")],
)
async def test_deadline_owned_background_job_inherits_runtime_limit(
    tmp_path: Path,
    job_kind: str,
    retention: str,
) -> None:
    deadline = ExecutionDeadline(total_seconds=4.0, closure_reserve_seconds=1.0)
    result = await StartBackgroundCommandTool(
        log_dir=str(tmp_path),
        safe_mode=False,
    ).execute(
        command="sleep 30",
        job_kind=job_kind,
        retention=retention,
        _deadline=deadline,
    )
    pid_line = next(
        line for line in result.splitlines() if line.strip().startswith("PID:")
    )
    meta_line = next(
        line for line in result.splitlines() if line.strip().startswith("Meta:")
    )
    supervisor_line = next(
        line
        for line in result.splitlines()
        if line.strip().startswith("Supervisor:")
    )
    pid = int(pid_line.split(":", 1)[1].strip())
    meta = Path(meta_line.split(":", 1)[1].strip())
    supervisor = Path(supervisor_line.split(":", 1)[1].strip())

    try:
        max_runtime_line = next(
            line
            for line in meta.read_text(encoding="utf-8").splitlines()
            if line.startswith("max_runtime_seconds:")
        )
        assert 1 <= float(max_runtime_line.split(":", 1)[1]) <= 3.0
        for _ in range(100):
            if read_supervisor_status(str(supervisor)) is not None:
                break
            await asyncio.sleep(0.05)
        status = read_supervisor_status(str(supervisor))
        assert status is not None
        assert status["exit_code"] == 124
        assert not _pid_alive(pid)
    finally:
        if _pid_alive(pid):
            shell_tools._terminate_process_tree(pid, force=True, grace_seconds=0.1)


def test_background_launch_schema_exposes_optional_runtime_estimate(
    tmp_path: Path,
) -> None:
    schema = StartBackgroundCommandTool(
        log_dir=str(tmp_path),
        safe_mode=False,
    ).input_schema

    assert "expected_seconds" in schema["properties"]
    assert "expected_seconds" not in schema["required"]


def test_budget_limit_is_a_semantic_tool_failure() -> None:
    failed, failure_class = _semantic_tool_failure(
        "execute_command",
        "Status: BUDGET_LIMIT\nCommand started: no",
        {"command": "long-running-task"},
    )

    assert failed is True
    assert failure_class == "timeout"


@pytest.mark.asyncio
async def test_wait_stops_batch_after_committed_anytime_result(tmp_path: Path) -> None:
    log = tmp_path / "job.log"
    progress = tmp_path / "progress.json"
    (tmp_path / "artifact.bin").write_bytes(b"validated")
    log.write_text("valid artifact committed\n", encoding="utf-8")
    progress.write_text(
        json.dumps(
            {
                "status": "complete",
                "done": 1,
                "total": 1,
                "artifact_committed": True,
                "validation_passed": True,
                "artifacts": [str(tmp_path / "artifact.bin")],
            }
        ),
        encoding="utf-8",
    )
    proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
    manager = JobManager(tmp_path, session_id="s1")
    record = manager.register_start(
        pid=proc.pid,
        command="sleep 30",
        working_dir=str(tmp_path),
        log_file=str(log),
        progress_file=str(progress),
        job_kind="batch",
        stop_on_completion=True,
    )
    token = shell_tools._job_context_var.set(
        {"session_id": "s1", "file_base_path": str(tmp_path)}
    )
    try:
        result = await WaitForBackgroundCommandTool().execute(job_id=record.job_id)
        await asyncio.to_thread(proc.wait, 3)
    finally:
        shell_tools._job_context_var.reset(token)
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2)

    assert "Status: COMPLETED" in result
    assert "committed progress marker" in result
    assert "Optional trailing work stopped: yes" in result
    assert JobManager(tmp_path, session_id="s1").get(record.job_id).status == "completed"


@pytest.mark.asyncio
async def test_wait_returns_at_operational_closure_boundary(tmp_path: Path) -> None:
    log = tmp_path / "job.log"
    log.write_text("still working\n", encoding="utf-8")
    proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
    manager = JobManager(tmp_path, session_id="s1")
    record = manager.register_start(
        pid=proc.pid,
        command="sleep 30",
        working_dir=str(tmp_path),
        log_file=str(log),
        job_kind="batch",
    )
    clock = FakeClock()
    deadline = ExecutionDeadline(
        total_seconds=60,
        closure_reserve_seconds=10,
        clock=clock,
    )
    clock.now = 50
    token = shell_tools._job_context_var.set(
        {"session_id": "s1", "file_base_path": str(tmp_path)}
    )
    try:
        result = await WaitForBackgroundCommandTool().execute(
            job_id=record.job_id,
            timeout_seconds=1800,
            _deadline=deadline,
        )
        await asyncio.to_thread(proc.wait, 3)
    finally:
        shell_tools._job_context_var.reset(token)
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2)

    assert "Status: BUDGET_LIMIT" in result
    assert "Closure reserve: 10s" in result


@pytest.mark.asyncio
async def test_wait_preserves_persistent_job_at_task_closure(tmp_path: Path) -> None:
    log = tmp_path / "persistent.log"
    log.write_text("still working\n", encoding="utf-8")
    proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
    manager = JobManager(tmp_path, session_id="s1")
    record = manager.register_start(
        pid=proc.pid,
        command="sleep 30",
        working_dir=str(tmp_path),
        log_file=str(log),
        job_kind="batch",
        retention="persistent",
    )
    clock = FakeClock()
    deadline = ExecutionDeadline(
        total_seconds=60,
        closure_reserve_seconds=10,
        clock=clock,
    )
    clock.now = 50
    token = shell_tools._job_context_var.set(
        {"session_id": "s1", "file_base_path": str(tmp_path)}
    )
    try:
        result = await WaitForBackgroundCommandTool().execute(
            job_id=record.job_id,
            observation_seconds=1800,
            _deadline=deadline,
        )
        assert "Status: BUDGET_LIMIT" in result
        assert "Job disposition: preserved" in result
        assert _pid_alive(proc.pid)
    finally:
        shell_tools._job_context_var.reset(token)
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=2)


def test_cancellation_reaper_preserves_only_opted_in_service(tmp_path: Path) -> None:
    batch = subprocess.Popen(["sleep", "30"], start_new_session=True)
    service = subprocess.Popen(["sleep", "30"], start_new_session=True)
    manager = JobManager(tmp_path, session_id="s1")
    manager.register_start(
        pid=batch.pid,
        command="sleep 30",
        working_dir=str(tmp_path / "batch"),
        log_file=str(tmp_path / "batch.log"),
        job_kind="batch",
    )
    kept = manager.register_start(
        pid=service.pid,
        command="sleep 30",
        working_dir=str(tmp_path / "service"),
        log_file=str(tmp_path / "service.log"),
        job_kind="service",
        preserve_on_cancel=True,
    )
    try:
        result = reap_session_bg_jobs(
            tmp_path,
            "s1",
            grace_seconds=0,
            preserve_requested_services=True,
        )
        batch.wait(timeout=3)

        assert any(row["job_id"] == kept.job_id for row in result["skipped"])
        assert service.poll() is None
    finally:
        for process in (batch, service):
            if process.poll() is None:
                process.kill()
            process.wait(timeout=2)


def test_zero_grace_reaper_force_kills_sigterm_resistant_batch(
    tmp_path: Path,
) -> None:
    process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "import signal,time; "
                "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                "print('ready', flush=True); time.sleep(30)"
            ),
        ],
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    assert process.stdout is not None
    assert process.stdout.readline().strip() == "ready"
    manager = JobManager(tmp_path, session_id="s1")
    manager.register_start(
        pid=process.pid,
        command="sigterm-resistant batch",
        working_dir=str(tmp_path),
        log_file=str(tmp_path / "resistant.log"),
        job_kind="batch",
    )
    try:
        reap_session_bg_jobs(tmp_path, "s1", grace_seconds=0)
        process.wait(timeout=3)
        assert not _pid_alive(process.pid)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=2)


@pytest.mark.asyncio
async def test_zero_grace_reaper_kills_supervisor_worker_tree(
    tmp_path: Path,
) -> None:
    worker_pid_file = tmp_path / "worker.pid"
    token = shell_tools._job_context_var.set({
        "session_id": "s1",
        "file_base_path": str(tmp_path),
    })
    result = ""
    try:
        result = await StartBackgroundCommandTool(
            log_dir=str(tmp_path),
            safe_mode=False,
        ).execute(
            command=(
                f"{sys.executable} -c \"import os,time; "
                f"open(r'{worker_pid_file}', 'w').write(str(os.getpid())); "
                "time.sleep(30)\""
            ),
        )
        supervisor_pid = int(next(
            line.split(":", 1)[1].strip()
            for line in result.splitlines()
            if line.strip().startswith("PID:")
        ))
        for _ in range(100):
            if worker_pid_file.exists():
                break
            await asyncio.sleep(0.01)
        assert worker_pid_file.exists()
        worker_pid = int(worker_pid_file.read_text(encoding="utf-8"))

        reap_session_bg_jobs(tmp_path, "s1", grace_seconds=0)
        for _ in range(100):
            if not _pid_alive(supervisor_pid) and not _pid_alive(worker_pid):
                break
            await asyncio.sleep(0.01)

        assert not _pid_alive(supervisor_pid)
        assert not _pid_alive(worker_pid)
    finally:
        shell_tools._job_context_var.reset(token)
        if result:
            for line in result.splitlines():
                if line.strip().startswith("PID:"):
                    pid = int(line.split(":", 1)[1].strip())
                    if _pid_alive(pid):
                        shell_tools._terminate_process_tree(
                            pid,
                            force=True,
                            grace_seconds=0.1,
                        )


@pytest.mark.asyncio
async def test_wait_cancellation_stops_batch_but_preserves_opted_in_service(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "copanion.utils.config.get_settings",
        lambda: SimpleNamespace(file_base_path=str(tmp_path)),
    )
    manager = JobManager(tmp_path, session_id="s1")
    events = []
    context = ExecutionContext(
        session_id="s1",
        cwd=str(tmp_path),
        on_tool_event=events.append,
    )
    processes = []

    async def cancel_wait(record):
        before = len(events)
        task = asyncio.create_task(
            WaitForBackgroundCommandTool().execute_with_context(
                context,
                job_id=record.job_id,
            )
        )
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return events[before:]

    try:
        batch = subprocess.Popen(["sleep", "30"], start_new_session=True)
        processes.append(batch)
        batch_record = manager.register_start(
            pid=batch.pid,
            command="sleep 30",
            working_dir=str(tmp_path / "batch"),
            log_file=str(tmp_path / "batch.log"),
            job_kind="batch",
        )
        await cancel_wait(batch_record)
        assert not _pid_alive(batch.pid)

        service = subprocess.Popen(["sleep", "30"], start_new_session=True)
        processes.append(service)
        service_progress = tmp_path / "service-progress.json"
        service_progress.write_text(
            '{"label":"running service","done":0,"total":2}',
            encoding="utf-8",
        )
        service_record = manager.register_start(
            pid=service.pid,
            command="sleep 30",
            working_dir=str(tmp_path / "service"),
            log_file=str(tmp_path / "service.log"),
            job_kind="service",
            preserve_on_cancel=True,
            progress_file=str(service_progress),
        )
        service_events = await cancel_wait(service_record)
        assert _pid_alive(service.pid)
        assert service_events
        assert {event.get("progress_id") for event in service_events} == {
            f"wait-bg-{service.pid}",
        }
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=2)


@pytest.mark.asyncio
async def test_wait_cancellation_stops_legacy_unregistered_pid(
    tmp_path: Path,
) -> None:
    log = tmp_path / "legacy.log"
    log.write_text("running\n", encoding="utf-8")
    process = subprocess.Popen(["sleep", "30"], start_new_session=True)
    context = ExecutionContext(session_id="s1", cwd=str(tmp_path))
    task = asyncio.create_task(
        WaitForBackgroundCommandTool().execute_with_context(
            context,
            pid=process.pid,
            log_file=str(log),
        )
    )
    try:
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not _pid_alive(process.pid)
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=2)


@pytest.mark.asyncio
async def test_background_supervisor_writes_exit_status(tmp_path: Path) -> None:
    tool = StartBackgroundCommandTool(log_dir=str(tmp_path), safe_mode=False)

    result = await tool.execute(
        command=f'{sys.executable} -c "print(\'done\')"',
        working_dir=str(tmp_path),
    )
    supervisor_line = next(
        line for line in result.splitlines() if line.strip().startswith("Supervisor:")
    )
    supervisor = Path(supervisor_line.split(":", 1)[1].strip())
    for _ in range(40):
        if read_supervisor_status(str(supervisor)) is not None:
            break
        await asyncio.sleep(0.05)

    status = read_supervisor_status(str(supervisor))
    assert status is not None
    assert status["exit_code"] == 0
