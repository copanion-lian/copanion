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


def test_question_a_client_has_not_seen_arrives_once_in_the_replay(ask_app):
    client = ask_app.client
    with client.websocket_connect("/ws") as first:
        first.send_json({"task": "colour", "session_id": "ask-test"})
        receive_type(first, "ask_human")

    # A client that was not there when the question was asked.
    with client.websocket_connect("/ws") as second:
        subscribe(second, "ask-test")
        replayed = receive_type(second, "ask_human")
        assert replayed["replayed"] is True and replayed["seq"] > 0
        assert "pending" not in replayed
        second.send_json({"type": "ask_human_response", "response": "blue"})
        rest = receive_until(second, "final_result")
    assert [event["type"] for event in rest].count("ask_human") == 0
    assert ask_app.agent.answers == ["blue"]


def test_answer_without_ids_is_accepted(ask_app):
    """What a page loaded before this change sends."""
    with ask_app.client.websocket_connect("/ws") as websocket:
        websocket.send_json({"task": "colour", "session_id": "ask-test"})
        receive_type(websocket, "ask_human")
        websocket.send_json({"type": "ask_human_response", "response": "blue"})
        assert receive_type(websocket, "final_result")["content"] == "You said: blue"


def test_every_client_watching_learns_the_answer(ask_app):
    client = ask_app.client
    with client.websocket_connect("/ws") as first, client.websocket_connect("/ws") as second:
        first.send_json({"task": "colour", "session_id": "ask-test"})
        asked = receive_type(first, "ask_human")
        subscribe(second, "ask-test", seen=asked)
        receive_type(second, "ask_human")

        second.send_json({
            "type": "ask_human_response", "response": "blue",
            "session_id": "ask-test", "question_id": asked["question_id"],
        })
        for websocket in (first, second):
            answered = receive_type(websocket, "ask_human_answered")
            assert answered["response"] == "blue"
            assert receive_type(websocket, "final_result")["content"] == "You said: blue"
    assert ask_app.agent.answers == ["blue"]


def test_answer_that_fits_no_open_question_is_reported_and_not_used(ask_app):
    client = ask_app.client
    with client.websocket_connect("/ws") as asking, client.websocket_connect("/ws") as other:
        asking.send_json({"task": "colour", "session_id": "ask-test"})
        asked = receive_type(asking, "ask_human")

        # From a socket that is watching another conversation.
        subscribe(other, "another-session")
        other.send_json({"type": "ask_human_response", "response": "red"})
        assert "not waiting" in receive_type(other, "info")["message"]

        # Naming a question that is not the open one.
        asking.send_json({
            "type": "ask_human_response", "response": "red",
            "session_id": "ask-test", "question_id": "not-this-one",
        })
        assert "not waiting" in receive_type(asking, "info")["message"]
        assert ask_app.agent.answers == []

        # The question is still open and takes the real answer.
        asking.send_json({
            "type": "ask_human_response", "response": "blue",
            "session_id": "ask-test", "question_id": asked["question_id"],
        })
        assert receive_type(asking, "final_result")["content"] == "You said: blue"

        # Nothing is open any more.
        asking.send_json({
            "type": "ask_human_response", "response": "green",
            "session_id": "ask-test", "question_id": asked["question_id"],
        })
        assert "not waiting" in receive_type(asking, "info")["message"]
    assert ask_app.agent.answers == ["blue"]


def test_answered_question_is_not_repeated(ask_app):
    client = ask_app.client
    with client.websocket_connect("/ws") as websocket:
        websocket.send_json({"task": "colour", "session_id": "ask-test"})
        receive_type(websocket, "ask_human")
        websocket.send_json({"type": "ask_human_response", "response": "blue"})
        final = receive_type(websocket, "final_result")

    with client.websocket_connect("/ws") as later:
        assert subscribe(later, "ask-test", seen=final)["replay_count"] == 0
        # The next thing this socket hears is the answer to its own ping.
        later.send_json({"type": "ping"})
        assert receive_json(later)["type"] == "pong"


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


@pytest.mark.asyncio
async def test_question_closes_with_the_task():
    session = server._TaskSession("session")
    asking = asyncio.create_task(session.ask_human("Still there?"))
    await asyncio.sleep(0.01)
    assert session.pending_question() is not None

    session.mark_completed()
    with pytest.raises(asyncio.CancelledError):
        await asking
    assert session.pending_question() is None
    assert session.answer_question("too late") is False
