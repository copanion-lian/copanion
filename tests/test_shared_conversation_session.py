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
