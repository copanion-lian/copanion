"""Browser checks for the names shown when the pointer rests on a button."""

from __future__ import annotations

from playwright.sync_api import expect, sync_playwright

from tests.test_webui_run_states import _open, _serve


def test_buttons_show_their_name():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, page = _open(playwright, server, 1280, 720)
            tip = page.locator(".tooltip")

            # Every icon button in view has a name, shown whole in the window.
            buttons = page.evaluate("""() => {
                const bare = [...document.querySelectorAll('button, label[title], a.footer-btn')]
                    .filter(b => b.checkVisibility({visibilityProperty: true}) && (b.title || !b.innerText.trim()));
                bare.forEach((b, i) => b.dataset.n = i);
                return bare.map(b => b.title);
            }""")
            assert len(buttons) >= 6 and all(buttons), buttons
            for index, name in enumerate(buttons):
                button = page.locator(f'[data-n="{index}"]')
                if button.is_disabled():
                    continue
                button.hover()
                expect(tip).to_have_text(name)
                box = tip.bounding_box()
                assert box["x"] >= 0 and box["x"] + box["width"] <= 1280, name
                assert box["y"] >= 0 and box["y"] + box["height"] <= 720, name
                # The browser's own bubble must not come on top.
                assert button.get_attribute("title") is None

            panel = page.locator("#toggleStepsBtn")
            panel.hover()
            expect(tip).to_have_text("Show side panel")
            panel.click()
            expect(tip).to_be_hidden()
            page.mouse.move(600, 300)
            assert panel.get_attribute("title") == "Hide side panel"
            panel.hover()
            expect(tip).to_have_text("Hide side panel")

            page.mouse.move(600, 300)
            expect(tip).to_be_hidden()
            page.locator("#messageInput").focus()
            page.keyboard.press("Tab")
            expect(tip).to_be_visible()
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
