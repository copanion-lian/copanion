"""Browser checks for quoting a passage."""

from __future__ import annotations

from playwright.sync_api import expect

from tests.test_webui_message_edit import _edit, _event, _exchange, _page, _turns

QUOTED = "What about quote 1 and quote 2?\n\nQuote 1:\n> Answer to First\n\nQuote 3:\n> First"


# What markdown.js does when its library arrives after the message was shown.
REDRAW = "s => { const e = document.querySelector(s); e.innerHTML = `<p>${e.textContent.replace('to', '<b>to</b>')}</p>`; }"


def _select(page, selector, label, redraw=False):
    """Select an element's text and pick from the menu beside it."""
    page.evaluate("""selector => {
        const range = document.createRange();
        range.selectNodeContents(document.querySelector(selector));
        getSelection().removeAllRanges();
        getSelection().addRange(range);
        document.activeElement.blur();
        document.querySelector(selector).dispatchEvent(new PointerEvent('pointerup', {bubbles: true}));
    }""", selector)
    button = page.locator(".quote-menu button", has_text=label)
    if redraw:      # the selection goes with the old text, and the menu a moment later
        button.evaluate(f"(button, s) => {{ ({REDRAW})(s); button.click(); }}", selector)
    else:
        button.click()


def test_quotes_are_numbered_sent_as_text_and_survive_an_edit():
    with _page() as page:
        _exchange(page, "First", 1)
        answer, own = "#messagesContainer .message.assistant > .message-content", ".message.user > .message-content"
        _select(page, answer, "Quote")
        _select(page, answer, "Quote", redraw=True)
        _select(page, own, "Quote")
        # Marked where they stand; the message box only names them.
        marks, pill = page.locator("#messagesContainer .quote-mark"), page.locator("#quotePill")
        expect(marks).to_have_count(3)
        expect(page.locator(f"{answer} .quote-mark")).to_have_count(2)
        page.evaluate("state.uploadedFiles = [{name: 'notes.md', size: 1200}]; renderUploadedFiles()")
        for chip in (pill, page.locator("#filesSummaryBar")):       # above the text it goes with
            assert chip.bounding_box()["y"] + chip.bounding_box()["height"] <= page.locator("#messageInput").bounding_box()["y"]
        page.get_by_role("button", name="Remove quote 2").click()
        # The others keep their numbers: the text may mention them already.
        expect(pill).to_have_text("Quotes 1, 3")

        # A message that is drawn again gets its mark back.
        page.evaluate(REDRAW, answer)
        expect(page.locator(f"{answer} .quote-mark")).to_have_attribute("data-n", "1")
        assert page.locator(answer).evaluate("e => e.textContent") == "Answer to First"
        assert page.evaluate("[...CSS.highlights.get('quote')].map(String).sort()") == ["Answer to First", "First"]

        page.locator("#messageInput").fill("What about quote 1 and quote 2?")
        page.locator("#messageInput").press("Enter")
        assert page.evaluate("window.__sent.at(-1).task") == QUOTED
        expect(marks).to_have_count(0)
        expect(pill).to_be_hidden()
        assert page.evaluate("CSS.highlights.get('quote').size") == 0
        _event(page, type="task_started", task=QUOTED, seq=3)
        _event(page, type="final_result", content="Done", success=True, seq=4)
        assert page.evaluate("state.messages.length") == 4      # its echo is recognized
        assert page.locator(".sent-quote").all_inner_texts() == ["Quote 1\nAnswer to First", "Quote 3\nFirst"]

        page.evaluate("loadConversation(state.currentConversationId)")
        expect(page.locator(".sent-quote")).to_have_count(2)

        _turns(page, (1, QUOTED))
        bubble = _edit(page, 1)
        expect(bubble.locator("textarea")).to_have_value("What about quote 1 and quote 2?")
        bubble.locator("textarea").fill("And now?")
        bubble.locator("textarea").press("Enter")
        assert page.evaluate("window.__sent.at(-1).task") == QUOTED.replace("What about quote 1 and quote 2?", "And now?")
