"""Conversation navigation regressions using real browser storage and tabs.

Only the HTTP/WebSocket backend is stubbed; no agent or model is started.
"""

import json
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
from playwright.sync_api import expect, sync_playwright


@pytest.fixture
def chat_app():
    frontend = Path(__file__).resolve().parents[1] / "frontend"
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=str(frontend))
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    app = SimpleNamespace(url=f"http://127.0.0.1:{server.server_port}", requests=[], tasks=[])

    def http(route):
        request = route.request
        parsed = urlparse(request.url)
        app.requests.append((request.method, parsed.path, parse_qs(parsed.query)))
        if parsed.netloc != urlparse(app.url).netloc:
            route.abort()
        elif parsed.path.startswith("/chat-static/"):
            route.continue_(url=app.url + parsed.path.removeprefix("/chat-static"))
        elif parsed.path == "/":
            route.continue_()
        else:
            route.fulfill(json={"files": [], "status": "healthy", "success": True})

    def websocket(ws):
        def receive(payload):
            data = json.loads(payload)
            if data.get("type") == "subscribe":
                ws.send(
                    json.dumps(
                        {
                            "type": "subscribed",
                            "session_id": data["session_id"],
                            "stream_id": "test-stream",
                            "active": False,
                        }
                    )
                )
            elif data.get("type") == "ping":
                ws.send('{"type":"pong"}')
            elif "task" in data:
                app.tasks.append(data)
                ws.send(
                    json.dumps(
                        {
                            "type": "final_result",
                            "session_id": data["session_id"],
                            "content": "Reply: " + data["task"],
                            "success": True,
                        }
                    )
                )

        ws.on_message(receive)

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            app.context = browser.new_context()
            app.context.route("**/*", http)
            app.context.route_web_socket("**/ws", websocket)
            yield app
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def open_chat(app):
    page = app.context.new_page()
    page.goto(app.url)
    expect(page.locator("#messageInput")).to_be_visible()
    return page


def send(page, text):
    page.locator("#messageInput").fill(text)
    page.locator("#messageInput").press("Enter")
    expect(page.get_by_text("Reply: " + text, exact=True)).to_be_visible()


def new_chat(page):
    page.get_by_role("button", name="New Chat", exact=True).click()


def select(page, title):
    page.locator(".history-item-title").filter(has_text=title).click()
    expect(page.locator(".history-item.active .history-item-title")).to_have_text(title)


def delete(page, title):
    item = page.locator(".history-item").filter(has=page.get_by_text(title, exact=True))
    item.hover()
    item.locator(".history-item-more").click()
    page.locator("#historyMenu [data-action=delete]").click()
    page.get_by_role("button", name="Delete permanently", exact=True).click()
    expect(page.get_by_role("dialog")).to_have_count(0)
    expect(page.locator(".history-item-title").filter(has_text=title)).to_have_count(0)


def seed_two_chats(app):
    page = open_chat(app)
    send(page, "Older conversation")
    new_chat(page)
    send(page, "Newer conversation")
    return page


def delay_storage_notifications(page):
    # Model a background tab whose storage event has not been dispatched yet.
    # Storage itself remains real and shared with the foreground tab.
    page.evaluate("""() => window.addEventListener('storage', event => {
        event.stopImmediatePropagation();
    }, {capture: true})""")


def test_deleted_active_conversation_stays_deleted(chat_app):
    page = open_chat(chat_app)
    send(page, "Delete this conversation")
    deleted_session = chat_app.tasks[-1]["session_id"]
    delete(page, "Delete this conversation")
    new_chat(page)
    page.reload()
    expect(page.locator(".history-item")).to_have_count(0)
    expect(page.locator("#messagesContainer .message")).to_have_count(0)
    send(page, "Fresh conversation")
    assert chat_app.tasks[-1]["session_id"] != deleted_session
    expect(page.locator(".history-item-title")).to_have_text(["Fresh conversation"])


def test_reload_restores_selection_and_continues_same_session(chat_app):
    page = seed_two_chats(chat_app)
    older_session = chat_app.tasks[0]["session_id"]
    select(page, "Older conversation")
    chat_app.requests.clear()
    page.reload()
    expect(page.locator(".history-item.active .history-item-title")).to_have_text(
        "Older conversation"
    )
    expect(page.get_by_text("Reply: Older conversation", exact=True)).to_be_visible()
    send(page, "Continue the older conversation")
    assert chat_app.tasks[-1]["session_id"] == older_session
    assert ("GET", "/files", {"session_id": [older_session]}) in chat_app.requests
    expect(page.locator(".history-item")).to_have_count(2)


def test_existing_local_storage_history_still_restores(chat_app):
    page = seed_two_chats(chat_app)
    # Older builds only stored the active session in localStorage.
    page.evaluate("sessionStorage.clear()")
    page.reload()
    expect(page.locator(".history-item-title")).to_have_text(
        ["Newer conversation", "Older conversation"]
    )
    expect(page.locator(".history-item.active .history-item-title")).to_have_text(
        "Newer conversation"
    )
    select(page, "Older conversation")
    page.reload()
    expect(page.locator(".history-item.active .history-item-title")).to_have_text(
        "Older conversation"
    )


def test_tabs_keep_independent_selections_including_empty_chat(chat_app):
    first = seed_two_chats(chat_app)
    second = open_chat(chat_app)
    select(first, "Older conversation")
    first.reload()
    second.reload()
    expect(first.locator(".history-item.active .history-item-title")).to_have_text(
        "Older conversation"
    )
    expect(second.locator(".history-item.active .history-item-title")).to_have_text(
        "Newer conversation"
    )
    new_chat(second)
    first.reload()
    second.reload()
    expect(first.locator(".history-item.active .history-item-title")).to_have_text(
        "Older conversation"
    )
    expect(second.locator(".history-item.active")).to_have_count(0)
    expect(second.locator("#messagesContainer .message")).to_have_count(0)


def test_new_chat_leaves_the_server_context_alone(chat_app):
    # Each conversation has its own session, and with it its own context on the
    # server. Asking the server to clear "the" context on New chat emptied the
    # one of the conversation being left.
    page = open_chat(chat_app)
    send(page, "First conversation")
    chat_app.requests.clear()
    new_chat(page)
    send(page, "Second conversation")
    select(page, "First conversation")
    send(page, "Back in the first one")
    assert not any(path == "/context/clear" for _, path, _ in chat_app.requests)
    first, second, again = (task["session_id"] for task in chat_app.tasks)
    assert first != second and again == first


def test_deletion_syncs_without_clearing_other_server_context(chat_app):
    first = seed_two_chats(chat_app)
    second = open_chat(chat_app)
    select(first, "Older conversation")
    chat_app.requests.clear()
    delete(first, "Newer conversation")
    expect(second.locator(".history-item-title")).to_have_text(["Older conversation"])
    expect(second.locator("#messagesContainer .message")).to_have_count(0)
    expect(second.locator(".history-item.active")).to_have_count(0)
    assert not any(path == "/context/clear" for _, path, _ in chat_app.requests)
    new_chat(second)
    first.reload()
    expect(first.locator(".history-item-title")).to_have_text(["Older conversation"])
    expect(first.locator(".history-item.active .history-item-title")).to_have_text(
        "Older conversation"
    )


@pytest.mark.parametrize("next_action", ["new_chat", "reload", "send"])
def test_delayed_storage_event_cannot_revive_deleted_session(chat_app, next_action):
    first = seed_two_chats(chat_app)
    second = open_chat(chat_app)
    deleted_session = chat_app.tasks[-1]["session_id"]
    delay_storage_notifications(second)
    select(first, "Older conversation")
    delete(first, "Newer conversation")
    if next_action == "new_chat":
        new_chat(second)
    elif next_action == "reload":
        second.reload()
    else:
        send(second, "Message after deletion")
        assert chat_app.tasks[-1]["session_id"] != deleted_session
    second.reload()
    first.reload()
    for page in [first, second]:
        expect(
            page.locator(".history-item-title").filter(has_text="Newer conversation")
        ).to_have_count(0)
        expect(page.get_by_text("Reply: Newer conversation", exact=True)).to_have_count(0)


def test_stale_tab_save_preserves_other_tabs_new_conversation(chat_app):
    first = open_chat(chat_app)
    send(first, "Original conversation")
    second = open_chat(chat_app)
    delay_storage_notifications(second)
    new_chat(first)
    send(first, "Another conversation")
    send(second, "Continue original")
    first.reload()
    expect(first.locator(".history-item-title")).to_have_text(
        ["Another conversation", "Original conversation"]
    )
    select(first, "Original conversation")
    expect(first.get_by_text("Reply: Continue original", exact=True)).to_be_visible()


def test_workspace_save_preserves_changes_from_another_tab(chat_app):
    first = seed_two_chats(chat_app)
    second = open_chat(chat_app)
    select(second, "Older conversation")
    delay_storage_notifications(second)
    delete(first, "Newer conversation")
    send(first, "Replacement conversation")
    # Workspace discovery is an asynchronous server event, independent of chat saves.
    second.evaluate("_persistWorkspacePathToConversation('sessions/older/workspaces/task')")
    first.reload()
    expect(first.locator(".history-item-title")).to_have_text(
        ["Replacement conversation", "Older conversation"]
    )
    saved = first.evaluate("JSON.parse(localStorage.getItem('conversationHistory'))")
    assert saved[1]["workspacePath"] == "sessions/older/workspaces/task"


def test_open_conversation_can_continue_after_history_limit_eviction(chat_app):
    first = open_chat(chat_app)
    send(first, "Keep working here")
    original_session = chat_app.tasks[-1]["session_id"]
    second = open_chat(chat_app)
    # Fill the shared history to its retention limit, as newer chats in another
    # tab would do. Eviction from this list is not a permanent server deletion.
    first.evaluate("""() => localStorage.setItem('conversationHistory', JSON.stringify(
        Array.from({length: 50}, (_, i) => ({
            id: `other-${i}`, sessionId: `other-session-${i}`, title: `Other ${i}`,
            messages: [], createdAt: new Date().toISOString()
        }))
    ))""")
    expect(second.locator(".history-item")).to_have_count(50)
    send(second, "Continue after history eviction")
    assert chat_app.tasks[-1]["session_id"] == original_session
    second.reload()
    expect(second.locator(".history-item")).to_have_count(50)
    expect(second.get_by_text("Reply: Continue after history eviction", exact=True)).to_be_visible()


def test_remote_noncurrent_deletion_preserves_active_chat_and_draft(chat_app):
    first = seed_two_chats(chat_app)
    second = open_chat(chat_app)
    second.locator("#messageInput").fill("Unsent draft")
    delete(first, "Older conversation")
    expect(second.locator(".history-item-title")).to_have_text(["Newer conversation"])
    expect(second.locator(".history-item.active .history-item-title")).to_have_text(
        "Newer conversation"
    )
    expect(second.get_by_text("Reply: Newer conversation", exact=True)).to_be_visible()
    expect(second.locator("#messageInput")).to_have_value("Unsent draft")


def test_confirmation_preserves_conversations_created_in_another_tab(chat_app):
    first = seed_two_chats(chat_app)
    second = open_chat(chat_app)
    delay_storage_notifications(first)
    item = first.locator(".history-item").filter(
        has=first.get_by_text("Older conversation", exact=True)
    )
    item.hover()
    item.locator(".history-item-more").click()
    first.locator("#historyMenu [data-action=delete]").click()
    expect(first.get_by_role("dialog")).to_be_visible()
    new_chat(second)
    send(second, "Created during confirmation")
    first.get_by_role("button", name="Delete permanently", exact=True).click()
    expect(first.get_by_role("dialog")).to_have_count(0)
    first.reload()
    expect(first.locator(".history-item-title")).to_have_text(
        ["Created during confirmation", "Newer conversation"]
    )
