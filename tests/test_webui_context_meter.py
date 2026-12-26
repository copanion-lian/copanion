"""Browser checks for the context ring in the composer and its panel."""

from __future__ import annotations

from playwright.sync_api import expect, sync_playwright

from tests.test_webui_run_states import _open, _serve

_EVENT = {
    "type": "context_usage", "model": "gpt-6.1-sol", "used": 46200, "window": 128000,
    "window_source": "assumed", "compact_at": 108800, "compact_auto": 108800,
    "compact_pick": None, "compact_max": 108800,
    "parts": [
        {"id": "system_prompt", "tokens": 11200}, {"id": "tools", "tokens": 21800},
        {"id": "mcp_tools", "tokens": 0}, {"id": "skills", "tokens": 7900},
        {"id": "memory", "tokens": 60}, {"id": "messages", "tokens": 5240},
    ],
}


def _show(page, **changes):
    page.evaluate("event => handleWebSocketMessage(event)", {**_EVENT, **changes})


def test_ring_opens_a_panel_with_the_parts():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, page = _open(playwright, server)
            ring, panel = page.locator("#contextBtn"), page.locator("#contextPanel")
            expect(ring).to_be_hidden()

            _show(page)
            expect(ring).to_have_attribute("aria-label", "Context: 36% used")
            ring.click()
            expect(panel).to_be_visible()
            text = panel.inner_text()
            for expected in ("36% used", "46.2K / 128K", "108.8K", "Built-in tools", "21.8K", "17.0%", "<0.1%",
                             "Free space", "81.8K", "gpt-6.1-sol is not known"):
                assert expected in text, expected
            assert "MCP tools" not in text      # nothing in it, no row

            # It follows the run while open, and stays inside any window.
            _show(page, used=120000)
            assert "94% used" in panel.inner_text()
            assert "is-near" in ring.get_attribute("class")
            for width, height in ((1280, 720), (390, 700), (1000, 420)):
                page.set_viewport_size({"width": width, "height": height})
                page.wait_for_timeout(100)
                box = panel.bounding_box()
                assert box["x"] >= 0 and box["x"] + box["width"] <= width, (width, box)
                assert box["y"] >= 0 and box["y"] + box["height"] <= height, (height, box)

            page.keyboard.press("Escape")
            expect(panel).to_be_hidden()
            ring.click()
            expect(panel).to_be_visible()
            ring.click()                        # a second press closes it
            expect(panel).to_be_hidden()
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_usage_belongs_to_its_conversation():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, page = _open(playwright, server)
            ring = page.locator("#contextBtn")
            page.locator("#messageInput").fill("First question")
            page.locator("#messageInput").press("Enter")
            _show(page)
            _show(page, used=99000, session_id="another-session")
            page.evaluate("handleWebSocketMessage({type: 'final_result', content: 'Done.', success: true})")
            expect(ring).to_have_attribute("aria-label", "Context: 36% used")

            page.locator(".new-chat-btn").click()
            expect(ring).to_be_hidden()
            page.locator("#historyList .history-item").first.click()
            expect(ring).to_have_attribute("aria-label", "Context: 36% used")
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_limits_are_set_in_the_panel_and_sent_with_the_message():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, page = _open(playwright, server)
            compact = page.locator("#contextPanel [data-setting=compact]")
            window = page.locator("#contextPanel [data-setting=window]")

            def payload(model="gpt-6.1-sol"):
                return page.evaluate("model => ContextMeter.payload(model)", model)

            _show(page)
            page.locator("#contextBtn").click()
            assert payload() == {}
            assert compact.locator("option").all_inner_texts() == ["Auto (108.8K)", "80K", "100K"]

            # A larger window makes room for later points.
            window.select_option(label="400K")
            assert compact.locator("option").last.inner_text() == "300K"
            compact.select_option(label="200K")
            assert payload() == {"context_window": 400000, "compact_at": 200000}
            assert payload("another-model") == {"compact_at": 200000}
            assert "applies from your next message" in page.locator("#contextPanel").inner_text()

            # Kept after a reload; the next call uses it.
            page.reload()
            in_use = {"window": 400000, "window_source": "chosen", "compact_at": 200000,
                      "compact_auto": 320000, "compact_pick": 200000, "compact_max": 340000}
            _show(page, **in_use)
            page.locator("#contextBtn").click()
            assert (compact.input_value(), window.input_value()) == ("200000", "400000")
            assert "next message" not in page.locator("#contextPanel").inner_text()

            # Known size: nothing to set. A point without room shows as automatic.
            _show(page, window_source="known")
            expect(window).to_have_count(0)
            expect(compact).to_have_value("")
            assert "next message" not in page.locator("#contextPanel").inner_text()

            _show(page, **in_use)
            compact.select_option("")
            window.select_option("")
            assert payload() == {}
            assert page.evaluate("Object.keys(localStorage).filter(key => /compactAt|contextWindows/.test(key))") == []
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
