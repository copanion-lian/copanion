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
