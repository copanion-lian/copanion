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


_HASH = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
_PATH = "reports/quarterly_usage_summary_by_region_and_team_final_version_reviewed_v2_" + "x" * 40 + ".md"

# How far the thread can be scrolled sideways, and the text that ends beyond
# its box. Text inside a box that scrolls or cuts on its own (a table, a code
# block, a shortened label) is that box's business.
_SIDEWAYS = """() => {
    const thread = document.getElementById('messagesContainer');
    thread.scrollLeft = 0;
    const box = thread.getBoundingClientRect();
    const left = box.left + thread.clientLeft;
    const right = left + thread.clientWidth;
    const out = {range: thread.scrollWidth - thread.clientWidth, beyond: []};
    const walker = document.createTreeWalker(thread, NodeFilter.SHOW_TEXT);
    const range = document.createRange();
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
        if (!node.textContent.trim() || !node.parentElement) continue;
        let own = false;
        for (let el = node.parentElement; el && el !== thread; el = el.parentElement) {
            const overflow = getComputedStyle(el).overflowX;
            if (/auto|scroll/.test(overflow)) { own = true; break; }
            if (/hidden|clip/.test(overflow) && el.getBoundingClientRect().right <= right + 1) { own = true; break; }
        }
        if (own) continue;
        range.selectNodeContents(node);
        for (const rect of range.getClientRects()) {
            if (rect.width >= 1 && (rect.right - right > 1 || left - rect.left > 1)) {
                out.beyond.push(node.parentElement.className + ': ' + node.textContent.trim().slice(0, 24));
                break;
            }
        }
    }
    return out;
}"""

_OPEN_LOGS = """() => {
    for (const selector of ['.turn-log-toggle', '.tl-group-head', '.tl-row-head']) {
        document.querySelectorAll(selector).forEach(button => {
            if (button.offsetParent && button.getAttribute('aria-expanded') !== 'true') button.click();
        });
    }
}"""


def test_thread_never_scrolls_sideways_whatever_long_strings_it_holds():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, page = _open(playwright, server)
            page.evaluate("content => handleHumanResponse({content})", "An earlier reply about " + _HASH * 2)
            page.locator("#messageInput").fill("Check " + _HASH * 2)
            page.keyboard.press("Enter")
            command = "execute_command"
            for event in [
                {"type": "thinking", "content": "Looking at " + _HASH * 2, "has_tool_calls": True},
                {"type": "tool_start", "tool_call_id": "c1", "tool_name": command, "tool_input": {"command": "sha256sum " + _PATH}},
                {"type": "tool_result", "tool_call_id": "c1", "tool_name": command, "output": _HASH + "  " + _PATH, "success": True},
                {"type": "info", "message": "Retrying after an error: upstream request " + _HASH + " timed out"},
                {"type": "tool_start", "tool_call_id": "c2", "tool_name": "write_file", "tool_input": {"path": _PATH, "content": "# Title\n" + _HASH * 3}},
                {"type": "tool_result", "tool_call_id": "c2", "tool_name": "write_file", "output": "Successfully wrote", "success": True},
                {"type": "tool_start", "tool_call_id": "c3", "tool_name": "read_file", "tool_input": {"path": _PATH}},
                {"type": "tool_error", "tool_call_id": "c3", "tool_name": "read_file", "output": "No such file: " + _PATH},
                {"type": "plan_update", "plan": {"goal": "Verify " + _HASH, "steps": [
                    {"description": "Hash " + _PATH, "status": "doing"},
                    {"description": "Report", "status": "todo", "result": _HASH},
                ]}},
                {"type": "map_progress", "label": "hashing_" + _HASH, "done": 3, "total": 12, "note": _PATH},
                {"type": "subagent_progress", "child_id": "s1", "label": "reviewer_" + _HASH, "phase": "reading_" + _HASH, "activity": _PATH},
                {"type": "tool_start", "tool_call_id": "c4", "tool_name": command, "tool_input": {"command": "python3 check.py --token " + _HASH}},
            ]:
                page.evaluate("event => handleWebSocketMessage(event)", event)

            def check(moment):
                page.evaluate(_OPEN_LOGS)
                for width in (360, 600, 861, 1280):
                    page.set_viewport_size({"width": width, "height": 720})
                    page.wait_for_timeout(150)
                    found = page.evaluate(_SIDEWAYS)
                    assert found == {"range": 0, "beyond": []}, (moment, width, found)

            check("running")
            wide = "| " + " | ".join(f"column {n}" for n in range(12)) + " |\n|" + " --- |" * 12 + "\n| " + " | ".join(["value"] * 12) + " |"
            answer = f"The checksum is `{_HASH}`.\n\n{wide}\n\n```\n{_HASH * 3}\n```\n"
            page.evaluate("event => handleWebSocketMessage(event)", {"type": "final_result", "content": answer, "steps": 4, "tool_calls": 4})
            check("finished")

            # What is wide by nature keeps a sideways scroll of its own.
            page.set_viewport_size({"width": 360, "height": 720})
            page.wait_for_timeout(150)
            own = page.evaluate("""() => {
                const last = [...document.querySelectorAll('.message.assistant')].pop();
                const range = element => element.scrollWidth - element.clientWidth;
                return {table: range(last.querySelector('.table-wrap')), code: range(last.querySelector('.message-content > pre'))};
            }""")
            assert own["table"] > 100 and own["code"] > 100, own
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


_START = """() => {
    const box = selector => {
        const element = document.querySelector(selector);
        if (!element || getComputedStyle(element).display === 'none') return null;
        const r = element.getBoundingClientRect();
        return {left: r.left, top: r.top, right: r.right, bottom: r.bottom};
    };
    const button = document.getElementById('wsReattachBtn');
    let reachable = null;
    if (button && box('#wsDisconnectedBanner')) {
        const r = button.getBoundingClientRect();
        reachable = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2) === button;
    }
    return {
        banner: box('#wsDisconnectedBanner'), reachable,
        icon: box('.welcome-icon'), title: box('.welcome-message h2'),
        composer: box('.composer'), column: box('.chat-main'),
    };
}"""

_SHOW_BANNER = "(showDisconnectedBanner(), clearReattachCountdown(), resetReattachButtonLabel())"


def test_disconnected_banner_on_the_start_screen_sits_on_top_and_moves_nothing():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, page = _open(playwright, server)

            def start(width, height):
                page.set_viewport_size({"width": width, "height": height})
                page.wait_for_timeout(150)
                return page.evaluate(_START)

            # The page under test has no server, so it may have put the
            # banner up by itself already.
            page.evaluate("hideDisconnectedBanner()")
            sizes = ((1280, 720), (1000, 720), (600, 900), (1920, 1200), (861, 480), (360, 480))
            plain = {size: start(*size) for size in sizes}
            assert all(found["banner"] is None for found in plain.values())
            page.evaluate(_SHOW_BANNER)

            for size in sizes:
                found = start(*size)
                banner, column = found["banner"], found["column"]
                # At the top of the column, under the strip that holds the
                # panel button, where it is in a conversation.
                assert banner["top"] == 48, (size, banner)
                assert banner["left"] >= column["left"] and banner["right"] <= column["right"], (size, banner)
                assert found["reachable"], size
                # Never over the welcome block, which keeps its own order.
                assert banner["bottom"] <= found["icon"]["top"], (size, found)
                assert found["title"]["bottom"] <= found["composer"]["top"], (size, found)
                if size[1] >= 720:
                    # With room to spare the start screen is where it was.
                    for part in ("icon", "title", "composer"):
                        assert abs(found[part]["top"] - plain[size][part]["top"]) <= 0.5, (size, part)

            # In a conversation it stays between the header and the thread.
            page.set_viewport_size({"width": 1280, "height": 720})
            page.evaluate("content => handleHumanResponse({content})", "A reply.")
            page.wait_for_function("!document.querySelector('.welcome-message')")
            banner = page.evaluate(_START)["banner"]
            thread_top = page.evaluate("document.getElementById('messagesContainer').getBoundingClientRect().top")
            assert banner["top"] == 48 and banner["bottom"] <= thread_top, (banner, thread_top)
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


# The attached-files popover: its box, and the controls of its header and
# toolbar that cannot be clicked where they are.
_DRAWER = """() => {
    const drawer = document.getElementById('filesDrawer');
    const box = drawer.getBoundingClientRect();
    const composer = document.getElementById('fileUploadArea').getBoundingClientRect();
    const unreachable = [];
    const controls = '.files-drawer-header button, .files-drawer-toolbar button, .files-drawer-toolbar input, .files-drawer-toolbar select';
    for (const control of drawer.querySelectorAll(controls)) {
        const r = control.getBoundingClientRect();
        if (r.width < 1 || control.closest('[hidden]')) continue;
        const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
        const reached = !!hit && (hit === control || control.contains(hit));
        if (!reached || r.top < 0 || r.bottom > innerHeight) unreachable.push(control.id || control.className);
    }
    return {
        open: !drawer.hidden, side: drawer.dataset.side, top: box.top, bottom: box.bottom,
        composer: {top: composer.top, bottom: composer.bottom}, unreachable,
        list: document.getElementById('filesDrawerList').clientHeight,
    };
}"""

_ATTACH = """count => {
    state.uploadedFiles = Array.from({length: count}, (_, i) => (
        {name: `attachment_${String(i).padStart(2, '0')}_notes.txt`, size: 80 + i, path: `/mock/${i}`}));
    state._filesUi.drawerOpen = false;
    renderUploadedFiles();
}"""


def test_attached_files_popover_stays_inside_the_window_with_its_toolbar():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, page = _open(playwright, server)
            page.evaluate("hideDisconnectedBanner()")

            def measure(moment, height):
                page.wait_for_timeout(150)
                found = page.evaluate(_DRAWER)
                assert found["open"], moment
                assert found["top"] >= 0 and found["bottom"] <= height, (moment, found)
                assert found["unreachable"] == [], (moment, found)
                over = found["bottom"] > found["composer"]["top"] and found["top"] < found["composer"]["bottom"]
                assert not over, (moment, found)
                assert found["list"] >= 34, (moment, found)   # one row of files at least
                return found

            def opened(moment, width, height):
                page.set_viewport_size({"width": width, "height": height})
                page.wait_for_timeout(150)
                page.evaluate("closeFilesDrawer()")
                page.click("#toggleFilesDrawerBtn")
                return measure(moment, height)

            # With reduced motion every style change takes a frame to apply,
            # which is when a popover placed by reading boxes goes wrong.
            for motion in ("no-preference", "reduce"):
                page.emulate_media(reduced_motion=motion)
                page.evaluate(_ATTACH, 40)
                # The start screen: the composer is mid-page, so the room over
                # it is short. Smallest window first, then growing and
                # shrinking, so each size starts from another one's placement.
                for width, height in ((360, 480), (360, 600), (861, 480), (1280, 720), (1920, 1200), (390, 480)):
                    opened(f"start screen, {motion}, {width}x{height}", width, height)
                # The window changes size while the popover is open.
                for height in (640, 480, 900):
                    page.set_viewport_size({"width": 390, "height": height})
                    measure(f"start screen, {motion}, resized to 390x{height} while open", height)
                # A few files fit over the composer, where the popover has
                # always opened.
                page.evaluate(_ATTACH, 3)
                found = opened(f"start screen, {motion}, 3 files", 1280, 720)
                assert found["side"] == "above" and found["bottom"] <= found["composer"]["top"], found
                page.evaluate("closeFilesDrawer()")

            # The start screen gives way to a conversation while it is open:
            # the composer goes to the foot of the window, the popover with it.
            page.emulate_media(reduced_motion="no-preference")
            page.evaluate(_ATTACH, 40)
            found = opened("start screen, before the first reply", 360, 480)
            assert found["side"] == "below", found
            page.evaluate("content => handleHumanResponse({content})", "A reply.")
            page.wait_for_function("!document.querySelector('.welcome-message')")
            found = measure("conversation, popover left open", 480)
            assert found["side"] == "above", found
            for width, height in ((360, 480), (1280, 720)):
                found = opened(f"conversation, {width}x{height}", width, height)
                assert found["side"] == "above", found
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


_TOAST = """() => {
    const toast = document.querySelector('.upload-notification');
    const box = toast.getBoundingClientRect();
    const overlaps = selector => {
        const r = document.querySelector(selector).getBoundingClientRect();
        return Math.min(box.right, r.right) - Math.max(box.left, r.left) > 1
            && Math.min(box.bottom, r.bottom) - Math.max(box.top, r.top) > 1;
    };
    const under = document.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2);
    return {
        left: box.left, top: box.top, right: box.right, bottom: box.bottom, width: box.width, height: box.height,
        offCentre: (box.left + box.right) / 2 - innerWidth / 2,
        covers: ['#actionBtn', '.upload-btn', '#messageInput'].filter(overlaps),
        takesClicks: !!under && toast.contains(under),
        controls: toast.querySelectorAll('button, a, input, select, textarea, [onclick], [tabindex]').length,
        sideways: toast.scrollWidth - toast.clientWidth,
    };
}"""

_LONG_TOAST = (
    "Could not upload quarterly_usage_summary_by_region_and_team_final_version_reviewed_v2.xlsx: "
    "the file is larger than the 50 MB limit for a single upload"
)


def test_toast_shows_at_the_top_centre_and_never_over_the_composer():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, page = _open(playwright, server)
            page.evaluate("hideDisconnectedBanner()")

            def toast(text, kind, width, height):
                page.set_viewport_size({"width": width, "height": height})
                page.evaluate("([text, kind]) => showNotification(text, kind)", [text, kind])
                page.wait_for_timeout(450)   # the slide-in is over
                found = page.evaluate(_TOAST)
                where = (text[:20], width, height, found)
                assert found["top"] == 16 and abs(found["offCentre"]) <= 0.5, where
                assert found["left"] >= 16 and found["right"] <= width - 16, where
                assert found["width"] <= 420.5 and found["sideways"] <= 0, where
                assert found["covers"] == [], where
                # Nothing in a toast is a control, so it lets clicks through.
                assert found["controls"] == 0 and not found["takesClicks"], where
                return found

            def everywhere(moment):
                for width, height in ((1280, 720), (861, 480), (390, 720), (360, 480)):
                    short = toast("Copied to clipboard", "success", width, height)
                    long = toast(_LONG_TOAST, "error", width, height)
                    # A long message wraps instead of leaving the window.
                    assert long["height"] > short["height"] * 1.8, (moment, width, long)
                    assert long["width"] >= min(420, width - 32) - 0.5, (moment, width, long)

            everywhere("start screen")
            page.evaluate("content => handleHumanResponse({content})", "A reply.")
            page.wait_for_function("!document.querySelector('.welcome-message')")
            everywhere("conversation")

            # The button under a toast still gets its click.
            page.set_viewport_size({"width": 360, "height": 480})
            page.evaluate("showNotification('Copied to clipboard', 'success')")
            page.wait_for_timeout(450)
            page.evaluate("""() => {
                const probe = document.createElement('button');
                probe.id = 'underToast';
                probe.style.cssText = 'position: fixed; top: 16px; left: 0; right: 0; height: 40px; z-index: 9000;';
                probe.onclick = () => { window.__underToast = true; };
                document.body.appendChild(probe);
            }""")
            box = page.evaluate("(r => [r.left + r.width / 2, r.top + r.height / 2])(document.querySelector('.upload-notification').getBoundingClientRect())")
            page.mouse.click(box[0], box[1])
            assert page.evaluate("window.__underToast === true")
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


_SHORT_START = """() => {
    const column = document.querySelector('.chat-main');
    const top = element => element.getBoundingClientRect().top;
    const bottom = element => element.getBoundingClientRect().bottom;
    const icon = document.querySelector('.welcome-icon');
    const title = document.querySelector('.welcome-message h2');
    const composer = document.querySelector('.composer');
    const last = [...document.querySelectorAll('.suggestion')].pop();
    column.scrollTop = 0;
    const out = {
        range: column.scrollHeight - column.clientHeight,
        scrolls: /auto|scroll/.test(getComputedStyle(column).overflowY),
        iconTop: top(icon),
        inOrder: bottom(icon) <= top(title) + 0.5 && bottom(title) <= top(composer) + 0.5 && bottom(composer) <= top(last) + 0.5,
        lastBottomAtRest: bottom(last),
    };
    column.scrollTop = column.scrollHeight;
    out.lastBottomScrolled = bottom(last);
    column.scrollTop = 0;
    return out;
}"""


def test_start_screen_in_a_short_window_keeps_its_top_and_scrolls_to_the_rest():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, page = _open(playwright, server)
            page.evaluate("hideDisconnectedBanner()")

            def start(width, height):
                page.set_viewport_size({"width": width, "height": height})
                page.wait_for_timeout(150)
                found = page.evaluate(_SHORT_START)
                assert found["iconTop"] >= 0, (width, height, found)        # nothing cut at the top
                assert found["inOrder"], (width, height, found)             # nothing overlaps
                if found["range"] > 0:
                    # What does not fit can be scrolled to.
                    assert found["scrolls"], (width, height, found)
                    assert found["lastBottomScrolled"] <= height + 0.5, (width, height, found)
                else:
                    assert found["lastBottomAtRest"] <= height + 0.5, (width, height, found)
                return found

            # With room for everything the start screen does not scroll.
            for width, height in ((1280, 720), (1920, 1200), (861, 480), (360, 480), (390, 600)):
                assert start(width, height)["range"] == 0, (width, height)
            # Too short for the block: it starts at the top and the column scrolls.
            assert start(360, 320)["range"] > 0
            start(1280, 320)

            # A long draft makes the composer taller than a short window allows.
            page.locator("#messageInput").fill("\n".join(f"line {n} of a longer request" for n in range(1, 13)))
            page.wait_for_timeout(150)
            for width, height in ((1280, 400), (360, 320), (768, 360)):
                assert start(width, height)["range"] > 0, (width, height)
            for width, height in ((1280, 720), (390, 900)):
                assert start(width, height)["range"] == 0, (width, height)
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
