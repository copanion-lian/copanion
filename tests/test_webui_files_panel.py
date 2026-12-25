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

from playwright.sync_api import sync_playwright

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


_COLUMNS = """() => {
    const panel = document.getElementById('rightPanel');
    const box = panel.getBoundingClientRect();
    const handle = panel.querySelector('.right-panel-resizer');
    const grip = handle.getBoundingClientRect();
    const middle = box.top + box.height / 2;
    const beside = document.elementFromPoint(box.left - 2, middle);
    return {
        panel: Math.round(box.width),
        chat: Math.round(document.querySelector('.chat-main').getBoundingClientRect().width),
        handle: getComputedStyle(handle).display === 'none' ? null : [grip.left - box.left, grip.right - box.left],
        besideIsChat: !!beside && !!beside.closest('.chat-main'),
        stored: Number(localStorage.getItem('copanion.panelWidth')) || 0,
        sized: panel.classList.contains('is-sized'),
    };
}"""


def _columns(page, **expected):
    """The widths once they have settled on what is expected."""
    page.wait_for_function(
        f"expected => {{ const now = ({_COLUMNS})(); return Object.keys(expected).every(key => now[key] === expected[key]); }}",
        arg=expected,
    )
    return page.evaluate(_COLUMNS)


def _resize_window(page, width, height=720):
    """Change the window and let the page lay itself out again."""
    page.set_viewport_size({"width": width, "height": height})
    page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")


def _drag_handle(page, to_x):
    box = page.locator(".right-panel-resizer").bounding_box()
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    page.mouse.move(x, y)
    page.mouse.down()
    for step in range(1, 11):
        page.mouse.move(x + (to_x - x) * step / 10, y)
    page.mouse.up()


def test_the_panel_handle_leaves_the_chat_column_its_width_and_goes_when_there_is_no_column():
    server, thread = _serve({f"{WORKSPACE}/notes.txt": "notes\n"})
    try:
        with sync_playwright() as playwright:
            browser, page, errors = _open(playwright, server, width=1280, height=720)
            # Widths are read right after they change: no sliding in between.
            page.emulate_media(reduced_motion="reduce")
            sidebar = page.evaluate("document.querySelector('.sidebar').getBoundingClientRect().width")
            assert sidebar > 0
            _show_workspace(page)

            # As it comes, the panel already leaves the chat column its 400 px,
            # also in a window where its usual width would not.
            for width in (1280, 1120, 1013):
                _resize_window(page, width)
                page.wait_for_function("document.getElementById('rightPanel').getBoundingClientRect().width >= 360")
                now = page.evaluate(_COLUMNS)
                assert now["chat"] >= 400 and now["stored"] == 0 and not now["sized"], (width, now)
            _resize_window(page, 1280)

            # The handle lies on the panel's edge and inside it: the last
            # pixels of the chat column (its scrollbar) are the chat column's.
            now = page.evaluate(_COLUMNS)
            assert now["handle"][0] >= 0 and now["handle"][1] - now["handle"][0] >= 6
            assert now["besideIsChat"]

            # Dragged as far as it goes, either way.
            _drag_handle(page, 0)
            widest = _columns(page, chat=400)
            assert widest["panel"] == 1280 - sidebar - 400 and widest["stored"] == widest["panel"] and widest["sized"]
            _drag_handle(page, 1275)
            assert _columns(page, panel=360)["stored"] == 360
            _drag_handle(page, 0)
            _columns(page, chat=400, stored=widest["panel"])

            # A narrower window gives less of the chosen width, a wider one
            # gives it back; what the user chose stays stored.
            _resize_window(page, 1100)
            assert _columns(page, chat=400, stored=widest["panel"])["panel"] == 1100 - sidebar - 400
            _resize_window(page, 1280)
            _columns(page, panel=widest["panel"], chat=400)

            # No column of its own under 1013 px: no handle, for the pointer or the keyboard.
            _resize_window(page, 1012)
            page.wait_for_function("getComputedStyle(document.querySelector('.right-panel-resizer')).display === 'none'")
            assert page.evaluate(
                "() => { const handle = document.querySelector('.right-panel-resizer'); handle.focus(); return document.activeElement === handle; }"
            ) is False
            _resize_window(page, 1013)
            assert _columns(page, chat=400)["handle"] is not None

            # From the keyboard, with the same limits.
            _resize_window(page, 1280)
            _columns(page, panel=widest["panel"])
            page.locator(".right-panel-resizer").focus()
            page.keyboard.press("ArrowLeft")
            _columns(page, panel=widest["panel"], chat=400)
            page.keyboard.press("ArrowRight")
            _columns(page, panel=widest["panel"] - 24, stored=widest["panel"] - 24)

            # A click is not a drag, and a double click gives the width back.
            page.locator(".right-panel-resizer").click()
            assert page.evaluate(_COLUMNS)["stored"] == widest["panel"] - 24
            page.locator(".right-panel-resizer").dblclick()
            now = _columns(page, stored=0, sized=False)
            assert now["chat"] >= 400 and page.evaluate("document.getElementById('rightPanel').style.getPropertyValue('--panel-width')") == ""

            assert errors == []
            browser.close()
    finally:
        _stop(server, thread)


# ── The files under a reply when the turn was not watched to its end ─────

STARTED = 2_000_000.0  # when a task began, by the server's clock

_KEPT = "Object.keys(localStorage).filter(key => key.startsWith('copanion.turnFiles.'))"


def _events(page, *events):
    """Events from the server, handed over in one go as a replay is."""
    page.evaluate(
        "events => events.forEach(event => handleWebSocketMessage({session_id: state.sessionId, ...event}))",
        list(events),
    )


def _script(task, folder, started, elsewhere=None):
    """What a task does to the disk, step by step, and what the server says
    of it. The work goes to ``folder``, the one the server names for the task,
    or to ``elsewhere``."""
    out = elsewhere or folder
    return [
        ({}, {"type": "task_started", "task": task, "started_at": started}),
        ({}, {"type": "workspace", "path": folder}),
        ({f"{out}/notes.md": "# notes\n"}, {"type": "file_changed", "path": f"{out}/notes.md", "by": "agent"}),
        # A command the task runs: nothing says what it left behind.
        ({f"{out}/plot.png": "png", f"{out}/data.csv": "a,b\n1,2\n3,4\n"}, None),
        ({f"{out}/report.md": "# report\n"}, {"type": "file_changed", "path": f"{out}/report.md", "by": "agent"}),
        ({}, {"type": "final_result", "content": "Done."}),
    ]


def _play(page, server, folder, *, leave_after=None, back_after=None, how="switch", elsewhere=None):
    """Send a task in a new conversation and play its script to the end.

    With ``leave_after`` the user leaves after that step, for another
    conversation (``how="switch"``) or by closing the page (``"reload"``: it
    is loaded again when they come back), and is back after step
    ``back_after``, by default the last one: the task has ended by then. The
    page gets what it missed as a replay. Returns the files under the reply
    (without the folder's name), the folder the panel shows, and how many
    notes on turns are left in the browser's storage.
    """
    out = elsewhere or folder
    task = f"make the report in {folder}"
    started = STARTED + 1000 * len(server.requests)  # later than anything made so far
    server.files.update({f"{out}/old.txt": "old\n", f"{out}/data.csv": "a,b\n1,2\n"})
    steps = _script(task, folder, started, elsewhere)
    last = len(steps) - 1
    if leave_after is not None and back_after is None:
        back_after = last

    page.locator(".new-chat-btn").click()
    page.fill("#messageInput", task)
    page.press("#messageInput", "Enter")
    page.wait_for_function("state.isStreaming && state.messages.length === 1")

    away, missed = False, []
    for index, (disk, event) in enumerate(steps):
        for path, text in disk.items():
            server.files[path] = text
            server.mtimes[path] = started + 5 + index
        if event and away:
            missed.append({**event, "replayed": True})
        elif event:
            _events(page, event)
            # A turn that is watched has the listing of each folder the panel
            # takes it to before the work goes on.
            if event["type"] == "workspace":
                page.wait_for_function("folder => state.turnTreeRoot === folder && !!state.turnTreeBefore", arg=folder)
            elif event["type"] == "file_changed":
                page.wait_for_function("folder => state.turnTreeRoot === folder", arg=out)
        if index == leave_after:
            away = True
            if how == "switch":
                page.locator(".new-chat-btn").click()
                page.wait_for_selector("#messagesContainer .welcome-message")
        if away and index == back_after:
            if how == "switch":
                page.locator("#historyList .history-item", has_text=task).click()
            else:
                page.reload(wait_until="domcontentloaded")
                _take_socket(page)
            page.wait_for_function("task => (state.messages[0] || {}).content === task", arg=task)
            _events(page, {"type": "subscribed", "active": index < last, "replay_count": len(missed)}, *missed)
            away, missed = False, []

    page.wait_for_function(
        """() => {
            const reply = state.messages[state.messages.length - 1];
            return !!reply && reply.role === 'assistant' && Array.isArray(reply.files);
        }"""
    )
    # The folder a conversation was saved with is opened again a moment
    # after the conversation comes back: let that pass.
    page.wait_for_timeout(150)
    result = page.evaluate(
        f"""() => ({{
            files: state.messages[state.messages.length - 1].files,
            chips: [...document.querySelectorAll('#messagesContainer > .message:last-child .file-chip')]
                .map(chip => chip.textContent.trim()),
            folder: state.canvasWorkspacePath,
            kept: {_KEPT}.length,
        }})"""
    )
    assert all(path.startswith(out + "/") for path in result["files"]), result
    result["files"] = [path[len(out) + 1:] for path in result["files"]]
    result["folder"] = {folder: "named", out: "work"}.get(result["folder"], result["folder"])
    return result


def test_a_turn_that_ends_off_screen_offers_the_files_a_watched_turn_does():
    server, thread = _serve({})
    try:
        with sync_playwright() as playwright:
            browser, page, errors = _open(playwright, server)

            watched = _play(page, server, "w0")
            # The two files Copanion wrote with its file tool, and what the
            # command it ran made or changed; not the file left alone.
            assert sorted(watched["files"]) == ["data.csv", "notes.md", "plot.png", "report.md"]
            assert sorted(watched["chips"]) == ["data.csv", "notes.md", "plot.png", "report.md"]
            assert watched["kept"] == 0

            # Left after the first file was written, the task ending meanwhile.
            assert _play(page, server, "w1", leave_after=2) == watched
            assert _play(page, server, "w2", leave_after=2, how="reload") == watched
            # Left before the server had named the task's folder.
            assert _play(page, server, "w3", leave_after=0) == watched
            assert _play(page, server, "w4", leave_after=0, how="reload") == watched
            # Back while the task is still at work.
            assert _play(page, server, "w5", leave_after=2, back_after=3) == watched
            assert _play(page, server, "w6", leave_after=1, back_after=3, how="reload") == watched
            assert _play(page, server, "w7", leave_after=0, back_after=1) == watched

            assert errors == []
            browser.close()
    finally:
        _stop(server, thread)


def test_a_turn_that_wrote_outside_its_folder_is_followed_there_when_it_was_not_watched():
    server, thread = _serve({})
    try:
        with sync_playwright() as playwright:
            browser, page, errors = _open(playwright, server)

            # The task leaves the folder the server named for it empty and
            # works in another one: the panel goes there with the first file.
            watched = _play(page, server, "n0", elsewhere="o0")
            assert sorted(watched["files"]) == ["data.csv", "notes.md", "plot.png", "report.md"]
            assert watched["folder"] == "work"

            # The same when the user was away as it did, whenever they left.
            assert _play(page, server, "n1", elsewhere="o1", leave_after=1) == watched
            assert _play(page, server, "n2", elsewhere="o2", leave_after=1, how="reload") == watched
            assert _play(page, server, "n3", elsewhere="o3", leave_after=1, back_after=3) == watched
            assert _play(page, server, "n4", elsewhere="o4", leave_after=2) == watched
            assert _play(page, server, "n5", elsewhere="o5", leave_after=0, back_after=2) == watched

            assert errors == []
            browser.close()
    finally:
        _stop(server, thread)


def test_the_notes_on_a_turn_are_small_and_do_not_outlive_it():
    files = {f"{WORKSPACE}/old.txt": "old\n", f"{WORKSPACE}/.cache/state.bin": "x", f"{WORKSPACE}/node_modules/pkg/index.js": "x"}
    server, thread = _serve(files)
    try:
        with sync_playwright() as playwright:
            browser, page, errors = _open(playwright, server)
            # Notes left by turns that never ended here: only the newest stay.
            page.evaluate(
                """() => {
                    for (let index = 0; index < 8; index++) {
                        localStorage.setItem('copanion.turnFiles.stale-' + index, JSON.stringify({at: 1000 + index, reported: []}));
                    }
                }"""
            )
            page.locator(".new-chat-btn").click()
            page.fill("#messageInput", "a task")
            page.press("#messageInput", "Enter")
            page.wait_for_function("state.isStreaming && state.messages.length === 1")
            session = page.evaluate("state.sessionId")
            kept = page.evaluate(_KEPT)
            assert sorted(kept) == sorted(
                [f"copanion.turnFiles.{session}"] + [f"copanion.turnFiles.stale-{index}" for index in (4, 5, 6, 7)]
            )

            _events(page, {"type": "task_started", "task": "a task", "started_at": STARTED},
                    {"type": "workspace", "path": WORKSPACE})
            page.wait_for_function("folder => state.turnTreeRoot === folder && !!state.turnTreeBefore", arg=WORKSPACE)
            server.files[f"{WORKSPACE}/made.md"] = "# made\n"
            server.mtimes[f"{WORKSPACE}/made.md"] = STARTED + 5
            _events(page, {"type": "file_changed", "path": f"{WORKSPACE}/made.md", "by": "agent"})
            notes = page.evaluate("session => JSON.parse(localStorage.getItem('copanion.turnFiles.' + session))", session)
            # Tool state and caches are never a turn's files: not kept.
            assert [path for path, _ in notes["before"]] == [f"{WORKSPACE}/old.txt"]
            assert (notes["reported"], notes["root"], notes["since"]) == ([f"{WORKSPACE}/made.md"], WORKSPACE, STARTED)

            # A listing too long to keep is left out; the rest stays.
            page.evaluate(
                """() => {
                    for (let index = 0; index < 5000; index++) {
                        state.turnTreeBefore.set(`ws/some/long/folder/name/file-number-${index}.txt`, '2026-12-22T10:00:00|100');
                    }
                    keepTurnFiles();
                }"""
            )
            notes = page.evaluate("session => JSON.parse(localStorage.getItem('copanion.turnFiles.' + session))", session)
            assert notes["before"] is None and notes["reported"] == [f"{WORKSPACE}/made.md"]
            assert len(page.evaluate("session => localStorage.getItem('copanion.turnFiles.' + session)", session)) < 1000

            # A task sent from another page while these notes were about an
            # earlier one: they start over, and that page keeps its own.
            page.evaluate("session => localStorage.setItem('copanion.turnFiles.' + session, 'theirs')", session)
            _events(page, {"type": "task_started", "task": "a task", "started_at": STARTED + 60})
            assert page.evaluate("[state.turnFiles.size, state.turnTreeBefore, state.turnSince, state.turnHeld]") == [
                0, None, STARTED + 60, False,
            ]
            assert page.evaluate("session => localStorage.getItem('copanion.turnFiles.' + session)", session) == "theirs"

            # The reply is in: nothing is kept for that conversation.
            _events(page, {"type": "final_result", "content": "Done."})
            page.wait_for_function(f"session => !{_KEPT}.includes('copanion.turnFiles.' + session)", arg=session)
            assert errors == []
            browser.close()
    finally:
        _stop(server, thread)


# ── A tab on a file that is not there; Copy ───────────────────────────────

_SHOWN = "document.getElementById('viewerContent').textContent.replace(/\\s+/g, ' ').trim()"
_ACTIONS = """['viewerCopyBtn', 'viewerOpenBtn', 'viewerDownloadBtn']
    .filter(id => !document.getElementById(id).hidden)"""


def test_a_missing_file_is_only_called_deleted_when_it_has_been_seen():
    files = {f"{WORKSPACE}/notes.md": "# The notes\n", f"{WORKSPACE}/listed.txt": "listed\n"}
    server, thread = _serve(files)
    try:
        with sync_playwright() as playwright:
            browser, page, errors = _open(playwright, server)
            _show_workspace(page)

            # A path in a reply can name a file that was never written.
            page.evaluate("path => Preview.open(path)", f"{WORKSPACE}/never.txt")
            page.wait_for_function(f"{_SHOWN}.startsWith('File not found.')")
            said = page.evaluate(_SHOWN)
            assert "It may have been moved or deleted, or not written yet." in said
            assert "was deleted" not in said
            # Its tab is as the tab of a deleted file: kept, with nothing to
            # do to the file, and showing the file as soon as it is written.
            assert page.locator("#canvasTabs .file-tab.active").get_attribute("data-path") == f"{WORKSPACE}/never.txt"
            assert page.evaluate(_ACTIONS) == []
            server.files[f"{WORKSPACE}/never.txt"] = "written after all\n"
            _events(page, {"type": "file_changed", "path": f"{WORKSPACE}/never.txt", "by": "agent"})
            page.wait_for_function(f"{_SHOWN}.includes('written after all')")
            assert page.evaluate(_ACTIONS) == ["viewerCopyBtn", "viewerOpenBtn", "viewerDownloadBtn"]

            # A file the listing has shown, gone with no word of it.
            del server.files[f"{WORKSPACE}/listed.txt"]
            page.evaluate("path => Preview.open(path)", f"{WORKSPACE}/listed.txt")
            page.wait_for_function(f"{_SHOWN}.startsWith('This file was deleted.')")

            # A file open in its tab when Copanion deletes it.
            page.evaluate("path => Preview.open(path)", f"{WORKSPACE}/notes.md")
            page.wait_for_function(f"{_SHOWN}.includes('The notes')")
            del server.files[f"{WORKSPACE}/notes.md"]
            _events(page, {"type": "file_changed", "path": f"{WORKSPACE}/notes.md", "by": "agent", "deleted": True})
            page.wait_for_function(f"{_SHOWN}.startsWith('This file was deleted.')")
            assert page.evaluate(_ACTIONS) == []

            # In another conversation none of that is known any more.
            page.evaluate("Preview.reset()")
            page.evaluate("path => Preview.open(path)", f"{WORKSPACE}/listed.txt")
            page.wait_for_function(f"{_SHOWN}.startsWith('File not found.')")

            assert errors == []
            browser.close()
    finally:
        _stop(server, thread)


def test_copy_answers_on_an_empty_file_too():
    files = {f"{WORKSPACE}/empty.txt": "", f"{WORKSPACE}/plain.txt": "one\ntwo\n"}
    server, thread = _serve(files)
    try:
        with sync_playwright() as playwright:
            browser, page, errors = _open(playwright, server)
            _show_workspace(page)
            page.evaluate(
                """() => {
                    window.__copied = [];
                    navigator.clipboard.writeText = text => { window.__copied.push(text); return Promise.resolve(); };
                }"""
            )
            toast = page.locator(".upload-notification .notification-text")

            _open_file(page, "plain.txt")
            page.wait_for_function(f"{_SHOWN}.includes('two')")
            page.click("#viewerCopyBtn")
            page.wait_for_function("window.__copied.length === 1")
            assert toast.text_content() == "Copied to clipboard"
            page.evaluate("document.querySelector('.upload-notification').remove()")

            _open_file(page, "empty.txt")
            page.wait_for_function("(state.canvasViewerFile || '').endsWith('empty.txt') && !document.getElementById('viewerCopyBtn').hidden")
            page.click("#viewerCopyBtn")
            page.wait_for_function("window.__copied.length === 2")
            assert page.evaluate("window.__copied") == ["one\ntwo\n", ""]
            assert toast.text_content() == "Copied to clipboard"

            assert errors == []
            browser.close()
    finally:
        _stop(server, thread)


def test_subagent_records_are_not_files_of_a_turn():
    server, thread = _serve({f"{WORKSPACE}/plain.txt": "one\n"})
    try:
        with sync_playwright() as playwright:
            browser, page, _ = _open(playwright, server)
            task = "sessions/s1/workspaces/T1__compare"
            quiet = page.evaluate("paths => paths.filter(path => Preview.isQuiet(path))", [
                f"{task}/subagents/SA1__look/turns.jsonl",
                f"{task}/subagents/SA1__look/subagents/SA2__deeper/task.json",
                f"{task}/subagent_reports/1_look.md.receipt.json",
                f"{task}/subagent_reports/1_look.md",
                f"{task}/subagents/SA1__look/prices.csv",
                f"{task}/data/task.json",
            ])
            assert [path.rsplit("/", 1)[1] for path in quiet] == ["turns.jsonl", "task.json", "1_look.md.receipt.json"]
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_the_rest_of_a_turns_files_show_in_place():
    server, thread = _serve({f"{WORKSPACE}/f{index}.txt": "x\n" for index in range(9)})
    try:
        with sync_playwright() as playwright:
            browser, page, errors = _open(playwright, server)
            page.evaluate("paths => document.getElementById('messagesContainer').replaceChildren(Preview.chips(paths))",
                          [f"{WORKSPACE}/f{index}.txt" for index in range(9)])
            shown = page.locator(".message-files .file-chip:visible")
            assert shown.count() == 7
            page.get_by_text("3 more").click()
            assert shown.count() == 9 and shown.last.inner_text().strip() == "f8.txt"
            assert page.evaluate("state.stepsPanelVisible") is False
            shown.last.click()
            page.wait_for_function("(state.canvasViewerFile || '').endsWith('f8.txt') && state.stepsPanelVisible")
            assert errors == []
            browser.close()
    finally:
        _stop(server, thread)
