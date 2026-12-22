"""Browser checks for the work log when a message joins the thread while a
call is still open: the user steers during a command, the agent asks a
question, an update arrives before its call has returned."""

from __future__ import annotations

from playwright.sync_api import sync_playwright

from tests.test_webui_run_states import _open, _serve

# The thread, message by message: what kind it is, the calls its work log
# lists as [status, verb, target], and its own text.
_THREAD = """() => [...document.querySelectorAll('#messagesContainer > .message')].map(el => ({
    kind: el.classList.contains('user') ? 'user'
        : el.classList.contains('streaming') ? 'live'
        : el.classList.contains('turn-segment') ? 'part' : 'reply',
    calls: [...el.querySelectorAll('.tl-row')].map(row => [
        row.dataset.status,
        row.querySelector('.tl-row-verb').textContent,
        row.querySelector('.tl-row-target').textContent,
    ]),
    text: ((el.querySelector(':scope > .message-content') || {}).textContent || '').trim(),
}))"""

# What is saved with each message: the calls of its work log.
_SAVED = """() => state.messages.map(message => ({
    role: message.role,
    part: !!message.segment,
    calls: (message.timeline || []).filter(entry => entry.t === 'tool')
        .map(entry => [entry.id, entry.status, entry.output || '']),
}))"""

_KINDS = "window.__sent.map(frame => frame.type || (frame.task ? 'task' : '?'))"


def _feed(page, *events):
    for event in events:
        page.evaluate("event => handleWebSocketMessage(event)", event)


def _start(tool, call_id, **tool_input):
    return {"type": "tool_start", "tool_call_id": call_id, "tool_name": tool, "tool_input": tool_input}


def _result(tool, call_id, output):
    return {"type": "tool_result", "tool_call_id": call_id, "tool_name": tool, "output": output, "success": True}


def _begin(page, text):
    """An open conversation with a task sent in it."""
    page.evaluate("content => handleHumanResponse({content})", "An earlier reply.")
    page.wait_for_function("!document.querySelector('.welcome-message')")
    page.locator("#messageInput").fill(text)
    page.keyboard.press("Enter")
    return 2   # messages in the thread so far: the earlier reply and the task


def _all_calls(thread):
    return [call for message in thread for call in message["calls"]]


def test_command_running_when_the_user_steers_stays_running_and_is_listed_once():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, page = _open(playwright, server)
            before = _begin(page, "Run the long job")
            _feed(
                page,
                {"type": "thinking", "content": "Starting the job.", "has_tool_calls": True},
                _start("execute_command", "c1", command="echo quick"),
                _result("execute_command", "c1", "quick"),
                _start("execute_command", "c2", command="sleep 6"),
                {"type": "tool_stdout", "chunk": "tick 1\n"},
            )

            page.locator("#messageInput").fill("be quick please")
            page.keyboard.press("Enter")
            assert page.evaluate(_KINDS) == ["task", "steer"]

            # The work that is over folds above the new message. The command
            # that is not over goes on below it, still running.
            parts = page.evaluate(_THREAD)[before:]
            assert [part["kind"] for part in parts] == ["part", "user", "live"]
            assert parts[0]["calls"] == [["ok", "Ran", "echo quick"]]
            assert parts[1]["text"].startswith("be quick please")
            assert parts[2]["calls"] == [["running", "Ran", "sleep 6"]]

            # Its output keeps arriving in the same row, and so does its end.
            _feed(
                page,
                {"type": "tool_stdout", "chunk": "tick 2\n"},
                {"type": "steer_received"},
                {"type": "steer_applied"},
            )
            page.locator(".message.streaming .tl-group-head").click()
            assert page.locator(".message.streaming .tl-row-detail pre.tl-io").last.text_content() == "tick 1\ntick 2\n"
            _feed(
                page,
                _result("execute_command", "c2", "tick 1\ntick 2\ndone"),
                _start("execute_command", "c3", command="echo checked"),
                _result("execute_command", "c3", "checked"),
                {"type": "final_result", "content": "The job is done.", "steps": 3, "tool_calls": 3},
            )

            expected = [["ok", "Ran", "echo quick"], ["ok", "Ran", "sleep 6"], ["ok", "Ran", "echo checked"]]
            ended = page.evaluate(_THREAD)[before:]
            assert [part["kind"] for part in ended] == ["part", "user", "reply"]
            assert _all_calls(ended) == expected
            assert ended[2]["text"] == "The job is done."
            saved = page.evaluate(_SAVED)[before:]
            assert saved[0] == {"role": "assistant", "part": True, "calls": [["c1", "ok", "quick"]]}
            assert saved[2]["calls"] == [["c2", "ok", "tick 1\ntick 2\ndone"], ["c3", "ok", "checked"]]

            # The saved conversation reads the same.
            page.evaluate("loadConversation(state.currentConversationId)")
            assert _all_calls(page.evaluate(_THREAD)[before:]) == expected
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
