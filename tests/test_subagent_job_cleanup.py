"""Shared-session cleanup belongs to the root, not a finishing subagent."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from copanion.core.agent import Agent
from copanion.core.agent_loop import ReActLoop
from copanion.core.agent_types import build_subagent_config
from copanion.core.jobs import JobManager
from copanion.core.runtime import LoopServices, RunRequest, RunState, SetupResult
from copanion.tools.shell import tools as shell_tools
from copanion.utils.config import get_settings


# The current process helpers contain signal-zero probes. Never exercise them
# on Windows: there signal zero can interrupt the shared console.
pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(os.name != "posix", reason="requires POSIX process helpers"),
]


@pytest.fixture
def agent_tree(tmp_path, monkeypatch):
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    monkeypatch.setattr(get_settings(), "file_base_path", str(tmp_path))
    monkeypatch.setattr(Agent, "_run_post_finalize_task", AsyncMock())
    monkeypatch.setattr(
        "copanion.core.gpu_resources.release_dead_gpu_reservations", lambda: None
    )
    monkeypatch.setattr(shell_tools, "release_dead_gpu_reservations", lambda: None)
    root = Agent(llm_client=object(), tools=[], log_dir=str(tmp_path), session_id="root")
    root._exec_ctx.task_id = "T001"
    config = build_subagent_config(read_only=True)
    child = root.clone_for_subagent(config, root._exec_ctx)
    child._exec_ctx.task_id = "SA001"
    grandchild = child.clone_for_subagent(config, child._exec_ctx)
    grandchild._exec_ctx.task_id = "SA001-child"
    assert [a._exec_ctx.subagent_depth for a in (root, child, grandchild)] == [0, 1, 2]
    assert root._session_id == child._session_id == grandchild._session_id
    return root, child, grandchild


async def _finish(agent, ending):
    agent.context.mark_task_start()
    agent.context.update_state(is_running=True)
    if ending != "cancel":
        await agent._finalize_task(
            task="check training",
            outcome=ending,
            step=1,
            tool_call_count=0,
            start_time=time.time(),
            success=ending == "success",
        )
        await agent.wait_for_background_tasks(timeout=2)
        assert agent.context.state.is_completed is (ending == "success")
    else:
        # Exercise the real loop's cancellation handler without model or
        # workspace setup calls. Cancellation enters at its first step guard.
        lifecycle = SimpleNamespace(
            setup=AsyncMock(return_value=SetupResult(metadata={"system_prompt": "test"})),
            cleanup=AsyncMock(),
            finalize=AsyncMock(),
        )
        request = RunRequest(task="check training")
        loop = ReActLoop(agent)
        loop.bind_runtime(
            request,
            RunState(request=request, context=agent.context, execution=agent._exec_ctx),
            LoopServices(
                lifecycle=lifecycle,
                completion=object(),
                guards=SimpleNamespace(before_step=AsyncMock(side_effect=asyncio.CancelledError)),
            ),
        )
        with pytest.raises(asyncio.CancelledError):
            async for _ in loop.run_events(request.task):
                pass
        lifecycle.cleanup.assert_awaited_once()
        lifecycle.finalize.assert_not_awaited()
    assert agent.context.state.is_running is False
    assert agent._last_log_path is not None


@pytest.mark.parametrize("depth", [0, 1, 2], ids=["root", "child", "grandchild"])
@pytest.mark.parametrize("ending", ["success", "failure", "cancel"])
async def test_only_root_reaps_shared_session(agent_tree, monkeypatch, depth, ending):
    reaper = Mock()
    monkeypatch.setattr("copanion.core.jobs.reap_session_bg_jobs", reaper)
    await _finish(agent_tree[depth], ending)
    if depth:
        reaper.assert_not_called()
    else:
        reaper.assert_called_once()
        assert reaper.call_args.args[1] == "root"
        assert reaper.call_args.kwargs["include_subagent_sessions"] is True
        assert reaper.call_args.kwargs["preserve_persistent_jobs"] is True
        assert reaper.call_args.kwargs["grace_seconds"] == 0.0
        assert reaper.call_args.kwargs.get("preserve_requested_services", False) is (
            ending == "cancel"
        )


@pytest.mark.parametrize("ending", ["success", "failure", "cancel"])
async def test_progress_sidecar_exit_does_not_reap_parent_session(
    agent_tree, monkeypatch, ending
):
    from copanion.tools.progress.sidecar import ProgressSidecarService

    root = agent_tree[0]
    assert root._run_factory is not None
    child = await ProgressSidecarService(root)._create_child()
    assert isinstance(child, Agent)
    assert child._session_id == root._session_id
    assert child._exec_ctx.subagent_depth == 1
    reaper = Mock()
    monkeypatch.setattr("copanion.core.jobs.reap_session_bg_jobs", reaper)
    await _finish(child, ending)
    reaper.assert_not_called()


_CPU_WORKER = """
import time
weight = 0.0
while True:
    weight -= 0.01 * 2 * (weight - 3.0)
    print('loss', (weight - 3.0) ** 2, flush=True)
    time.sleep(0.02)
"""


@pytest.mark.parametrize("ending", ["success", "failure", "cancel"])
async def test_subagent_exit_preserves_live_training_until_root_exit(
    agent_tree, tmp_path, ending
):
    root, child, grandchild = agent_tree
    processes = {}
    records = {}
    try:
        for name, session, options in (
            ("parent", "root", {"task_id": "T001"}),
            ("sibling", "root", {"task_id": "SA002", "parent_task_id": "T001"}),
            ("persistent", "root", {"retention": "persistent"}),
            ("service", "root", {"job_kind": "service", "preserve_on_cancel": True}),
            ("unrelated", "other", {}),
        ):
            log = tmp_path / f"{name}.log"
            with log.open("wb") as stream:
                process = subprocess.Popen(
                    [sys.executable, "-u", "-c", _CPU_WORKER],
                    stdin=subprocess.DEVNULL,
                    stdout=stream,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            processes[name] = process
            records[name] = JobManager(tmp_path, session_id=session).register_start(
                pid=process.pid,
                command=f"test CPU training {name}",
                working_dir=str(tmp_path),
                log_file=str(log),
                **options,
            )
        deadline = time.monotonic() + 5
        while not all((tmp_path / f"{name}.log").stat().st_size for name in processes):
            assert all(process.poll() is None for process in processes.values())
            assert time.monotonic() < deadline, "isolated CPU workers did not start"
            await asyncio.sleep(0.02)

        for agent, locator in ((grandchild, "job_id"), (child, "pid")):
            if ending == "cancel":
                waiting = asyncio.Event()
                agent._exec_ctx.on_tool_event = lambda event: waiting.set()
                parent_record = records["parent"]
                arguments = (
                    {"job_id": parent_record.job_id}
                    if locator == "job_id"
                    else {"pid": parent_record.pid, "log_file": parent_record.log_file}
                )
                wait_task = asyncio.create_task(
                    shell_tools.WaitForBackgroundCommandTool().execute_with_context(
                        agent._exec_ctx, **arguments, observation_seconds=60
                    )
                )
                try:
                    await asyncio.wait_for(waiting.wait(), timeout=2)
                finally:
                    wait_task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await wait_task
                    agent._exec_ctx.on_tool_event = None
            await _finish(agent, ending)
            assert all(process.poll() is None for process in processes.values())
            assert all(
                JobManager(tmp_path, session_id=record.session_id).get(record.job_id).status
                == "running"
                for record in records.values()
            )

        await _finish(root, ending)
        survivors = {"persistent", "unrelated"}
        if ending == "cancel":
            survivors.add("service")
        for name, process in processes.items():
            record = records[name]
            current = JobManager(tmp_path, session_id=record.session_id).get(record.job_id)
            if name in survivors:
                assert process.poll() is None
                assert current.status == "running"
            else:
                process.wait(timeout=5)
                assert current.status == "cancelled"
    finally:
        # Target only children created by this test, never the pytest host or
        # its console/process group. Also reap every child on assertion failure.
        for process in processes.values():
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)


@pytest.mark.parametrize("depth", [0, 1, 2], ids=["root", "child", "grandchild"])
@pytest.mark.parametrize("locator", ["job_id", "pid"])
async def test_cancelled_wait_respects_shared_session_owner(
    agent_tree, monkeypatch, depth, locator
):
    record = SimpleNamespace(pid=424242, retention="task", preserve_on_cancel=False)
    manager = SimpleNamespace(get=Mock(return_value=record), mark_cancelled=Mock())
    monkeypatch.setattr(shell_tools, "_job_manager_for_id", lambda job_id: manager)
    stop = Mock()
    snapshot = Mock()
    monkeypatch.setattr(shell_tools, "_terminate_process_tree", stop)
    monkeypatch.setattr(shell_tools, "_emit_progress_file_snapshot", snapshot)
    tool = shell_tools.WaitForBackgroundCommandTool()
    monkeypatch.setattr(tool, "execute", AsyncMock(side_effect=asyncio.CancelledError))
    context = agent_tree[depth]._exec_ctx
    events = []
    context.on_tool_event = events.append
    arguments = {"job_id": "parent-training"} if locator == "job_id" else {"pid": record.pid}
    prior_job_context = shell_tools._job_context_var.get()
    with pytest.raises(asyncio.CancelledError):
        await tool.execute_with_context(context, **arguments, progress_file="training.json")
    assert shell_tools._job_context_var.get() == prior_job_context
    # The observer's own wait indicator may close; the training must not be
    # killed, marked cancelled in its ledger, or shown as cancelled progress.
    if depth:
        stop.assert_not_called()
        manager.mark_cancelled.assert_not_called()
        snapshot.assert_not_called()
    else:
        stop.assert_called_once_with(record.pid, force=False, grace_seconds=1.0)
        assert manager.mark_cancelled.call_count == (locator == "job_id")
        snapshot.assert_called_once_with(
            "training.json", status="cancelled", note="wait cancelled"
        )


@pytest.mark.parametrize("policy", ["persistent", "service"])
async def test_root_cancelled_wait_keeps_opted_in_jobs(agent_tree, monkeypatch, policy):
    record = SimpleNamespace(
        pid=424242,
        retention="persistent" if policy == "persistent" else "task",
        preserve_on_cancel=policy == "service",
    )
    manager = SimpleNamespace(get=Mock(return_value=record), mark_cancelled=Mock())
    monkeypatch.setattr(shell_tools, "_job_manager_for_id", lambda job_id: manager)
    stop = Mock()
    snapshot = Mock()
    monkeypatch.setattr(shell_tools, "_terminate_process_tree", stop)
    monkeypatch.setattr(shell_tools, "_emit_progress_file_snapshot", snapshot)
    tool = shell_tools.WaitForBackgroundCommandTool()
    monkeypatch.setattr(tool, "execute", AsyncMock(side_effect=asyncio.CancelledError))
    context = agent_tree[0]._exec_ctx
    context.on_tool_event = Mock()
    with pytest.raises(asyncio.CancelledError):
        await tool.execute_with_context(context, job_id="kept", progress_file="training.json")
    stop.assert_not_called()
    manager.mark_cancelled.assert_not_called()
    snapshot.assert_not_called()
