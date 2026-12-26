"""A question from the agent stays answerable in the page.

Real browser, real storage and tabs. Behind the page sits a small stand-in for
the server's task session: it numbers its events, replays the ones a client
has not seen, says again that a question is open (``pending``), and takes the
answer from whichever socket sends it.
"""

from __future__ import annotations

import json
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest
from playwright.sync_api import expect, sync_playwright

QUESTION = "Which colour should the chart use?"
REPLY_BOX = "Reply to Copanion"
IDLE_BOX = "Ask Copanion to do something"


class _Session:
    def __init__(self, session_id):
        self.session_id = session_id
        self.events = []
        self.next_seq = 1
        self.sockets = set()
        self.question_id = None
        self.asked = 0

    def emit(self, event):
        event = {**event, "session_id": self.session_id, "stream_id": "test-stream",
                 "seq": self.next_seq}
        self.next_seq += 1
        self.events.append(event)
        for socket in list(self.sockets):
            socket.send(json.dumps(event))

    @property
    def active(self):
        return self.question_id is not None


@pytest.fixture
def ask_app():
    frontend = Path(__file__).resolve().parents[1] / "frontend"
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=str(frontend))
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    app = SimpleNamespace(url=f"http://127.0.0.1:{server.server_port}", sessions={}, received=[])

    def session(session_id):
        return app.sessions.setdefault(session_id, _Session(session_id))

    def http(route):
        parsed = urlparse(route.request.url)
        if parsed.netloc != urlparse(app.url).netloc:
            route.abort()
        elif parsed.path.startswith("/chat-static/"):
            route.continue_(url=app.url + parsed.path.removeprefix("/chat-static"))
        elif parsed.path == "/":
            route.continue_()
        else:
            route.fulfill(json={"files": [], "status": "healthy", "success": True})

    def websocket(ws):
        def watch(target):
            for other in app.sessions.values():
                other.sockets.discard(ws)
            target.sockets.add(ws)

        def receive(payload):
            data = json.loads(payload)
            kind = data.get("type")
            if kind == "ping":
                ws.send('{"type":"pong"}')
                return
            app.received.append(data)
            if kind == "subscribe":
                target = session(data["session_id"])
                seen = data.get("last_seen_seq") or 0
                if data.get("stream_id") != "test-stream":
                    seen = 0
                replay = [event for event in target.events if event["seq"] > seen]
                restore = target.active and not any(
                    event["type"] == "ask_human" and event["question_id"] == target.question_id
                    for event in replay
                )
                ws.send(json.dumps({
                    "type": "subscribed", "session_id": target.session_id,
                    "stream_id": "test-stream", "active": target.active,
                    "replay_count": len(replay) + (1 if restore else 0),
                    "status_snapshot": {},
                }))
                for event in replay:
                    ws.send(json.dumps({**event, "replayed": True}))
                if restore:
                    ws.send(json.dumps({
                        "type": "ask_human", "question": QUESTION,
                        "question_id": target.question_id, "session_id": target.session_id,
                        "stream_id": "test-stream", "replayed": True, "pending": True,
                    }))
                watch(target)
            elif kind == "ask_human_response":
                target = session(data.get("session_id") or "")
                if target.active and data.get("question_id") == target.question_id:
                    question_id, target.question_id = target.question_id, None
                    target.emit({"type": "ask_human_answered", "question_id": question_id,
                                 "response": data["response"]})
                    target.emit({"type": "final_result",
                                 "content": "Used " + data["response"] + ".", "success": True})
            elif "task" in data:
                target = session(data["session_id"])
                # A new task starts a new buffer and keeps counting.
                target.events = []
                watch(target)
                target.emit({"type": "task_started", "task": data["task"]})
                if data["task"].startswith("Ask"):
                    target.asked += 1
                    target.question_id = f"question-{target.asked}"
                    target.emit({"type": "ask_human", "question": QUESTION,
                                 "question_id": target.question_id})
                else:
                    target.emit({"type": "final_result",
                                 "content": "Reply: " + data["task"], "success": True})

        ws.on_message(receive)

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            app.context = browser.new_context()
            app.context.route("**/*", http)
            app.context.route_web_socket("**/ws", websocket)
            yield app
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def open_chat(app):
    page = app.context.new_page()
    page.goto(app.url)
    expect(page.locator("#messageInput")).to_be_visible()
    return page


def send(page, text):
    page.locator("#messageInput").fill(text)
    page.locator("#messageInput").press("Enter")


def ask(page):
    send(page, "Ask me about the chart")
    expect(page.get_by_text(QUESTION, exact=True)).to_be_visible()
    expect(page.locator("#messageInput")).to_have_attribute("placeholder", REPLY_BOX)


def replies(app):
    return [data for data in app.received if data.get("type") == "ask_human_response"]


def frames_of(app, kind):
    return [data for data in app.received if data.get("type") == kind]


def expect_one_exchange(page, answer):
    expect(page.get_by_text(QUESTION, exact=True)).to_have_count(1)
    expect(page.locator(".message.user").filter(has_text=answer)).to_have_count(1)
    expect(page.get_by_text(f"Used {answer}.", exact=True)).to_have_count(1)
    expect(page.locator("#messageInput")).to_have_attribute("placeholder", IDLE_BOX)
    expect(page.locator(".message.assistant.streaming")).to_have_count(0)


def test_question_can_be_answered_after_a_reload(ask_app):
    page = open_chat(ask_app)
    ask(page)

    page.reload()
    expect(page.locator("#messageInput")).to_have_attribute("placeholder", REPLY_BOX)
    expect(page.locator("#actionBtn")).to_have_attribute("data-state", "send")
    expect(page.get_by_text(QUESTION, exact=True)).to_have_count(1)
    expect(page.locator(".message.assistant.streaming")).to_have_count(0)

    send(page, "blue")
    expect_one_exchange(page, "blue")
    assert frames_of(ask_app, "steer") == []
    [reply] = replies(ask_app)
    assert reply["response"] == "blue" and reply["question_id"] == "question-1"
    assert reply["session_id"] == ask_app.received[0]["session_id"]

    # Nothing is shown twice when the page comes back once more.
    page.reload()
    expect_one_exchange(page, "blue")


def test_question_can_be_answered_after_a_look_at_another_conversation(ask_app):
    page = open_chat(ask_app)
    send(page, "Older conversation")
    expect(page.get_by_text("Reply: Older conversation", exact=True)).to_be_visible()
    page.get_by_role("button", name="New chat").click()
    ask(page)

    # The other conversation's box is not a reply box: what is typed there
    # is a message for that conversation, not the answer.
    page.locator(".history-item-title").filter(has_text="Older conversation").click()
    expect(page.locator("#messageInput")).to_have_attribute("placeholder", IDLE_BOX)
    send(page, "A second message here")
    expect(page.get_by_text("Reply: A second message here", exact=True)).to_be_visible()
    assert replies(ask_app) == []

    page.locator(".history-item-title").filter(has_text="Ask me about the chart").click()
    expect(page.locator("#messageInput")).to_have_attribute("placeholder", REPLY_BOX)
    expect(page.get_by_text(QUESTION, exact=True)).to_have_count(1)
    send(page, "green")
    expect_one_exchange(page, "green")
    assert len(replies(ask_app)) == 1 and frames_of(ask_app, "steer") == []


def test_answer_given_in_another_tab_shows_in_both(ask_app):
    first = open_chat(ask_app)
    ask(first)

    second = open_chat(ask_app)
    expect(second.get_by_text(QUESTION, exact=True)).to_have_count(1)
    expect(second.locator("#messageInput")).to_have_attribute("placeholder", REPLY_BOX)

    send(second, "blue")
    expect_one_exchange(second, "blue")
    expect_one_exchange(first, "blue")
    assert len(replies(ask_app)) == 1


def test_question_asked_while_the_page_was_closed_is_shown_on_return(ask_app):
    page = open_chat(ask_app)
    send(page, "Hold on")
    expect(page.get_by_text("Reply: Hold on", exact=True)).to_be_visible()
    session_id = ask_app.received[0]["session_id"]
    page.close()

    # The run asks while nobody is watching.
    session = ask_app.sessions[session_id]
    session.question_id = "question-later"
    session.emit({"type": "ask_human", "question": QUESTION, "question_id": "question-later"})

    page = open_chat(ask_app)
    expect(page.get_by_text(QUESTION, exact=True)).to_have_count(1)
    expect(page.locator("#messageInput")).to_have_attribute("placeholder", REPLY_BOX)
    send(page, "blue")
    expect_one_exchange(page, "blue")
    assert replies(ask_app)[0]["question_id"] == "question-later"
