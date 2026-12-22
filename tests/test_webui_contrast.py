"""Browser checks that small text can be read: secondary text against the
backgrounds it sits on, and text on the error-coloured button fill."""

from __future__ import annotations

from playwright.sync_api import sync_playwright

from tests.test_webui_run_states import _open, _serve

# The colours as the browser resolves them, from real elements and from the
# tokens at the top of styles.css.
_COLOURS = """() => {
    const probe = document.createElement('span');
    document.body.appendChild(probe);
    const resolve = value => {
        probe.style.color = value;
        return getComputedStyle(probe).color;
    };
    const root = getComputedStyle(document.documentElement);
    const token = name => resolve(root.getPropertyValue(name).trim());
    const out = {};
    for (const name of ['--bg-0', '--bg-1', '--surface', '--code-bg', '--text-0', '--text-1', '--text-2', '--syn-comment']) {
        out[name] = token(name);
    }
    probe.remove();
    const heading = document.querySelector('.history-section h3');
    out.heading = getComputedStyle(heading).color;
    out.placeholder = getComputedStyle(document.getElementById('messageInput'), '::placeholder').color;
    const button = document.querySelector('#deleteSessionDialog [data-action="delete"]');
    out.deleteText = getComputedStyle(button).color;
    out.deleteFill = getComputedStyle(button).backgroundColor;
    return out;
}"""


def _channels(colour):
    inside = colour[colour.index("(") + 1:colour.index(")")]
    return [float(part) for part in inside.replace(",", " ").replace("/", " ").split()][:3]


def _luminance(colour):
    def linear(value):
        value /= 255
        return value / 12.92 if value <= 0.03928 else ((value + 0.055) / 1.055) ** 2.4

    red, green, blue = (linear(value) for value in _channels(colour))
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def _contrast(first, second):
    lighter, darker = sorted((_luminance(first), _luminance(second)), reverse=True)
    return (lighter + 0.05) / (darker + 0.05)


def test_secondary_text_and_the_delete_button_meet_4_5_to_1_in_both_themes():
    server, thread = _serve()
    try:
        with sync_playwright() as playwright:
            browser, page = _open(playwright, server)
            page.evaluate("void confirmSessionDeletion({title: 'A conversation', sessionId: 'none'})")
            page.wait_for_selector("#deleteSessionDialog[open]")
            for theme in ("light", "dark"):
                page.evaluate("theme => document.documentElement.setAttribute('data-theme', theme)", theme)
                page.wait_for_timeout(250)   # colours fade from one theme to the other
                found = page.evaluate(_COLOURS)
                # The elements really use the token.
                assert found["heading"] == found["--text-2"], (theme, found)
                assert found["placeholder"] == found["--text-2"], (theme, found)
                for background in ("--bg-0", "--bg-1", "--surface"):
                    ratio = _contrast(found["--text-2"], found[background])
                    assert ratio >= 4.5, (theme, background, round(ratio, 2))
                assert _contrast(found["--syn-comment"], found["--code-bg"]) >= 4.5, theme
                # Still a step below the text above it.
                for background in ("--bg-0", "--bg-1"):
                    quiet = _contrast(found["--text-2"], found[background])
                    middle = _contrast(found["--text-1"], found[background])
                    strong = _contrast(found["--text-0"], found[background])
                    assert middle / quiet >= 1.35 and strong / middle >= 1.35, (theme, background, quiet, middle, strong)
                ratio = _contrast(found["deleteText"], found["deleteFill"])
                assert ratio >= 4.5, (theme, "Delete permanently", round(ratio, 2), found)
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
