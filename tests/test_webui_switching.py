"""Browser checks for answers that arrive after the user has moved on to
another file or conversation: they must not land on the one now in front."""

from __future__ import annotations

from playwright.sync_api import expect, sync_playwright

from tests.test_webui_activity import _answer
from tests.test_webui_files_panel import (
    _CONVERSATIONS, WORKSPACE, _open, _open_file, _serve, _show_workspace, _stop,
)

_FRONT = """() => ({
    file: state.canvasViewerFile, mode: state.editorMode, raw: state.canvasViewerRaw,
    editor: document.getElementById('editorFallback')?.value ?? null,
})"""


def test_the_editor_does_not_open_on_a_file_picked_while_it_loads():
    server, thread = _serve({f"{WORKSPACE}/small.txt": "small\n", f"{WORKSPACE}/big.txt": "the big one\n"})
    try:
        with sync_playwright() as playwright:
            browser, page, errors = _open(playwright, server)
            page.evaluate("""() => {
                loadCodeMirror = () => new Promise((_, fail) => { window.finish = () => { fail(Error('offline')); }; });
            }""")
            _show_workspace(page)
            _open_file(page, "small.txt")
            page.wait_for_function("state.canvasViewerRaw === 'small\\n'")
            page.click("#editorToggleBtn")
            _open_file(page, "big.txt")
            page.wait_for_function("state.canvasViewerRaw === 'the big one\\n'")
            page.evaluate("window.finish()")
            page.wait_for_timeout(100)
            front = page.evaluate(_FRONT)
            assert (front["file"], front["mode"], front["editor"]) == (f"{WORKSPACE}/big.txt", "view", None)
            expect(page.locator("#viewerContent")).to_contain_text("the big one")

            # Asked for again on the file in front, it opens there.
            page.click("#editorToggleBtn")
            page.evaluate("window.finish()")
            page.wait_for_selector("#editorFallback")
            assert page.evaluate(_FRONT)["editor"] == "the big one\n"
            assert errors == []
            browser.close()
    finally:
        _stop(server, thread)


def test_a_save_that_ends_after_a_switch_leaves_the_other_file_alone():
    server, thread = _serve({f"{WORKSPACE}/a.txt": "text of a\n", f"{WORKSPACE}/b.txt": "text of b\n"})
    try:
        with sync_playwright() as playwright:
            browser, page, errors = _open(playwright, server)
            page.route("https://esm.sh/**", lambda route: route.abort())
            page.on("dialog", lambda dialog: dialog.accept())
            held = []
            page.route("**/workspace/save", lambda route: held.append(route))
            _show_workspace(page)
            _open_file(page, "a.txt")
            page.wait_for_function("state.canvasViewerRaw === 'text of a\\n'")
            page.click("#editorToggleBtn")
            page.fill("#editorFallback", "new text of a\n")
            page.click("#editorSaveBtn")
            _open_file(page, "b.txt")
            page.wait_for_function("state.canvasViewerRaw === 'text of b\\n'")
            held[0].continue_()
            expect(page.get_by_text("File saved")).to_be_visible()

            assert server.files[f"{WORKSPACE}/a.txt"] == "new text of a\n"
            assert page.evaluate(_FRONT)["raw"] == "text of b\n"
            _open_file(page, "a.txt")
            page.wait_for_function("state.canvasViewerRaw === 'new text of a\\n'")
            assert errors == []
            browser.close()
    finally:
        _stop(server, thread)


def test_open_files_come_back_to_a_conversation_without_a_folder():
    server, thread = _serve({"notes.txt": "hello\n"})
    try:
        with sync_playwright() as playwright:
            browser, page, errors = _open(playwright, server)
            page.evaluate(_CONVERSATIONS)
            page.evaluate("Preview.open('notes.txt')")
            page.wait_for_function("Preview.activePath() === 'notes.txt'")
            page.locator("#historyList .history-item", has_text="second conversation").click()
            page.wait_for_function("Preview.activePath() === null")
            page.locator("#historyList .history-item", has_text="first conversation").click()
            page.wait_for_function("Preview.activePath() === 'notes.txt'")
            assert errors == []
            browser.close()
    finally:
        _stop(server, thread)


def test_what_belongs_to_the_conversation_left_stays_there():
    server, thread = _serve({})
    try:
        with sync_playwright() as playwright:
            browser, page, errors = _open(playwright, server)
            _answer(page, [])
            page.locator("#toggleActivityBtn").click()
            listed = page.locator("#activityList")

            # The late answer to a subscription, with that run's plan.
            subscribed = """session => handleWebSocketMessage({type: 'subscribed', session_id: session, active: true,
                replay_count: 0, status_snapshot: {plan: {steps: [{description: 'Count the rows', status: 'running'}]}}})"""
            page.evaluate(subscribed, "another-session")
            assert page.evaluate("state.isStreaming") is False
            expect(listed).not_to_contain_text("Count the rows")
            page.evaluate(subscribed, "files-panel-session")
            expect(listed).to_contain_text("Count the rows")

            # A run started from another tab begins without the old plan.
            page.evaluate("followRunStartedElsewhere()")
            expect(listed).not_to_contain_text("Count the rows")

            # A message that waits for the connection is not sent elsewhere.
            page.evaluate("""() => {
                state.isStreaming = false;
                state.ws.readyState = WebSocket.CLOSED;
                document.getElementById('messageInput').value = 'for the first one';
                sendMessage();
                state.sessionId = 'another-session';
                state.ws.readyState = WebSocket.OPEN;
            }""")
            expect(page.get_by_text("Your last message was not sent")).to_be_visible()
            assert not page.evaluate("window.__sent.some(sent => sent.task)")
            assert errors == []
            browser.close()
    finally:
        _stop(server, thread)


def test_a_burst_of_file_events_lists_the_folder_once_in_a_while():
    server, thread = _serve({f"{WORKSPACE}/a.txt": "a\n"})
    try:
        with sync_playwright() as playwright:
            browser, page, errors = _open(playwright, server)
            _show_workspace(page)
            page.wait_for_timeout(700)
            del server.requests[:]
            page.evaluate("""workspace => { for (let i = 0; i < 60; i++) handleFileChanged(
                {type: 'file_changed', by: 'agent', path: `${workspace}/f${i}.txt`}); }""", WORKSPACE)
            page.wait_for_timeout(1000)
            assert 1 <= server.requests.count(("files", WORKSPACE)) <= 2
            assert errors == []
            browser.close()
    finally:
        _stop(server, thread)
