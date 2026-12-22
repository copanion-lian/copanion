"""Browser checks for where the thread is scrolled to: a reader at the bottom
stays there whatever changes, a reader who moved up is left alone."""

from __future__ import annotations

from playwright.sync_api import sync_playwright

from tests.test_webui_run_states import _open, _serve

_GAP = """() => {
    const thread = document.getElementById('messagesContainer');
    return thread.scrollHeight - thread.scrollTop - thread.clientHeight;
}"""
_TOP = "document.getElementById('messagesContainer').scrollTop"
_FRAMES = "() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(() => done())))"


def _long_thread(page, replies=4):
    """Replies long enough for the thread to scroll, then a run in progress."""
    for number in range(replies):
        body = "\n\n".join(f"Paragraph {number}.{line} of a long reply." for line in range(14))
        page.evaluate("content => handleHumanResponse({content})", body)
    box = page.locator("#messageInput")
    box.fill("Summarise the report")
    box.press("Enter")
    page.wait_for_selector(".message.assistant.streaming")
    page.evaluate(_FRAMES)


def _work(page, number):
    """One note and one finished command, as a run reports them."""
    for event in (
        {"type": "thinking", "content": f"Step {number}: looking at the next part of the report.", "has_tool_calls": True},
        {"type": "tool_start", "tool_call_id": f"c{number}", "tool_name": "execute_command",
         "tool_input": {"command": f"echo step {number}"}},
        {"type": "tool_result", "tool_call_id": f"c{number}", "tool_name": "execute_command",
         "output": "\n".join(f"line {line}" for line in range(12)), "success": True},
    ):
        page.evaluate("event => handleWebSocketMessage(event)", event)


def test_reader_at_the_bottom_stays_there_whatever_changes():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, page = _open(playwright, server, 1280, 720)
            _long_thread(page)
            assert page.evaluate("document.getElementById('messagesContainer').scrollHeight") > 1500
            assert page.evaluate(_GAP) <= 2

            # Work reported by the run.
            for number in range(1, 4):
                _work(page, number)
                assert page.evaluate(_GAP) <= 2, number

            # Height that no event announces: a picture or a widget that
            # gets its size late.
            page.evaluate(
                """() => {
                    const late = document.createElement('div');
                    late.style.height = '180px';
                    document.querySelector('.message.assistant.streaming').appendChild(late);
                }"""
            )
            page.evaluate(_FRAMES)
            assert page.evaluate(_GAP) <= 2

            # The composer grows.
            box = page.locator("#messageInput")
            box.click()
            for line in range(10):
                page.keyboard.type(f"line {line}")
                page.keyboard.press("Shift+Enter")
            page.evaluate(_FRAMES)
            assert page.evaluate("document.getElementById('messageInput').offsetHeight") > 150
            assert page.evaluate(_GAP) <= 2
            box.fill("")
            page.evaluate(_FRAMES)
            assert page.evaluate(_GAP) <= 2

            # The panel opens and closes.
            for visible in (True, False):
                page.evaluate("visible => setRightPanelVisible(visible)", visible)
                page.wait_for_timeout(600)
                assert page.evaluate(_GAP) <= 2, visible

            # The window is resized.
            for width, height in ((1280, 500), (700, 800), (390, 700), (1280, 720)):
                page.set_viewport_size({"width": width, "height": height})
                page.wait_for_timeout(250)
                assert page.evaluate(_GAP) <= 2, (width, height)
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_reader_who_moved_up_is_left_alone_until_back_at_the_bottom():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, page = _open(playwright, server, 1000, 700)
            _long_thread(page)
            _work(page, 1)
            assert page.evaluate(_GAP) <= 2

            # A small move up is enough.
            bounds = page.locator("#messagesContainer").bounding_box()
            page.mouse.move(bounds["x"] + bounds["width"] / 2, bounds["y"] + bounds["height"] / 2)
            page.mouse.wheel(0, -40)
            page.wait_for_function(f"{_TOP} > 0 && ({_GAP})() >= 38")
            page.evaluate(_FRAMES)
            held = page.evaluate(_TOP)

            for number in range(2, 5):
                _work(page, number)
                page.evaluate(_FRAMES)
                assert page.evaluate(_TOP) == held, number
            page.evaluate("setRightPanelVisible(true)")
            page.wait_for_timeout(600)
            page.evaluate("setRightPanelVisible(false)")
            page.wait_for_timeout(600)
            assert abs(page.evaluate(_TOP) - held) <= 2
            assert page.evaluate(_GAP) > 100

            # Back at the bottom: followed again.
            page.mouse.wheel(0, 20000)
            page.wait_for_function(f"({_GAP})() <= 2")
            page.evaluate(_FRAMES)
            _work(page, 5)
            assert page.evaluate(_GAP) <= 2

            # Sending a message brings a reader who is elsewhere to the end.
            page.mouse.wheel(0, -300)
            page.wait_for_function(f"({_GAP})() >= 250")
            page.evaluate(_FRAMES)
            _work(page, 6)
            assert page.evaluate(_GAP) >= 250
            box = page.locator("#messageInput")
            box.fill("and keep it short")
            box.press("Enter")
            page.evaluate(_FRAMES)
            assert page.evaluate(_GAP) <= 2
            _work(page, 7)
            assert page.evaluate(_GAP) <= 2
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_opening_a_command_at_the_bottom_keeps_it_where_it_was_clicked():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, page = _open(playwright, server, 1280, 720)
            _long_thread(page)
            _work(page, 1)
            assert page.evaluate(_GAP) <= 2

            head = page.locator(".message.assistant.streaming .tl-group-head").last.element_handle()
            before = head.bounding_box()["y"]
            head.click()
            page.evaluate(_FRAMES)
            opened = page.locator(".message.assistant.streaming .tl-row[data-open='true'] .tl-row-detail")
            assert opened.count() == 1 and opened.bounding_box()["height"] > 100
            assert abs(head.bounding_box()["y"] - before) <= 1
            # The reader is now reading what they opened: more work does not
            # move it away.
            _work(page, 2)
            page.evaluate(_FRAMES)
            assert abs(head.bounding_box()["y"] - before) <= 1
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
