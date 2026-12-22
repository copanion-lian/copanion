"""The same conversation open in two tabs of one browser.

Real browser, real storage and tabs. Behind the page sits a small stand-in for
the server's task session that does what the server does for every socket
watching a conversation: it numbers its events, sends each one to all of
them, and replays to a socket that subscribes the events after the number
that socket gives.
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

STREAM = "test-stream"


class _Session:
    def __init__(self, session_id):
        self.session_id = session_id
        self.events = []
        self.next_seq = 1
        self.sockets = set()
        self.running = False

    def emit(self, event):
        event = {**event, "session_id": self.session_id, "stream_id": STREAM,
                 "seq": self.next_seq}
        self.next_seq += 1
        self.events.append(event)
        self.send(event)
        return event

    def send(self, event):
        for socket in list(self.sockets):
            socket.send(json.dumps(event))

    def note(self, text):
        self.emit({"type": "thinking", "content": text, "has_tool_calls": True})

    def command(self, number):
        call = {"tool_call_id": f"call-{number}", "tool_name": "execute_command"}
        self.emit({"type": "tool_start", **call, "tool_input": {"command": f"echo {number}"}})
        self.emit({"type": "tool_result", **call, "output": str(number), "success": True})

    def finish(self, text):
        self.running = False
        return self.emit({"type": "final_result", "content": text, "success": True})


@pytest.fixture
def tabs_app():
    frontend = Path(__file__).resolve().parents[1] / "frontend"
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=str(frontend))
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    app = SimpleNamespace(
        url=f"http://127.0.0.1:{server.server_port}", sessions={}, received=[],
        cut_off=set(), sockets={},
    )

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

    def websocket(tab, ws):
        if tab in app.cut_off:
            ws.close()
            return
        app.sockets[tab] = ws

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
            app.received.append({**data, "tab": tab})
            if kind == "subscribe":
                target = session(data["session_id"])
                seen = data.get("last_seen_seq") or 0
                if data.get("stream_id") != STREAM:
                    seen = 0
                replay = [event for event in target.events if event["seq"] > seen]
                ws.send(json.dumps({
                    "type": "subscribed", "session_id": target.session_id,
                    "stream_id": STREAM, "active": target.running,
                    "replay_count": len(replay), "status_snapshot": {},
                }))
                for event in replay:
                    ws.send(json.dumps({**event, "replayed": True}))
                watch(target)
            elif kind == "steer":
                session(data["session_id"]).emit(
                    {"type": "steer_received", "message": data["message"]})
            elif kind == "abort":
                for target in app.sessions.values():
                    if ws in target.sockets and target.running:
                        target.running = False
                        target.emit({"type": "aborted", "message": "Stopped by user"})
            elif "task" in data:
                target = session(data["session_id"])
                # A new task starts a new buffer and keeps counting. Everyone
                # watching the conversation keeps watching it.
                target.events = []
                watch(target)
                target.running = True
                target.emit({"type": "task_started", "task": data["task"]})
                if not data["task"].startswith("Work"):
                    target.finish("Reply: " + data["task"])

        ws.on_message(receive)

    def cut_off(tab):
        """The tab loses the server: its socket closes and no new one opens."""
        app.cut_off.add(tab)
        ws = app.sockets.pop(tab)
        for target in app.sessions.values():
            target.sockets.discard(ws)
        ws.close()

    def open_chat(tab):
        page = app.context.new_page()
        page.route_web_socket("**/ws", partial(websocket, tab))
        page.goto(app.url)
        expect(page.locator("#messageInput")).to_be_visible()
        return page

    app.cut_off_tab = cut_off
    app.open_chat = open_chat
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            app.context = browser.new_context()
            app.context.route("**/*", http)
            yield app
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def send(page, text):
    page.locator("#messageInput").fill(text)
    page.locator("#messageInput").press("Enter")


def said(page):
    return page.locator(".message.user .message-content").all_inner_texts()


def expect_said(page, messages):
    expect(page.locator(".message.user")).to_have_count(len(messages))
    assert [text.strip() for text in said(page)] == messages


def saved_conversations(page):
    return page.evaluate(
        "JSON.parse(localStorage.getItem('conversationHistory') || '[]')"
        ".map(c => ({session: c.sessionId, said: c.messages.filter(m => m.role === 'user')"
        ".map(m => m.content)}))"
    )


def the_session(app):
    [session] = app.sessions.values()
    return session


def test_tab_opened_during_a_run_shows_all_of_it(tabs_app):
    first = tabs_app.open_chat("first")
    send(first, "Work on the report")
    session = the_session(tabs_app)
    session.note("Looking at the data.")
    session.command(1)
    # The first tab writes its copy of the running turn a moment after the
    # events arrive; wait for that copy, then let the run go on past it.
    first.wait_for_function(
        "() => JSON.parse(localStorage.getItem('conversationHistory') || '[]')"
        ".some(c => c.liveTurn && c.liveTurn.entries.length >= 2)"
    )
    session.note("Drawing the chart.")
    session.command(2)
    session.command(3)
    expect(first.locator(".tl-row")).to_have_count(3)

    second = tabs_app.open_chat("second")
    expect(second.locator(".tl-note")).to_have_count(2)
    expect(second.locator(".tl-row")).to_have_count(3)
    expect(second.locator("#actionBtn")).to_have_attribute("data-state", "stop")

    session.command(4)
    session.finish("The report is ready.")
    for page in (first, second):
        expect(page.get_by_text("The report is ready.", exact=True)).to_have_count(1)
        expect(page.locator(".tl-note")).to_have_count(2)
        expect(page.locator(".tl-row")).to_have_count(4)
        expect(page.locator("#actionBtn")).to_have_attribute("data-state", "send")
        expect_said(page, ["Work on the report"])
    assert len(saved_conversations(first)) == 1


def test_message_sent_from_another_tab_is_followed_and_kept(tabs_app):
    first = tabs_app.open_chat("first")
    send(first, "one")
    expect(first.get_by_text("Reply: one", exact=True)).to_be_visible()
    second = tabs_app.open_chat("second")
    expect_said(second, ["one"])

    # A run started in the second tab: the first follows it like its own.
    send(second, "Work on two")
    session = the_session(tabs_app)
    expect_said(first, ["one", "Work on two"])
    expect(first.locator("#actionBtn")).to_have_attribute("data-state", "stop")
    session.command(1)
    expect(first.locator(".message.assistant.streaming .tl-row")).to_have_count(1)
    session.finish("Two is done.")
    for page in (first, second):
        expect(page.get_by_text("Two is done.", exact=True)).to_have_count(1)
        expect(page.locator("#actionBtn")).to_have_attribute("data-state", "send")

    send(first, "three")
    for page in (first, second):
        expect(page.get_by_text("Reply: three", exact=True)).to_have_count(1)
        expect_said(page, ["one", "Work on two", "three"])

    first.reload()
    expect_said(first, ["one", "Work on two", "three"])
    expect(first.get_by_text("Two is done.", exact=True)).to_have_count(1)
    assert [c["said"] for c in saved_conversations(first)] == [["one", "Work on two", "three"]]


def test_stop_and_guidance_from_the_tab_that_did_not_start_the_run(tabs_app):
    first = tabs_app.open_chat("first")
    send(first, "Work on the report")
    session = the_session(tabs_app)
    session.command(1)
    second = tabs_app.open_chat("second")
    expect(second.locator("#actionBtn")).to_have_attribute("data-state", "stop")

    send(second, "keep it short")
    for page in (first, second):
        expect_said(page, ["Work on the report", "keep it short"])
        # The work logged before the guidance stays above it.
        expect(page.locator(".message.turn-segment .tl-row")).to_have_count(1)
    assert [data["tab"] for data in tabs_app.received if data.get("type") == "steer"] == ["second"]

    session.command(2)
    second.locator("#actionBtn").click()
    for page in (first, second):
        expect(page.locator("#actionBtn")).to_have_attribute("data-state", "send")
        expect(page.locator(".message.assistant.streaming")).to_have_count(0)
        expect(page.locator(".tl-row")).to_have_count(2)

    second.reload()
    expect_said(second, ["Work on the report", "keep it short"])
    expect(second.locator(".tl-row")).to_have_count(2)


def test_tab_that_was_cut_off_takes_over_the_saved_copy(tabs_app):
    first = tabs_app.open_chat("first")
    send(first, "one")
    expect(first.get_by_text("Reply: one", exact=True)).to_be_visible()
    second = tabs_app.open_chat("second")
    expect_said(second, ["one"])

    # The second tab loses the server for a whole exchange in the first.
    tabs_app.cut_off_tab("second")
    send(first, "two")
    expect(first.get_by_text("Reply: two", exact=True)).to_be_visible()
    # It reads the exchange from the copy the first tab saved in the browser.
    expect_said(second, ["one", "two"])
    expect(second.get_by_text("Reply: two", exact=True)).to_have_count(1)

    tabs_app.cut_off.clear()
    second.evaluate("reattachWebSocket()")
    expect(second.locator("#statusText")).not_to_have_text("Disconnected")
    resubscribed = [data for data in tabs_app.received
                    if data.get("type") == "subscribe" and data["tab"] == "second"][-1]
    session = the_session(tabs_app)
    assert resubscribed["last_seen_seq"] == session.next_seq - 1

    # What it sends next goes on top of that exchange, not in place of it.
    send(second, "three")
    for page in (first, second):
        expect(page.get_by_text("Reply: three", exact=True)).to_have_count(1)
        expect(page.get_by_text("Reply: two", exact=True)).to_have_count(1)
        expect_said(page, ["one", "two", "three"])
    assert [c["said"] for c in saved_conversations(second)] == [["one", "two", "three"]]


def test_same_words_from_each_tab_are_two_messages(tabs_app):
    first = tabs_app.open_chat("first")
    send(first, "continue")
    expect(first.get_by_text("Reply: continue", exact=True)).to_have_count(1)
    second = tabs_app.open_chat("second")
    send(second, "continue")
    for page in (first, second):
        expect(page.get_by_text("Reply: continue", exact=True)).to_have_count(2)
        expect_said(page, ["continue", "continue"])


def test_event_delivered_twice_is_applied_once(tabs_app):
    page = tabs_app.open_chat("first")
    send(page, "Work on the report")
    session = the_session(tabs_app)
    session.command(1)
    done = session.finish("The report is ready.")
    # Live, and once more as part of a replay.
    session.send(done)
    session.send({**done, "replayed": True})
    # Something visible that comes after them, so the page has had them all.
    session.emit({"type": "info", "message": "All sent"})
    expect(page.locator(".upload-notification")).to_contain_text("All sent")
    expect(page.get_by_text("The report is ready.", exact=True)).to_have_count(1)
    expect(page.locator(".message.assistant")).to_have_count(1)


def test_two_tabs_on_a_new_conversation_save_it_once(tabs_app):
    first = tabs_app.open_chat("first")
    send(first, "an older conversation")
    expect(first.get_by_text("Reply: an older conversation", exact=True)).to_be_visible()
    first.get_by_role("button", name="New chat").click()
    second = tabs_app.open_chat("second")
    expect(second.locator(".message")).to_have_count(0)

    send(first, "Work on something new")
    expect_said(second, ["Work on something new"])
    session = tabs_app.sessions[first.evaluate("state.sessionId")]
    session.command(1)
    session.finish("Done.")
    for page in (first, second):
        expect(page.get_by_text("Done.", exact=True)).to_have_count(1)
    saved = saved_conversations(second)
    assert sorted(c["said"] for c in saved) == [["Work on something new"], ["an older conversation"]]
    expect(second.locator(".history-item-title")).to_have_count(2)


# ---- A copy that is read before the thread is next saved ----
#
# A tab saves its thread when a message is sent or an answer arrives, and
# while a run goes on only every two seconds. In between, whatever reads
# the saved copy (a tab that opens, the conversation picked again in the
# sidebar) asks the server for the events after the count that copy
# carries, and must end up with each message once.

def _hold_the_periodic_save(page):
    """Make the time before a tab next saves its running turn last for the test."""
    page.evaluate("window.scheduleLiveTurnSave = () => {}")


def _open_workspace(session, path):
    call = {"tool_call_id": "call-canvas", "tool_name": "open_canvas"}
    session.emit({"type": "tool_start", **call, "tool_input": {"path": path}})
    session.emit({"type": "tool_result", **call, "success": True,
                  "output": json.dumps({"canvas_action": "open", "path": path})})


def _saved_copy(page):
    return page.evaluate(
        "(() => { const c = JSON.parse(localStorage.getItem('conversationHistory') || '[]')[0];"
        " return c && {said: c.messages.filter(m => m.role === 'user').map(m => m.content),"
        " answers: c.messages.filter(m => m.role === 'assistant').map(m => m.content),"
        " seq: c.seen ? c.seen.seq : null, workspace: c.workspacePath || ''}; })()"
    )


def test_tab_opened_as_a_run_starts_shows_the_message_once(tabs_app):
    first = tabs_app.open_chat("first")
    _hold_the_periodic_save(first)
    send(first, "Work on the report")
    session = the_session(tabs_app)
    # The run names its workspace straight away. The first tab notes it on
    # the saved conversation at once, before it has saved the thread again.
    _open_workspace(session, "research/report/workspace")
    expect(first.locator(".tl-row")).to_have_count(1)
    first.wait_for_function(
        "() => (JSON.parse(localStorage.getItem('conversationHistory') || '[]')[0] || {})"
        ".workspacePath === 'research/report/workspace'"
    )

    second = tabs_app.open_chat("second")
    expect(second.locator(".tl-row")).to_have_count(1)
    expect(second.locator("#actionBtn")).to_have_attribute("data-state", "stop")
    expect_said(second, ["Work on the report"])

    session.command(2)
    session.finish("The report is ready.")
    for page in (first, second):
        expect(page.get_by_text("The report is ready.", exact=True)).to_have_count(1)
        expect(page.locator(".tl-row")).to_have_count(2)
        expect_said(page, ["Work on the report"])
    second.reload()
    expect_said(second, ["Work on the report"])
    assert [c["said"] for c in saved_conversations(first)] == [["Work on the report"]]


def test_conversation_picked_again_as_its_run_starts_shows_the_message_once(tabs_app):
    page = tabs_app.open_chat("first")
    _hold_the_periodic_save(page)
    send(page, "Work on the report")
    session = the_session(tabs_app)
    session.note("Looking at the data.")
    session.command(1)
    expect(page.locator(".tl-row")).to_have_count(1)

    # Its own entry in the sidebar: the thread is drawn again from the copy
    # saved when the message was sent. Twice, as the second time starts from
    # a thread that was itself drawn from that copy.
    for _ in range(2):
        page.locator(".history-item").click()
        expect(page.locator(".tl-note")).to_have_count(1)
        expect(page.locator(".tl-row")).to_have_count(1)
        expect(page.locator("#actionBtn")).to_have_attribute("data-state", "stop")
        expect_said(page, ["Work on the report"])

    session.command(2)
    session.finish("The report is ready.")
    expect(page.get_by_text("The report is ready.", exact=True)).to_have_count(1)
    expect(page.locator(".tl-row")).to_have_count(2)
    expect_said(page, ["Work on the report"])
    assert [c["said"] for c in saved_conversations(page)] == [["Work on the report"]]


def test_note_on_a_saved_conversation_leaves_its_thread_as_saved(tabs_app):
    page = tabs_app.open_chat("first")
    send(page, "one")
    expect(page.get_by_text("Reply: one", exact=True)).to_be_visible()
    before = _saved_copy(page)
    assert before["said"] == ["one"] and before["seq"] == 2

    # The saved copy moves on without this tab having read it yet (another
    # tab had an exchange and saved), and this tab then notes a workspace on
    # the conversation from the record it still holds.
    page.evaluate(
        """() => {
            const history = JSON.parse(localStorage.getItem('conversationHistory'));
            const copy = history[0];
            copy.messages.push({role: 'user', content: 'two', echoed: 3},
                               {role: 'assistant', content: 'Reply: two'});
            copy.seen = {streamId: copy.seen.streamId, seq: 4};
            localStorage.setItem('conversationHistory', JSON.stringify(history));
            _persistWorkspacePathToConversation('research/report/workspace');
        }"""
    )
    after = _saved_copy(page)
    assert after == {"said": ["one", "two"], "answers": ["Reply: one", "Reply: two"],
                     "seq": 4, "workspace": "research/report/workspace"}
