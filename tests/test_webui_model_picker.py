"""Browser checks for the model and reasoning effort pickers in the composer."""

from __future__ import annotations

import json

from playwright.sync_api import sync_playwright

from tests.test_webui_run_states import _open, _serve

_MANY = ["gpt-6.1-sol", *(f"demo-model-{number:02d}" for number in range(1, 25)), "gpt-6-luna", "o9-reasoner"]


def _catalog(ids=_MANY, **changes):
    """What GET /api/models answers."""
    catalog = {
        "models": [
            {"id": model, "context_window": None, "max_output_tokens": None, "reasoning": "unknown", "reasoning_efforts": None}
            for model in ids
        ],
        "default_model": ids[0],
        "reasoning_efforts": ["disabled", "low", "medium", "high", "xhigh"],
        "default_reasoning_effort": "disabled",
        "source": "endpoint",
        "error": None,
    }
    catalog.update(changes)
    return catalog


def _load_models(page, catalog):
    """Answer /api/models with `catalog` from now on and let the pickers load it."""
    page.unroute("**/api/models*")
    page.route(
        "**/api/models*",
        lambda route: route.fulfill(status=200, content_type="application/json", body=json.dumps(catalog)),
    )
    page.evaluate("window.ModelPicker.refresh({force: true})")
    page.wait_for_selector("#modelPickerBtn", state="visible")


# Every box around the pickers that is not where it started, and the window.
_SCROLLED = """() => {
    const moved = [];
    for (let box = document.getElementById('modelPickerBtn').parentElement; box; box = box.parentElement) {
        if (box.scrollTop || box.scrollLeft) moved.push([box.className || box.tagName, box.scrollTop, box.scrollLeft]);
    }
    if (window.scrollX || window.scrollY) moved.push(['window', window.scrollY, window.scrollX]);
    return moved;
}"""

_OPEN_LIST = """() => {
    const list = document.querySelector('.picker-menu:not([hidden]) .picker-list');
    const focused = document.activeElement;
    const box = list.getBoundingClientRect(), row = focused.getBoundingClientRect();
    return {
        scrolled: list.scrollTop,
        focused: focused.dataset.value || focused.className,
        inView: row.top >= box.top - 1 && row.bottom <= box.bottom + 1,
    };
}"""


def _open_by_key(page, kind):
    # A click would be refused where the column is too narrow for the button,
    # and focus() without preventScroll is itself a scroll.
    page.evaluate("id => document.getElementById(id).focus({preventScroll: true})", f"{kind}PickerBtn")
    page.keyboard.press("ArrowDown")
    page.wait_for_selector(f"#{kind}PickerMenu:not([hidden])")


def test_pickers_scroll_nothing_but_their_own_list():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, page = _open(playwright, server, 1280, 480)
            _load_models(page, _catalog())
            # A chat column narrower than the menus, as beside a wide panel,
            # that can scroll both ways: a box with overflow: hidden moves
            # for any focus() or scrollIntoView() inside it.
            page.evaluate(
                """() => {
                    const column = document.querySelector('.chat-main');
                    column.style.flex = 'none';
                    column.style.width = '213px';
                    const far = document.createElement('div');
                    far.style.cssText = 'position: absolute; left: 3000px; top: 3000px; width: 1px; height: 1px;';
                    column.appendChild(far);
                }"""
            )
            assert page.evaluate("(() => { const c = document.querySelector('.chat-main'); return c.scrollWidth > c.clientWidth && c.scrollHeight > c.clientHeight; })()")

            for kind in ("effort", "model"):
                _open_by_key(page, kind)
                assert page.evaluate(_SCROLLED) == [], f"{kind} menu opened"
                for key in ("ArrowDown", "End", "ArrowUp", "Home", "End"):
                    page.keyboard.press(key)
                    assert page.evaluate(_SCROLLED) == [], f"{kind} menu, {key}"
                page.keyboard.press("Escape")
                assert page.evaluate(_SCROLLED) == [], f"{kind} menu closed"
                assert page.evaluate("document.activeElement.id") == f"{kind}PickerBtn"

            # The list is what moves: the last of 27 models is reached by
            # scrolling the list, and the pick is shown again on reopening.
            _open_by_key(page, "model")
            page.keyboard.press("ArrowDown")
            page.keyboard.press("End")
            last = page.evaluate(_OPEN_LIST)
            assert last["focused"] == "o9-reasoner" and last["inView"] and last["scrolled"] > 0
            page.keyboard.press("Enter")
            _open_by_key(page, "model")
            assert page.evaluate(
                """() => {
                    const list = document.querySelector('#modelPickerMenu .picker-list');
                    const picked = list.querySelector('[aria-selected="true"]');
                    const box = list.getBoundingClientRect(), row = picked.getBoundingClientRect();
                    return picked.dataset.value === 'o9-reasoner' && row.top >= box.top - 1 && row.bottom <= box.bottom + 1;
                }"""
            )
            assert page.evaluate(_SCROLLED) == []
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


_LONG_ID = "provider/a-very-long-model-identifier-2026-12-22-preview"

# The open menu, once it has finished appearing: where it is, and which of its
# parts cannot be reached with the pointer or do not show their whole name.
_MENU = """async () => {
    const menu = document.querySelector('.picker-menu:not([hidden])');
    await Promise.all(menu.getAnimations().map(animation => animation.finished));
    const kind = menu.id.replace('PickerMenu', '');
    const button = document.getElementById(kind + 'PickerBtn').getBoundingClientRect();
    const column = document.querySelector('.chat-main').getBoundingClientRect();
    const box = menu.getBoundingClientRect();
    const list = menu.querySelector('.picker-list');
    const hit = (part, x, y) => { const at = document.elementFromPoint(x, y); return !!at && part.contains(at); };
    const ends = part => {
        const at = part.getBoundingClientRect();
        return hit(part, at.left + 4, at.top + at.height / 2) && hit(part, at.right - 4, at.top + at.height / 2);
    };
    const unreachable = [], cut = [];
    const filter = menu.querySelector('.picker-filter');
    if (filter && !ends(filter)) unreachable.push('filter box');
    const scrolled = list.scrollTop;
    for (const option of list.querySelectorAll('.picker-option')) {
        const frame = list.getBoundingClientRect(), row = option.getBoundingClientRect();
        if (row.top < frame.top) list.scrollTop -= frame.top - row.top;
        else if (row.bottom > frame.bottom) list.scrollTop += row.bottom - frame.bottom;
        if (!ends(option)) unreachable.push(option.dataset.value);
        const name = option.querySelector('.picker-option-label');
        if (name.scrollWidth > name.clientWidth + 1) cut.push(option.dataset.value);
    }
    list.scrollTop = scrolled;
    return {
        side: menu.dataset.side,
        gap: Math.round(menu.dataset.side === 'above' ? button.top - box.bottom : box.top - button.bottom),
        inWindow: box.left >= 0 && box.top >= 0 && box.right <= innerWidth && box.bottom <= innerHeight,
        inColumn: box.left >= column.left - 1 && box.right <= column.right + 1,
        column: Math.round(column.width),
        width: Math.round(box.width),
        rows: list.querySelectorAll('.picker-option').length,
        unreachable,
        cut,
    };
}"""



def _menu_beside_its_button(page):
    """The open menu, measured once it is beside its button. A menu that never
    gets there is returned as it was last seen, for the caller to report."""
    for _ in range(40):
        menu = page.evaluate(_MENU)
        if menu["gap"] == 12 and menu["inWindow"]:
            break
        page.wait_for_timeout(25)
    return menu


def test_menus_are_whole_however_narrow_the_chat_column():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            # With "reduce motion" on, the stylesheet gives every property a
            # transition, and a size read right after it is set is the old one.
            for motion in ("no-preference", "reduce"):
                browser, page = _open(playwright, server, 1280, 900)
                page.emulate_media(reduced_motion=motion)
                _load_models(page, _catalog([*_MANY, _LONG_ID]))
                page.evaluate(
                    """() => {
                        const column = document.querySelector('.chat-main');
                        column.style.flex = 'none';
                        const far = document.createElement('div');
                        far.style.cssText = 'position: absolute; left: 3000px; top: 3000px; width: 1px; height: 1px;';
                        column.appendChild(far);
                    }"""
                )
                for screen in ("start", "conversation"):
                    if screen == "conversation":
                        page.evaluate("document.querySelector('.welcome-message').remove()")
                    for width in (213, 320, 400):
                        page.evaluate("width => { document.querySelector('.chat-main').style.width = width + 'px'; }", width)
                        page.wait_for_function("width => document.querySelector('.chat-main').offsetWidth === width", arg=width)
                        for kind in ("model", "effort"):
                            where = f"{kind} menu, {screen}, column {width} px, motion {motion}"
                            _open_by_key(page, kind)
                            menu = _menu_beside_its_button(page)
                            if screen == "conversation":
                                assert menu["side"] == "above", where
                            assert menu["column"] == width, f"{where}: {menu}"
                            assert menu["gap"] == 12 and menu["inWindow"] and menu["inColumn"], f"{where}: {menu}"
                            assert menu["unreachable"] == [] and menu["cut"] == [], f"{where}: {menu}"
                            assert menu["rows"] == (28 if kind == "model" else 5), where
                            if kind == "model":
                                page.keyboard.type("identifier")
                                assert page.evaluate(_SCROLLED) == [], where
                                found = page.evaluate(_MENU)
                                assert found["rows"] == 1 and found["width"] == menu["width"], f"{where}: {found}"
                                assert found["unreachable"] == [] and found["cut"] == [], f"{where}: {found}"
                            page.keyboard.press("Escape")
                            assert page.evaluate(_SCROLLED) == [], where
                browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_open_menu_follows_its_button():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, page = _open(playwright, server, 1280, 900)
            _load_models(page, _catalog())
            page.locator("#modelPickerBtn").click()
            page.keyboard.type("demo")
            menu = _menu_beside_its_button(page)
            assert menu["side"] == "below" and menu["gap"] == 12 and menu["rows"] == 24, menu

            # The start screen ends under the open menu: the composer drops
            # to the bottom of the window and the menu goes with it.
            page.evaluate("document.querySelector('.welcome-message').remove()")
            page.wait_for_function("document.getElementById('modelPickerMenu').dataset.side === 'above'")
            menu = _menu_beside_its_button(page)
            assert menu["side"] == "above" and menu["gap"] == 12 and menu["inWindow"], menu
            assert menu["rows"] == 24 and menu["unreachable"] == [], menu
            typed = "(() => { const box = document.activeElement; return [box.className, box.value, box.selectionStart]; })()"
            assert page.evaluate(typed) == ["picker-filter", "demo", 4]

            # The window shrinks: still beside the button, the keyboard still
            # on the same row.
            page.keyboard.press("ArrowDown")
            page.keyboard.press("ArrowDown")
            assert page.evaluate("document.activeElement.dataset.value") == "demo-model-02"
            page.set_viewport_size({"width": 700, "height": 420})
            page.wait_for_function("document.getElementById('modelPickerMenu').getBoundingClientRect().right < 700")
            menu = _menu_beside_its_button(page)
            assert menu["side"] == "above" and menu["gap"] == 12 and menu["inWindow"] and menu["inColumn"], menu
            assert menu["unreachable"] == [], menu
            assert page.evaluate("document.activeElement.dataset.value") == "demo-model-02"

            page.keyboard.press("Escape")
            assert page.evaluate("document.getElementById('modelPickerMenu').hidden")
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


_LONGEST_ID = "accounts/fireworks/models/deepseek-v5-reasoner-0915"

# The composer's bottom row, a few frames after the last change: what is wrong
# with it, and how it has been fitted.
_ROW = """async () => {
    for (let frames = 0; frames < 3; frames++) await new Promise(resolve => requestAnimationFrame(resolve));
    // Where the start screen is taller than the window it scrolls, so the
    // composer can be below the fold: look at it where the user would.
    document.getElementById('actionBtn').scrollIntoView({block: 'center'});
    await new Promise(resolve => requestAnimationFrame(resolve));
    const composer = document.querySelector('.composer').getBoundingClientRect();
    const column = document.querySelector('.chat-main');
    const selectors = {attach: '.upload-btn', files: '#toggleFilesDrawerBtn', model: '#modelPickerBtn', effort: '#effortPickerBtn', send: '#actionBtn'};
    const boxes = {};
    for (const [name, selector] of Object.entries(selectors)) {
        const control = document.querySelector(selector);
        if (control.getClientRects().length) boxes[name] = control.getBoundingClientRect();
    }
    const names = Object.keys(boxes), problems = [];
    for (const name of names) {
        const box = boxes[name];
        if (box.left < composer.left || box.right > composer.right || box.top < composer.top || box.bottom > composer.bottom) problems.push(name + ' leaves the composer');
    }
    names.forEach((one, at) => names.slice(at + 1).forEach(other => {
        const a = boxes[one], b = boxes[other];
        if (Math.min(a.right, b.right) - Math.max(a.left, b.left) > 0.5 && Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top) > 0.5) problems.push(one + ' overlaps ' + other);
    }));
    const send = boxes.send;
    const hit = document.elementFromPoint(send.left + send.width / 2, send.top + send.height / 2);
    if (!hit || !document.getElementById('actionBtn').contains(hit)) problems.push('the send button is covered');
    if (column.scrollWidth > column.clientWidth) problems.push('the row is wider than the chat column');
    const name = id => {
        const value = document.querySelector('#' + id + ' .picker-value');
        return {text: value.textContent, shown: Math.round(value.getBoundingClientRect().width), whole: value.scrollWidth <= value.clientWidth};
    };
    const chip = document.getElementById('toggleFilesDrawerBtn');
    const count = chip.querySelector('.summary-count');
    return {
        problems,
        column: Math.round(column.getBoundingClientRect().width),
        ownLine: boxes.model.top > boxes.attach.bottom - 1,
        folded: !!boxes.files && count.getBoundingClientRect().width <= 1,
        count: boxes.files ? getComputedStyle(chip, '::after').content.replace(/^"|".*$/g, '') : null,
        files: boxes.files ? chip.innerText.replace(/\\s+/g, ' ').trim() : null,
        model: name('modelPickerBtn'),
        effort: name('effortPickerBtn'),
    };
}"""


def _attach(page, count):
    page.evaluate(
        """count => {
            state.uploadedFiles = Array.from({length: count}, (_, at) => ({name: `notes-${at}.txt`, size: 81, path: `/mock/notes-${at}.txt`}));
            renderUploadedFiles();
        }""",
        count,
    )


def _pick(page, model, effort, levels=("disabled", "low", "medium", "high", "xhigh")):
    """Choose a model (not the default one) and one of its effort levels with the keyboard."""
    _open_by_key(page, "model")
    page.keyboard.type(model)
    page.keyboard.press("Enter")
    _open_by_key(page, "effort")
    page.keyboard.press("Home")
    for _ in range(levels.index(effort)):
        page.keyboard.press("ArrowDown")
    page.keyboard.press("Enter")
    picked = {"model": model, "reasoning_effort": effort} if effort != "disabled" else {"model": model}
    assert page.evaluate("window.ModelPicker.payload()") == picked


def _row(page):
    """The composer's bottom row once it has stopped changing."""
    row = page.evaluate(_ROW)
    for _ in range(20):
        again = page.evaluate(_ROW)
        if again == row:
            break
        row = again
    return row


def test_composer_row_holds_every_control_at_any_width():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            for motion in ("no-preference", "reduce"):
                browser, page = _open(playwright, server, 414, 780)
                page.emulate_media(reduced_motion=motion)
                _load_models(page, _catalog([*_MANY, _LONGEST_ID]))
                page.evaluate("document.fonts.ready.then(() => true)")
                _attach(page, 3)

                # A phone, the panel closed.
                for model in ("gpt-6-luna", _LONGEST_ID):
                    for effort in ("disabled", "xhigh"):
                        _pick(page, model, effort)
                        for width in (414, 390, 360, 320):
                            page.set_viewport_size({"width": width, "height": 780})
                            page.wait_for_function("width => document.querySelector('.chat-main').offsetWidth === width", arg=width)
                            row = _row(page)
                            where = f"{model}, {effort}, window {width} px, motion {motion}: {row}"
                            assert row["problems"] == [], where
                            assert row["effort"]["whole"], where
                            assert row["model"]["whole"] or row["model"]["shown"] >= 55, where
                            # The files chip folds to share a line, not on a line of its own.
                            assert not (row["folded"] and row["ownLine"]), where
                            assert (row["count"], row["files"]) == (("3", "3 files") if row["folded"] else ("none", "3 files · 243 B")), where

                # What gives way, in order: the chip, the model name, the line.
                _pick(page, "gpt-6-luna", "xhigh")
                page.set_viewport_size({"width": 700, "height": 780})
                wide = _row(page)
                assert not wide["folded"] and not wide["ownLine"] and wide["model"]["whole"], wide
                assert wide["files"] == "3 files · 243 B", wide
                _pick(page, "gpt-6-luna", "disabled")
                page.set_viewport_size({"width": 360, "height": 780})
                shared = _row(page)
                assert shared["folded"] and not shared["ownLine"] and shared["model"]["whole"], shared
                # The folded chip counts what is attached now.
                _attach(page, 5)
                assert _row(page)["count"] == "5"
                _attach(page, 123)
                _pick(page, "gpt-6-luna", "xhigh")
                page.set_viewport_size({"width": 320, "height": 780})
                split = _row(page)
                assert split["ownLine"] and not split["folded"] and split["model"]["whole"], split
                assert split["problems"] == [] and split["files"].startswith("123 files · "), split
                _attach(page, 0)
                empty = _row(page)
                assert empty["problems"] == [] and empty["files"] is None and not empty["ownLine"], empty
                _attach(page, 3)

                # A narrow chat column in a wide window, as beside the panel.
                page.set_viewport_size({"width": 1280, "height": 780})
                page.evaluate("document.querySelector('.chat-main').style.flex = 'none'")
                for model in ("gpt-6-luna", _LONGEST_ID):
                    _pick(page, model, "xhigh")
                    for width in (640, 400, 320, 213):
                        page.evaluate("width => { document.querySelector('.chat-main').style.width = width + 'px'; }", width)
                        page.wait_for_function("width => document.querySelector('.chat-main').offsetWidth === width", arg=width)
                        row = _row(page)
                        where = f"{model}, column {width} px, motion {motion}: {row}"
                        assert row["column"] == width and row["problems"] == [], where
                        if width >= 320:
                            assert row["effort"]["whole"], where
                            assert row["model"]["whole"] or row["model"]["shown"] >= 55, where
                browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


# The label under the newest reply: the model that wrote it and the effort.
_LABEL = """() => {
    const label = [...document.querySelectorAll('.message.assistant .message-model')].at(-1);
    const row = label.closest('.message-meta'), message = label.closest('.message').getBoundingClientRect();
    const name = label.firstElementChild, effort = label.querySelector('.message-model-effort');
    const time = row.querySelector('.message-time');
    const thread = document.getElementById('messagesContainer');
    const shade = part => { const style = getComputedStyle(part); return [style.color, style.opacity]; };
    return {
        time: time.textContent,
        timeWhole: time.scrollWidth <= time.clientWidth && time.getBoundingClientRect().height <= 19,
        name: name.textContent,
        hint: name.title,
        nameCut: name.scrollWidth > name.clientWidth,
        nameShown: Math.round(name.getBoundingClientRect().width),
        effort: effort ? effort.textContent : null,
        effortWhole: !effort || (effort.scrollWidth <= effort.clientWidth && effort.getBoundingClientRect().right <= label.getBoundingClientRect().right + 0.5),
        effortShade: effort ? shade(effort) : null,
        timeShade: shade(row.querySelector('.message-time')),
        oneLine: row.getBoundingClientRect().height <= 27 && label.getBoundingClientRect().height <= 19,
        inside: label.getBoundingClientRect().right <= message.right + 0.5,
        sideways: thread.scrollWidth - thread.clientWidth,
    };
}"""


# The time under the newest reply, as another clock or another day would have it.
_SET_TIME = "text => { [...document.querySelectorAll('.message.assistant .message-time')].at(-1).textContent = text; }"
# What a 24-hour clock writes; a 12-hour one at its widest, with a space the
# line could break at; and the same on a reply from another year.
_TIMES = ("17:54", "12:58 PM", "Dec 21, 2025, 12:58 PM")


def _reply(page, model, effort):
    """A finished reply written by `model` at `effort`."""
    box = page.locator("#messageInput")
    box.fill("Summarise the report")
    box.press("Enter")
    page.wait_for_selector(".message.assistant.streaming")
    page.evaluate(
        "run => { handleWebSocketMessage({type: 'task_started', ...run}); handleWebSocketMessage({type: 'final_result', content: 'Done.'}); }",
        {"model": model, "reasoning_effort": effort},
    )
    page.wait_for_selector(".message.assistant:not(.streaming) .message-model")


def test_model_label_under_a_reply_stays_on_its_line():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, page = _open(playwright, server, 1280, 780)
            _load_models(page, _catalog([*_MANY, _LONGEST_ID]))
            page.evaluate("document.fonts.ready.then(() => true)")

            # A short id is shown in full, the effort beside it as readable as the time.
            _reply(page, "gpt-6-luna", "medium")
            short = page.evaluate(_LABEL)
            assert (short["name"], short["effort"]) == ("gpt-6-luna", "Medium"), short
            assert not short["nameCut"] and short["effortWhole"] and short["oneLine"] and short["inside"], short
            assert short["effortShade"] == short["timeShade"] and short["effortShade"][1] == "1", short

            # A long one is cut short where the thread is narrow, never wrapped or pushed out,
            # and the time beside it stays whole on the line however the browser writes it.
            _reply(page, _LONGEST_ID, "xhigh")
            wide = page.evaluate(_LABEL)
            assert (wide["name"], wide["hint"], wide["effort"]) == (_LONGEST_ID, _LONGEST_ID, "Extra high"), wide
            assert not wide["nameCut"] and wide["oneLine"] and wide["inside"] and wide["sideways"] == 0, wide
            for width in (414, 360, 320):
                page.set_viewport_size({"width": width, "height": 780})
                page.wait_for_function("width => document.querySelector('.chat-main').offsetWidth === width", arg=width)
                for shown, least in zip(_TIMES, (100, 80, 0)):
                    page.evaluate(_SET_TIME, shown)
                    label = page.evaluate(_LABEL)
                    where = f"window {width} px: {label}"
                    assert label["nameCut"] and label["nameShown"] >= least and label["effortWhole"], where
                    assert label["timeWhole"] and label["oneLine"] and label["inside"] and label["sideways"] == 0, where

            # A column narrower than any window is: nothing wraps or sticks out even there.
            page.set_viewport_size({"width": 1280, "height": 780})
            page.evaluate("document.querySelector('.chat-main').style.flex = 'none'")
            for width in (400, 320, 213):
                page.evaluate("width => { document.querySelector('.chat-main').style.width = width + 'px'; }", width)
                page.wait_for_function("width => document.querySelector('.chat-main').offsetWidth === width", arg=width)
                for shown, least in zip(_TIMES, (60, 60, 0)):
                    page.evaluate(_SET_TIME, shown)
                    label = page.evaluate(_LABEL)
                    where = f"column {width} px: {label}"
                    assert label["oneLine"] and label["inside"] and label["sideways"] == 0, where
                    if width >= 320:
                        assert label["nameCut"] and label["nameShown"] >= least and label["effortWhole"], where
                        assert label["timeWhole"], where
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _ask(page, text):
    box = page.locator("#messageInput")
    box.fill(text)
    box.press("Enter")
    page.wait_for_selector(".message.assistant.streaming")


def test_reply_is_labelled_by_the_event_that_ends_its_turn():
    """The start of a turn names the model too, but a page is not always there for it."""
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, page = _open(playwright, server, 1280, 780)
            _load_models(page, _catalog())

            # Reloaded during the turn: the start is not sent again.
            _ask(page, "Summarise the report")
            page.evaluate(
                """() => {
                    state.turnModel = null;
                    handleWebSocketMessage({type: 'final_result', content: 'Done.', model: 'gpt-6-luna', reasoning_effort: 'high'});
                }"""
            )
            page.wait_for_selector(".message.assistant:not(.streaming) .message-model")
            label = page.evaluate(_LABEL)
            assert (label["name"], label["effort"]) == ("gpt-6-luna", "High"), label

            # A run that started in another conversation since does not rename this one's reply.
            _ask(page, "And the appendix")
            page.evaluate(
                """() => {
                    handleWebSocketMessage({type: 'task_started', model: 'gpt-6-luna', reasoning_effort: 'low'});
                    state.turnModel = {model: 'o9-reasoner', effort: 'xhigh'};
                    handleWebSocketMessage({type: 'aborted', message: 'Stopped.', model: 'gpt-6-luna', reasoning_effort: 'low'});
                }"""
            )
            page.wait_for_function("document.querySelectorAll('.message.assistant:not(.streaming) .message-model').length === 2")
            label = page.evaluate(_LABEL)
            assert (label["name"], label["effort"]) == ("gpt-6-luna", "Low"), label

            # A server that does not say at the end leaves it to the start.
            _ask(page, "And the index")
            page.evaluate(
                """() => {
                    handleWebSocketMessage({type: 'task_started', model: 'o9-reasoner', reasoning_effort: 'medium'});
                    handleWebSocketMessage({type: 'final_result', content: 'Done.'});
                }"""
            )
            page.wait_for_function("document.querySelectorAll('.message.assistant:not(.streaming) .message-model').length === 3")
            label = page.evaluate(_LABEL)
            assert (label["name"], label["effort"]) == ("o9-reasoner", "Medium"), label

            # Kept with the conversation, so it is there after a reload as well.
            kept = page.evaluate("state.messages.filter(m => m.role === 'assistant').map(m => [m.model, m.effort])")
            assert kept == [["gpt-6-luna", "high"], ["gpt-6-luna", "low"], ["o9-reasoner", "medium"]], kept
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


# What the pickers show, what is remembered, and what the next message would carry.
_PICKS = """() => {
    const shown = kind => {
        const button = document.getElementById(kind + 'PickerBtn');
        return button.closest('.picker').hidden ? null : button.querySelector('.picker-value').textContent;
    };
    const toast = document.querySelector('.upload-notification .notification-text');
    return {
        model: shown('model'),
        effort: shown('effort'),
        stored: [localStorage.getItem('copanion.model'), localStorage.getItem('copanion.reasoningEffort')],
        sent: window.ModelPicker.payload(),
        toast: toast ? toast.textContent : null,
    };
}"""


def test_saved_picks_wait_through_a_failed_listing():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, page = _open(playwright, server)
            _load_models(page, _catalog())
            _pick(page, "demo-model-05", "medium")
            picked = {"model": "demo-model-05", "effort": "Medium", "stored": ["demo-model-05", "medium"],
                      "sent": {"model": "demo-model-05", "reasoning_effort": "medium"}, "toast": None}
            assert page.evaluate(_PICKS) == picked

            # The service cannot list its models: the server names only the
            # one it is configured with. The pick is not in use, and not lost.
            failed = "The model service did not answer"
            _load_models(page, _catalog(["gpt-6.1-sol"], source="fallback", error=failed))
            waiting = dict(picked, model="gpt-6.1-sol", sent={"reasoning_effort": "medium"})
            assert page.evaluate(_PICKS) == waiting
            _open_by_key(page, "model")
            menu = page.evaluate(
                """() => {
                    const menu = document.getElementById('modelPickerMenu');
                    const rows = [...menu.querySelectorAll('.picker-option')];
                    return [rows.map(row => [row.dataset.value, row.getAttribute('aria-selected')]), menu.querySelector('.picker-foot span').textContent];
                }"""
            )
            assert menu == [[["gpt-6.1-sol", "true"]], f"{failed}. Showing the configured model."]
            page.keyboard.press("Escape")

            _load_models(page, _catalog())
            assert page.evaluate(_PICKS) == picked

            # The same when the server falls back to the models named in its settings.
            _load_models(page, _catalog(["gpt-6.1-sol", "gpt-6-luna"], source="configured", error=failed))
            assert page.evaluate(_PICKS) == waiting
            _load_models(page, _catalog())
            assert page.evaluate(_PICKS) == picked

            # An effort only one model offers waits with that model.
            own = _catalog()
            own["models"][-1]["reasoning_efforts"] = ["disabled", "turbo-2"]
            _load_models(page, own)
            _pick(page, "o9-reasoner", "turbo-2", levels=("disabled", "turbo-2"))
            special = {"model": "o9-reasoner", "effort": "Turbo 2", "stored": ["o9-reasoner", "turbo-2"],
                       "sent": {"model": "o9-reasoner", "reasoning_effort": "turbo-2"}, "toast": None}
            assert page.evaluate(_PICKS) == special
            _load_models(page, _catalog(["gpt-6.1-sol"], source="fallback", error=failed))
            assert page.evaluate(_PICKS) == dict(special, model="gpt-6.1-sol", effort="Auto", sent={})
            _load_models(page, own)
            assert page.evaluate(_PICKS) == special

            # A list that did load and no longer has the model: the pick goes, with a word about it.
            gone = _catalog([model for model in _MANY if model != "o9-reasoner"])
            _load_models(page, gone)
            assert page.evaluate(_PICKS) == {"model": "gpt-6.1-sol", "effort": "Auto", "stored": [None, None], "sent": {},
                                             "toast": "o9-reasoner is no longer offered. Using gpt-6.1-sol."}
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


# Which menu is open, where the keyboard is, and what the filter holds.
_KEYBOARD = """() => {
    const open = document.querySelector('.picker-menu:not([hidden])');
    const focused = document.activeElement;
    const filter = open && open.querySelector('.picker-filter');
    return {
        open: open ? open.id.replace('PickerMenu', '') : null,
        focus: focused.id || focused.dataset.value || focused.className || focused.tagName,
        filter: filter ? filter.value : null,
        rows: open ? [...open.querySelectorAll('.picker-option')].map(row => row.dataset.value) : [],
        escapes: window.__escapes,
    };
}"""


def test_picker_menu_keyboard():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, page = _open(playwright, server)
            _load_models(page, _catalog())
            # What reaches the rest of the page: the menu's Escape must not.
            page.evaluate("window.__escapes = 0; document.addEventListener('keydown', event => { if (event.key === 'Escape') window.__escapes += 1; })")
            closed = {"open": None, "focus": "modelPickerBtn", "filter": None, "rows": [], "escapes": 0}

            # Escape with the focus on the button of the open menu.
            page.locator("#modelPickerBtn").click()
            page.evaluate("document.getElementById('modelPickerBtn').focus({preventScroll: true})")
            assert page.evaluate(_KEYBOARD)["open"] == "model"
            page.keyboard.press("Escape")
            assert page.evaluate(_KEYBOARD) == closed

            # Escape after a click on a part of the menu that takes no focus.
            page.locator("#modelPickerBtn").click()
            page.keyboard.type("no such model")
            page.locator("#modelPickerMenu .picker-empty").click()
            assert page.evaluate(_KEYBOARD) == {"open": "model", "focus": "BODY", "filter": "no such model", "rows": [], "escapes": 0}
            page.keyboard.press("Escape")
            assert page.evaluate(_KEYBOARD) == closed

            # With no menu open, Escape is the page's again.
            page.keyboard.press("Escape")
            assert page.evaluate(_KEYBOARD) == dict(closed, escapes=1)

            # Typing while a row has the focus goes on in the filter box.
            _open_by_key(page, "model")
            page.keyboard.press("ArrowDown")
            page.keyboard.press("ArrowDown")
            assert page.evaluate(_KEYBOARD)["focus"] == "demo-model-01"
            page.keyboard.type("lun")
            assert page.evaluate(_KEYBOARD) == {"open": "model", "focus": "picker-filter", "filter": "lun", "rows": ["gpt-6-luna"], "escapes": 1}
            page.keyboard.press("ArrowDown")
            assert page.evaluate(_KEYBOARD)["focus"] == "gpt-6-luna"
            page.keyboard.press("Backspace")
            page.keyboard.press("Backspace")
            page.keyboard.type("-")
            typed = page.evaluate(_KEYBOARD)
            assert typed["focus"] == "picker-filter" and typed["filter"] == "l-" and len(typed["rows"]) == 24, typed
            # Space on a row still chooses it.
            page.keyboard.press("ArrowDown")
            page.keyboard.press("ArrowDown")
            page.keyboard.press("Space")
            assert page.evaluate(_KEYBOARD) == dict(closed, escapes=1)
            assert page.evaluate("window.ModelPicker.payload()") == {"model": "demo-model-02"}
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_pick_made_in_another_tab_shows_here():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, alone = _open(playwright, server)
            # Two tabs of one browser profile: they share what the page stores.
            profile = browser.new_context(viewport={"width": 1280, "height": 720})
            tabs = []
            for _ in range(2):
                tab = profile.new_page()
                tab.goto(alone.url, wait_until="domcontentloaded")
                tab.evaluate("connectWebSocket = () => {}; scheduleWebSocketReconnect = () => {};")
                tabs.append(tab)
            first, second = tabs
            _load_models(first, _catalog())
            # The second tab knows fewer models, as one opened before the service added some.
            _load_models(second, _catalog([model for model in _MANY if model != "o9-reasoner"]))
            shown = "id => document.querySelector('#' + id + ' .picker-value').textContent"

            _pick(first, "gpt-6-luna", "high")
            second.wait_for_function("document.querySelector('#modelPickerBtn .picker-value').textContent === 'gpt-6-luna'")
            assert second.evaluate(shown, "effortPickerBtn") == "High"
            assert second.evaluate("window.ModelPicker.payload()") == {"model": "gpt-6-luna", "reasoning_effort": "high"}

            # A pick this tab's list does not have is not in use here, and is left alone.
            _pick(first, "o9-reasoner", "high")
            second.wait_for_function("document.querySelector('#modelPickerBtn .picker-value').textContent === 'gpt-6.1-sol'")
            assert second.evaluate("window.ModelPicker.payload()") == {"reasoning_effort": "high"}
            second.wait_for_timeout(200)
            for tab in (first, second):
                assert tab.evaluate("localStorage.getItem('copanion.model')") == "o9-reasoner"
            assert first.evaluate(shown, "modelPickerBtn") == "o9-reasoner"

            # And back: picking the default in the second tab clears the pick in both.
            _open_by_key(second, "model")
            second.keyboard.type("gpt-6.1-sol")
            second.keyboard.press("Enter")
            first.wait_for_function("document.querySelector('#modelPickerBtn .picker-value').textContent === 'gpt-6.1-sol'")
            assert first.evaluate("window.ModelPicker.payload()") == {"reasoning_effort": "high"}
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
