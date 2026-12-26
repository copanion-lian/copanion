"""Browser checks for the work log when a message joins the thread while a
call is still open: the user steers during a command, the agent asks a
question, an update arrives before its call has returned."""

from __future__ import annotations

import json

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


def test_steering_when_nothing_is_over_yet_folds_nothing():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, page = _open(playwright, server)
            before = _begin(page, "Run the long job")
            _feed(page, _start("execute_command", "c1", command="sleep 6"))

            page.locator("#messageInput").fill("be quick please")
            page.keyboard.press("Enter")

            # There is no finished work to fold: the bubble with the running
            # command simply moves below the new message.
            parts = page.evaluate(_THREAD)[before:]
            assert [part["kind"] for part in parts] == ["user", "live"]
            assert parts[1]["calls"] == [["running", "Ran", "sleep 6"]]

            _feed(
                page,
                _result("execute_command", "c1", "done"),
                {"type": "final_result", "content": "The job is done.", "steps": 1, "tool_calls": 1},
            )
            ended = page.evaluate(_THREAD)[before:]
            assert [part["kind"] for part in ended] == ["user", "reply"]
            assert ended[1]["calls"] == [["ok", "Ran", "sleep 6"]]
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_call_that_made_a_message_is_listed_once_above_it():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, page = _open(playwright, server)
            before = _begin(page, "Draw the chart")

            # An update that reaches the page before its call has returned,
            # with a command running beside it.
            _feed(
                page,
                {"type": "thinking", "content": "Looking at the data.", "has_tool_calls": True},
                _start("execute_command", "c1", command="sleep 6"),
                _start("response_to_human", "u1", message="Half way."),
                {"type": "human_response", "content": "Half way."},
            )
            parts = page.evaluate(_THREAD)[before:]
            assert [part["kind"] for part in parts] == ["part", "reply", "live"]
            assert parts[0]["calls"] == [["ok", "Sent you an update", ""]]
            assert parts[1]["text"] == "Half way."
            assert parts[2]["calls"] == [["running", "Ran", "sleep 6"]]
            _feed(
                page,
                _result("response_to_human", "u1", "Message sent to the human user."),
                _result("execute_command", "c1", "done"),
            )

            # A question: its call stays open until the user has answered.
            _feed(
                page,
                _start("ask_human", "q1", question="Green or blue?"),
                {"type": "ask_human", "question": "Green or blue?"},
            )
            page.locator("#messageInput").fill("green")
            page.keyboard.press("Enter")
            assert page.evaluate(_KINDS) == ["task", "ask_human_response"]
            _feed(
                page,
                _result("ask_human", "q1", "green"),
                _start("execute_command", "c2", command="echo green"),
                _result("execute_command", "c2", "green"),
                {"type": "final_result", "content": "The chart is green.", "steps": 4, "tool_calls": 4},
            )

            ended = page.evaluate(_THREAD)[before:]
            assert [part["kind"] for part in ended] == ["part", "reply", "reply", "user", "reply"]
            assert [part["calls"] for part in ended] == [
                [["ok", "Sent you an update", ""]],
                [],
                [["ok", "Ran", "sleep 6"], ["ok", "Asked you a question", ""]],
                [],
                [["ok", "Ran", "echo green"]],
            ]
            assert ended[2]["text"] == "Green or blue?"
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_answer_to_a_question_asked_before_a_reload_is_not_listed_again():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, page = _open(playwright, server)
            before = _begin(page, "Draw the chart")
            _feed(
                page,
                {"type": "thinking", "content": "Looking at the data.", "has_tool_calls": True},
                _start("ask_human", "q1", question="Green or blue?"),
                {"type": "ask_human", "question": "Green or blue?"},
            )
            conversation = page.evaluate("state.currentConversationId")
            history = page.evaluate("JSON.stringify(readConversationHistory())")
            browser.close()

            # The page is loaded afresh while the question waits. What it
            # knows about the question's call is what was saved with it.
            browser, page = _open(playwright, server)
            page.evaluate(
                """([history, id]) => {
                    writeConversationHistory(JSON.parse(history), null);
                    loadConversationHistory();
                    loadConversation(id);
                }""",
                [history, conversation],
            )
            asked = page.evaluate(_THREAD)[before:]
            assert [part["calls"] for part in asked] == [[["ok", "Asked you a question", ""]]]

            # The answer is given and the call returns.
            _feed(
                page,
                _result("ask_human", "q1", "green"),
                _start("execute_command", "c1", command="echo green"),
                _result("execute_command", "c1", "green"),
                {"type": "final_result", "content": "The chart is green.", "steps": 2, "tool_calls": 2},
            )
            ended = page.evaluate(_THREAD)[before:]
            assert [part["calls"] for part in ended] == [
                [["ok", "Asked you a question", ""]],
                [["ok", "Ran", "echo green"]],
            ]
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


_LOG = """() => [...document.querySelectorAll('.streaming .turn-log-body > *')].map(el =>
    el.classList.contains('tl-note') ? 'note: ' + el.innerText.trim()
        : 'calls: ' + el.querySelector('.tl-summary').textContent)"""


def test_data_the_model_writes_for_its_own_next_step_is_folded_away():
    handoff = json.dumps({
        "handoff_type": "core_handoff", "decision": "route_to_planner",
        "state": {"text": 'a } brace and a " quote', "items": [1, 2, 3], "note": "x" * 200},
    }, indent=2)
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, page = _open(playwright, server)
            _begin(page, "Research this")

            def note(text):
                _feed(page, {"type": "thinking", "content": text, "has_tool_calls": True})

            note("I'll check the hardware first.")
            _feed(page, _start("read_file", "c1", path="/w/a.md"), _result("read_file", "c1", "ok"))
            note(handoff)
            _feed(page, _start("activate_skill", "c2", skill_name="scope"),
                  _result("activate_skill", "c2", "ok"))
            note(f"Before.\n\n```json\n{handoff}\n```\n\nAfter.")
            # A short example belongs to what is said about it.
            note('Set it like this:\n\n```json\n{"theme": "dark"}\n```')
            # Not JSON: a list and a link.
            note("[Report](report.md) is ready.\n\n[ ] one open point")
            expected = [
                "note: I'll check the hardware first.",
                "calls: Read a file, prepared data for the next step, loaded a skill",
                "note: Before.", "calls: Prepared data for the next step", "note: After.",
            ]
            log = page.evaluate(_LOG)
            assert log[:5] == expected
            assert "dark" in log[5] and "one open point" in log[6] and len(log) == 7

            # The data is there for whoever opens the row.
            page.locator(".streaming .tl-group-head").nth(1).click()
            assert "route_to_planner" in page.locator(".streaming .tl-group").nth(1).inner_text()

            # A note saved before this, cut short, is folded as well.
            page.evaluate("""text => {
                const el = document.createElement('div');
                el.className = 'message assistant streaming saved';
                document.getElementById('messagesContainer').replaceChildren(el);
                Transcript.restore(el, {startedAt: Date.now(), entries: [{t: 'note', text}]});
            }""", handoff[:150] + "\n… 3000 more characters")
            assert page.evaluate(_LOG) == ["calls: Prepared data for the next step"]
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
