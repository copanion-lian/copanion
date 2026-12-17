from __future__ import annotations

import asyncio
import threading
import time

import pytest

import copanion.api.server as server
from copanion.tools.file.tools import WriteFileTool


class _SlowWebSocket:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.closed = False

    async def send_json(self, _message: dict) -> None:
        self.started.set()
        await self.release.wait()

    async def close(self, code: int = 1000) -> None:
        self.closed = True
        self.release.set()


@pytest.mark.asyncio
async def test_slow_websocket_queue_cannot_block_session(monkeypatch) -> None:
    monkeypatch.setattr(server, "WS_SEND_QUEUE_SIZE", 1)
    websocket = _SlowWebSocket()
    sender = server._WebSocketSendQueue(websocket)
    session = server._TaskSession("session")
    session.subscribers.add(sender)

    await session.broadcast({"type": "first"})
    await websocket.started.wait()
    await session.broadcast({"type": "second"})
    outcome = await session.broadcast({"type": "third"})

    assert outcome["failed_count"] == 1
    assert not session.subscribers
    await asyncio.sleep(0)
    await sender.close()


@pytest.mark.asyncio
async def test_websocket_sender_applies_send_timeout(monkeypatch) -> None:
    monkeypatch.setattr(server, "WS_SEND_TIMEOUT", 0.01)
    websocket = _SlowWebSocket()
    sender = server._WebSocketSendQueue(websocket)

    await sender.send_json({"type": "event"})
    await asyncio.wait_for(websocket.started.wait(), timeout=1)
    await asyncio.wait_for(sender._sender, timeout=1)

    assert isinstance(sender.failed, asyncio.TimeoutError)
    assert websocket.closed is True
    await sender.close()


@pytest.mark.asyncio
async def test_websocket_replay_uses_bounded_backpressure(monkeypatch) -> None:
    monkeypatch.setattr(server, "WS_SEND_QUEUE_SIZE", 2)

    class _YieldingWebSocket:
        def __init__(self) -> None:
            self.messages = []

        async def send_json(self, message: dict) -> None:
            await asyncio.sleep(0)
            self.messages.append(message)

        async def close(self, code: int = 1000) -> None:
            return None

    websocket = _YieldingWebSocket()
    sender = server._WebSocketSendQueue(websocket)
    for index in range(20):
        await sender.send_json_wait({"index": index})
    await asyncio.wait_for(sender.queue.join(), timeout=1)

    assert [message["index"] for message in websocket.messages] == list(range(20))
    assert sender.failed is None
    await sender.close()


@pytest.mark.asyncio
async def test_fast_live_burst_gets_sender_fairness(monkeypatch) -> None:
    monkeypatch.setattr(server, "WS_SEND_QUEUE_SIZE", 2)

    class _FastWebSocket:
        def __init__(self) -> None:
            self.messages = []

        async def send_json(self, message: dict) -> None:
            self.messages.append(message)

        async def close(self, code: int = 1000) -> None:
            return None

    websocket = _FastWebSocket()
    sender = server._WebSocketSendQueue(websocket)
    for index in range(20):
        await sender.send_json({"index": index})
    await asyncio.wait_for(sender.queue.join(), timeout=1)

    assert [message["index"] for message in websocket.messages] == list(range(20))
    assert sender.failed is None
    await sender.close()


@pytest.mark.asyncio
async def test_only_agent_events_refresh_task_progress() -> None:
    session = server._TaskSession("session")
    initial_progress = session.last_progress_at

    await session.broadcast({"type": "steer_received"})
    assert session.last_progress_at == initial_progress

    await session.broadcast({"type": "thinking"}, mark_progress=True)
    assert session.last_progress_at > initial_progress


def test_replay_cursor_resets_when_stream_changes() -> None:
    session = server._TaskSession("session", stream_id="current-stream")

    assert session.resolve_replay_cursor("current-stream", 210) == (210, False)
    assert session.resolve_replay_cursor("expired-stream", 210) == (0, True)
    assert session.resolve_replay_cursor(None, 210) == (0, True)


def test_replay_cursor_resets_after_completed_session_gc(monkeypatch) -> None:
    monkeypatch.setattr(server._TaskSession, "COMPLETED_TTL_SECONDS", 10)
    expired = server._TaskSession("session", stream_id="expired-stream")
    expired._next_seq = 211
    expired.mark_completed()
    expired.completed_at = time.monotonic() - 11
    sessions = {"session": expired}

    server._gc_task_sessions(sessions)
    replacement = server._TaskSession("session")

    assert "session" not in sessions
    assert replacement.stream_id != expired.stream_id
    assert replacement.resolve_replay_cursor(expired.stream_id, 210) == (0, True)


@pytest.mark.asyncio
async def test_session_events_include_stream_identity() -> None:
    session = server._TaskSession("session", stream_id="stream-id")

    await session.broadcast({"type": "status"})
    event = session.events[0]

    assert event["stream_id"] == "stream-id"
    assert event["seq"] == 1


def test_watchdog_abort_is_scoped_to_run_lock_owner() -> None:
    owner = object()

    class _Agent:
        def __init__(self) -> None:
            self._run_lock_owner = owner
            self.aborted = False

        def abort(self) -> None:
            self.aborted = True

    agent = _Agent()
    waiting_task = object()

    assert server._abort_agent_run_if_owned(agent, waiting_task) is False
    assert agent.aborted is False

    agent._run_lock_owner = waiting_task
    assert server._abort_agent_run_if_owned(agent, waiting_task) is True
    assert agent.aborted is True


@pytest.mark.asyncio
async def test_no_progress_watchdog_aborts_and_cancels_task() -> None:
    session = server._TaskSession("session")
    aborted = False

    def abort() -> None:
        nonlocal aborted
        aborted = True

    task = asyncio.create_task(asyncio.sleep(10))
    await server._watch_task_progress(session, task, abort, 0.01)

    assert aborted is True
    assert task.cancelled() or task.cancelling()
    assert "No task progress" in (session.watchdog_reason or "")
    await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_write_file_tool_offloads_blocking_work(tmp_path, monkeypatch) -> None:
    event_loop_thread = threading.get_ident()
    worker_thread = None
    tool = WriteFileTool(base_path=str(tmp_path))

    def execute_sync(**_kwargs) -> str:
        nonlocal worker_thread
        worker_thread = threading.get_ident()
        return "ok"

    monkeypatch.setattr(tool, "_execute_sync", execute_sync)

    assert await tool.execute(path="result.txt", content="data") == "ok"
    assert worker_thread is not None
    assert worker_thread != event_loop_thread
