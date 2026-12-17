import asyncio
import json
import shlex
import subprocess
import sys

import pytest

from copanion.core.execution_context import ExecutionContext
from copanion.tools.shell.progress import (
    _emit_progress_cleanup,
    _emit_progress_records,
    _progress_terminal_status,
)
from copanion.tools.shell.tools import ExecuteCommandTool, WaitForBackgroundCommandTool


def test_progress_records_use_stable_private_ids_and_terminal_status(tmp_path):
    events = []
    progress_file = tmp_path / "progress.json"
    running = [{"label": "running task", "done": 0, "total": 2}]
    completed = [{"label": "completed 2/2 task", "done": 2, "total": 2}]

    _emit_progress_records(running, events.append, source=str(progress_file))
    _emit_progress_records(
        completed,
        events.append,
        status="finished",
        source=str(progress_file),
    )

    assert events[0]["progress_id"] == events[1]["progress_id"]
    assert str(progress_file) not in events[0]["progress_id"]
    assert events[1]["status"] == "finished"

    seen_ids = {events[0]["progress_id"], "vanished-id"}
    _emit_progress_cleanup(seen_ids, events.append)
    assert {event["progress_id"] for event in events[-2:]} == seen_ids


def test_progress_ids_survive_reorder_and_removed_records_are_cleaned(tmp_path):
    events = []
    source = str(tmp_path / "progress.json")
    first_active = set()
    _emit_progress_records(
        [
            {"label": "running alpha", "done": 0, "total": 2},
            {"label": "running beta", "done": 0, "total": 2},
        ],
        events.append,
        source=source,
        active_ids=first_active,
    )
    first_ids = {event["progress_id"] for event in events}

    second_active = set()
    _emit_progress_records(
        [{"label": "completed 1/2 beta", "done": 1, "total": 2}],
        events.append,
        source=source,
        active_ids=second_active,
    )
    assert second_active < first_ids

    _emit_progress_cleanup(first_active - second_active, events.append)
    assert events[-1]["progress_id"] in first_ids - second_active
    assert events[-1]["status"] == "finished"


def test_terminal_status_prefers_aggregate_failures():
    assert _progress_terminal_status({
        "incomplete": False,
        "has_failures": True,
    }) == "failed"


@pytest.mark.asyncio
async def test_foreground_command_emits_terminal_progress_cleanup(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setenv("EXECUTE_COMMAND_HEARTBEAT_INTERVAL", "1")
    events = []
    context = ExecutionContext(
        session_id="progress-test",
        cwd=str(tmp_path),
        workspace_root=str(tmp_path),
        on_tool_event=events.append,
    )
    payload = json.dumps({"label": "running task", "done": 0, "total": 2})
    program = (
        "import pathlib,time; "
        f"pathlib.Path('progress.json').write_text({payload!r}); time.sleep(1.2)"
    )
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(program)}"

    await ExecuteCommandTool(timeout=5, safe_mode=False).execute_with_context(
        context,
        command=command,
    )

    progress_events = [event for event in events if event.get("type") == "map_progress"]
    assert len(progress_events) >= 2
    assert len({event["progress_id"] for event in progress_events}) == 1
    assert progress_events[-1]["status"] == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("progress", "expected_status"),
    [
        ({"label": "task", "done": 2, "total": 2}, "done"),
        ({"label": "task", "done": 1, "total": 2}, "failed"),
        (
            {
                "label": "task",
                "completed_success": 1,
                "completed_failed": 1,
                "pending": 0,
                "active": 0,
                "total": 2,
            },
            "failed",
        ),
    ],
)
async def test_foreground_command_uses_aggregate_terminal_progress(
    tmp_path,
    monkeypatch,
    progress,
    expected_status,
):
    monkeypatch.setenv("EXECUTE_COMMAND_HEARTBEAT_INTERVAL", "1")
    events = []
    context = ExecutionContext(
        session_id="progress-aggregate-test",
        cwd=str(tmp_path),
        workspace_root=str(tmp_path),
        on_tool_event=events.append,
    )
    payload = json.dumps(progress)
    program = (
        "import pathlib,time; "
        f"pathlib.Path('progress.json').write_text({payload!r}); time.sleep(1.2)"
    )
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(program)}"

    await ExecuteCommandTool(timeout=5, safe_mode=False).execute_with_context(
        context,
        command=command,
    )

    progress_events = [
        event for event in events if event.get("type") == "map_progress"
    ]
    assert progress_events[-1]["status"] == expected_status


@pytest.mark.asyncio
async def test_foreground_command_ignores_unchanged_preexisting_progress(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setenv("EXECUTE_COMMAND_HEARTBEAT_INTERVAL", "1")
    (tmp_path / "progress.json").write_text(
        json.dumps({"label": "stale task", "done": 0, "total": 2}),
        encoding="utf-8",
    )
    events = []
    context = ExecutionContext(
        session_id="stale-progress-test",
        cwd=str(tmp_path),
        workspace_root=str(tmp_path),
        on_tool_event=events.append,
    )
    program = "import time; time.sleep(1.2)"
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(program)}"

    await ExecuteCommandTool(timeout=5, safe_mode=False).execute_with_context(
        context,
        command=command,
    )

    assert not [event for event in events if event.get("type") == "map_progress"]


@pytest.mark.asyncio
async def test_wait_command_emits_and_cleans_progress_on_cancel(tmp_path):
    events = []
    log_file = tmp_path / "wait.log"
    log_file.write_text("running\n", encoding="utf-8")
    process = subprocess.Popen(["sleep", "30"], start_new_session=True)
    context = ExecutionContext(
        session_id="wait-progress-test",
        cwd=str(tmp_path),
        workspace_root=str(tmp_path),
        on_tool_event=events.append,
    )
    task = asyncio.create_task(
        WaitForBackgroundCommandTool().execute_with_context(
            context,
            pid=process.pid,
            log_file=str(log_file),
        )
    )
    try:
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=5)

    progress_events = [event for event in events if event.get("type") == "map_progress"]
    assert progress_events[0]["progress_id"] == f"wait-bg-{process.pid}"
    assert progress_events[-1]["progress_id"] == progress_events[0]["progress_id"]
    assert progress_events[-1]["status"] == "cancelled"