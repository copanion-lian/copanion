"""Browser checks for where things sit in the window: the panel beside or over
the chat column, and the pieces that float above the page."""

from __future__ import annotations

from playwright.sync_api import sync_playwright

from tests.test_webui_run_states import _open, _serve

_BOXES = """() => {
    const box = element => {
        const r = element.getBoundingClientRect();
        return {left: r.left, top: r.top, right: r.right, bottom: r.bottom, width: r.width, height: r.height};
    };
    const panel = document.getElementById('rightPanel');
    const close = panel.querySelector('[aria-label="Close panel"]');
    const closeBox = close.getBoundingClientRect();
    const hit = document.elementFromPoint(closeBox.left + closeBox.width / 2, closeBox.top + closeBox.height / 2);
    const sidebar = document.querySelector('.sidebar');
    return {
        panel: box(panel),
        chat: box(document.querySelector('.chat-main')),
        sidebar: getComputedStyle(sidebar).display === 'none' ? null : box(sidebar),
        closeReachable: !!hit && (hit === close || close.contains(hit)),
        sideways: document.documentElement.scrollWidth - innerWidth,
    };
}"""


def test_open_panel_leaves_the_chat_column_400px_or_covers_it():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, page = _open(playwright, server, 1400, 720)
            page.evaluate("setRightPanelVisible(true)")

            def boxes(width):
                page.set_viewport_size({"width": width, "height": 720})
                page.wait_for_timeout(400)
                found = page.evaluate(_BOXES)
                assert found["closeReachable"], width
                assert found["sideways"] <= 0, width
                return found

            # Side by side: the panel gives way before the chat column does.
            # Its usual width is 600 px or 44% of the window, whichever is less.
            for width, panel_width in ((1400, 600), (1280, 563), (1124, 472), (1100, 448), (1013, 361)):
                found = boxes(width)
                assert abs(found["panel"]["width"] - panel_width) <= 1, (width, found["panel"])
                assert found["chat"]["width"] >= 399.5, (width, found["chat"])
                assert abs(found["chat"]["right"] - found["panel"]["left"]) <= 1, width
                assert abs(found["panel"]["right"] - width) <= 1, width
                assert found["sidebar"]["width"] == 252, width

            # No room for both: the panel covers the chat column, which keeps
            # its full width underneath. The sidebar stays.
            for width in (1012, 940, 861):
                found = boxes(width)
                assert found["sidebar"]["width"] == 252, width
                assert abs(found["panel"]["left"] - 252) <= 1 and abs(found["panel"]["right"] - width) <= 1, (width, found["panel"])
                assert abs(found["chat"]["width"] - (width - 252)) <= 1, (width, found["chat"])
                assert found["panel"]["height"] == 720, width

            # Narrow windows: the panel takes the whole window, as before.
            for width in (860, 390):
                found = boxes(width)
                assert found["sidebar"] is None, width
                assert found["panel"]["left"] == 0 and abs(found["panel"]["right"] - width) <= 1, (width, found["panel"])

            # A width asked for from outside (a resize handle) is honoured
            # within the same limits.
            page.evaluate("document.getElementById('rightPanel').style.setProperty('--panel-width', '900px')")
            found = boxes(1280)
            assert abs(found["panel"]["width"] - (1280 - 252 - 400)) <= 1, found["panel"]
            assert found["chat"]["width"] >= 399.5
            page.evaluate("document.getElementById('rightPanel').style.setProperty('--panel-width', '380px')")
            assert abs(boxes(1280)["panel"]["width"] - 380) <= 1
            page.evaluate("document.getElementById('rightPanel').style.setProperty('--panel-width', '200px')")
            assert abs(boxes(1280)["panel"]["width"] - 360) <= 1

            # Closed, it takes no room at any width.
            page.evaluate("setRightPanelVisible(false)")
            for width in (1280, 1000, 600):
                page.set_viewport_size({"width": width, "height": 720})
                page.wait_for_timeout(400)
                assert page.evaluate("document.getElementById('rightPanel').getBoundingClientRect().width") == 0, width
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
