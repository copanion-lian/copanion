"""What is running in the background, for the WebUI's Background tasks pane.

Two kinds of work go on beside the conversation: commands the agent left
running (``start_background_command``, recorded on disk by ``JobManager``) and
subagents (``spawn_subagent``, which live in this process). This module puts
both into one list, gives the details of one, and stops one.

Every function blocks on files or processes: call them off the event loop.
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from copanion.core.jobs import (
    JobManager,
    JobRecord,
    enumerate_session_ids,
    progress_completion_state,
    read_log_tail,
    read_supervisor_status,
    session_is_descendant,
)
from copanion.tools.shell.process import _terminate_process_tree
from copanion.tools.subagent import (
    SubagentRun,
    find_subagent_run,
    stop_subagent_run,
    subagent_runs,
)

# How many ended tasks of a conversation are listed after the running ones.
ENDED_LIMIT = 20
OUTPUT_BYTES = 64 * 1024

_STATUS = {
    "running": "running",
    "stalled": "running",
    "completed": "completed",
    "failed": "failed",
    "cancelled": "stopped",
}
_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
_LEADING_CD = re.compile(r"^\s*cd\s+(?:'[^']*'|\"[^\"]*\"|\S+)\s*(?:&&|;)\s*")


def _settled(manager: JobManager, record: JobRecord) -> JobRecord:
    """The record with the state its process is really in.

    ``refresh`` writes the index, so it is only asked once a process recorded
    as running has ended, not every time the pane looks.
    """
    if record.status != "running":
        return record
    if manager.process_alive(record.job_id) and read_supervisor_status(record.supervisor_file) is None:
        return record
    return manager.refresh(record.job_id)


def _command_title(command: str) -> str:
    """The command on one line, without the ``cd`` it often starts with."""
    line = " ".join(command.split())
    return (_LEADING_CD.sub("", line) or line)[:300]


def _command_entry(record: JobRecord) -> Dict[str, Any]:
    status = _STATUS.get(record.status, "ended")
    progress = progress_completion_state(record.progress_file)
    done, total = progress.get("done"), progress.get("total")
    return {
        "id": record.job_id,
        "kind": "command",
        "title": _command_title(record.command),
        "status": status,
        "session_id": record.session_id,
        "started_at": record.started_at,
        "ended_at": None if status == "running" else record.updated_at,
        "exit_code": record.exit_code,
        "detail": "" if status == "running" else str(record.summary or "")[:300],
        "done": done if isinstance(done, (int, float)) and total else None,
        "total": total if isinstance(total, (int, float)) and total else None,
        # Goes on after the reply that started it.
        "keeps_running": record.retention == "persistent",
    }


def _subagent_entry(run: SubagentRun) -> Dict[str, Any]:
    return {
        "id": run.child_id,
        "kind": "subagent",
        "title": run.label,
        "status": run.status,
        "session_id": run.session_id,
        "started_at": run.started_at,
        "ended_at": run.ended_at,
        "exit_code": None,
        "detail": run.activity,
        "done": run.done,
        "total": run.total,
        "keeps_running": False,
    }


def list_background_tasks(base: "str | Path", session_id: str) -> Dict[str, Any]:
    """The conversation's tasks, and whatever still runs in the others.

    A server or a training run started in an earlier conversation still uses
    this machine, so it is listed until it ends.
    """
    own: List[Dict[str, Any]] = []
    elsewhere: List[Dict[str, Any]] = []
    for owner in enumerate_session_ids(base):
        mine = session_is_descendant(owner, session_id)
        manager = JobManager(base, owner)
        for record in manager.recent_jobs(limit=200):
            if record.status != "running" and not mine:
                continue
            entry = _command_entry(_settled(manager, record))
            if mine:
                own.append(entry)
            elif entry["status"] == "running":
                elsewhere.append(entry)
    for run in subagent_runs():
        if run.session_id == session_id:
            own.append(_subagent_entry(run))
        elif run.status == "running":
            elsewhere.append(_subagent_entry(run))

    running = [entry for entry in own if entry["status"] == "running"]
    ended = [entry for entry in own if entry["status"] != "running"]
    for entries in (running, elsewhere):
        entries.sort(key=lambda entry: entry["started_at"], reverse=True)
    ended.sort(key=lambda entry: entry["ended_at"] or 0, reverse=True)
    return {
        "now": time.time(),
        "tasks": running + ended[:ENDED_LIMIT],
        "elsewhere": elsewhere,
    }


def _find_command(base: "str | Path", task_id: str) -> Tuple[Optional[JobManager], Optional[JobRecord]]:
    for owner in enumerate_session_ids(base):
        manager = JobManager(base, owner)
        record = manager.get(task_id)
        if record is not None:
            return manager, record
    return None, None


def _readable(text: str) -> str:
    """Terminal output as text: no colours, a redrawn line in its last state."""
    lines = _ANSI.sub("", text).replace("\r\n", "\n").split("\n")
    return "\n".join(line.rstrip("\r").rsplit("\r", 1)[-1] for line in lines)


def describe_background_task(base: "str | Path", task_id: str) -> Optional[Dict[str, Any]]:
    """One task with what it was asked to do and what it has said so far."""
    run = find_subagent_run(task_id)
    if run is not None:
        return {**_subagent_entry(run), "input": run.prompt, "output": run.result}
    manager, record = _find_command(base, task_id)
    if manager is None or record is None:
        return None
    record = _settled(manager, record)
    return {
        **_command_entry(record),
        "input": record.command,
        "output": _readable(read_log_tail(record.log_file, OUTPUT_BYTES)),
        "folder": record.working_dir,
    }


def stop_background_task(base: "str | Path", task_id: str) -> Optional[Dict[str, Any]]:
    """Stop a task. Stopping one that has ended changes nothing.

    None when there is no such task.
    """
    if find_subagent_run(task_id) is not None:
        stop_subagent_run(task_id)
        # Its own cleanup runs on the event loop; it is quick but not instant.
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            run = find_subagent_run(task_id)
            if run is None or run.status != "running":
                break
            time.sleep(0.05)
        return describe_background_task(base, task_id)
    manager, record = _find_command(base, task_id)
    if manager is None or record is None:
        return None
    record = _settled(manager, record)
    if record.status == "running":
        # Asks first, and kills what is still there three seconds later.
        _terminate_process_tree(record.pid, grace_seconds=3.0)
        manager.mark_cancelled(task_id)
    return describe_background_task(base, task_id)
