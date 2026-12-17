"""Tests for deterministic progress reports and interrupted-task snapshots."""

from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import datetime
from types import SimpleNamespace

import pytest

from copanion.core import progress_report as pr_mod
from copanion.core.progress_report import ProgressReporter


# ── fakes ────────────────────────────────────────────────────────────


class _Agent:
    def __init__(self, *, spent=None, task="Big research task"):
        self._current_plan = None
        self.skill_executor = None
        budget = SimpleNamespace(spent_usd=spent) if spent is not None else None
        self._exec_ctx = SimpleNamespace(
            budget=budget,
            subagent_depth=0,
            on_tool_event=None,
            workspace_root=None,
            session_id="session-test",
            task_id="T001",
        )
        self.context = SimpleNamespace(state=SimpleNamespace(current_task=task))


def _settings(**over):
    base = dict(
        progress_reports_enabled=True,
        progress_report_auto_enabled=True,
        progress_report_min_task_seconds=10,
        progress_report_min_interval_seconds=5,
        progress_report_heartbeat_seconds=60.0,
        progress_report_dir=None,
        file_base_path="",
    )
    base.update(over)
    return SimpleNamespace(**base)


@pytest.fixture
def patch_settings(monkeypatch):
    def _apply(**over):
        monkeypatch.setattr(pr_mod, "get_settings", lambda: _settings(**over))
        # _download_rel also consults the FILE_BASE_PATH env var first.
        monkeypatch.delenv("FILE_BASE_PATH", raising=False)

    return _apply


# ── download metadata ────────────────────────────────────────────────


def test_push_event_has_download_fields_when_under_base(patch_settings, tmp_path):
    patch_settings(
        progress_report_dir=str(tmp_path / "reports"),
        file_base_path=str(tmp_path),
    )
    r = ProgressReporter(_Agent(spent=1.0))
    out = r.maybe_auto_report(task="Long research", step=5, start_time=time.time() - 20)
    assert len(out) == 1
    ev = out[0]
    assert ev["type"] == "human_response"
    assert datetime.fromisoformat(ev["timestamp"]).tzinfo is not None
    assert ev["report_rel"].startswith("reports/")
    assert ev["report_rel"].endswith(".md")
    name = ev["report_name"]
    assert name[:3].isdigit() and name[3] == "-" and name.endswith(".md")
    # The absolute server path must NOT leak into the pushed event.
    assert "report_path" not in ev


def test_push_event_no_download_when_outside_base(patch_settings, tmp_path):
    # report dir is NOT under file_base_path → endpoint can't serve it → no link.
    patch_settings(
        progress_report_dir=str(tmp_path / "reports"),
        file_base_path=str(tmp_path / "elsewhere"),
    )
    r = ProgressReporter(_Agent(spent=1.0))
    out = r.maybe_auto_report(task="Long research", step=5, start_time=time.time() - 20)
    assert len(out) == 1
    assert "report_rel" not in out[0]
    assert "report_name" not in out[0]


def test_clock_heartbeat_emits_during_long_tool_on_canonical_stream(
    patch_settings,
    monkeypatch,
    tmp_path,
):
    from copanion.core import agent_loop as loop_mod
    from copanion.core.agent_loop import AgentLoop, ReActLoop

    patch_settings(
        progress_report_min_task_seconds=0,
        progress_report_min_interval_seconds=100,
        progress_report_heartbeat_seconds=0.05,
        progress_report_dir=None,
        file_base_path=str(tmp_path),
    )
    monkeypatch.setattr(
        loop_mod,
        "get_settings",
        lambda: SimpleNamespace(progress_report_heartbeat_seconds=0.05),
    )

    async def _run():
        agent = _Agent()
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        agent._exec_ctx.workspace_root = str(workspace)
        agent._progress_reporter = ProgressReporter(agent)
        start_time = time.time() - 1
        agent._progress_reporter.start_task(task="Long tool task", start_time=start_time)
        strategy = ReActLoop(agent)
        loop = AgentLoop(agent, strategy=strategy)
        state = SimpleNamespace(current_step=7, started_at=start_time)

        async def delayed_stream(*args, **kwargs):
            await asyncio.sleep(0.12)
            yield {"type": "tool_result", "tool_name": "slow_tool"}

        strategy.run_events = delayed_stream
        events = [
            event
            async for event in loop._strategy_events_with_progress(
                task="Long tool task",
                state=state,
                context=None,
                images=None,
            )
        ]
        return workspace, events

    workspace, events = asyncio.run(_run())
    assert events[0]["type"] == "human_response"
    assert events[0]["report_trigger"] == "heartbeat"
    assert events[-1]["type"] == "tool_result"
    report_dir = workspace / ".copanion" / "progress-reports"
    assert list(report_dir.glob("[0-9][0-9][0-9]-*.md"))
    rows = [json.loads(line) for line in (report_dir / "events.jsonl").read_text().splitlines()]
    assert any(row["event"] == "report_created" for row in rows)
    assert any(
        row["event"] == "report_enqueued"
        and row["channel"] == "agent_event_stream"
        for row in rows
    )


def test_stopping_event_suppresses_completion_adjacent_heartbeat(
    patch_settings,
    monkeypatch,
    tmp_path,
):
    from copanion.core import agent_loop as loop_mod
    from copanion.core.agent_loop import AgentLoop, ReActLoop

    patch_settings(
        progress_report_min_task_seconds=0,
        progress_report_min_interval_seconds=100,
        progress_report_dir=str(tmp_path),
    )
    monkeypatch.setattr(
        loop_mod,
        "get_settings",
        lambda: SimpleNamespace(progress_report_heartbeat_seconds=0.05),
    )
    agent = _Agent()
    reporter = ProgressReporter(agent)
    agent._progress_reporter = reporter
    start_time = time.time() - 1
    reporter.start_task(task="Finalizing task", start_time=start_time)
    strategy = ReActLoop(agent)
    loop = AgentLoop(agent, strategy=strategy)
    state = SimpleNamespace(current_step=3, started_at=start_time)

    async def finalizing_stream(*args, **kwargs):
        yield {"type": "stopping", "reason": "complete"}
        await asyncio.sleep(0.12)
        yield {"type": "final_result", "content": "Done.", "success": True}

    strategy.run_events = finalizing_stream

    async def _run():
        return [
            event
            async for event in loop._strategy_events_with_progress(
                task="Finalizing task",
                state=state,
                context=None,
                images=None,
            )
        ]

    events = asyncio.run(_run())
    assert [event["type"] for event in events] == ["stopping", "final_result"]


def test_chatty_stream_does_not_starve_absolute_heartbeat(
    patch_settings,
    monkeypatch,
    tmp_path,
):
    from copanion.core import agent_loop as loop_mod
    from copanion.core.agent_loop import AgentLoop, ReActLoop

    patch_settings(
        progress_report_min_task_seconds=0,
        progress_report_min_interval_seconds=100,
        progress_report_dir=str(tmp_path),
    )
    monkeypatch.setattr(
        loop_mod,
        "get_settings",
        lambda: SimpleNamespace(progress_report_heartbeat_seconds=0.05),
    )
    agent = _Agent()
    reporter = ProgressReporter(agent)
    agent._progress_reporter = reporter
    start_time = time.time() - 1
    reporter.start_task(task="Chatty tool", start_time=start_time)
    strategy = ReActLoop(agent)
    loop = AgentLoop(agent, strategy=strategy)
    state = SimpleNamespace(current_step=3, started_at=start_time)

    async def chatty_stream(*args, **kwargs):
        for index in range(7):
            await asyncio.sleep(0.02)
            yield {"type": "tool_result", "tool_name": "chatty", "index": index}

    strategy.run_events = chatty_stream

    async def _run():
        return [
            event
            async for event in loop._strategy_events_with_progress(
                task="Chatty tool",
                state=state,
                context=None,
                images=None,
            )
        ]

    events = asyncio.run(_run())
    heartbeat_positions = [
        index
        for index, event in enumerate(events)
        if event.get("report_trigger") == "heartbeat"
    ]
    assert heartbeat_positions
    assert heartbeat_positions[0] < len(events) - 1


def test_report_content_includes_results_current_work_and_next(patch_settings, tmp_path):
    patch_settings(
        progress_report_min_task_seconds=10,
        progress_report_min_interval_seconds=5,
        progress_report_dir=str(tmp_path),
    )
    plan = SimpleNamespace(
        steps=[
            SimpleNamespace(
                id=1,
                status="done",
                description="Collect evidence",
                result="Reviewed 12 primary sources and saved the evidence matrix.",
            ),
            SimpleNamespace(
                id=2,
                status="doing",
                description="Run controlled experiments",
                result="Pilot passed; full matrix is running.",
            ),
            SimpleNamespace(
                id=3,
                status="todo",
                description="Analyze results",
                result="",
            ),
        ],
        progress_summary=lambda: "1/3 done",
        has_incomplete_steps=lambda: True,
    )
    agent = _Agent()
    agent._current_plan = plan
    reporter = ProgressReporter(agent)
    events = reporter.maybe_auto_report(
        task="Research task",
        step=8,
        start_time=time.time() - 20,
    )
    assert len(events) == 1
    content = events[0]["content"]
    assert "Reviewed 12 primary sources" in content
    assert "Run controlled experiments" in content
    assert "Analyze results" in content


def test_planless_report_does_not_invent_finalization(patch_settings, tmp_path):
    patch_settings(
        progress_report_min_task_seconds=10,
        progress_report_min_interval_seconds=5,
        progress_report_dir=str(tmp_path),
    )
    reporter = ProgressReporter(_Agent())
    events = reporter.maybe_auto_report(
        task="Unstructured long task",
        step=3,
        start_time=time.time() - 20,
    )
    assert len(events) == 1
    assert "Finalize" not in events[0]["content"]
    assert "Continue the current task" in events[0]["content"]


def test_task_report_root_is_stable_after_first_write(patch_settings, tmp_path):
    patch_settings(
        progress_report_min_task_seconds=10,
        progress_report_min_interval_seconds=5,
        progress_report_dir=None,
        file_base_path=str(tmp_path),
    )
    first_workspace = tmp_path / "first"
    second_workspace = tmp_path / "second"
    first_workspace.mkdir()
    second_workspace.mkdir()
    agent = _Agent()
    agent._exec_ctx.workspace_root = str(first_workspace)
    reporter = ProgressReporter(agent)
    start = time.time() - 20
    assert reporter.maybe_auto_report(task="Long task", step=1, start_time=start)
    agent._exec_ctx.workspace_root = str(second_workspace)
    reporter._last_report_at -= 6
    assert reporter.maybe_auto_report(task="Long task", step=2, start_time=start)

    first_dir = first_workspace / ".copanion" / "progress-reports"
    assert len(list(first_dir.glob("[0-9][0-9][0-9]-*.md"))) == 2
    assert not (second_workspace / ".copanion" / "progress-reports").exists()


def test_channel_manager_forwards_progress_event() -> None:
    from copanion.channels.manager import ChannelManager

    class _StreamingAgent:
        async def run_events(self, task, context, images=None):
            yield {"type": "human_response", "content": "Experiment finished."}
            yield {"type": "final_result", "content": "Done."}

    received = []

    async def on_progress(event):
        received.append(event)

    manager = SimpleNamespace(_agent=_StreamingAgent())
    result = asyncio.run(
        ChannelManager._run_agent_events(
            manager,
            task="Long task",
            context=object(),
            on_progress=on_progress,
        )
    )

    assert result == "Done."
    assert [event["content"] for event in received] == ["Experiment finished."]


def test_channel_progress_exception_records_failure() -> None:
    from copanion.channels.manager import ChannelManager

    deliveries = []
    reporter = SimpleNamespace(
        record_delivery=lambda event, **kwargs: deliveries.append((event, kwargs))
    )
    manager = SimpleNamespace(_agent=SimpleNamespace(_progress_reporter=reporter))
    original = SimpleNamespace(
        channel=SimpleNamespace(value="test"),
        chat_id="chat",
    )

    class _FailingChannel:
        async def send(self, message):
            raise RuntimeError("channel offline")

    emit = ChannelManager._make_progress_emitter(manager, _FailingChannel(), original)
    with pytest.raises(RuntimeError, match="channel offline"):
        asyncio.run(emit({"report_id": "r1", "content": "Progress"}))

    assert deliveries[0][1]["status"] == "channel_failed"
    assert deliveries[0][1]["error"] == "channel offline"


def test_channel_progress_uses_chunked_delivery() -> None:
    from copanion.channels.manager import ChannelManager

    deliveries = []
    reporter = SimpleNamespace(
        record_delivery=lambda event, **kwargs: deliveries.append((event, kwargs))
    )
    manager = SimpleNamespace(_agent=SimpleNamespace(_progress_reporter=reporter))
    original = SimpleNamespace(
        channel=SimpleNamespace(value="test"),
        chat_id="chat",
    )

    class _Channel:
        def __init__(self):
            self.messages = []

        async def send(self, message):
            self.messages.append(message)
            return True

    channel = _Channel()
    emit = ChannelManager._make_progress_emitter(manager, channel, original)
    asyncio.run(emit({"report_id": "r1", "content": "x" * 2500}))

    assert len(channel.messages) == 2
    assert all(message.reply_to_message_id is None for message in channel.messages)
    assert deliveries[-1][1]["status"] == "channel_delivered"


def test_late_delivery_receipt_uses_original_report_directory(
    patch_settings,
    monkeypatch,
    tmp_path,
):
    patch_settings(
        progress_report_min_task_seconds=10,
        progress_report_min_interval_seconds=5,
        file_base_path=str(tmp_path),
    )
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    first_workspace = tmp_path / "first"
    second_workspace = tmp_path / "second"
    first_workspace.mkdir()
    second_workspace.mkdir()
    agent = _Agent()
    agent._exec_ctx.workspace_root = str(first_workspace)
    reporter = ProgressReporter(agent)
    start = time.time() - 20
    event = reporter.maybe_auto_report(task="First task", step=1, start_time=start)[0]

    agent._exec_ctx.workspace_root = str(second_workspace)
    agent._exec_ctx.task_id = "T002"
    reporter.start_task(task="Second task", start_time=time.time())
    reporter.record_delivery(event, status="replayed_live")

    first_events = first_workspace / ".copanion" / "progress-reports" / "events.jsonl"
    rows = [json.loads(line) for line in first_events.read_text().splitlines()]
    assert rows[-1]["event"] == "report_delivery"
    assert rows[-1]["status"] == "replayed_live"
    assert rows[-1]["task_id"] == "T001"
    assert not (second_workspace / ".copanion" / "progress-reports" / "events.jsonl").exists()


# ── cancel-path task log snapshot ────────────────────────────────────


def test_write_task_log_snapshot(tmp_path):
    from copanion.core.agent import Agent
    from copanion.core.context import Context

    ctx = Context()
    ctx.mark_task_start()
    fake_self = SimpleNamespace(
        context=ctx, log_dir=str(tmp_path), _last_log_path=None,
        _session_id="snapshot-test-session",
    )

    path = Agent.write_task_log_snapshot(
        fake_self,
        task="My interrupted task",
        outcome="[cancelled before completion]",
        step=4,
        tool_call_count=2,
        start_time=time.time() - 3,
        success=False,
    )

    assert path and os.path.isfile(path)
    assert fake_self._last_log_path == path
    data = json.load(open(path, encoding="utf-8"))
    assert data["task"] == "My interrupted task"
    assert data["session_id"] == "snapshot-test-session"
    assert data["telemetry"]["parent_model_requested_tool_calls"] == 2
    assert data["success"] is False
    assert data["outcome"] == "[cancelled before completion]"
    assert data["steps"] == 4
    assert "agent-logs" in path
