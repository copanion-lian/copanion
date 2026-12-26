"""Browser checks for the side panel: the file tabs.

The page is served from ``frontend/`` by a small server that also answers the
workspace routes from a dictionary of files, so no agent, model or network is
involved. The socket is replaced by a recorder, as in ``test_webui_run_states.py``.
"""

from __future__ import annotations

import json
import threading
from datetime import datetime
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from playwright.sync_api import expect, sync_playwright

WORKSPACE = "ws"
# When a file last changed unless a test says otherwise (``server.mtimes``),
# in seconds since the epoch.
LONG_AGO = 1_000_000.0


class _Handler(SimpleHTTPRequestHandler):
    """The frontend, plus ``/workspace/files``, ``/workspace/content`` and
    ``/workspace/raw`` answered from ``server.files`` (path -> text)."""

    def _json(self, payload, status=200):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _listing(self, folder):
        prefix = folder.rstrip("/") + "/"
        root = []
        folders = {prefix: root}
        for path in sorted(self.server.files):
            if not path.startswith(prefix):
                continue
            parts = path[len(prefix):].split("/")
            items, walked = root, prefix
            for part in parts[:-1]:
                walked += part + "/"
                if walked not in folders:
                    folders[walked] = []
                    items.append({"name": part, "path": walked.rstrip("/"), "type": "dir", "children": folders[walked]})
                items = folders[walked]
            changed = self.server.mtimes.get(path, LONG_AGO)
            items.append({
                "name": parts[-1], "path": path, "type": "file",
                "size": len(self.server.files[path].encode()),
                "modified": datetime.fromtimestamp(changed).isoformat(), "mtime": changed,
            })
        return {"root": "/base/" + folder, "relative": folder, "files": root}

    def _workspace(self):
        """Answer a workspace route. False when the address is not one."""
        url = urlparse(self.path)
        query = parse_qs(url.query)
        files = self.server.files
        if url.path == "/workspace/files":
            folder = query.get("path", [""])[0]
            self.server.requests.append(("files", folder))
            self._json(self._listing(folder))
        elif url.path == "/workspace/content":
            path = query.get("path", [""])[0]
            self.server.requests.append(("content", path))
            if path not in files:
                self._json({"detail": "File not found"}, 404)
            else:
                text = files[path]
                self._json({
                    "type": "text", "content": text, "path": path, "size": len(text.encode()),
                    "modified": "2026-12-22T10:00:00",
                })
        elif url.path.startswith("/workspace/raw/"):
            path = unquote(url.path[len("/workspace/raw/"):])
            if path in files:
                self._json({"raw": path})
            else:
                self._json({"detail": "File not found"}, 404)
        else:
            return False
        return True

    def do_GET(self):
        if self.path.startswith("/workspace/"):
            if not self._workspace():
                self._json({"detail": "Not found"}, 404)
            return
        if self.path.startswith("/chat-static/"):
            self.path = "/" + self.path.removeprefix("/chat-static/")
        elif self.path == "/":
            self.path = "/index.html"
        super().do_GET()

    def do_HEAD(self):
        if self.path.startswith("/workspace/"):
            if not self._workspace():
                self._json({"detail": "Not found"}, 404)
            return
        super().do_HEAD()

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        if urlparse(self.path).path == "/workspace/save":
            self.server.files[body["path"]] = body["content"]
            self.server.requests.append(("save", body["path"]))
            self._json({"status": "saved", "mtime": "2026-12-22T10:00:01"})
        else:
            self._json({"detail": "Not found"}, 404)

    def do_DELETE(self):
        path = urlparse(self.path).path
        if path.startswith("/sessions/"):
            self.server.requests.append(("delete", unquote(path[len("/sessions/"):])))
            self._json({"status": "deleted"})
        else:
            self._json({"detail": "Not found"}, 404)

    def log_message(self, _format, *args):
        return


def _serve(files):
    frontend = Path(__file__).resolve().parents[1] / "frontend"
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(_Handler, directory=str(frontend)))
    server.files = dict(files)
    server.mtimes = {}
    server.requests = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _stop(server, thread):
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def _open(playwright, server, width=1280, height=720):
    """A page with no agent behind it, showing the workspace in its panel."""
    browser = playwright.chromium.launch(headless=True)
    page = browser.new_page(viewport={"width": width, "height": height})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(f"http://127.0.0.1:{server.server_port}/", wait_until="domcontentloaded")
    _take_socket(page)
    page.evaluate("state.sessionId = 'files-panel-session'")
    return browser, page, errors


def _take_socket(page):
    """Put a recorder in the place of the page's socket (after every load)."""
    page.evaluate(
        """
        if (state.ws) {
            state.ws.onopen = null;
            state.ws.onclose = null;
            state.ws.onerror = null;
            state.ws.onmessage = null;
            try { state.ws.close(); } catch (_) {}
        }
        if (state.wsReconnectTimer) clearTimeout(state.wsReconnectTimer);
        state.wsReconnectTimer = null;
        stopWsHeartbeat();
        connectWebSocket = () => {};
        scheduleWebSocketReconnect = () => {};
        window.__sent = [];
        state.ws = {readyState: WebSocket.OPEN, send: payload => window.__sent.push(JSON.parse(payload))};
        """
    )


def _show_workspace(page):
    page.evaluate("workspace => { openCanvas(workspace); setRightPanelVisible(true); }", WORKSPACE)
    page.wait_for_function("Preview.treeSnapshot() !== null")


def _open_file(page, name):
    page.evaluate("path => { Preview.open(path); }", f"{WORKSPACE}/{name}")


# Names a shell, an editor or a careless script can leave on disk. Several
# would run as script if a name ever reached markup or a handler unescaped.
ODD_FILES = [
    "single'quote.md",
    'double"quote.md',
    "back\\slash.md",
    "amp&semi;.md",
    "back`tick`.md",
    "<img src=x onerror=window.__ran=1>.md",
    "');window.__ran=2;('.md",
    'x" onmouseover="window.__ran=3" y.md',
    "${window.__ran=4}.md",
    "&#39;);window.__ran=5;(&#39;.md",
]


def test_odd_names_open_and_never_run():
    # The text of a file says which one it is without repeating its name,
    # which Markdown would read as markup.
    files = {f"{WORKSPACE}/names/{name}": f"body number {index}." for index, name in enumerate(ODD_FILES)}
    server, thread = _serve(files)
    try:
        with sync_playwright() as playwright:
            browser, page, errors = _open(playwright, server)
            _show_workspace(page)

            for index, name in enumerate(ODD_FILES):
                path = f"{WORKSPACE}/names/{name}"
                _open_file(page, f"names/{name}")
                page.wait_for_function(
                    "text => document.getElementById('viewerContent').textContent.includes(text)",
                    arg=f"body number {index}.",
                )
                front = page.evaluate(
                    """() => {
                        const tab = document.querySelector('#canvasTabs .file-tab.active');
                        return {
                            path: tab.dataset.path,
                            label: tab.querySelector('.file-tab-name').textContent,
                            close: tab.querySelector('.file-tab-close').getAttribute('aria-label'),
                            header: document.getElementById('viewerFilename').textContent,
                        };
                    }"""
                )
                assert front["path"] == path
                assert front["label"] == name and front["close"] == f"Close {name}"
                assert front["header"] == f"names/{name}"
                assert ("content", path) in server.requests
                page.locator("#canvasTabs .file-tab.active .file-tab-close").click()
                page.wait_for_function("document.querySelectorAll('#canvasTabs .file-tab').length === 0")
                # Nothing left to look at: the panel goes too.
                assert page.evaluate("state.stepsPanelVisible") is False

            # The same names as chips under a reply and as tabs.
            page.evaluate(
                """paths => {
                    const holder = document.createElement('div');
                    holder.id = 'chipProbe';
                    holder.appendChild(Preview.chips(paths));
                    document.getElementById('messagesContainer').appendChild(holder);
                }""",
                [f"{WORKSPACE}/names/{name}" for name in ODD_FILES[:6]],
            )
            for index, name in enumerate(ODD_FILES[:6]):
                chip = page.locator("#chipProbe .file-chip").nth(index)
                assert chip.inner_text().strip() == name
                assert chip.get_attribute("title") == f"names/{name}"
                chip.hover()
                chip.click()
                page.wait_for_function(
                    "path => (document.querySelector('#canvasTabs .file-tab.active') || {dataset: {}}).dataset.path === path",
                    arg=f"{WORKSPACE}/names/{name}",
                )

            assert page.evaluate("typeof window.__ran") == "undefined"
            assert errors == []
            browser.close()
    finally:
        _stop(server, thread)


QUESTION = "You have unsaved changes. Discard them?"

_CONVERSATIONS = """() => {
    const now = new Date().toISOString();
    const make = (id, title) => ({
        id, title, sessionId: 'session-' + id, workspacePath: 'ws', createdAt: now, updatedAt: now,
        messages: [
            {role: 'user', content: title, timestamp: now},
            {role: 'assistant', content: 'Done.', timestamp: now},
        ],
    });
    localStorage.setItem('conversationHistory', JSON.stringify([
        make('conv_a', 'first conversation'), make('conv_b', 'second conversation'),
    ]));
    loadConversationHistory();
    loadConversation('conv_a');
    setRightPanelVisible(true);
}"""

# Whether a reload would have the browser check with the user first.
_UNLOAD_HELD = """() => {
    const event = new Event('beforeunload', {cancelable: true});
    window.dispatchEvent(event);
    return event.defaultPrevented;
}"""

_EDITING = """() => ({
    conversation: state.currentConversationId,
    title: document.getElementById('chatTitle').textContent,
    mode: state.editorMode,
    dirty: state.editorDirty,
    text: (document.getElementById('editorFallback') || {value: null}).value,
})"""


def _edit(page, name, text):
    """Open a file in the editor and type at its start."""
    _open_file(page, name)
    page.wait_for_function("state.editorEditable && document.querySelector('#viewerContent .code-lines, #viewerContent pre')")
    page.click("#editorToggleBtn")
    page.wait_for_selector("#editorFallback")
    _type(page, text)


def _type(page, text):
    page.evaluate("() => { const box = document.getElementById('editorFallback'); box.focus(); box.setSelectionRange(0, 0); }")
    page.keyboard.type(text)


def test_unsaved_edits_are_asked_about_before_the_conversation_or_the_page_goes():
    path = f"{WORKSPACE}/notes.txt"
    server, thread = _serve({path: "first line\n", f"{WORKSPACE}/other.txt": "other\n"})
    try:
        with sync_playwright() as playwright:
            browser, page, errors = _open(playwright, server)
            # The editor's library comes from a CDN; without it the page falls
            # back to a plain text box, which is all this test needs.
            page.route("https://esm.sh/**", lambda route: route.abort())
            dialogs, answer = [], {"accept": False}

            def on_dialog(dialog):
                dialogs.append((dialog.type, dialog.message))
                if answer["accept"]:
                    dialog.accept()
                else:
                    dialog.dismiss()

            page.on("dialog", on_dialog)
            page.evaluate(_CONVERSATIONS)
            assert page.evaluate(_UNLOAD_HELD) is False

            _edit(page, "notes.txt", "DRAFT ")
            assert page.evaluate(_EDITING) == {
                "conversation": "conv_a", "title": "first conversation", "mode": "edit", "dirty": True,
                "text": "DRAFT first line\n",
            }
            assert page.evaluate(_UNLOAD_HELD) is True

            # Declining keeps the conversation, the editor and the text.
            page.locator("#historyList .history-item", has_text="second conversation").click()
            assert dialogs == [("confirm", QUESTION)]
            page.locator(".new-chat-btn").click()
            assert dialogs == [("confirm", QUESTION)] * 2
            page.locator("#historyList .history-item", has_text="first conversation").click()
            assert dialogs == [("confirm", QUESTION)] * 3
            assert page.evaluate(_EDITING) == {
                "conversation": "conv_a", "title": "first conversation", "mode": "edit", "dirty": True,
                "text": "DRAFT first line\n",
            }
            assert page.locator("#messagesContainer .message").count() == 2
            assert server.files[path] == "first line\n"

            # Saved text is not at risk: nothing holds the page back.
            page.click("#editorSaveBtn")
            page.wait_for_function("!state.editorDirty")
            assert server.files[path] == "DRAFT first line\n"
            assert page.evaluate(_UNLOAD_HELD) is False
            _type(page, "MORE ")
            assert page.evaluate(_UNLOAD_HELD) is True

            # Agreeing drops the edit and goes where the click pointed.
            del dialogs[:]
            answer["accept"] = True
            page.locator("#historyList .history-item", has_text="second conversation").click()
            page.wait_for_function("state.currentConversationId === 'conv_b'")
            assert dialogs == [("confirm", QUESTION)]
            state = page.evaluate(_EDITING)
            assert (state["title"], state["mode"], state["dirty"], state["text"]) == ("second conversation", "view", False, None)
            assert page.evaluate(_UNLOAD_HELD) is False
            assert server.files[path] == "DRAFT first line\n"

            # A conversation that is deleted while a file is being edited is
            # left without a second question: its own dialog was the question.
            del dialogs[:]
            answer["accept"] = False
            _edit(page, "notes.txt", "GONE ")
            assert page.evaluate("state.editorDirty") is True
            page.locator("#historyList .history-item.active .history-item-more").click()
            page.locator('#historyMenu [data-action="delete"]').click()
            page.locator('#deleteSessionDialog [data-action="delete"]').click()
            page.wait_for_selector("#messagesContainer .welcome-message")
            assert ("delete", "session-conv_b") in server.requests
            assert dialogs == []
            state = page.evaluate(_EDITING)
            assert (state["conversation"], state["mode"], state["dirty"]) == (None, "view", False)
            assert page.evaluate(_UNLOAD_HELD) is False

            # New chat from a conversation with nothing unsaved asks nothing.
            page.locator("#historyList .history-item", has_text="first conversation").click()
            page.wait_for_function("state.currentConversationId === 'conv_a' && state.canvasWorkspacePath === 'ws'")
            page.locator(".new-chat-btn").click()
            page.wait_for_selector("#messagesContainer .welcome-message")
            assert dialogs == []

            # A reload with unsaved text: the browser's own question.
            page.locator("#historyList .history-item", has_text="first conversation").click()
            page.wait_for_function("state.currentConversationId === 'conv_a'")
            page.evaluate("setRightPanelVisible(true)")
            _edit(page, "notes.txt", "LOST ")
            assert errors == []
            answer["accept"] = True
            page.reload(wait_until="domcontentloaded")
            assert dialogs == [("beforeunload", "")]
            assert server.files[path] == "DRAFT first line\n"
            browser.close()
    finally:
        _stop(server, thread)


# ── The files under a reply when the turn was not watched to its end ─────

STARTED = 2_000_000.0  # when a task began, by the server's clock


def _events(page, *events):
    """Events from the server, handed over in one go as a replay is."""
    page.evaluate(
        "events => events.forEach(event => handleWebSocketMessage({session_id: state.sessionId, ...event}))",
        list(events),
    )


# ── A tab on a file that is not there; Copy ───────────────────────────────


def test_a_file_changed_by_a_command_is_shown_as_it_is_now():
    """No event names a file that a command changed: the listing tells."""
    notes, other = f"{WORKSPACE}/notes.txt", f"{WORKSPACE}/other.txt"
    server, thread = _serve({notes: "first\n", other: "other\n"})

    def command(page, path, text, at):
        server.files[path] = text
        server.mtimes[path] = at
        page.evaluate("refreshCanvas()")

    try:
        with sync_playwright() as playwright:
            browser, page, errors = _open(playwright, server)
            page.route("https://esm.sh/**", lambda route: route.abort())
            _show_workspace(page)
            _open_file(page, "other.txt")
            _open_file(page, "notes.txt")
            expect(page.locator("#viewerContent")).to_contain_text("first")
            command(page, notes, "second\n", STARTED)
            expect(page.locator("#viewerContent")).to_contain_text("second")
            # A tab in the background is marked, and is up to date once opened.
            command(page, other, "changed\n", STARTED)
            expect(page.locator(".file-tab-dot")).to_have_count(1)
            _open_file(page, "other.txt")
            expect(page.locator("#viewerContent")).to_contain_text("changed")
            # A listing with nothing new asks for no file.
            asked = len(server.requests)
            page.evaluate("refreshCanvas()")
            page.wait_for_timeout(400)
            assert [kind for kind, _ in server.requests[asked:]] == ["files"]

            # While the user edits it, the change is offered, not put in place.
            _edit(page, "notes.txt", "mine ")
            page.evaluate("state.editorBaseMtime = 'when the edit began'")
            command(page, notes, "third\n", STARTED + 1)
            expect(page.locator("#editorConflictBanner")).to_be_visible()
            assert page.locator("#editorFallback").input_value() == "mine second\n"

            # Save works with the focus outside the editor too.
            page.locator("#messageInput").focus()
            page.keyboard.press("ControlOrMeta+s")
            page.wait_for_function("!state.editorDirty")
            assert server.files[notes] == "mine second\n"

            # A file that a command removed.
            page.evaluate("state.editorMode === 'edit' && toggleEditorMode()")
            del server.files[notes]
            page.evaluate("refreshCanvas()")
            page.wait_for_function("document.querySelector('#viewerContent').textContent.includes('deleted')")
            assert errors == []
            browser.close()
    finally:
        _stop(server, thread)


def test_a_turn_that_ended_off_screen_keeps_its_own_times():
    server, thread = _serve({})
    try:
        with sync_playwright() as playwright:
            browser, page, errors = _open(playwright, server)
            page.fill("#messageInput", "wait a little")
            page.press("#messageInput", "Enter")
            _events(page, {"type": "task_started", "task": "wait a little", "started_at": STARTED})
            page.locator(".new-chat-btn").click()
            page.locator("#historyList .history-item", has_text="wait a little").click()
            _events(
                page, {"type": "subscribed", "active": False, "replay_count": 3},
                {"type": "tool_start", "tool_name": "execute_command", "tool_input": {"command": "sleep 65"},
                 "tool_call_id": "c1", "replayed": True},
                {"type": "tool_result", "tool_name": "execute_command", "tool_call_id": "c1", "output": "ok",
                 "replayed": True},
                {"type": "final_result", "content": "Done.", "started_at": STARTED, "finished_at": STARTED + 65,
                 "replayed": True},
            )
            expect(page.locator("#messagesContainer")).to_contain_text("Worked for 1m 5s")
            reply = page.evaluate("state.messages.at(-1)")
            assert reply["workedMs"] == 65000 and reply["timestamp"].startswith("1970-01-24T")
            assert errors == []
            browser.close()
    finally:
        _stop(server, thread)
