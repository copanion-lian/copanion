"""A question from the running task belongs to its session, not to one socket.

The agent's ``ask_human`` question has to stay answerable when the page that
showed it reloads, when the user looks at another conversation and comes back,
and from a second tab. These tests drive the real ``/ws`` handler with an agent
double that asks one question and reports the answer.
"""

from __future__ import annotations

import asyncio
import inspect
import threading
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import copanion.api.server as server
import copanion.tools.human_ai_coo.ask_human as ask_human_module
from copanion.tools.human_ai_coo.ask_human import AskHumanTool


class AskingAgent:
    """Asks one question per task and answers with what the user said."""

    # A question nobody can answer ends the run, so a failing test ends too.
    ANSWER_TIMEOUT = 5

    def __init__(self):
        self.answers = []

    async def run_stream(self, task, **kwargs):
        try:
            answer = await asyncio.wait_for(
                AskHumanTool().execute(question=f"Which {task}?"), self.ANSWER_TIMEOUT
            )
            self.answers.append(answer)
        except asyncio.TimeoutError:
            answer = "(no answer arrived)"
        yield {"type": "final_result", "content": f"You said: {answer}", "steps": 1, "tool_calls": 1}

    def abort(self, *args, **kwargs):
        pass


@pytest.fixture
def ask_app(monkeypatch, tmp_path):
    settings = server.get_settings().model_copy(update={
        "file_base_path": str(tmp_path), "agent_no_progress_timeout": 0,
        "bypass_approvals": False,
    })
    monkeypatch.setattr(server, "get_settings", lambda: settings)
    monkeypatch.setattr(ask_human_module, "get_settings", lambda: settings)
    app = server.create_app()
    endpoint = next(route.endpoint for route in app.routes if getattr(route, "path", None) == "/ws")
    shared = inspect.getclosurevars(endpoint).nonlocals["shared_state"]
    agent = AskingAgent()
    shared["components"] = SimpleNamespace(agent=agent, scheduler=None)

    @asynccontextmanager
    async def lifespan(app):
        yield

    app.router.lifespan_context = lifespan
    with TestClient(app) as client:
        yield SimpleNamespace(client=client, agent=agent)


def receive_json(websocket, timeout=10):
    """The next event, or a failed test instead of a wait without end."""
    box = {}

    def read():
        try:
            box["event"] = websocket.receive_json()
        except BaseException as error:  # the socket closed under a failed test
            box["error"] = error

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    reader.join(timeout)
    if "event" not in box:
        pytest.fail(f"No event arrived: {box.get('error', 'timed out')}")
    return box["event"]


def receive_until(websocket, kind):
    """Events up to and including the first one of ``kind``."""
    events = []
    for _ in range(40):
        event = receive_json(websocket)
        events.append(event)
        if event["type"] == kind:
            return events
        if event["type"] in ("final_result", "error", "aborted"):
            break
    pytest.fail(f"Did not receive {kind}: {[event['type'] for event in events]}")


def receive_type(websocket, kind):
    return receive_until(websocket, kind)[-1]


def subscribe(websocket, session_id, seen=None):
    websocket.send_json({
        "type": "subscribe", "session_id": session_id,
        "stream_id": seen["stream_id"] if seen else None,
        "last_seen_seq": seen["seq"] if seen else 0,
    })
    return receive_type(websocket, "subscribed")


def test_question_can_be_answered_after_the_asking_socket_is_gone(ask_app):
    client = ask_app.client
    with client.websocket_connect("/ws") as first:
        first.send_json({"task": "colour", "session_id": "ask-test"})
        asked = receive_type(first, "ask_human")
    assert asked["question"] == "Which colour?"
    assert asked["question_id"] and asked["seq"] > 0

    # A reload: a new socket that has already seen the question.
    with client.websocket_connect("/ws") as second:
        subscribed = subscribe(second, "ask-test", seen=asked)
        assert subscribed["active"] is True
        assert subscribed["replay_count"] == 1
        restored = receive_type(second, "ask_human")
        assert restored["pending"] is True and restored["replayed"] is True
        assert restored["question_id"] == asked["question_id"]
        assert restored["question"] == asked["question"]
        assert "seq" not in restored

        second.send_json({
            "type": "ask_human_response", "response": "blue",
            "session_id": "ask-test", "question_id": asked["question_id"],
        })
        answered = receive_type(second, "ask_human_answered")
        assert answered["question_id"] == asked["question_id"]
        assert answered["response"] == "blue"
        assert receive_type(second, "final_result")["content"] == "You said: blue"
    assert ask_app.agent.answers == ["blue"]


def test_the_server_tells_which_conversations_have_a_task(ask_app):
    client = ask_app.client

    def running():
        return client.get("/sessions/running").json()["running"]

    assert running() == {}
    with client.websocket_connect("/ws") as websocket:
        websocket.send_json({"task": "colour", "session_id": "ask-test"})
        receive_type(websocket, "ask_human")
        assert running() == {"ask-test": "question"}
        websocket.send_json({"type": "ask_human_response", "response": "blue"})
        receive_type(websocket, "final_result")
        assert running() == {}


@pytest.mark.asyncio
async def test_second_question_waits_for_the_first_to_be_answered():
    session = server._TaskSession("session")
    first = asyncio.create_task(session.ask_human("First?"))
    second = asyncio.create_task(session.ask_human("Second?"))
    await asyncio.sleep(0.01)

    asked = [event for event in session.events if event["type"] == "ask_human"]
    assert [event["question"] for event in asked] == ["First?"]
    assert session.pending_question()["question"] == "First?"

    assert session.answer_question("one", asked[0]["question_id"]) is True
    assert await first == "one"
    await asyncio.sleep(0.01)
    assert session.pending_question()["question"] == "Second?"
    assert session.answer_question("two") is True
    assert await second == "two"

    assert session.pending_question() is None
    assert session.answer_question("three") is False
    assert [event["type"] for event in session.events] == [
        "ask_human", "ask_human_answered", "ask_human", "ask_human_answered",
    ]
