"""The list behind the WebUI's Background tasks pane: commands left running and
subagents, in one list, each of which can be looked into and stopped."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time

import pytest

from copanion.api.background_tasks import (
    describe_background_task,
    list_background_tasks,
    stop_background_task,
)
from copanion.core.agent import Agent
from copanion.core.jobs import JobManager
from copanion.tools.subagent import AgentTool, subagent_runs
from copanion.utils.config import get_settings

posix_only = pytest.mark.skipif(os.name != "posix", reason="requires POSIX process helpers")


def _command(base, session, code, *, name="run", **more):
    log = base / f"{name}.log"
    with log.open("w") as handle:
        process = subprocess.Popen(
            [sys.executable, "-c", code], stdout=handle, stderr=subprocess.STDOUT, start_new_session=True,
        )
    record = JobManager(base, session).register_start(
        pid=process.pid, command=f"cd '/some where' && python {name}.py", working_dir=str(base), log_file=str(log), **more,
    )
    return process, record


@posix_only
def test_commands_are_listed_for_their_conversation_and_stopped(tmp_path):
    progress = tmp_path / "progress.json"
    progress.write_text(json.dumps({"done": 3, "total": 10}))
    training, record = _command(
        tmp_path, "one",
        "import time\nprint('\\x1b[32m10%\\r20%\\x1b[0m', flush=True)\ntime.sleep(60)",
        name="train", progress_file=str(progress), retention="persistent",
    )
    other, elsewhere = _command(tmp_path, "one-more", "import time; time.sleep(60)", name="serve")
    try:
        listed = list_background_tasks(tmp_path, "one")
        assert [task["id"] for task in listed["tasks"]] == [record.job_id]
        task = listed["tasks"][0]
        assert (task["kind"], task["status"], task["title"]) == ("command", "running", "python train.py")
        assert (task["done"], task["total"], task["keeps_running"]) == (3, 10, True)
        # "one-more" is another conversation, although its name starts alike.
        assert [task["id"] for task in listed["elsewhere"]] == [elsewhere.job_id]

        for _ in range(100):
            output = describe_background_task(tmp_path, record.job_id)["output"]
            if output:
                break
            time.sleep(0.05)
        assert output.strip() == "20%"

        stopped = stop_background_task(tmp_path, record.job_id)
        assert stopped["status"] == "stopped"
        assert training.wait(timeout=5) != 0
        assert other.poll() is None, "only the one that was asked for"
        # Stopping it again says the same and does nothing.
        assert stop_background_task(tmp_path, record.job_id)["status"] == "stopped"

        listed = list_background_tasks(tmp_path, "one")
        assert [task["status"] for task in listed["tasks"]] == ["stopped"]
        stop_background_task(tmp_path, elsewhere.job_id)
        other.wait(timeout=5)
        # What ended in another conversation is that conversation's business.
        assert list_background_tasks(tmp_path, "one")["elsewhere"] == []
    finally:
        for process in (training, other):
            if process.poll() is None:
                process.kill()
                process.wait()


def test_unknown_task_is_none(tmp_path):
    assert describe_background_task(tmp_path, "job_none") is None
    assert stop_background_task(tmp_path, "job_none") is None


@pytest.mark.asyncio
async def test_one_subagent_is_stopped_and_the_other_goes_on(tmp_path, monkeypatch):
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    monkeypatch.setattr(get_settings(), "file_base_path", str(tmp_path))
    release = asyncio.Event()

    async def work(self, prompt, **_):
        await release.wait()
        return "three plans"

    monkeypatch.setattr(Agent, "run", work)
    parent = Agent(llm_client=object(), tools=[], log_dir=str(tmp_path), session_id="parent-session")
    tool = AgentTool(parent)
    first, second = (
        asyncio.ensure_future(tool.execute(prompt=f"Look at {name}.", description=name))
        for name in ("pricing", "limits")
    )
    session = parent._exec_ctx.session_id if getattr(parent._exec_ctx, "session_id", None) else parent._session_id
    for _ in range(200):
        runs = {run.label: run for run in subagent_runs() if run.session_id == session}
        if len(runs) == 2:
            break
        await asyncio.sleep(0.01)
    listed = await asyncio.to_thread(list_background_tasks, tmp_path, session)
    assert {(t["kind"], t["title"], t["status"]) for t in listed["tasks"]} == {
        ("subagent", "pricing", "running"), ("subagent", "limits", "running"),
    }

    stopped = await asyncio.to_thread(stop_background_task, tmp_path, runs["pricing"].child_id)
    assert stopped["status"] == "stopped"
    # The parent is told, instead of being stopped along with it.
    assert "user stopped this sub-agent" in await first
    assert not second.done()

    release.set()
    assert "three plans" in await second
    ended = describe_background_task(tmp_path, runs["limits"].child_id)
    assert (ended["status"], ended["input"], ended["output"]) == ("completed", "Look at limits.", "three plans")


@pytest.mark.asyncio
async def test_stopping_the_parent_stops_its_subagent(tmp_path, monkeypatch):
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    monkeypatch.setattr(get_settings(), "file_base_path", str(tmp_path))
    ended = []

    async def work(self, prompt, **_):
        try:
            await asyncio.sleep(60)
        finally:
            ended.append(prompt)

    monkeypatch.setattr(Agent, "run", work)
    parent = Agent(llm_client=object(), tools=[], log_dir=str(tmp_path), session_id="stopped-parent")
    call = asyncio.ensure_future(AgentTool(parent).execute(prompt="Look.", description="stopped with parent"))
    for _ in range(200):
        run = next((run for run in subagent_runs() if run.label == "stopped with parent"), None)
        if run:
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.02)
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert ended and run.status == "stopped"
