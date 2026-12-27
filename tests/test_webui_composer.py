"""Browser checks for the composer: what a click, a double click and the Enter
key send, and what the box does when it cannot send."""

from __future__ import annotations

from playwright.sync_api import sync_playwright

from tests.test_webui_run_states import _SNAPSHOT, _open, _serve

_KINDS = "window.__sent.map(frame => frame.type || (frame.task ? 'task' : '?'))"


def _conversation(page):
    """An open conversation: the composer sits at the bottom and does not move
    when a message is sent, as it does on the start screen."""
    page.evaluate("content => handleHumanResponse({content})", "An earlier reply.")
    page.wait_for_function("!document.querySelector('.welcome-message')")


def test_double_click_on_send_sends_once_and_does_not_stop():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, page = _open(playwright, server)
            _conversation(page)
            box = page.locator("#messageInput")
            button = page.locator("#actionBtn")

            box.fill("Summarise the report")
            button.dblclick()
            assert page.evaluate(_KINDS) == ["task"]
            running = page.evaluate(_SNAPSHOT)
            assert running["button"] == "stop" and running["disabled"] is False
            assert running["header"] != "Stopping..."

            # The same for guidance sent to a run in progress.
            box.fill("and add a chart")
            button.dblclick()
            assert page.evaluate(_KINDS) == ["task", "steer"]
            assert page.evaluate(_SNAPSHOT)["button"] == "stop"

            # A press of Stop that is its own decision still stops the run.
            page.wait_for_timeout(450)
            button.click()
            assert page.evaluate(_KINDS) == ["task", "steer", "abort"]
            assert page.evaluate(_SNAPSHOT)["button"] == "stopping"
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_stop_and_guidance_wait_for_the_connection():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, page = _open(playwright, server)
            _conversation(page)
            box = page.locator("#messageInput")
            button = page.locator("#actionBtn")
            toast = page.locator(".upload-notification .notification-text")
            shown = """() => ({
                users: document.querySelectorAll('#messagesContainer > .message.user').length,
                parts: document.querySelectorAll('#messagesContainer > .message.assistant').length,
                folded: document.querySelectorAll('#messagesContainer > .message.turn-segment').length,
                stored: state.messages.length,
            })"""

            box.fill("Summarise the report")
            box.press("Enter")
            page.wait_for_selector(".message.assistant.streaming")
            page.evaluate("handleWebSocketMessage({type: 'thinking', content: 'Reading the report.', has_tool_calls: true})")
            running = page.evaluate(_SNAPSHOT)
            thread_before = page.evaluate(shown)
            assert running["button"] == "stop"

            # The connection drops; the run goes on at the server.
            page.evaluate("state.ws.readyState = WebSocket.CLOSED")

            button.click()
            assert page.evaluate(_KINDS) == ["task"]
            assert page.evaluate(_SNAPSHOT) == running
            assert toast.text_content() == "Reconnect before stopping this task"

            box.fill("and add a chart")
            box.press("Enter")
            assert page.evaluate(_KINDS) == ["task"]
            assert box.input_value() == "and add a chart"
            assert page.evaluate(shown) == thread_before
            assert toast.text_content() == "Reconnect before steering this task"

            # Back again: the kept text goes out, and Stop stops.
            page.evaluate("state.ws.readyState = WebSocket.OPEN")
            box.press("Enter")
            assert page.evaluate(_KINDS) == ["task", "steer"]
            assert page.evaluate("window.__sent.at(-1).message") == "and add a chart"
            assert box.input_value() == ""
            assert page.evaluate(shown)["users"] == thread_before["users"] + 1
            button.click()
            assert page.evaluate(_KINDS) == ["task", "steer", "abort"]
            assert page.evaluate(_SNAPSHOT)["button"] == "stopping"
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
