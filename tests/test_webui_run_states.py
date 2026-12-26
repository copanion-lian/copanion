"""Browser checks for the states a run puts the page in: the start screen,
a run that is being stopped, and the page shell itself."""

from __future__ import annotations

import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import expect, sync_playwright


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


def test_the_list_marks_the_conversations_with_a_task():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, page = _open(playwright, server)
            runs = {"a": "running", "b": "queued", "c": "question"}
            page.route("**/sessions/running", lambda route: route.fulfill(json={"running": runs}))
            page.evaluate("""() => {
                state.conversationHistory = ['a', 'b', 'c', 'd'].map(id => (
                    {id, sessionId: id, title: id, messages: [{role: 'user', content: id}]}));
                renderHistoryList();
            }""")
            marks = page.locator(".history-item-run")
            expect(marks).to_have_count(0)
            page.evaluate("handleWebSocketMessage({type: 'subscribed', active: false})")
            expect(marks).to_have_count(3)
            assert page.locator(".history-item").evaluate_all(
                "items => items.map(item => item.querySelector('.history-item-run')?.title || '')"
            ) == ["Running", "Waiting for another conversation", "Waiting for your answer", ""]
            # A task that ends in a conversation not on screen sends this page nothing.
            runs.clear()
            expect(marks).to_have_count(0, timeout=8000)
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
