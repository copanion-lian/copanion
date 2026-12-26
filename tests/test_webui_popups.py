"""Browser checks for the popups laid over the page: what Escape closes, and
where keyboard focus goes when one opens and closes."""

from __future__ import annotations

from playwright.sync_api import sync_playwright

from tests.test_webui_run_states import _open, _serve

_STATE = """() => {
    const picture = document.getElementById('imageModal');
    const active = document.activeElement;
    return {
        token: document.getElementById('tokenModalOverlay').classList.contains('active'),
        picture: !!picture && getComputedStyle(picture).display !== 'none',
        drawer: !document.getElementById('filesDrawer').hidden,
        focus: active ? (active.id || active.className || active.tagName) : null,
        inToken: !!(active && active.closest('.token-modal')),
        inPicture: !!(active && active.closest('#imageModal')),
    };
}"""

_PICTURE = (
    "data:image/svg+xml;utf8,"
    "%3Csvg xmlns='http://www.w3.org/2000/svg' width='300' height='200'%3E"
    "%3Crect width='300' height='200' fill='%23789'/%3E%3C/svg%3E"
)

# The page under test has no server: the dialog gets its figures from here.
_USAGE = '{"daily": [], "total": {"input_tokens": 0, "output_tokens": 0, "request_count": 0}}'


def _page(playwright, server):
    browser, page = _open(playwright, server)
    page.route("**/token-usage*", lambda route: route.fulfill(status=200, content_type="application/json", body=_USAGE))
    page.evaluate("hideDisconnectedBanner()")
    return browser, page


def _state(page):
    page.wait_for_timeout(100)
    return page.evaluate(_STATE)


def test_token_usage_dialog_takes_focus_keeps_it_and_gives_it_back():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, page = _page(playwright, server)
            page.focus("#tokenUsageBtn")
            page.keyboard.press("Enter")
            opened = _state(page)
            assert opened["token"] and opened["inToken"], opened

            # Tab goes round the dialog's own controls, both ways.
            seen = []
            for key in ("Tab", "Tab", "Tab", "Tab", "Shift+Tab", "Shift+Tab", "Shift+Tab"):
                page.keyboard.press(key)
                found = _state(page)
                assert found["inToken"], (key, found)
                seen.append(found["focus"])
            assert seen == [
                "tokenDaysSelect", "token-modal-close", "tokenDaysSelect", "token-modal-close",
                "tokenDaysSelect", "token-modal-close", "tokenDaysSelect",
            ], seen

            # Focus sent to the page behind comes back.
            page.evaluate("document.getElementById('messageInput').focus()")
            assert _state(page)["inToken"]

            page.keyboard.press("Escape")
            closed = _state(page)
            assert not closed["token"] and closed["focus"] == "tokenUsageBtn", closed

            # The close button and a click outside give focus back as well.
            for how, close in (
                ("close button", lambda: page.click(".token-modal-close")),
                ("click outside", lambda: page.mouse.click(20, 20)),
            ):
                page.focus("#tokenUsageBtn")
                page.keyboard.press("Enter")
                assert _state(page)["token"]
                close()
                closed = _state(page)
                assert not closed["token"] and closed["focus"] == "tokenUsageBtn", (how, closed)
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_enlarged_picture_closes_on_escape_and_its_close_control_is_a_button():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, page = _page(playwright, server)
            page.evaluate("content => handleHumanResponse({content})", "A reply with a picture.")
            page.evaluate(
                """source => {
                    const picture = document.createElement('img');
                    picture.className = 'chat-image';
                    picture.id = 'probePicture';
                    picture.alt = 'probe';
                    picture.src = source;
                    [...document.querySelectorAll('.message.assistant .message-content')].pop().appendChild(picture);
                }""",
                _PICTURE,
            )
            page.click("#probePicture")
            opened = _state(page)
            assert opened["picture"] and opened["focus"] == "image-modal-close", opened
            close = page.evaluate(
                """() => {
                    const control = document.querySelector('#imageModal .image-modal-close');
                    return {tag: control.tagName, type: control.type, name: control.getAttribute('aria-label')};
                }"""
            )
            assert close == {"tag": "BUTTON", "type": "button", "name": "Close picture"}, close

            # Its one control keeps focus.
            for key in ("Tab", "Shift+Tab"):
                page.keyboard.press(key)
                assert _state(page)["inPicture"], key
            page.keyboard.press("Escape")
            closed = _state(page)
            assert not closed["picture"] and not closed["inPicture"], closed

            # Opened while a control has focus, it gives focus back to it.
            page.focus("#messageInput")
            page.evaluate("openImageModal(document.getElementById('probePicture').src)")
            assert _state(page)["inPicture"]
            page.keyboard.press("Enter")   # the close button, from the keyboard
            closed = _state(page)
            assert not closed["picture"] and closed["focus"] == "messageInput", closed
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_escape_closes_one_popup_at_a_time_from_the_top():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, page = _page(playwright, server)
            page.evaluate(
                """() => {
                    state.uploadedFiles = [{name: 'notes.txt', size: 3, path: '/mock/notes.txt'}];
                    renderUploadedFiles();
                }"""
            )
            page.click("#toggleFilesDrawerBtn")
            page.evaluate("openTokenUsage()")
            page.evaluate("source => openImageModal(source)", _PICTURE)
            found = _state(page)
            assert found["drawer"] and found["token"] and found["picture"], found

            def still_open():
                found = _state(page)
                return [name for name in ("picture", "token", "drawer") if found[name]]

            page.keyboard.press("Escape")
            assert still_open() == ["token", "drawer"]
            page.keyboard.press("Escape")
            assert still_open() == ["drawer"]
            page.keyboard.press("Escape")
            assert still_open() == []

            # With nothing open Escape leaves the page as it is, typed text included.
            page.locator("#messageInput").fill("a draft")
            page.keyboard.press("Escape")
            assert still_open() == []
            assert page.locator("#messageInput").input_value() == "a draft"

            # The delete confirmation is a dialog of its own: Escape closes it
            # and not the popup underneath.
            page.evaluate("openTokenUsage()")
            page.evaluate("void confirmSessionDeletion({title: 'A conversation', sessionId: 'none'})")
            page.wait_for_selector("#deleteSessionDialog[open]")
            page.keyboard.press("Escape")
            page.wait_for_selector("#deleteSessionDialog", state="detached")
            assert still_open() == ["token"]
            page.keyboard.press("Escape")
            assert still_open() == []
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
