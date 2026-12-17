from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
from pathlib import Path

import pytest

from copanion.core import job_health
from copanion.core.exceptions import ShellError
from copanion.core.job_health import assess_job_health, normalize_health_policy
from copanion.core.jobs import JobManager, reap_session_bg_jobs
from copanion.tools.shell import tools as shell_tools
from copanion.tools.shell.process import _pid_alive
from copanion.tools.shell.tools import (
    CheckBackgroundCommandTool,
    ReattachBackgroundJobTool,
    StartBackgroundCommandTool,
    WaitForBackgroundCommandTool,
)


def _write_metrics(path: Path, values: list[float]) -> None:
    path.write_text(
        "".join(json.dumps({"loss": value}) + "\n" for value in values),
        encoding="utf-8",
    )


def test_health_policy_is_generic_and_validated() -> None:
    policy = normalize_health_policy(
        {
            "primary_metric": "validation.score",
            "direction": "maximize",
            "min_delta": 0.01,
            "warmup_samples": 2,
            "patience_samples": 3,
            "expected_update_seconds": 120,
        }
    )

    assert policy["primary_metric"] == "validation.score"
    assert policy["direction"] == "maximize"
    with pytest.raises(ValueError, match="direction"):
        normalize_health_policy(
            {"primary_metric": "score", "direction": "sideways"}
        )
    with pytest.raises(ValueError, match="integer"):
        normalize_health_policy(
            {"primary_metric": "score", "patience_samples": 3.5}
        )


def test_terminal_job_refresh_is_idempotent(tmp_path: Path) -> None:
    log = tmp_path / "job.log"
    log.write_text('{\n  "status": "done"\n}\n', encoding="utf-8")
    supervisor = tmp_path / "supervisor.json"
    manager = JobManager(tmp_path, session_id="s1")
    record = manager.register_start(
        pid=999_999_999,
        command="completed command",
        working_dir=str(tmp_path),
        log_file=str(log),
        supervisor_file=str(supervisor),
    )
    supervisor.write_text(
        json.dumps({"exit_code": 0, "finished_at": time.time()}),
        encoding="utf-8",
    )

    first = manager.refresh(record.job_id)
    line_count = len(manager.log_path.read_text(encoding="utf-8").splitlines())
    updated_at = first.updated_at
    second = manager.refresh(record.job_id)

    assert second.status == "completed"
    assert second.summary == '"status": "done"'
    assert second.updated_at == updated_at
    assert len(manager.log_path.read_text(encoding="utf-8").splitlines()) == line_count


def test_terminal_job_refresh_accepts_late_supervisor_failure(tmp_path: Path) -> None:
    log = tmp_path / "job.log"
    log.write_text("apparent completion\n", encoding="utf-8")
    supervisor = tmp_path / "supervisor.json"
    artifact = tmp_path / "artifact.json"
    artifact.write_text("{}", encoding="utf-8")
    progress = tmp_path / "progress.json"
    progress.write_text(json.dumps({
        "status": "completed",
        "done": 1,
        "total": 1,
        "artifact_committed": True,
        "validation_passed": True,
        "artifacts": [artifact.name],
    }), encoding="utf-8")
    manager = JobManager(tmp_path, session_id="s1")
    record = manager.register_start(
        pid=999_999_999,
        command="failing command",
        working_dir=str(tmp_path),
        log_file=str(log),
        progress_file=str(progress),
        supervisor_file=str(supervisor),
    )
    manager.mark_completed(record.job_id, summary="apparent completion")
    assert manager.refresh(record.job_id).status == "completed"

    supervisor.write_text(
        json.dumps({"exit_code": 1, "finished_at": time.time()}),
        encoding="utf-8",
    )

    refreshed = manager.refresh(record.job_id)
    assert refreshed.status == "failed"
    assert refreshed.exit_code == 1


def test_failed_progress_preserves_successful_supervisor_exit(tmp_path: Path) -> None:
    log = tmp_path / "job.log"
    log.write_text("batch finished\n", encoding="utf-8")
    progress = tmp_path / "progress.json"
    progress.write_text(json.dumps({
        "completed_success": 2,
        "completed_failed": 1,
        "total": 3,
    }), encoding="utf-8")
    supervisor = tmp_path / "supervisor.json"
    supervisor.write_text(json.dumps({
        "exit_code": 0,
        "finished_at": time.time(),
    }), encoding="utf-8")
    manager = JobManager(tmp_path, session_id="s1")
    record = manager.register_start(
        pid=999_999_999,
        command="batch command",
        working_dir=str(tmp_path),
        log_file=str(log),
        progress_file=str(progress),
        supervisor_file=str(supervisor),
    )

    first = manager.refresh(record.job_id)
    lines = len(manager.log_path.read_text(encoding="utf-8").splitlines())
    second = manager.refresh(record.job_id)

    assert first.status == second.status == "failed"
    assert first.exit_code == second.exit_code == 0
    assert len(manager.log_path.read_text(encoding="utf-8").splitlines()) == lines


@pytest.mark.asyncio
async def test_rejected_duplicate_start_leaves_no_job_directory(
    tmp_path: Path,
    monkeypatch,
) -> None:
    manager = JobManager(tmp_path, session_id="s1")
    record = manager.register_start(
        pid=999_999_999,
        command="printf done > artifact.txt",
        working_dir=str(tmp_path),
        log_file=str(tmp_path / "prior.log"),
        progress_file=str(tmp_path / "progress.json"),
    )
    manager.mark_completed(record.job_id, summary="done")
    monkeypatch.setattr(shell_tools, "_job_manager_from_context", lambda _path: manager)

    with pytest.raises(ShellError, match="already completed"):
        await StartBackgroundCommandTool(
            log_dir=str(tmp_path),
            safe_mode=False,
        ).execute(
            command="printf done > artifact.txt",
            working_dir=str(tmp_path),
            progress_file=str(tmp_path / "progress.json"),
        )

    assert not (tmp_path / "bg_jobs").exists()


def test_missing_configured_metric_is_not_reported_healthy(tmp_path: Path) -> None:
    metrics = tmp_path / "metrics.jsonl"
    metrics.write_text('{"accuracy": 0.9}\n', encoding="utf-8")

    assessment = assess_job_health(
        process_alive=True,
        status="running",
        log_file=None,
        progress_file=None,
        metrics_file=str(metrics),
        health_policy={"primary_metric": "loss"},
    )

    assert assessment.state == "unknown"
    assert assessment.metric_name == "loss"
    assert "not observed" in assessment.reasons[0]


def test_large_jsonl_health_read_is_bounded_to_recent_records(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    metrics = tmp_path / "metrics.jsonl"
    _write_metrics(metrics, [10.0, 9.0, 8.0, 7.0, 6.0])
    monkeypatch.setattr(job_health, "_MAX_METRIC_READ_BYTES", 48)

    records = job_health._read_metric_records(str(metrics), limit=2)

    assert records == [{"loss": 7.0}, {"loss": 6.0}]


def test_health_assessment_distinguishes_improvement_and_plateau(
    tmp_path: Path,
) -> None:
    log = tmp_path / "train.log"
    metrics = tmp_path / "metrics.jsonl"
    log.write_text("training\n", encoding="utf-8")
    policy = {
        "primary_metric": "loss",
        "direction": "minimize",
        "warmup_samples": 2,
        "patience_samples": 3,
        "min_delta": 0.01,
    }

    _write_metrics(metrics, [1.0, 0.9, 0.8, 0.7, 0.6, 0.5])
    improving = assess_job_health(
        process_alive=True,
        status="running",
        log_file=str(log),
        progress_file=None,
        metrics_file=str(metrics),
        health_policy=policy,
    )
    assert improving.state == "healthy"
    assert improving.latest_metric == 0.5

    _write_metrics(metrics, [1.0, 0.8, 0.7, 0.699, 0.698, 0.697])
    plateau = assess_job_health(
        process_alive=True,
        status="running",
        log_file=str(log),
        progress_file=None,
        metrics_file=str(metrics),
        health_policy=policy,
    )
    assert plateau.state == "plateau"
    assert "early-stopping" in plateau.recommended_action


def test_health_trend_uses_recent_baseline_not_old_lucky_optimum(
    tmp_path: Path,
) -> None:
    metrics = tmp_path / "metrics.jsonl"
    # The first value is an old lucky optimum. The current two windows show a
    # clear recovery and should not be classified as a permanent plateau.
    _write_metrics(metrics, [0.1, 1.0, 0.9, 0.8, 0.7, 0.6, 0.5])

    assessment = assess_job_health(
        process_alive=True,
        status="running",
        log_file=None,
        progress_file=None,
        metrics_file=str(metrics),
        health_policy={
            "primary_metric": "loss",
            "direction": "minimize",
            "warmup_samples": 2,
            "patience_samples": 3,
            "min_delta": 0.01,
        },
    )

    assert assessment.state == "healthy"


def test_fresh_heartbeat_counts_as_liveness_without_semantic_progress(
    tmp_path: Path,
) -> None:
    progress = tmp_path / "progress.json"
    progress.write_text(
        json.dumps({"status": "running", "heartbeat_at": time.time()}),
        encoding="utf-8",
    )

    assessment = assess_job_health(
        process_alive=True,
        status="running",
        log_file=None,
        progress_file=str(progress),
        metrics_file=None,
        health_policy={"expected_update_seconds": 1},
        default_stall_seconds=1,
    )

    assert assessment.state == "healthy"
    assert assessment.last_activity_age_seconds is not None
    assert assessment.last_activity_age_seconds < 1

    old = time.time() - 35
    os.utime(progress, (old, old))
    stale = assess_job_health(
        process_alive=True,
        status="running",
        log_file=None,
        progress_file=str(progress),
        metrics_file=None,
        health_policy={"expected_update_seconds": 10},
        default_stall_seconds=600,
    )
    assert stale.state == "stalled"


@pytest.mark.asyncio
async def test_observation_window_never_terminates_healthy_job(
    tmp_path: Path,
) -> None:
    log = tmp_path / "job.log"
    log.write_text("healthy\n", encoding="utf-8")
    process = subprocess.Popen(["sleep", "30"], start_new_session=True)
    manager = JobManager(tmp_path, session_id="s1")
    record = manager.register_start(
        pid=process.pid,
        command="sleep 30",
        working_dir=str(tmp_path),
        log_file=str(log),
    )
    token = shell_tools._job_context_var.set(
        {"session_id": "s1", "file_base_path": str(tmp_path)}
    )
    try:
        result = await WaitForBackgroundCommandTool().execute(
            job_id=record.job_id,
            observation_seconds=0.05,
            stall_seconds=30,
        )
        assert "Status: RUNNING" in result
        assert _pid_alive(process.pid)
    finally:
        shell_tools._job_context_var.reset(token)
        if process.poll() is None:
            os.killpg(os.getpgid(process.pid), 9)
        process.wait(timeout=2)


def test_task_reaper_preserves_persistent_jobs(tmp_path: Path) -> None:
    task_process = subprocess.Popen(["sleep", "30"], start_new_session=True)
    persistent_process = subprocess.Popen(["sleep", "30"], start_new_session=True)
    manager = JobManager(tmp_path, session_id="s1")
    manager.register_start(
        pid=task_process.pid,
        command="sleep 30",
        working_dir=str(tmp_path / "task"),
        log_file=str(tmp_path / "task.log"),
        retention="task",
    )
    manager.register_start(
        pid=persistent_process.pid,
        command="sleep 30",
        working_dir=str(tmp_path / "persistent"),
        log_file=str(tmp_path / "persistent.log"),
        retention="persistent",
    )
    try:
        result = reap_session_bg_jobs(
            tmp_path,
            "s1",
            grace_seconds=0,
            preserve_persistent_jobs=True,
        )
        assert not _pid_alive(task_process.pid)
        assert _pid_alive(persistent_process.pid)
        assert any(
            item.get("reason") == "persistent job"
            for item in result["skipped"]
        )
    finally:
        for process in (task_process, persistent_process):
            if process.poll() is None:
                os.killpg(os.getpgid(process.pid), 9)
            process.wait(timeout=2)


@pytest.mark.asyncio
async def test_later_session_can_reattach_persistent_job(tmp_path: Path) -> None:
    log = tmp_path / "job.log"
    log.write_text("running\n", encoding="utf-8")
    process = subprocess.Popen(["sleep", "30"], start_new_session=True)
    owner = JobManager(tmp_path, session_id="owner-session")
    record = owner.register_start(
        pid=process.pid,
        command="sleep 30",
        working_dir=str(tmp_path),
        log_file=str(log),
        retention="persistent",
    )
    token = shell_tools._job_context_var.set(
        {"session_id": "later-session", "file_base_path": str(tmp_path)}
    )
    try:
        result = await ReattachBackgroundJobTool().execute(job_id=record.job_id)
        payload = json.loads(result)
        assert payload["job"]["session_id"] == "owner-session"
        assert payload["job"]["retention"] == "persistent"
        assert payload["health"]["state"] == "healthy"
    finally:
        shell_tools._job_context_var.reset(token)
        if process.poll() is None:
            os.killpg(os.getpgid(process.pid), 9)
        process.wait(timeout=2)


@pytest.mark.asyncio
async def test_parent_can_reattach_task_scoped_subagent_job(tmp_path: Path) -> None:
    log = tmp_path / "job.log"
    log.write_text("running\n", encoding="utf-8")
    process = subprocess.Popen(["sleep", "30"], start_new_session=True)
    owner = JobManager(tmp_path, session_id="parent.subworker")
    record = owner.register_start(
        pid=process.pid,
        command="sleep 30",
        working_dir=str(tmp_path),
        log_file=str(log),
        retention="task",
    )
    token = shell_tools._job_context_var.set(
        {"session_id": "parent", "file_base_path": str(tmp_path)}
    )
    try:
        result = await ReattachBackgroundJobTool().execute(job_id=record.job_id)
        assert json.loads(result)["job"]["session_id"] == "parent.subworker"
    finally:
        shell_tools._job_context_var.reset(token)
        if process.poll() is None:
            os.killpg(os.getpgid(process.pid), 9)
        process.wait(timeout=2)


@pytest.mark.asyncio
async def test_new_session_cannot_launch_into_live_job_outputs(
    tmp_path: Path,
) -> None:
    log = tmp_path / "shared.log"
    log.write_text("running\n", encoding="utf-8")
    process = subprocess.Popen(["sleep", "30"], start_new_session=True)
    owner = JobManager(tmp_path, session_id="earlier-session")
    owner.register_start(
        pid=process.pid,
        command="sleep 30",
        working_dir=str(tmp_path),
        log_file=str(log),
        retention="persistent",
    )
    token = shell_tools._job_context_var.set(
        {"session_id": "new-session", "file_base_path": str(tmp_path)}
    )
    try:
        with pytest.raises(ShellError, match="already running"):
            await StartBackgroundCommandTool(
                log_dir=str(tmp_path),
                safe_mode=False,
            ).execute(
                command="sleep 30",
                working_dir=str(tmp_path),
                log_file=str(log),
                retention="persistent",
            )
    finally:
        shell_tools._job_context_var.reset(token)
        if process.poll() is None:
            os.killpg(os.getpgid(process.pid), 9)
        process.wait(timeout=2)


@pytest.mark.asyncio
async def test_unrelated_session_cannot_reattach_task_scoped_job(
    tmp_path: Path,
) -> None:
    log = tmp_path / "job.log"
    log.write_text("running\n", encoding="utf-8")
    process = subprocess.Popen(["sleep", "30"], start_new_session=True)
    owner = JobManager(tmp_path, session_id="owner-session")
    record = owner.register_start(
        pid=process.pid,
        command="sleep 30",
        working_dir=str(tmp_path),
        log_file=str(log),
        retention="task",
    )
    token = shell_tools._job_context_var.set(
        {"session_id": "unrelated-session", "file_base_path": str(tmp_path)}
    )
    try:
        with pytest.raises(ShellError, match="Unknown background job_id"):
            await ReattachBackgroundJobTool().execute(job_id=record.job_id)
    finally:
        shell_tools._job_context_var.reset(token)
        if process.poll() is None:
            os.killpg(os.getpgid(process.pid), 9)
        process.wait(timeout=2)


@pytest.mark.asyncio
async def test_check_handles_shell_metacharacters_in_log_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    log = tmp_path / 'metrics "$(touch injected)".log'
    log.write_text("healthy\n", encoding="utf-8")
    process = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        result = await CheckBackgroundCommandTool().execute(
            pid=process.pid,
            log_file=str(log),
        )
        assert "Status: RUNNING" in result
        assert "healthy" in result
        assert not (tmp_path / "injected").exists()
    finally:
        if process.poll() is None:
            os.killpg(os.getpgid(process.pid), 9)
        process.wait(timeout=2)


@pytest.mark.asyncio
async def test_start_validates_health_policy_before_launch(tmp_path: Path) -> None:
    with pytest.raises(ShellError, match="direction"):
        await StartBackgroundCommandTool(
            log_dir=str(tmp_path),
            safe_mode=False,
        ).execute(
            command="sleep 30",
            health_policy={
                "primary_metric": "loss",
                "direction": "sideways",
            },
        )

    assert not (tmp_path / "bg_jobs").exists()


def test_background_launch_registration_is_serialized() -> None:
    assert StartBackgroundCommandTool().is_concurrency_safe is False


def test_health_persistence_only_writes_decision_transitions(tmp_path: Path) -> None:
    log = tmp_path / "job.log"
    log.write_text("running\n", encoding="utf-8")
    manager = JobManager(tmp_path, session_id="s1")
    record = manager.register_start(
        pid=os.getpid(),
        command="long-running work",
        working_dir=str(tmp_path),
        log_file=str(log),
    )
    manager.record_health(
        record.job_id,
        {"state": "healthy", "reasons": [], "latest_metric": 1.0},
    )
    lines_after_transition = manager.log_path.read_text(encoding="utf-8").splitlines()

    reloaded = JobManager(tmp_path, session_id="s1")
    reloaded.record_health(
        record.job_id,
        {"state": "healthy", "reasons": (), "latest_metric": 0.9},
    )
    lines_after_sample = manager.log_path.read_text(encoding="utf-8").splitlines()

    assert len(lines_after_sample) == len(lines_after_transition)


@pytest.mark.asyncio
async def test_explicit_job_runtime_cap_remains_destructive(tmp_path: Path) -> None:
    log = tmp_path / "job.log"
    log.write_text("running\n", encoding="utf-8")
    process = subprocess.Popen(["sleep", "30"], start_new_session=True)
    manager = JobManager(tmp_path, session_id="s1")
    record = manager.register_start(
        pid=process.pid,
        command="sleep 30",
        working_dir=str(tmp_path),
        log_file=str(log),
        retention="persistent",
        max_runtime_seconds=1,
    )
    record.started_at = time.time() - 2
    manager._save(record)
    token = shell_tools._job_context_var.set(
        {"session_id": "s1", "file_base_path": str(tmp_path)}
    )
    try:
        result = await WaitForBackgroundCommandTool().execute(
            job_id=record.job_id,
            observation_seconds=30,
        )
        assert "Status: DEADLINE_EXCEEDED" in result
        assert not _pid_alive(process.pid)
    finally:
        shell_tools._job_context_var.reset(token)
        if process.poll() is None:
            os.killpg(os.getpgid(process.pid), 9)
        process.wait(timeout=2)


@pytest.mark.asyncio
async def test_start_tool_enforces_hard_cap_without_an_active_wait(
    tmp_path: Path,
) -> None:
    token = shell_tools._job_context_var.set(
        {"session_id": "s1", "file_base_path": str(tmp_path)}
    )
    try:
        result = await StartBackgroundCommandTool(
            log_dir=str(tmp_path),
            safe_mode=False,
        ).execute(
            command="sleep 30",
            working_dir=str(tmp_path),
            retention="persistent",
            max_runtime_seconds=1,
        )
        job_id = next(
            line.split(":", 1)[1].strip()
            for line in result.splitlines()
            if line.strip().startswith("Job ID:")
        )
        manager = JobManager(tmp_path, session_id="s1")
        record = manager.get(job_id)
        assert record is not None
        deadline = time.time() + 4
        while _pid_alive(record.pid) and time.time() < deadline:
            await asyncio.sleep(0.05)
        assert not _pid_alive(record.pid)
        refreshed = JobManager(tmp_path, session_id="s1").refresh(job_id)
        assert refreshed.status == "failed"
        assert refreshed.exit_code == 124
    finally:
        shell_tools._job_context_var.reset(token)
        manager = JobManager(tmp_path, session_id="s1")
        for record in manager.list_jobs():
            if _pid_alive(record.pid):
                os.killpg(os.getpgid(record.pid), 9)
