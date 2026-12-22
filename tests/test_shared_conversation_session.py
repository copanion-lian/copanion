"""One conversation watched from several sockets (two tabs, two devices).

A task started from one socket used to replace the conversation's session
object and take only that socket along. Every other socket watching the same
conversation kept its place in the finished object: it got none of the new
run's events, and its Stop was answered with "No task is currently running".
These tests drive the real ``/ws`` handler with an agent double.
"""

from __future__ import annotations

import asyncio
import inspect
import threading
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import copanion.api.server as server
from tests.test_ask_human_session import receive_json, receive_type, receive_until, subscribe

SESSION = "shared-test"


class SteppingAgent:
    """Answers at once, or (a task that starts with "long") runs until stopped."""

    # A run nobody stops ends by itself, so a failing test ends too.
    RUN_TIMEOUT = 5

    def __init__(self):
        self.stopped = None
        self.steers = []
        self.tasks = []

    async def run_stream(self, task, **kwargs):
        self.tasks.append(task)
        self.stopped = asyncio.Event()
        yield {"type": "thinking", "content": f"Working on {task}", "has_tool_calls": True}
        if task.startswith("long"):
            try:
                await asyncio.wait_for(self.stopped.wait(), self.RUN_TIMEOUT)
            except asyncio.TimeoutError:
                pass
            if self.stopped.is_set():
                yield {"type": "aborted", "message": "Stopped", "step": 1, "tool_calls": 0}
                return
        yield {"type": "final_result", "content": f"Done: {task}", "steps": 1, "tool_calls": 0}

    def abort(self, *args, **kwargs):
        if self.stopped is not None:
            self.stopped.set()

    def steer(self, message, *, source="user"):
        self.steers.append(message)
        return {"message": message, "source": source, "received_at": time.time()}


@pytest.fixture
def shared_app(monkeypatch, tmp_path):
    settings = server.get_settings().model_copy(update={
        "file_base_path": str(tmp_path), "agent_no_progress_timeout": 0,
    })
    monkeypatch.setattr(server, "get_settings", lambda: settings)
    app = server.create_app()
    endpoint = next(route.endpoint for route in app.routes if getattr(route, "path", None) == "/ws")
    shared = inspect.getclosurevars(endpoint).nonlocals["shared_state"]
    agent = SteppingAgent()
    shared["components"] = SimpleNamespace(agent=agent, scheduler=None)

    @asynccontextmanager
    async def lifespan(app):
        yield

    app.router.lifespan_context = lifespan
    with TestClient(app) as client:
        yield SimpleNamespace(client=client, agent=agent, sessions=shared["task_sessions"])


def kinds(events):
    return [event["type"] for event in events]


def nothing_more(websocket):
    """The socket is alive and has no event waiting."""
    websocket.send_json({"type": "ping"})
    assert receive_json(websocket)["type"] == "pong"


def test_watcher_sees_a_task_started_from_another_socket(shared_app):
    client = shared_app.client
    with client.websocket_connect("/ws") as first, client.websocket_connect("/ws") as second:
        subscribe(first, SESSION)
        subscribe(second, SESSION)

        first.send_json({"task": "one", "session_id": SESSION})
        own = receive_until(first, "final_result")
        watched = receive_until(second, "final_result")

        assert kinds(watched) == kinds(own)
        assert kinds(own)[0] == "task_started" and own[0]["task"] == "one"
        assert [event["seq"] for event in watched] == [event["seq"] for event in own]
        # Live events, not a replay: the watcher was there when they happened.
        assert not any(event.get("replayed") for event in watched)
        nothing_more(first)
        nothing_more(second)


def test_watchers_follow_each_other_across_tasks(shared_app):
    client = shared_app.client
    with client.websocket_connect("/ws") as first, client.websocket_connect("/ws") as second:
        subscribe(second, SESSION)
        first.send_json({"task": "one", "session_id": SESSION})
        end_one = receive_type(first, "final_result")
        assert receive_type(second, "final_result")["seq"] == end_one["seq"]

        # The other way round: the socket that started the first task now
        # holds the session object that this task replaces.
        second.send_json({"task": "two", "session_id": SESSION})
        started = receive_type(first, "task_started")
        assert started["task"] == "two" and started["seq"] == end_one["seq"] + 1
        assert started["stream_id"] == end_one["stream_id"]
        assert receive_type(first, "final_result")["content"] == "Done: two"
        assert receive_type(second, "final_result")["content"] == "Done: two"

        first.send_json({"task": "three", "session_id": SESSION})
        assert receive_type(second, "final_result")["content"] == "Done: three"
        assert receive_type(first, "final_result")["content"] == "Done: three"
    assert shared_app.agent.tasks == ["one", "two", "three"]


def test_stop_from_the_socket_that_did_not_start_the_run(shared_app):
    client = shared_app.client
    with client.websocket_connect("/ws") as first, client.websocket_connect("/ws") as second:
        # Subscribed before the task: this socket holds the replaced object.
        subscribe(second, SESSION)
        first.send_json({"task": "long job", "session_id": SESSION})
        receive_type(first, "thinking")
        receive_type(second, "thinking")

        second.send_json({"type": "abort"})
        answers = receive_until(second, "aborted")
        assert "abort_received" in kinds(answers)
        assert "info" not in kinds(answers)
        assert receive_type(first, "aborted")["message"] == "Stopped"


def test_two_sockets_sending_while_a_run_is_being_stopped_leave_one_run(shared_app, monkeypatch):
    agent = shared_app.agent
    running, most = set(), []
    plain_run = agent.run_stream

    async def slow_to_stop(task, **kwargs):
        running.add(task)
        most.append(len(running))
        try:
            async for event in plain_run(task, **kwargs):
                if event["type"] == "aborted":
                    await asyncio.sleep(0.3)
                yield event
        finally:
            running.discard(task)

    monkeypatch.setattr(agent, "run_stream", slow_to_stop)
    client = shared_app.client
    with client.websocket_connect("/ws") as first, client.websocket_connect("/ws") as second:
        subscribe(second, SESSION)
        first.send_json({"task": "long one", "session_id": SESSION})
        receive_type(first, "thinking")

        # Both arrive while the first run is still winding down.
        first.send_json({"task": "long two", "session_id": SESSION})
        second.send_json({"task": "long three", "session_id": SESSION})
        deadline = time.monotonic() + 4
        while len(agent.tasks) < 3 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert sorted(agent.tasks) == ["long one", "long three", "long two"]
        time.sleep(0.1)
        # Never two at once, and Stop reaches the one that is left.
        assert max(most) == 1 and running == {agent.tasks[-1]}
        second.send_json({"type": "abort"})
        deadline = time.monotonic() + 4
        while running and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not running


def test_guidance_from_the_other_socket_reaches_every_watcher(shared_app):
    client = shared_app.client
    with client.websocket_connect("/ws") as first, client.websocket_connect("/ws") as second:
        subscribe(second, SESSION)
        first.send_json({"task": "long job", "session_id": SESSION})
        receive_type(first, "thinking")
        receive_type(second, "thinking")

        second.send_json({"type": "steer", "message": "keep it short", "session_id": SESSION})
        told_second = receive_type(second, "steer_received")
        told_first = receive_type(first, "steer_received")
        assert told_first["message"] == told_second["message"] == "keep it short"
        assert told_first["seq"] == told_second["seq"]
        assert shared_app.agent.steers == ["keep it short"]

        first.send_json({"type": "abort"})
        receive_type(first, "aborted")
        receive_type(second, "aborted")


def test_a_socket_that_leaves_takes_only_itself_along(shared_app):
    client = shared_app.client
    with client.websocket_connect("/ws") as second:
        subscribe(second, SESSION)
        with client.websocket_connect("/ws") as first:
            first.send_json({"task": "long job", "session_id": SESSION})
            receive_type(first, "thinking")
            receive_type(second, "thinking")
        # The socket that started the run is gone; the run and its watcher stay.
        second.send_json({"type": "abort"})
        assert "abort_received" in kinds(receive_until(second, "aborted"))

        second.send_json({"task": "next", "session_id": SESSION})
        assert receive_type(second, "final_result")["content"] == "Done: next"
        assert len(shared_app.sessions[SESSION].subscribers) == 1


def test_other_conversations_are_left_alone(shared_app):
    client = shared_app.client
    with client.websocket_connect("/ws") as first, client.websocket_connect("/ws") as other:
        subscribe(other, "another-conversation")
        subscribe(first, SESSION)
        first.send_json({"task": "one", "session_id": SESSION})
        receive_type(first, "final_result")
        nothing_more(other)

        # A socket that moves on to another conversation stops watching this one.
        subscribe(first, "another-conversation")
        other.send_json({"task": "elsewhere", "session_id": "another-conversation"})
        assert receive_type(first, "final_result")["content"] == "Done: elsewhere"
        assert shared_app.sessions[SESSION].subscribers == set()


def test_late_watcher_gets_the_run_so_far_then_follows_it(shared_app):
    client = shared_app.client
    with client.websocket_connect("/ws") as first:
        first.send_json({"task": "long job", "session_id": SESSION})
        thinking = receive_type(first, "thinking")
        with client.websocket_connect("/ws") as second:
            subscribed = subscribe(second, SESSION)
            assert subscribed["active"] is True
            replayed = receive_until(second, "thinking")
            assert kinds(replayed)[0] == "task_started"
            assert all(event["replayed"] for event in replayed)
            assert replayed[-1]["seq"] == thinking["seq"]

            first.send_json({"type": "abort"})
            stopped = receive_type(second, "aborted")
            assert not stopped.get("replayed")
            receive_type(first, "aborted")


def test_task_started_from_another_socket_while_a_replay_is_being_sent(shared_app, monkeypatch):
    """A tab opened at the moment another tab sends the next message."""
    client = shared_app.client
    held, release = threading.Event(), threading.Event()
    send = server._WebSocketSendQueue.send_json_wait

    async def hold_the_replay(self, event):
        # Stand still on the first replayed event until the test lets go.
        if event.get("replayed") and not held.is_set():
            held.set()
            while not release.is_set():
                await asyncio.sleep(0.005)
        await send(self, event)

    monkeypatch.setattr(server._WebSocketSendQueue, "send_json_wait", hold_the_replay)
    try:
        with client.websocket_connect("/ws") as first, client.websocket_connect("/ws") as late:
            first.send_json({"task": "one", "session_id": SESSION})
            end_one = receive_type(first, "final_result")

            late.send_json({
                "type": "subscribe", "session_id": SESSION, "stream_id": None, "last_seen_seq": 0,
            })
            assert held.wait(5), "the replay did not start"
            # The late socket is not a watcher yet: it is still being sent the
            # first task. The next task starts and ends without it.
            first.send_json({"task": "two", "session_id": SESSION})
            end_two = receive_type(first, "final_result")
            release.set()

            assert receive_type(late, "subscribed")["replay_count"] == end_one["seq"]
            first_task = receive_until(late, "final_result")
            assert all(event["replayed"] for event in first_task)
            assert first_task[-1]["seq"] == end_one["seq"]
            # The task it missed follows, in order and with nothing left out,
            # and is not passed off as history it asked for.
            second_task = receive_until(late, "final_result")
            assert [event["seq"] for event in second_task] == list(range(end_one["seq"] + 1, end_two["seq"] + 1))
            assert second_task[0]["type"] == "task_started" and second_task[0]["task"] == "two"
            assert second_task[-1]["content"] == "Done: two"
            assert not any(event.get("replayed") for event in second_task)

            # From here on it watches the conversation like any other socket,
            # and what it sends reaches the run in progress.
            first.send_json({"task": "long job", "session_id": SESSION})
            assert receive_type(late, "thinking")["seq"] > end_two["seq"]
            late.send_json({"type": "abort"})
            assert receive_type(late, "abort_received")
            assert receive_type(late, "aborted")
            receive_type(first, "aborted")
    finally:
        release.set()


def test_numbering_carries_on_after_what_a_client_has_seen():
    """A session restored from a snapshot older than its last events."""

    async def scenario():
        session = server._TaskSession("restored", next_seq=5, stream_id="stream")
        # The client holds event 12 of this stream.
        assert session.resolve_replay_cursor("stream", 12) == (12, False)
        await session.broadcast({"type": "status", "message": "next"})
        assert session.events[-1]["seq"] == 13

        # A cursor from another stream says nothing about this one.
        other = server._TaskSession("restored", next_seq=5, stream_id="stream")
        assert other.resolve_replay_cursor("older-stream", 12) == (0, True)
        # Nor does one that is not ahead.
        assert other.resolve_replay_cursor("stream", 3) == (3, False)
        await other.broadcast({"type": "status", "message": "next"})
        assert other.events[-1]["seq"] == 5

    asyncio.run(scenario())
