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


def _press(page, button, count):
    """One press of the mouse that the browser counts as the count-th click
    of a series, the way it does for clicks that follow each other closely."""
    bounds = button.bounding_box()
    page.mouse.move(bounds["x"] + bounds["width"] / 2, bounds["y"] + bounds["height"] / 2)
    page.mouse.down(click_count=count)
    page.mouse.up(click_count=count)


def test_stop_is_only_swallowed_as_the_tail_of_the_click_that_sent():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, page = _open(playwright, server)
            _conversation(page)
            box = page.locator("#messageInput")
            button = page.locator("#actionBtn")

            # Three quick clicks: the third is no longer the other half of a
            # double click, but it is still too soon after the send to be
            # meant.
            box.fill("Summarise the report")
            button.click(click_count=3)
            assert page.evaluate(_KINDS) == ["task"]
            assert page.evaluate(_SNAPSHOT)["button"] == "stop"
            # A reader who keeps clicking is not locked out: once that moment
            # has passed the next click stops the run, although the browser
            # still counts it into the same series.
            page.wait_for_timeout(450)
            _press(page, button, 4)
            assert page.evaluate(_KINDS) == ["task", "abort"]
            assert page.evaluate(_SNAPSHOT)["button"] == "stopping"
            page.evaluate("handleWebSocketMessage({type: 'aborted', message: 'Task was stopped.', step: 1})")

            # A slow double click: its second click comes after that moment,
            # and is still the other half of the click that sent. The one
            # after it is a decision.
            box.fill("Try again")
            _press(page, button, 1)
            assert page.evaluate(_KINDS) == ["task", "abort", "task"]
            page.wait_for_timeout(450)
            _press(page, button, 2)
            assert page.evaluate(_KINDS) == ["task", "abort", "task"]
            assert page.evaluate(_SNAPSHOT)["button"] == "stop"
            _press(page, button, 3)
            assert page.evaluate(_KINDS) == ["task", "abort", "task", "abort"]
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


_BOX = """() => ({
    placeholder: document.getElementById('messageInput').placeholder,
    button: document.getElementById('actionBtn').dataset.state,
    header: document.getElementById('stepsStatus').textContent.trim(),
    errors: document.querySelectorAll('.message.assistant.is-error').length,
})"""


def test_placeholder_goes_back_to_idle_when_a_run_ends_in_an_error():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, page = _open(playwright, server)
            _conversation(page)
            box = page.locator("#messageInput")
            idle = page.evaluate(_BOX)["placeholder"]
            assert idle == "Ask Copanion to do something"

            def run_that_fails(first_events):
                box.fill("Summarise the report")
                page.keyboard.press("Enter")
                for event in first_events:
                    page.evaluate("event => handleWebSocketMessage(event)", event)
                assert page.evaluate(_BOX)["placeholder"] == "Steer Copanion while it works"
                page.evaluate(
                    "event => handleWebSocketMessage(event)",
                    {"type": "error", "message": "Unknown model 'demo-model-07'. Choose one of the models listed by /api/models."},
                )
                return page.evaluate(_BOX)

            # Refused before any work, and failing after some.
            for first_events in (
                [],
                [
                    {"type": "thinking", "content": "Reading the report.", "has_tool_calls": True},
                    {"type": "tool_start", "tool_call_id": "c1", "tool_name": "read_file", "tool_input": {"path": "report.md"}},
                ],
            ):
                errors = page.evaluate(_BOX)["errors"]
                after = run_that_fails(first_events)
                assert after["button"] == "send" and after["header"] == "Error", after
                assert after["errors"] == errors + 1, after
                assert after["placeholder"] == idle, after

            # A question left open keeps its own prompt in the box.
            page.evaluate("event => handleWebSocketMessage(event)", {"type": "ask_human", "question": "Which report?"})
            assert page.evaluate(_BOX)["placeholder"] == "Reply to Copanion"
            page.evaluate("event => handleWebSocketMessage(event)", {"type": "error", "message": "Progress action is stale"})
            assert page.evaluate(_BOX)["placeholder"] == "Reply to Copanion"
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
