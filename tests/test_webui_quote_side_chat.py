"""Browser checks for quoting a passage and for the side chat."""

from __future__ import annotations

from playwright.sync_api import expect

from tests.test_webui_message_edit import _edit, _exchange, _page, _turns

ANSWER = "#messagesContainer .message.assistant > .message-content"
QUOTES = "\n\nQuote 1:\n> Answer to First\n\nQuote 3:\n> First"
# What markdown.js does when its library arrives after the message was shown.
REDRAW = f"(e => {{ e.innerHTML = `<p>${{e.textContent.replace('to', '<b>to</b>')}}</p>`; }})(document.querySelector('{ANSWER}'));"


def _select(page, selector, label, meanwhile=""):
    """Select an element's text and pick from the menu beside it."""
    page.evaluate("""selector => {
        const element = document.querySelector(selector);
        document.activeElement.blur();
        getSelection().selectAllChildren(element);
        element.dispatchEvent(new PointerEvent('pointerup', {bubbles: true}));
    }""", selector)
    page.locator(".quote-menu button", has_text=label).evaluate(f"button => {{ {meanwhile} button.click(); }}")


def test_quotes_are_numbered_sent_as_text_and_survive_an_edit():
    with _page() as page:
        _exchange(page, "First", 1)
        _select(page, ANSWER, "Quote")
        _select(page, ANSWER, "Quote", meanwhile=REDRAW)
        _select(page, ".message.user > .message-content", "Quote")
        marks, pill = page.locator("#messagesContainer .quote-mark"), page.locator("#quotePill")
        expect(marks).to_have_count(3)
        page.get_by_role("button", name="Remove quote 2").click()
        expect(pill).to_have_text("Quotes 1, 3")        # the text may mention them already
        page.evaluate(REDRAW)
        expect(page.locator(f"{ANSWER} .quote-mark")).to_have_attribute("data-n", "1")
        assert page.locator(ANSWER).evaluate("e => e.textContent") == "Answer to First"
        assert page.evaluate("[...CSS.highlights.get('quote')].map(String).sort()") == ["Answer to First", "First"]

        _exchange(page, "What about quote 1?", 3)
        sent = page.evaluate("window.__sent.at(-1).task")
        assert sent == "What about quote 1?" + QUOTES
        expect(marks).to_have_count(0)
        expect(pill).to_be_hidden()
        page.evaluate("loadConversation(state.currentConversationId)")
        assert page.locator(".sent-quote").all_inner_texts() == ["Quote 1\nAnswer to First", "Quote 3\nFirst"]

        _turns(page, (1, sent))
        editor = _edit(page, 1).locator("textarea")
        expect(editor).to_have_value("What about quote 1?")
        editor.fill("And now?")
        editor.press("Enter")
        assert page.evaluate("window.__sent.at(-1).task") == "And now?" + QUOTES


def test_side_chat_keeps_to_itself():
    with _page() as page:
        asked = []

        def answer(route):
            asked.append(route.request.post_data_json)
            if len(asked) == 3:
                route.fulfill(status=502, json={"detail": "too long"})
            else:
                route.fulfill(json={"answer": f"Side answer {len(asked)}"})

        def ask(text):
            box.fill(text)
            box.press("Enter")

        page.route("**/side-chat", answer)
        box, thread = page.locator("#sideChatInput"), page.locator("#sideChatThread")
        messages = thread.locator(".message")
        _exchange(page, "First", 1)
        page.evaluate("state.isStreaming = true")               # a task may be running
        _select(page, ANSWER, "Ask in side chat")
        ask("Why?")
        expect(thread).to_contain_text("Side answer 1")
        ask("And then?")
        expect(thread).to_contain_text("Side answer 2")
        assert asked[0]["question"] == "Why?\n\nQuote 1:\n> Answer to First"
        assert [message["content"] for message in asked[1]["earlier"]] == [asked[0]["question"], "Side answer 1"]
        assert page.evaluate("[state.messages.length, window.__sent.length]") == [2, 1]
        ask("Once more")
        expect(box).to_have_value("Once more")                  # it failed: back in the box, and not kept
        expect(messages).to_have_count(4)

        thread.locator(".side-chat-add").last.click()
        expect(page.locator("#quotePill")).to_have_text("Quote 1")
        assert page.evaluate("quoteTray.list()[0].text") == "Side answer 2"

        # One panel at a time, and one side chat for each conversation.
        page.locator("#toggleActivityBtn").click()
        expect(page.locator("#sideChatPanel")).to_be_hidden()
        page.keyboard.press("Control+;")
        expect(page.locator("#activityPanel")).to_be_hidden()
        conversation = page.evaluate("state.currentConversationId")
        page.evaluate("clearConversation()")
        expect(messages).to_have_count(0)
        page.evaluate("id => loadConversation(id)", conversation)
        expect(messages).to_have_count(4)
        page.locator("#clearSideChatBtn").click()
        expect(messages).to_have_count(0)
