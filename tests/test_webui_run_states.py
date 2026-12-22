"""Browser checks for the states a run puts the page in: the start screen,
a run that is being stopped, and the page shell itself."""

from __future__ import annotations

import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright


class _Handler(SimpleHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/chat-static/"):
            self.path = "/" + self.path.removeprefix("/chat-static/")
        elif self.path == "/":
            self.path = "/index.html"
        super().do_GET()

    def log_message(self, _format, *args):
        return


def _serve():
    frontend = Path(__file__).resolve().parents[1] / "frontend"
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(_Handler, directory=str(frontend)))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _open(playwright, server, width=1280, height=720):
    """A page with no server behind it: the socket is replaced by a recorder."""
    browser = playwright.chromium.launch(headless=True)
    page = browser.new_page(viewport={"width": width, "height": height})
    page.goto(f"http://127.0.0.1:{server.server_port}/", wait_until="domcontentloaded")
    page.evaluate(
        """
        if (state.ws) {
            state.ws.onopen = null;
            state.ws.onclose = null;
            state.ws.onerror = null;
            state.ws.onmessage = null;
            try { state.ws.close(); } catch (_) {}
        }
        if (state.wsReconnectTimer) clearTimeout(state.wsReconnectTimer);
        state.wsReconnectTimer = null;
        stopWsHeartbeat();
        connectWebSocket = () => {};
        scheduleWebSocketReconnect = () => {};
        state.sessionId = 'run-states-session';
        window.__sent = [];
        state.ws = {readyState: WebSocket.OPEN, send: payload => window.__sent.push(JSON.parse(payload))};
        """
    )
    return browser, page


_SNAPSHOT = """() => {
    const button = document.getElementById('actionBtn');
    const line = document.querySelector('.message.assistant.streaming .streaming-text');
    return {
        button: button.dataset.state,
        disabled: button.disabled,
        line: line ? line.textContent : null,
        header: document.getElementById('stepsStatus').textContent.trim(),
        box: document.getElementById('messageInput').value,
    };
}"""


def test_stop_holds_until_the_run_has_ended():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, page = _open(playwright, server)
            box = page.locator("#messageInput")
            box.fill("Summarise the report")
            box.press("Enter")
            page.wait_for_selector(".message.assistant.streaming")
            page.evaluate("handleWebSocketMessage({type: 'thinking', content: 'Reading the report.', has_tool_calls: true})")
            assert page.evaluate(_SNAPSHOT)["button"] == "stop"

            page.locator("#actionBtn").click()
            assert page.evaluate("window.__sent.at(-1)") == {"type": "abort"}
            stopping = {"button": "stopping", "disabled": True, "line": "Stopping…", "header": "Stopping...", "box": ""}
            assert page.evaluate(_SNAPSHOT) == stopping

            # The run goes on reporting what it had under way.
            for event in (
                {"type": "abort_received"},
                {"type": "status", "message": "Working"},
                {"type": "thinking", "content": "Now the figures.", "has_tool_calls": True},
                {"type": "tool_start", "tool_call_id": "c1", "tool_name": "read_file", "tool_input": {"path": "report.md"}},
                {"type": "tool_result", "tool_call_id": "c1", "tool_name": "read_file", "output": "ok", "success": True},
                {"type": "steer_received"},
            ):
                page.evaluate("event => handleWebSocketMessage(event)", event)
                assert page.evaluate(_SNAPSHOT) == stopping, event

            # Typing must not turn the run back into one that takes guidance.
            box.fill("and add a chart")
            typed = dict(stopping, box="and add a chart")
            assert page.evaluate(_SNAPSHOT) == typed
            sent = page.evaluate("window.__sent.length")
            box.press("Enter")
            assert page.evaluate("window.__sent.length") == sent
            assert page.evaluate(_SNAPSHOT) == typed

            page.evaluate("handleWebSocketMessage({type: 'aborted', message: 'Task was stopped.', step: 1})")
            ended = page.evaluate(_SNAPSHOT)
            assert ended["button"] == "send" and ended["disabled"] is False
            assert ended["header"] == "Stopped" and ended["line"] is None
            assert ended["box"] == "and add a chart"

            # The kept text goes out as an ordinary new message.
            box.press("Enter")
            assert page.evaluate("window.__sent.at(-1).task") == "and add a chart"
            running = page.evaluate(_SNAPSHOT)
            assert running["button"] == "stop" and running["line"] != "Stopping…"
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_resync_offers_stop_again():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, page = _open(playwright, server)
            box = page.locator("#messageInput")
            box.fill("Summarise the report")
            box.press("Enter")
            page.wait_for_selector(".message.assistant.streaming")
            page.locator("#actionBtn").click()
            assert page.evaluate(_SNAPSHOT)["button"] == "stopping"
            # A reconnect: the server says the run is still going. The page
            # cannot know whether its Stop arrived, so Stop is offered again.
            page.evaluate("handleWebSocketMessage({type: 'subscribed', active: true, count: 0, snapshot: {}})")
            again = page.evaluate(_SNAPSHOT)
            assert again["button"] == "stop" and again["disabled"] is False
            assert again["line"] != "Stopping…"
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_start_screen_ends_when_something_arrives_before_a_message():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, page = _open(playwright, server)
            assert page.locator(".welcome-message").count() == 1
            # Two long replies delivered to a fresh page, as a report or a
            # background result is: nothing was sent from here first.
            for number in (1, 2):
                body = "\\n\\n".join(f"Paragraph {number}.{line} of a long reply." for line in range(40))
                page.evaluate("content => handleHumanResponse({content})", body)
            page.wait_for_function("!document.querySelector('.welcome-message')")
            geometry = page.evaluate(
                """() => {
                    const thread = document.getElementById('messagesContainer');
                    const composer = document.querySelector('.input-container').getBoundingClientRect();
                    thread.scrollTop = 0;
                    const first = thread.firstElementChild.getBoundingClientRect();
                    return {
                        scrolls: thread.scrollHeight > thread.clientHeight + 1,
                        overflowY: getComputedStyle(thread).overflowY,
                        firstTop: first.top, composerBottom: composer.bottom, height: innerHeight,
                    };
                }"""
            )
            assert geometry["overflowY"] == "auto" and geometry["scrolls"]
            assert geometry["firstTop"] >= 0, geometry
            assert geometry["composerBottom"] <= geometry["height"] + 1, geometry
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_page_shell_does_not_scroll_or_rubber_band():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            for width, height in ((1280, 720), (390, 560)):
                browser, page = _open(playwright, server, width, height)
                for selector in ("html", "body"):
                    style = page.evaluate(
                        """selector => {
                            const s = getComputedStyle(document.querySelector(selector));
                            return [s.overflowX, s.overflowY, s.overscrollBehaviorY];
                        }""",
                        selector,
                    )
                    assert style == ["hidden", "hidden", "none"], (selector, style)
                page.mouse.move(width / 2, height / 2)
                page.mouse.wheel(0, 600)
                page.wait_for_timeout(150)
                assert page.evaluate("[scrollX, scrollY, document.scrollingElement.scrollTop]") == [0, 0, 0]
                assert page.evaluate("document.documentElement.scrollHeight <= innerHeight")
                browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
