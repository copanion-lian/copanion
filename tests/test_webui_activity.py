"""Browser checks for the Activity panel, with a scripted server."""

from __future__ import annotations

import json
import time

from playwright.sync_api import expect, sync_playwright

from tests.test_webui_run_states import _open, _serve


def _task(task_id, title, **more):
    return {
        "id": task_id, "kind": "command", "title": title, "status": "running", "session_id": "run-states-session",
        "started_at": time.time() - 134, "ended_at": None, "exit_code": None, "detail": "", "done": None,
        "total": None, "keeps_running": False, **more,
    }


def _answer(page, own, elsewhere=()):
    """Serve these lists; returns the ids asked to stop."""
    stopped = []

    def handle(route):
        url = route.request.url
        if url.endswith("/stop"):
            task_id = url.split("/")[-2]
            stopped.append(task_id)
            for task in [*own, *elsewhere]:
                if task["id"] == task_id:
                    task.update(status="stopped", ended_at=time.time())
            body = {}
        elif "session_id=" in url:
            body = {"now": time.time(), "tasks": own, "elsewhere": [t for t in elsewhere if t["status"] == "running"]}
        else:
            body = {**own[0], "input": "python <b>train</b>.py", "output": "epoch 1\nepoch 2"}
        route.fulfill(status=200, content_type="application/json", body=json.dumps(body))

    page.route("**/background-tasks**", handle)
    page.route("**/background-tasks/**", handle)
    return stopped


def _box(page, selector):
    return page.evaluate("s => (r => ({left: r.left, right: r.right, width: r.width, height: r.height}))"
                         "(document.querySelector(s).getBoundingClientRect())", selector)


def test_activity_lists_opens_and_stops_tasks():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, page = _open(playwright, server, 1400, 800)
            page.evaluate("""state.conversationHistory = [{id: 'x', sessionId: 'other', title: 'Data <i>server</i>'}]""")
            own, elsewhere = [], []
            stopped = _answer(page, own, elsewhere)
            button, panel = page.locator("#toggleActivityBtn"), page.locator("#activityPanel")

            button.click()
            expect(panel).to_contain_text("Nothing yet")
            assert not page.evaluate("state.stepsPanelVisible"), "the side panel is its own business"
            page.locator("#closeActivityBtn").click()
            expect(panel).to_be_hidden()

            own += [
                _task("job_1", "python <b>train</b>.py", done=3, total=10),
                _task("subagent-1", "Compare plans", kind="subagent", detail="running execute_command"),
                _task("job_2", "python broken.py", status="failed", ended_at=time.time() - 130, exit_code=3),
            ]
            elsewhere.append(_task("job_3", "python -m http.server", session_id="other"))

            # An event of the run brings the new number; the panel stays closed.
            page.evaluate("""handleWebSocketMessage({type: 'tool_result', session_id: state.sessionId,
                tool_name: 'start_background_command', tool_call_id: 'c1', result: 'started'})""")
            expect(button.locator(".header-count")).to_have_text("3")
            expect(panel).to_be_hidden()
            page.mouse.move(300, 300)
            button.hover()
            expect(page.locator(".tooltip")).to_have_text("Show activity (3 running)")

            button.click()
            row = page.locator('[data-task="job_1"]')
            expect(row).to_contain_text("python <b>train</b>.py")
            expect(row).to_contain_text("3 of 10")
            expect(row).to_contain_text("2m 1")
            expect(page.locator('[data-task="subagent-1"]')).to_contain_text("running a command")
            expect(page.locator('[data-task="job_2"]')).to_contain_text("exit code 3")
            expect(page.locator('[data-task="job_3"]')).to_contain_text("In “Data <i>server</i>”")
            assert page.locator('[data-task="job_2"] .task-stop').count() == 0

            row.locator(".task-open").click()
            expect(row.locator(".task-output")).to_have_text("epoch 1\nepoch 2")
            # The time runs on; the focus and a selection stay.
            page.evaluate("getSelection().selectAllChildren(document.querySelector('.task-output'))")
            before = row.locator(".task-time").text_content()
            page.wait_for_timeout(2500)
            assert row.locator(".task-time").text_content() != before
            assert page.evaluate("document.activeElement.closest('.task')?.dataset.task") == "job_1"
            assert page.evaluate("getSelection().toString()") == "epoch 1\nepoch 2"

            page.locator('[data-task="subagent-1"] .task-stop').click()
            expect(page.locator('[data-task="subagent-1"]')).to_contain_text("Stopped after")
            page.locator('[data-task="job_3"] .task-stop').click()
            expect(page.locator('[data-task="job_3"]')).to_have_count(0)
            assert stopped == ["subagent-1", "job_3"]
            expect(button.locator(".header-count")).to_have_text("1")
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_the_plan_and_running_subagents_show_in_the_conversation_only():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, page = _open(playwright, server, 1400, 800)
            _answer(page, [])
            page.locator("#toggleActivityBtn").click()

            def send(event):
                page.evaluate("event => { handleWebSocketMessage({session_id: state.sessionId, ...event}); }", event)

            def child(name, status="running", phase="working"):
                send({"type": "subagent_progress", "child_id": name, "label": name, "phase": phase, "status": status})

            send({"type": "status", "message": "Working…"})
            send({"type": "plan_update", "plan": {"goal": "g", "steps": [
                {"id": 1, "description": "Read the <b>data</b>", "status": "done"},
                {"id": 2, "description": "Fit it", "status": "doing"}]}})
            chat = page.locator(".message.assistant.streaming")
            expect(chat.locator(".turn-plan-progress")).to_have_text("1/2")
            expect(chat).to_contain_text("Read the <b>data</b>")
            expect(page.locator("#activityList")).to_contain_text("Nothing yet")

            # A subagent leaves the list when it has ended, however it ended.
            rows = chat.locator(".turn-subagent-label")
            for name in ("one", "two", "three"):
                child(name)
            child("one", phase="reading")
            expect(rows).to_have_text(["one", "two", "three"])
            child("two", "completed")
            expect(rows).to_have_text(["one", "three"])
            expect(chat.locator(".turn-subagents-head")).to_contain_text("2 active")
            child("one", "failed")
            child("three", "stopped")
            expect(chat.locator(".turn-subagents")).to_have_count(0)
            expect(chat).to_contain_text("Fit it")
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_only_one_of_activity_and_side_panel_is_open():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, page = _open(playwright, server, 1600, 800)
            _answer(page, [])
            activity, side = page.locator("#activityPanel"), page.locator("#rightPanel")
            for width in (1600, 1100, 1000, 390):
                page.set_viewport_size({"width": width, "height": 800})
                page.evaluate("document.querySelector('#toggleActivityBtn').click()")
                expect(activity).to_be_visible()
                expect(side).to_be_hidden()
                box = _box(page, "#activityPanel")
                assert box["left"] >= 0 and abs(box["right"] - width) <= 1, (width, box)
                # New files do not push it out; asking for the side panel does.
                page.evaluate("openCanvas('work')")
                expect(activity).to_be_visible()
                page.evaluate("document.querySelector('#toggleStepsBtn').click()")
                expect(activity).to_be_hidden()
                expect(side).to_be_visible()
                assert page.locator("#toggleActivityBtn").get_attribute("aria-pressed") == "false"
                page.evaluate("document.querySelector('#toggleActivityBtn').click()")
                expect(activity).to_be_visible()
                expect(side).to_be_hidden()
                assert page.locator("#toggleStepsBtn").get_attribute("aria-pressed") == "false"
                page.locator("#closeActivityBtn").click()
                expect(activity).to_be_hidden()
                expect(side).to_be_hidden()

            # Left open, it is open next time.
            page.set_viewport_size({"width": 1400, "height": 800})
            page.locator("#toggleActivityBtn").click()
            page.reload(wait_until="domcontentloaded")
            expect(activity).to_be_visible()
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_activity_lists_what_the_thread_did():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, page = _open(playwright, server, 1400, 800)
            _answer(page, [])
            page.locator("#toggleActivityBtn").click()
            page.evaluate("""() => {
                window.ev = (type, more) => handleWebSocketMessage({type, session_id: state.sessionId, ...more});
                window.tool = (id, tool_name, tool_input, result = 'ok') => {
                    ev('tool_start', {tool_name, tool_input, tool_call_id: id});
                    if (result !== null) ev('tool_result', {tool_name, tool_call_id: id, output: result});
                };
                state.isStreaming = true;
                state.turnStartedAt = Date.now();
                messagesContainer.appendChild(createMessageElement('user', 'Write the <b>report</b>'));
                updateConversationStatus('Starting…');
                for (let i = 1; i <= 8; i++) tool('w' + i, 'write_file', {path: `out/part${i}.md`, content: 'x'});
                tool('w9', 'write_file', {path: 'out/part1.md', content: 'y'});
                tool('n1', 'navigate', {url: 'https://www.example.org/a?b=<i>'});
                tool('n2', 'navigate', {url: 'file:///etc/hosts'});
                tool('n3', 'navigate', {url: 'javascript:alert(1)'});
                tool('c1', 'execute_command', {command: 'sleep 5'}, null);
            }""")
            listed = page.locator("#activityList")
            files = listed.locator("[data-file]")
            expect(files).to_have_count(5)
            expect(files.first).to_have_attribute("data-file", "out/part1.md")
            listed.get_by_text("Show all 8").click()
            expect(files).to_have_count(8)
            pages = listed.locator("a.activity-row")
            expect(pages).to_have_count(1)
            expect(pages).to_contain_text("example.org")
            assert pages.get_attribute("href").startswith("https://www.example.org/a")
            assert pages.get_attribute("rel") == "noopener noreferrer"

            # The list is drawn again under the keyboard: the focus stays.
            files.nth(2).focus()
            focused = files.nth(2).get_attribute("data-file")
            page.evaluate("tool('w10', 'write_file', {path: 'out/part4.md', content: 'x'})")
            expect(files.first).to_have_attribute("data-file", "out/part4.md")
            assert page.evaluate("document.activeElement.dataset.file") == focused

            page.evaluate("ev('final_result', {content: 'Done.', steps: 2})")
            page.wait_for_timeout(500)
            expect(files).to_have_count(8)
            assert [head.split("\n")[0] for head in listed.locator("h3").all_inner_texts()] == ["Files 8", "Pages read 1"]

            # A file opens in the side panel, which takes the place of this one.
            page.evaluate("() => { if (window.Preview) Preview.openToolPath = () => setRightPanelVisible(true); }")
            files.first.click()
            expect(page.locator("#rightPanel")).to_be_visible()
            expect(page.locator("#activityPanel")).to_be_hidden()
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
