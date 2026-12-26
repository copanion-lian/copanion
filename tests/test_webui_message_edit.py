"""Browser checks for editing a sent message and for renaming a conversation."""

from __future__ import annotations

from contextlib import contextmanager

from playwright.sync_api import expect, sync_playwright

from tests.test_webui_run_states import _open, _serve


@contextmanager
def _page():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, page = _open(playwright, server)
            yield page
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _event(page, **event):
    page.evaluate("event => handleWebSocketMessage(event)", event)


def _exchange(page, text, seq):
    page.locator("#messageInput").fill(text)
    page.locator("#messageInput").press("Enter")
    _event(page, type="task_started", task=text, seq=seq)
    _event(page, type="final_result", content=f"Answer to {text}", success=True, seq=seq + 1)


def _turns(page, *texts):
    """What the server says it can go back to: these messages of the thread."""
    page.route("**/turns", lambda route: route.fulfill(json={"turns": [
        {"id": f"turn-{i}", "text": text, "sent_at": page.evaluate(
            "i => Date.parse(state.messages.filter(m => m.role === 'user')[i].timestamp) / 1000 + 0.01", i)}
        for i, text in texts]}))


def _bubbles(page):
    return page.locator(".message.user > .message-content").all_inner_texts()


def _edit(page, index):
    bubble = page.locator(".message.user").nth(index)
    bubble.hover()
    bubble.locator(".msg-edit-btn").click()
    return bubble


def test_editing_a_message_goes_back_to_it():
    with _page() as page:
        for i, text in enumerate(["First", "Same", "Same"]):
            _exchange(page, text, i * 2 + 1)
            page.wait_for_timeout(30)
        _turns(page, (0, "First"), (1, "Same"), (2, "Same"))

        # Leaving the editor changes nothing.
        editor = _edit(page, 1).locator("textarea")
        expect(editor).to_have_value("Same")
        editor.press("Escape")
        expect(page.locator(".message-editor")).to_have_count(0)
        assert _bubbles(page) == ["First", "Same", "Same"]

        editor = _edit(page, 1).locator("textarea")
        editor.fill("Changed")
        editor.press("Enter")
        sent = page.evaluate("window.__sent.at(-1)")
        assert (sent["task"], sent["rewind_to"]) == ("Changed", "turn-1")

        # Refused: the text stays, and so does the thread.
        _event(page, type="rewind_refused", message="Stop the running task first.")
        expect(editor).to_be_enabled()
        expect(editor).to_have_value("Changed")
        assert len(page.evaluate("state.messages")) == 6

        editor.press("Enter")
        _event(page, type="task_started", task="Changed", seq=7,
               rewound={"text": "Same", "sent_at": page.evaluate("Date.parse(state.messages[2].timestamp) / 1000")})
        assert _bubbles(page) == ["First", "Changed"]
        assert page.evaluate("state.isStreaming") is True
        _event(page, type="final_result", content="New answer", success=True, seq=8)
        saved = page.evaluate("readConversationHistory()[0].messages.map(m => m.content)")
        assert saved == ["First", "Answer to First", "Changed", "New answer"]


def test_the_same_text_sent_twice_is_told_apart():
    with _page() as page:
        for i, text in enumerate(["continue", "Other", "continue"]):
            page.locator("#messageInput").fill(text)
            page.locator("#messageInput").press("Enter")
            _event(page, type="task_started", task=text, seq=i * 2 + 1, turn_id=f"id-{i}")
            _event(page, type="final_result", content=f"Answer {i}", success=True, seq=i * 2 + 2)
        # The last one was stopped before it reached the context.
        page.route("**/turns", lambda route: route.fulfill(json={"turns": [
            {"id": f"id-{i}", "text": text, "sent_at": 1} for i, text in enumerate(["continue", "Other"])]}))
        _edit(page, 2)
        expect(page.get_by_text("no longer in Copanion")).to_be_visible()
        expect(page.locator(".message-editor")).to_have_count(0)
        _edit(page, 0).locator("textarea").press("Enter")
        assert page.evaluate("window.__sent.at(-1).rewind_to") == "id-0"

        # Saved before messages had names, and one of the two is gone.
        page.evaluate("state.messages.forEach(message => delete message.turnId)")
        page.evaluate("MessageEdit.release()")
        page.locator(".message-editor [data-action=cancel]").click()
        for index in (0, 2):
            _edit(page, index)
            expect(page.locator(".message-editor")).to_have_count(0)
        # Another page is told by the message's own time.
        at = page.evaluate("state.messages[4].timestamp")
        _event(page, type="task_started", task="continue", seq=9, turn_id="id-9",
               rewound={"id": "id-2", "text": "continue", "sent_at": 1, "message_at": at})
        assert _bubbles(page) == ["continue", "Other", "continue"]
        assert page.evaluate("state.messages.at(-1).turnId") == "id-9"


def test_another_page_cuts_its_thread_at_the_same_message():
    with _page() as page:
        _exchange(page, "First", 1)
        _exchange(page, "Second", 3)
        at = page.evaluate("Date.parse(state.messages[2].timestamp) / 1000")
        # Sent again unchanged, from elsewhere.
        _event(page, type="task_started", task="Second", seq=5, rewound={"text": "Second", "sent_at": at})
        assert page.evaluate("state.messages.map(m => m.content)") == ["First", "Answer to First", "Second"]
        assert _bubbles(page) == ["First", "Second"]
        # Replayed after a reconnect: it has been done.
        _event(page, type="task_started", task="Second", seq=5, replayed=True,
               rewound={"text": "Second", "sent_at": at})
        assert _bubbles(page) == ["First", "Second"]


def test_edit_is_offered_only_where_it_can_work():
    with _page() as page:
        _exchange(page, "First", 1)
        page.locator("#messageInput").fill("Second")
        page.locator("#messageInput").press("Enter")
        _event(page, type="task_started", task="Second", seq=3)
        page.locator("#messageInput").fill("Be brief")
        page.locator("#messageInput").press("Enter")
        assert page.locator(".message.user").nth(2).locator(".msg-edit-btn").count() == 0

        _edit(page, 0)      # a task is running
        expect(page.locator(".message-editor")).to_have_count(0)
        _event(page, type="final_result", content="Done", success=True, seq=4)

        _turns(page, (1, "Second"))
        _edit(page, 0)      # summarized since
        expect(page.get_by_text("no longer in Copanion")).to_be_visible()
        expect(page.locator(".message-editor")).to_have_count(0)


def test_a_conversation_keeps_the_name_it_was_given():
    with _page() as page:
        _exchange(page, "First question", 1)
        title = page.locator(".history-item-title")

        def rename(name, key="Enter"):
            page.locator(".history-item").hover()
            page.locator(".history-item-more").click()
            page.locator("#historyMenu [data-action=rename]").click()
            field = page.locator(".history-item-input")
            field.fill(name)
            field.press(key)
            expect(field).to_have_count(0)

        rename("Dropped", key="Escape")
        expect(title).to_have_text("First question")
        rename("My <b>notes</b>")
        expect(title).to_have_text("My <b>notes</b>")
        expect(page.locator("#chatTitle")).to_have_text("My <b>notes</b>")

        _exchange(page, "Second question", 3)       # saved again
        page.evaluate("loadConversationHistory(); renderHistoryList()")
        expect(title).to_have_text("My <b>notes</b>")

        rename("")
        expect(title).to_have_text("First question")

        # A click elsewhere in the list ends the edit and still counts.
        page.evaluate("clearConversation()")
        _exchange(page, "Another", 1)
        page.locator(".history-item", has_text="Another").hover()
        page.locator(".history-item", has_text="Another").locator(".history-item-more").click()
        page.locator("#historyMenu [data-action=rename]").click()
        page.locator(".history-item-input").fill("Renamed")
        page.locator(".history-item", has_text="First question").click()
        expect(page.locator("#chatTitle")).to_have_text("First question")
        expect(page.locator(".history-item", has_text="Renamed")).to_have_count(1)
