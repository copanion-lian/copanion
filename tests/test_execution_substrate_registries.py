from __future__ import annotations

import json
import os
import subprocess
import time
import pytest
from types import SimpleNamespace
from pathlib import Path

from copanion.core.artifacts import ArtifactRegistry
from copanion.core.failure_classifier import classify_failure
from copanion.core.gpu_resources import (
    GpuPolicy,
    acquire_gpu_reservation,
    command_may_use_gpu,
    policy_from_instruction,
    release_dead_gpu_reservations,
    resolve_task_gpu_policy,
    visible_devices_for_policy,
)
from copanion.core import jobs as job_records
from copanion.core.jobs import JobManager, progress_completion_state
from copanion.core.search_ledger import SearchLedger
from copanion.skills.registry import SkillRegistry
from copanion.tools.shell.tools import CheckBackgroundCommandTool, WaitForBackgroundCommandTool
from copanion.tools.plan_tool import _step_substantiated_by_history


def test_failure_classifier_common_classes():
    assert classify_failure(tool_name="read_file", error_text="No such file or directory").failure_class == "missing_file"
    assert classify_failure(tool_name="execute_command", stderr="CUDA unknown error").failure_class == "gpu_cuda"
    assert classify_failure(tool_name="execute_command", stderr="usage: train.py [-h]", exit_code=2).failure_class == "bad_command_invocation"
    assert classify_failure(tool_name="execute_command", stderr="ModuleNotFoundError: No module named 'torch'").failure_class == "dependency_missing"
    assert classify_failure(
        tool_name="background_job",
        stderr="Traceback (most recent call last):\nAssertionError: NaN/Inf in scores",
    ).failure_class == "runtime_error"
    assert classify_failure(tool_name="navigate", stdout="403 - Forbidden").failure_class == "permission_denied"
    assert classify_failure(
        tool_name="get_text",
        stdout="Your request resembles an abusive automated request.",
    ).failure_class == "permission_denied"
    assert classify_failure(
        tool_name="execute_command",
        stderr="HARD BLOCK: evidence receipt is stale",
    ).failure_class == "validation_failed"
    assert classify_failure(
        tool_name="execute_command",
        command="rg 'HARD BLOCK:' logs",
        error_text="command exited with code 1",
        exit_code=1,
    ).failure_class == "unknown"


def test_failed_action_history_does_not_substantiate_plan_step():
    history = [
        {
            "tool_name": "execute_command",
            "tool_input": {"command": "python train.py"},
            "error": "CUDA unknown error",
            "success": False,
            "failure_class": "gpu_cuda",
        }
    ]
    assert not _step_substantiated_by_history("Run training command", history)
    assert not _step_substantiated_by_history("do it", history)


def test_artifact_registry_marks_stale_and_missing(tmp_path: Path):
    selection = tmp_path / "runs" / "selection.json"
    report = tmp_path / "deliverables" / "report.md"
    selection.parent.mkdir(parents=True)
    report.parent.mkdir(parents=True)
    selection.write_text('{"best": "a"}', encoding="utf-8")
    report.write_text("report", encoding="utf-8")

    registry = ArtifactRegistry(tmp_path)
    registry.register(str(selection), "selection", "test")
    registry.register(str(report), "report", "test", inputs=[str(selection)])

    assert {r.path: r.status for r in registry.validate()}[str(report.resolve())] == "current"
    selection.write_text('{"best": "b"}', encoding="utf-8")
    assert {r.path: r.status for r in registry.validate()}[str(report.resolve())] == "stale"
    report.unlink()
    assert {r.path: r.status for r in registry.validate()}[str(report.resolve())] == "missing"


def test_artifact_registry_resolves_relative_paths_against_workspace(tmp_path: Path):
    report = tmp_path / "deliverables" / "report.md"
    report.parent.mkdir()
    report.write_text("report", encoding="utf-8")

    record = ArtifactRegistry(tmp_path).register("deliverables/report.md", "report", "test")

    assert record.path == str(report.resolve())
    assert record.status == "current"


def test_job_manager_register_reattach_and_cancel(tmp_path: Path):
    log = tmp_path / "job.log"
    log.write_text("done\n", encoding="utf-8")
    manager = JobManager(tmp_path, session_id="s1")
    record = manager.register_start(
        pid=99999999,
        command="echo done",
        working_dir=str(tmp_path),
        log_file=str(log),
    )

    refreshed = manager.reattach(record.job_id)
    assert refreshed.job_id == record.job_id
    assert refreshed.status in {"completed", "unknown"}
    cancelled = manager.mark_cancelled(record.job_id)
    assert cancelled.status == "cancelled"


def test_progress_completion_state_preserves_failure_counts(tmp_path: Path):
    progress = tmp_path / "progress.json"
    progress.write_text(
        '{"completed_success": 3, "completed_failed": 2, "pending": 0, "active": 0}',
        encoding="utf-8",
    )

    state = progress_completion_state(str(progress))

    assert state["incomplete"] is False
    assert state["has_failures"] is True
    assert state["done"] == 5
    assert state["completed_failed"] == 2


def test_job_manager_blocks_same_output_target(tmp_path: Path):
    log = tmp_path / "job.log"
    progress = tmp_path / "progress.json"
    log.write_text("running\n", encoding="utf-8")
    progress.write_text("{}", encoding="utf-8")
    manager = JobManager(tmp_path, session_id="s1")
    manager.register_start(
        pid=os.getpid(),
        command="python train.py --output results.jsonl",
        working_dir=str(tmp_path),
        log_file=str(log),
        progress_file=str(progress),
    )

    try:
        manager.register_start(
            pid=os.getpid(),
            command="python train.py --output results.jsonl",
            working_dir=str(tmp_path),
            log_file=str(log),
            progress_file=str(progress),
        )
    except RuntimeError as exc:
        message = str(exc)
        assert "already running" in message
        assert "Reattach to the existing job or wait for it" in message
        assert "Only stop a running job when it is stalled" in message
    else:
        raise AssertionError("expected conflicting background job to be blocked")


def test_job_manager_blocks_completed_same_output_target_rerun(tmp_path: Path):
    log = tmp_path / "job.log"
    progress = tmp_path / "progress.json"
    output = tmp_path / "results.jsonl"
    log.write_text("finished\n", encoding="utf-8")
    progress.write_text('{"label": "train", "done": 3, "total": 3}', encoding="utf-8")
    output.write_text("metric\n", encoding="utf-8")
    manager = JobManager(tmp_path, session_id="s1")
    record = manager.register_start(
        pid=99999999,
        command="python train.py --output results.jsonl",
        working_dir=str(tmp_path),
        log_file=str(log),
        progress_file=str(progress),
    )
    refreshed = manager.refresh(record.job_id)
    assert refreshed.status == "completed"

    try:
        manager.register_start(
            pid=os.getpid(),
            command="python train.py --output results.jsonl",
            working_dir=str(tmp_path),
            log_file=str(log),
            progress_file=str(progress),
        )
    except RuntimeError as exc:
        assert "already completed" in str(exc)
    else:
        raise AssertionError("expected completed target rerun to be blocked")


def test_job_manager_preserves_concurrent_stale_manager_records(tmp_path: Path):
    first_log = tmp_path / "first.log"
    second_log = tmp_path / "second.log"
    first_log.write_text("running\n", encoding="utf-8")
    second_log.write_text("running\n", encoding="utf-8")
    first = JobManager(tmp_path, session_id="s1")
    stale_second = JobManager(tmp_path, session_id="s1")

    first_record = first.register_start(
        pid=os.getpid(),
        command="python train.py --output first.json",
        working_dir=str(tmp_path),
        log_file=str(first_log),
    )
    second_record = stale_second.register_start(
        pid=os.getpid(),
        command="python train.py --output second.json",
        working_dir=str(tmp_path),
        log_file=str(second_log),
    )

    reloaded = JobManager(tmp_path, session_id="s1")
    assert reloaded.get(first_record.job_id) is not None
    assert reloaded.get(second_record.job_id) is not None


def test_stale_job_manager_reloads_before_conflict_check(tmp_path: Path):
    log = tmp_path / "shared.log"
    log.write_text("running\n", encoding="utf-8")
    first = JobManager(tmp_path, session_id="s1")
    stale_second = JobManager(tmp_path, session_id="s1")
    first.register_start(
        pid=os.getpid(),
        command="python train.py --output shared.json",
        working_dir=str(tmp_path),
        log_file=str(log),
    )

    with pytest.raises(RuntimeError, match="already running"):
        stale_second.register_start(
            pid=os.getpid(),
            command="python train.py --output shared.json",
            working_dir=str(tmp_path),
            log_file=str(log),
        )


def test_job_manager_skips_one_malformed_record_without_losing_valid_jobs(
    tmp_path: Path,
):
    jobs_dir = tmp_path / "agent-jobs" / "s1"
    jobs_dir.mkdir(parents=True)
    valid = {
        "job_id": "valid-job",
        "session_id": "s1",
        "pid": 99999999,
        "command": "echo done",
        "working_dir": str(tmp_path),
        "log_file": str(tmp_path / "valid.log"),
        "status": "unknown",
        "started_at": 1,
        "updated_at": 1,
    }
    malformed = dict(valid, job_id="bad-job", pid="not-an-integer")
    (jobs_dir / "jobs.json").write_text(
        json.dumps({"jobs": [malformed, valid]}),
        encoding="utf-8",
    )

    manager = JobManager(tmp_path, session_id="s1")

    assert manager.get("bad-job") is None
    assert manager.get("valid-job") is not None


def test_job_manager_does_not_follow_a_reused_pid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    log = tmp_path / "job.log"
    log.write_text("", encoding="utf-8")
    manager = JobManager(tmp_path, session_id="s1")
    record = manager.register_start(
        pid=os.getpid(),
        command="long-running work",
        working_dir=str(tmp_path),
        log_file=str(log),
    )
    assert record.pid_start_time is not None
    monkeypatch.setattr(
        job_records,
        "_pid_start_time",
        lambda _pid: record.pid_start_time + 1,
    )

    refreshed = manager.refresh(record.job_id)

    assert refreshed.status != "running"
    assert manager.process_alive(record.job_id) is False


def test_job_manager_marks_completed_progress_with_empty_log(tmp_path: Path):
    log = tmp_path / "job.log"
    progress = tmp_path / "progress.json"
    log.write_text("", encoding="utf-8")
    progress.write_text('{"label": "train", "done": 4, "total": 4}', encoding="utf-8")
    manager = JobManager(tmp_path, session_id="s1")
    record = manager.register_start(
        pid=99999999,
        command="python train.py --output results.jsonl",
        working_dir=str(tmp_path),
        log_file=str(log),
        progress_file=str(progress),
    )

    refreshed = manager.refresh(record.job_id)

    assert refreshed.status == "completed"
    assert refreshed.exit_code == 0
    assert refreshed.failure_class is None
    assert refreshed.summary == "completed progress (4/4)"


def test_job_manager_traceback_overrides_completed_progress(tmp_path: Path):
    log = tmp_path / "job.log"
    progress = tmp_path / "progress.json"
    log.write_text(
        "Traceback (most recent call last):\n"
        "  File \"train.py\", line 1, in <module>\n"
        "AssertionError: NaN/Inf in scores\n",
        encoding="utf-8",
    )
    progress.write_text('{"label": "train", "done": 4, "total": 4}', encoding="utf-8")
    manager = JobManager(tmp_path, session_id="s1")
    record = manager.register_start(
        pid=99999999,
        command="python train.py --output results.jsonl",
        working_dir=str(tmp_path),
        log_file=str(log),
        progress_file=str(progress),
    )

    refreshed = manager.refresh(record.job_id)

    assert refreshed.status == "failed"
    assert refreshed.exit_code == 1
    assert refreshed.failure_class == "runtime_error"
    assert "AssertionError" in (refreshed.summary or "")


def test_job_manager_allows_completed_job_when_output_target_missing(tmp_path: Path):
    log = tmp_path / "job.log"
    progress = tmp_path / "progress.json"
    log.write_text("finished\n", encoding="utf-8")
    progress.write_text('{"label": "eval", "done": 16, "total": 16}', encoding="utf-8")
    manager = JobManager(tmp_path, session_id="s1")
    record = manager.register_start(
        pid=99999999,
        command="python eval.py --output_json missing_metrics.json",
        working_dir=str(tmp_path),
        log_file=str(log),
        progress_file=str(progress),
    )
    refreshed = manager.refresh(record.job_id)
    assert refreshed.status == "completed"

    next_record = manager.register_start(
        pid=os.getpid(),
        command="python eval.py --output_json missing_metrics.json",
        working_dir=str(tmp_path),
        log_file=str(tmp_path / "job2.log"),
        progress_file=str(tmp_path / "progress2.json"),
    )

    assert next_record.status == "running"


def test_job_manager_allows_completed_job_with_distinct_output_target(tmp_path: Path):
    log = tmp_path / "job.log"
    progress = tmp_path / "progress.json"
    log.write_text("finished\n", encoding="utf-8")
    progress.write_text('{"label": "train", "done": 3, "total": 3}', encoding="utf-8")
    manager = JobManager(tmp_path, session_id="s1")
    record = manager.register_start(
        pid=99999999,
        command="python train.py --output results.jsonl",
        working_dir=str(tmp_path),
        log_file=str(log),
        progress_file=str(progress),
    )
    refreshed = manager.refresh(record.job_id)
    assert refreshed.status == "completed"

    next_log = tmp_path / "job_rerun.log"
    next_progress = tmp_path / "progress_rerun.json"
    next_record = manager.register_start(
        pid=os.getpid(),
        command="python train.py --output results_rerun.jsonl",
        working_dir=str(tmp_path),
        log_file=str(next_log),
        progress_file=str(next_progress),
    )

    assert next_record.status == "running"


def test_job_manager_allows_completed_job_with_same_progress_but_new_command(tmp_path: Path):
    log = tmp_path / "job.log"
    progress = tmp_path / "progress.json"
    log.write_text("finished\n", encoding="utf-8")
    progress.write_text('{"label": "eval", "done": 16, "total": 16}', encoding="utf-8")
    manager = JobManager(tmp_path, session_id="s1")
    record = manager.register_start(
        pid=99999999,
        command="python eval.py --output_json smoke.json --user_batch_size 16",
        working_dir=str(tmp_path),
        log_file=str(log),
        progress_file=str(progress),
    )
    refreshed = manager.refresh(record.job_id)
    assert refreshed.status == "completed"

    next_record = manager.register_start(
        pid=os.getpid(),
        command="python eval.py --output_json val_metrics.json --user_batch_size 64",
        working_dir=str(tmp_path),
        log_file=str(tmp_path / "job2.log"),
        progress_file=str(progress),
    )

    assert next_record.status == "running"


def test_job_manager_blocks_completed_same_progress_and_same_command(tmp_path: Path):
    log = tmp_path / "job.log"
    progress = tmp_path / "progress.json"
    command = "python eval.py --user_batch_size 16"
    log.write_text("finished\n", encoding="utf-8")
    progress.write_text('{"label": "eval", "done": 16, "total": 16}', encoding="utf-8")
    manager = JobManager(tmp_path, session_id="s1")
    record = manager.register_start(
        pid=99999999,
        command=command,
        working_dir=str(tmp_path),
        log_file=str(log),
        progress_file=str(progress),
    )
    refreshed = manager.refresh(record.job_id)
    assert refreshed.status == "completed"

    with pytest.raises(RuntimeError, match="already completed"):
        manager.register_start(
            pid=os.getpid(),
            command=command,
            working_dir=str(tmp_path),
            log_file=str(tmp_path / "job2.log"),
            progress_file=str(progress),
        )


def test_job_manager_marks_dead_job_with_incomplete_progress_failed(tmp_path: Path):
    log = tmp_path / "job.log"
    progress = tmp_path / "progress.json"
    log.write_text("epoch 1\n", encoding="utf-8")
    progress.write_text('{"label": "train", "done": 1, "total": 3}', encoding="utf-8")
    manager = JobManager(tmp_path, session_id="s1")
    record = manager.register_start(
        pid=99999999,
        command="python train.py",
        working_dir=str(tmp_path),
        log_file=str(log),
        progress_file=str(progress),
    )

    refreshed = manager.refresh(record.job_id)

    assert refreshed.status == "failed"
    assert refreshed.failure_class == "incomplete_progress"
    assert "1/3" in (refreshed.summary or "")


@pytest.mark.asyncio
async def test_wait_background_dead_job_with_incomplete_progress_is_failed(tmp_path: Path):
    from copanion.tools.shell import tools as shell_tools

    log = tmp_path / "job.log"
    progress = tmp_path / "progress.json"
    log.write_text("training log exists\n", encoding="utf-8")
    progress.write_text('{"label": "train", "done": 2, "total": 5}', encoding="utf-8")
    token = shell_tools._job_context_var.set(
        {"session_id": "s1", "file_base_path": str(tmp_path)}
    )
    try:
        out = await WaitForBackgroundCommandTool().execute(
            pid=99999999,
            log_file=str(log),
            progress_file=str(progress),
            timeout_seconds=10,
            stall_seconds=30,
        )
    finally:
        shell_tools._job_context_var.reset(token)

    assert "Status: FAILED" in out
    assert "Progress was incomplete" in out
    assert "2/5" in out


@pytest.mark.asyncio
async def test_wait_background_dead_job_emits_final_progress_snapshot(tmp_path: Path):
    from copanion.tools.shell import tools as shell_tools

    events = []
    log = tmp_path / "job.log"
    progress = tmp_path / "progress.json"
    log.write_text("all done\n", encoding="utf-8")
    progress.write_text(
        '{"label": "resumes", "done": 11, "total": 11}',
        encoding="utf-8",
    )
    job_token = shell_tools._job_context_var.set(
        {"session_id": "s1", "file_base_path": str(tmp_path)}
    )
    emit_token = shell_tools._on_tool_event_var.set(events.append)
    try:
        out = await WaitForBackgroundCommandTool().execute(
            pid=99999999,
            log_file=str(log),
            progress_file=str(progress),
            timeout_seconds=10,
            stall_seconds=30,
        )
    finally:
        shell_tools._on_tool_event_var.reset(emit_token)
        shell_tools._job_context_var.reset(job_token)

    assert "Status: COMPLETED" in out
    assert any(
        event.get("type") == "map_progress"
        and event.get("label") == "resumes"
        and event.get("done") == 11
        and event.get("total") == 11
        and event.get("status") == "done"
        for event in events
    )


@pytest.mark.asyncio
async def test_wait_background_timeout_alias_is_non_destructive_observation(tmp_path: Path):
    from copanion.tools.shell import tools as shell_tools

    log = tmp_path / "job.log"
    log.write_text("still running\n", encoding="utf-8")
    proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
    manager = JobManager(tmp_path, session_id="s1")
    record = manager.register_start(
        pid=proc.pid,
        command="sleep 30",
        working_dir=str(tmp_path),
        log_file=str(log),
        progress_file=None,
    )
    record.started_at = time.time() - 20
    manager._save(record)
    token = shell_tools._job_context_var.set(
        {"session_id": "s1", "file_base_path": str(tmp_path)}
    )
    alive_after_wait = False
    try:
        out = await WaitForBackgroundCommandTool().execute(
            job_id=record.job_id,
            timeout_seconds=10,
            stall_seconds=30,
        )
        alive_after_wait = proc.poll() is None
    finally:
        shell_tools._job_context_var.reset(token)
        try:
            proc.terminate()
        except ProcessLookupError:
            pass
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2)

    assert "Status: RUNNING" in out
    assert "not terminated" in out
    assert alive_after_wait


def test_progress_completion_state_ignores_non_numeric_progress(tmp_path: Path):
    progress = tmp_path / "progress.json"
    progress.write_text('{"label": "train", "done": "2", "total": 5}', encoding="utf-8")

    state = progress_completion_state(str(progress))

    assert state["available"] is True
    assert state["incomplete"] is None


def test_progress_completion_state_ignores_bool_and_nan_progress(tmp_path: Path):
    progress = tmp_path / "progress.json"

    progress.write_text('{"done": false, "total": true}', encoding="utf-8")
    state = progress_completion_state(str(progress))
    assert state["available"] is True
    assert state["incomplete"] is None

    progress.write_text('{"done": NaN, "total": 5}', encoding="utf-8")
    state = progress_completion_state(str(progress))
    assert state["available"] is True
    assert state["incomplete"] is None


def test_search_ledger_budget_and_best(tmp_path: Path):
    ledger = SearchLedger(tmp_path)
    a = ledger.record_trial_start({"lr": 1e-3}, trial_id="a")
    ledger.record_trial_result(a.trial_id, 0.1, artifacts=["a.json"])
    b = ledger.record_trial_start({"lr": 1e-4}, trial_id="b")
    ledger.record_trial_result(b.trial_id, 0.2, artifacts=["b.json"])
    c = ledger.record_trial_start({"lr": 1e-5}, trial_id="c")
    ledger.record_trial_failure(c.trial_id, "gpu_cuda")

    assert ledger.best_so_far(maximize=True).trial_id == "b"
    assert ledger.trials["c"].failure_class == "gpu_cuda"
    should_continue, reason = ledger.should_continue(max_trials=3, max_seconds=3600, min_delta=0.01, patience=2)
    assert not should_continue
    assert "max_trials" in reason


def test_search_ledger_patience_stops_after_no_incumbent_improvement(tmp_path: Path):
    ledger = SearchLedger(tmp_path)
    for trial_id, metric in [("best_early", 0.9), ("flat1", 0.1), ("flat2", 0.1)]:
        trial = ledger.record_trial_start({}, trial_id=trial_id)
        ledger.record_trial_result(trial.trial_id, metric)

    should_continue, reason = ledger.should_continue(
        max_trials=10,
        max_seconds=3600,
        min_delta=0.01,
        patience=3,
    )

    assert not should_continue
    assert "no improvement" in reason


def test_background_job_id_is_exposed_on_check_and_wait_schemas():
    check_schema = CheckBackgroundCommandTool().input_schema
    wait_schema = WaitForBackgroundCommandTool().input_schema

    assert "job_id" in check_schema["properties"]
    assert "job_id" in wait_schema["properties"]
    assert check_schema.get("required", []) == []
    assert wait_schema.get("required", []) == []


def test_gpu_preflight_masks_unhealthy_devices(monkeypatch):
    from copanion.tools.shell import tools as shell_tools

    shell_tools._gpu_visible_cache["expires_at"] = 0
    shell_tools._gpu_visible_cache["value"] = None
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    monkeypatch.setattr(shell_tools.shutil, "which", lambda name: "/usr/bin/nvidia-smi")

    def fake_run(cmd, **kwargs):
        if cmd[:2] == ["nvidia-smi", "-L"]:
            return SimpleNamespace(returncode=0, stdout="GPU 0: A\nGPU 1: A\nGPU 2: A\nGPU 3: A\n", stderr="")
        if "-i" in cmd:
            idx = cmd[cmd.index("-i") + 1]
            if idx == "3":
                return SimpleNamespace(returncode=1, stdout="", stderr="Unknown Error")
            return SimpleNamespace(returncode=0, stdout=idx, stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(shell_tools.subprocess, "run", fake_run)

    env = shell_tools._build_subprocess_env()

    assert env["CUDA_VISIBLE_DEVICES"] == "0,1,2"


def test_gpu_policy_default_is_unlimited(monkeypatch):
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    monkeypatch.delenv("COPANION_GPU_ADMIN_MAX_COUNT", raising=False)
    monkeypatch.delenv("COPANION_GPU_ADMIN_VISIBLE_DEVICES", raising=False)
    monkeypatch.delenv("COPANION_ADMIN_MAX_GPUS", raising=False)
    monkeypatch.delenv("COPANION_ADMIN_VISIBLE_GPUS", raising=False)

    policy = resolve_task_gpu_policy("run the experiment normally")

    assert not policy.constrained
    assert policy.max_gpus is None
    assert policy.allowed_devices is None


def test_gpu_command_classifier_only_catches_gpu_like_work():
    assert command_may_use_gpu("python train.py --epochs 1")
    assert command_may_use_gpu("CUDA_VISIBLE_DEVICES=0 python script.py")
    assert command_may_use_gpu("torchrun --nproc_per_node=2 finetune.py")
    assert not command_may_use_gpu("python -c \"print('hello')\"")
    assert not command_may_use_gpu("rg -n TODO src")


def test_gpu_policy_parses_user_quota_and_explicit_devices(monkeypatch):
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    capped = policy_from_instruction("please use at most 2 GPUs for this job")
    explicit = policy_from_instruction("restrict to GPUs 1,3 for the sweep")
    explicit_and = policy_from_instruction("use GPUs 1 and 3 for the sweep")
    do_not_exceed = policy_from_instruction("do not use more than 2 GPUs")
    parallel_jobs = policy_from_instruction(
        "Use at most 3 GPUs total. Launch 3 jobs; each job uses one distinct GPU."
    )
    unlimited = policy_from_instruction("no GPU limit; use any GPUs if useful")
    cpu = policy_from_instruction("CPU only; do not use GPU")

    assert capped.max_gpus == 2
    assert explicit.allowed_devices == ("1", "3")
    assert explicit.max_gpus == 2
    assert explicit_and.allowed_devices == ("1", "3")
    assert do_not_exceed.max_gpus == 2
    assert parallel_jobs.max_gpus == 3
    assert not unlimited.constrained
    assert unlimited.source == "user:unlimited"
    assert cpu.max_gpus == 0
    assert cpu.allowed_devices == ()


def test_gpu_policy_merges_admin_cap(monkeypatch):
    monkeypatch.setenv("COPANION_GPU_ADMIN_VISIBLE_DEVICES", "0,1,2,3")
    monkeypatch.setenv("COPANION_GPU_ADMIN_MAX_COUNT", "2")

    policy = resolve_task_gpu_policy("use at most 3 GPUs")

    assert policy.max_gpus == 2
    assert policy.allowed_devices == ("0", "1")
    assert policy.constrained


def test_gpu_policy_unlimited_user_request_keeps_admin_cap(monkeypatch):
    monkeypatch.setenv("COPANION_GPU_ADMIN_VISIBLE_DEVICES", "0,1")
    monkeypatch.setenv("COPANION_GPU_ADMIN_MAX_COUNT", "1")

    policy = resolve_task_gpu_policy("no GPU limit from my side")

    assert policy.max_gpus == 1
    assert policy.allowed_devices == ("0",)
    assert policy.constrained
    assert "admin" in policy.source
    assert "user:unlimited" in policy.source


def test_gpu_policy_soft_visible_window(monkeypatch):
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    monkeypatch.setattr(
        "copanion.core.gpu_resources.visible_gpu_ids",
        lambda: ["0", "1", "2", "3", "4"],
    )
    policy = GpuPolicy(max_gpus=3, source="test")

    assert visible_devices_for_policy(policy) == "0,1,2"


def test_gpu_reservation_rejects_empty_admin_intersection():
    policy = GpuPolicy(max_gpus=1, allowed_devices=(), source="admin+user:explicit-devices")

    with pytest.raises(ValueError, match="no GPU devices are allowed"):
        acquire_gpu_reservation(policy, owner="blocked")


def test_gpu_release_dead_reservations_removes_dead_pid_locks(tmp_path: Path):
    policy = GpuPolicy(max_gpus=1, allowed_devices=("0",), source="test")
    reservation = acquire_gpu_reservation(policy, owner="dead", lock_dir=str(tmp_path))
    assert reservation is not None
    reservation.update_owner_pid(99999999)

    removed = release_dead_gpu_reservations(lock_dir=str(tmp_path))

    assert removed == 1
    assert not list(tmp_path.glob("*.lock"))


def test_gpu_reservation_lock_is_cooperative(tmp_path: Path):
    policy = GpuPolicy(max_gpus=1, allowed_devices=("0",), source="test")
    first = acquire_gpu_reservation(policy, owner="first", lock_dir=str(tmp_path))
    assert first is not None
    assert first.visible_devices == "0"

    with pytest.raises(ValueError):
        acquire_gpu_reservation(policy, owner="second", lock_dir=str(tmp_path))

    first.release()
    second = acquire_gpu_reservation(policy, owner="second", lock_dir=str(tmp_path))
    assert second is not None
    second.release()


def test_gpu_reservation_uses_available_device_when_first_is_busy(tmp_path: Path):
    first_policy = GpuPolicy(max_gpus=1, allowed_devices=("0",), source="test")
    first = acquire_gpu_reservation(first_policy, owner="first", lock_dir=str(tmp_path))
    assert first is not None
    try:
        broad_policy = GpuPolicy(max_gpus=1, allowed_devices=("0", "1"), source="test")
        second = acquire_gpu_reservation(broad_policy, owner="second", lock_dir=str(tmp_path))
        assert second is not None
        assert second.visible_devices == "1"
        second.release()
    finally:
        first.release()


def test_memory_empty_hnsw_error_is_non_warning():
    from copanion.memory.store import ChromaMemoryStore

    assert ChromaMemoryStore._is_empty_index_error(
        RuntimeError("Error creating hnsw segment reader: Nothing found on disk")
    )


def test_skill_registry_deduplicates_same_directory(tmp_path: Path):
    skill_dir = tmp_path / "skills"
    alpha = skill_dir / "alpha"
    alpha.mkdir(parents=True)
    (alpha / "SKILL.md").write_text(
        "---\nname: alpha\ndescription: Alpha skill\n---\nUse alpha.\n",
        encoding="utf-8",
    )

    registry = SkillRegistry([skill_dir, skill_dir.resolve()])
    assert registry.list_skills() == ["alpha"]
    assert registry.scan_stats()["dirs"] == 1
    assert registry.scan_stats()["duplicates_ignored"] >= 1


# ── Session-scoped background-job reaper ─────────────────────────────────


def _spawn_sleeper() -> "subprocess.Popen":
    """Start a long-lived child process for reaper tests.

    Returns the Popen handle so tests can call .poll() to observe exit
    (and reap zombies) — without this, ``os.kill(pid, 0)`` keeps
    returning success against the un-waited zombie and the test
    cannot tell whether the signal worked.
    """
    import subprocess
    return subprocess.Popen(
        ["sleep", "120"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def _wait_for_exit(proc: "subprocess.Popen", timeout: float = 5.0) -> bool:
    import time as _time
    deadline = _time.time() + timeout
    while _time.time() < deadline:
        if proc.poll() is not None:
            return True
        _time.sleep(0.05)
    return proc.poll() is not None


def _kill_and_reap(proc: "subprocess.Popen") -> None:
    try:
        proc.kill()
    except ProcessLookupError:
        pass
    try:
        proc.wait(timeout=2.0)
    except Exception:
        pass


def test_reap_session_bg_jobs_skips_dead_pids(tmp_path: Path):
    from copanion.core.jobs import reap_session_bg_jobs

    log = tmp_path / "dead.log"
    log.write_text("done\n", encoding="utf-8")
    manager = JobManager(tmp_path, session_id="root")
    manager.register_start(
        pid=99999999,  # known-dead pid (refresh will mark non-running)
        command="echo dead",
        working_dir=str(tmp_path),
        log_file=str(log),
    )

    result = reap_session_bg_jobs(tmp_path, "root")

    assert result["reaped"] == []
    assert result["errors"] == []


def test_reap_session_bg_jobs_terminates_running_job(tmp_path: Path):
    from copanion.core.jobs import reap_session_bg_jobs

    proc = _spawn_sleeper()
    try:
        manager = JobManager(tmp_path, session_id="root")
        record = manager.register_start(
            pid=proc.pid,
            command="sleep 120",
            working_dir=str(tmp_path),
            log_file=str(tmp_path / "job.log"),
        )

        result = reap_session_bg_jobs(tmp_path, "root", grace_seconds=2.0)

        assert any(r["job_id"] == record.job_id for r in result["reaped"])
        assert _wait_for_exit(proc, timeout=5.0)

        # Reaping is reflected in the durable index so subsequent reads
        # don't mistake the slot for a still-running job.
        manager_after = JobManager(tmp_path, session_id="root")
        refreshed = manager_after.get(record.job_id)
        assert refreshed is not None
        assert refreshed.status == "cancelled"
    finally:
        _kill_and_reap(proc)


def test_reap_session_bg_jobs_reaps_subagent_sessions(tmp_path: Path):
    from copanion.core.jobs import reap_session_bg_jobs

    parent = _spawn_sleeper()
    child = _spawn_sleeper()
    sibling = _spawn_sleeper()
    try:
        JobManager(tmp_path, session_id="root").register_start(
            pid=parent.pid,
            command="sleep 120",
            working_dir=str(tmp_path),
            log_file=str(tmp_path / "parent.log"),
        )
        JobManager(tmp_path, session_id="root.sub42").register_start(
            pid=child.pid,
            command="sleep 120",
            working_dir=str(tmp_path),
            log_file=str(tmp_path / "child.log"),
        )
        # Sibling task (not a descendant) — must NOT be reaped.
        JobManager(tmp_path, session_id="other").register_start(
            pid=sibling.pid,
            command="sleep 120",
            working_dir=str(tmp_path),
            log_file=str(tmp_path / "sibling.log"),
        )

        result = reap_session_bg_jobs(tmp_path, "root", grace_seconds=2.0)

        reaped_pids = {entry["pid"] for entry in result["reaped"]}
        assert parent.pid in reaped_pids
        assert child.pid in reaped_pids
        assert sibling.pid not in reaped_pids

        assert _wait_for_exit(parent, timeout=5.0)
        assert _wait_for_exit(child, timeout=5.0)
        # Sibling must still be alive — the reaper deliberately skipped it.
        assert sibling.poll() is None
    finally:
        for p in (parent, child, sibling):
            _kill_and_reap(p)


def test_reap_session_bg_jobs_is_idempotent_and_handles_missing_index(tmp_path: Path):
    from copanion.core.jobs import reap_session_bg_jobs

    # Empty / nonexistent file_base_path: must not raise.
    result = reap_session_bg_jobs(tmp_path, "never-existed")
    assert result == {"reaped": [], "skipped": [], "errors": []}

    proc = _spawn_sleeper()
    try:
        JobManager(tmp_path, session_id="root").register_start(
            pid=proc.pid,
            command="sleep 120",
            working_dir=str(tmp_path),
            log_file=str(tmp_path / "job.log"),
        )
        first = reap_session_bg_jobs(tmp_path, "root", grace_seconds=2.0)
        second = reap_session_bg_jobs(tmp_path, "root", grace_seconds=1.0)
        assert any(r["pid"] == proc.pid for r in first["reaped"])
        # Second pass finds no running jobs and is a no-op.
        assert second["reaped"] == []
        assert second["errors"] == []
    finally:
        _kill_and_reap(proc)


def test_reap_session_bg_jobs_can_disable_descendant_reaping(tmp_path: Path):
    from copanion.core.jobs import reap_session_bg_jobs

    parent = _spawn_sleeper()
    child = _spawn_sleeper()
    try:
        JobManager(tmp_path, session_id="root").register_start(
            pid=parent.pid,
            command="sleep 120",
            working_dir=str(tmp_path),
            log_file=str(tmp_path / "parent.log"),
        )
        JobManager(tmp_path, session_id="root.sub99").register_start(
            pid=child.pid,
            command="sleep 120",
            working_dir=str(tmp_path),
            log_file=str(tmp_path / "child.log"),
        )

        result = reap_session_bg_jobs(
            tmp_path, "root", include_subagent_sessions=False, grace_seconds=2.0,
        )

        reaped_pids = {entry["pid"] for entry in result["reaped"]}
        assert parent.pid in reaped_pids
        assert child.pid not in reaped_pids
    finally:
        for p in (parent, child):
            _kill_and_reap(p)
