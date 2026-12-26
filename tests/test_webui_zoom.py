"""Browser checks for zooming a file in the side panel.

A pinch over the page must never zoom the app itself: over an open file it
zooms that file, elsewhere it does nothing. The server's own app serves the
page and the files (its agent never starts), because an HTML page only takes
part with the lines the raw route adds to it.
"""

from __future__ import annotations

import re
import socket
import threading
import time
import urllib.request
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path

import pytest
import uvicorn
from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright

from copanion.api import server
from copanion.api.workspace_preview import PREVIEW_SANDBOX_CSP

PINCH = "copanion-preview-zoom"


def _pdf(pages: int) -> bytes:
    """A small PDF with a line of text on each page."""
    objects = ["<< /Type /Catalog /Pages 2 0 R >>"]
    kids = " ".join(f"{4 + 2 * index} 0 R" for index in range(pages))
    objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {pages} >>")
    objects.append("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    for index in range(pages):
        text = f"BT /F1 24 Tf 72 700 Td (This is page {index + 1}) Tj ET"
        objects.append(
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {5 + 2 * index} 0 R >>"
        )
        objects.append(f"<< /Length {len(text)} >>\nstream\n{text}\nendstream")
    out = b"%PDF-1.4\n"
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n{body}\nendobj\n".encode()
    start = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets)
    return out + f"trailer << /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{start}\n%%EOF\n".encode()


PDF_VIEW = (Path(__file__).parents[1] / "frontend/pdf_view.js").read_text(encoding="utf-8")
PDF_CDN = re.search(r"const BASE = '([^']+)'", PDF_VIEW).group(1)
PDF_SCRIPTS = re.findall(r"\['([^']+)', 'sha384-", PDF_VIEW)


@lru_cache(maxsize=None)
def _from_cdn(address):
    with urllib.request.urlopen(address, timeout=120) as response:
        return response.read(), response.headers["Content-Type"]


def _use_pdf_library(page):
    """The PDF library comes from a CDN: fetched once here, not by each new
    browser. Without a network there is none."""
    try:
        for name in ["package.json", *PDF_SCRIPTS]:
            _from_cdn(PDF_CDN + name)
    except OSError as error:
        pytest.skip(f"cannot reach the CDN of the PDF library: {error}")

    def answer(route):
        body, kind = _from_cdn(route.request.url)
        route.fulfill(body=body, content_type=kind, headers={"access-control-allow-origin": "*"})

    page.route(f"{PDF_CDN}**", answer)


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    base = tmp_path / "base"
    base.mkdir()
    monkeypatch.setenv("FILE_BASE_PATH", str(base))
    (base / "code.py").write_text("print('one line')\n" * 200)
    (base / "notes.md").write_text("# Notes\n\n" + "Some words to read. " * 40)
    (base / "table.csv").write_text("a,b\n1,2\n")
    (base / "page.html").write_text("<!doctype html><title>t</title><h1>Page</h1>")
    (base / "drawing.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="120" height="80"><rect width="120" height="80"/></svg>'
    )
    (base / "paper.pdf").write_bytes(_pdf(6))
    (base / "broken.pdf").write_bytes(b"%PDF-1.4\nnothing here\n\xff\x00")
    return base


@contextmanager
def _page(workspace):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    running = uvicorn.Server(uvicorn.Config(
        server.create_app(), host="127.0.0.1", port=port, lifespan="off", log_level="error"))
    thread = threading.Thread(target=running.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 15
        while not running.started and time.monotonic() < deadline:
            time.sleep(0.05)
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 1280, "height": 720})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
            yield page
            assert errors == []
            browser.close()
    finally:
        running.should_exit = True
        thread.join(timeout=5)


def _open(page, name, ready):
    page.evaluate("path => Preview.open(path)", name)
    page.wait_for_selector(f"#viewerContent {ready}")
    # The panel slides open the first time.
    page.wait_for_function("document.getElementById('rightPanel').getAnimations().length === 0")
    box = page.locator("#viewerContent").bounding_box()
    return box["x"] + box["width"] / 2, box["y"] + box["height"] / 2


def _pinch(page, x, y, factor):
    """What a trackpad pinch is to the browser."""
    page.context.new_cdp_session(page).send("Input.synthesizePinchGesture", {
        "x": x, "y": y, "scaleFactor": factor, "gestureSourceType": "mouse"})


def _level(page):
    return int(page.locator("#viewerZoomLevel").text_content().rstrip("%"))


def _wait_level(page, test):
    page.wait_for_function(
        "test => { const z = parseInt(document.getElementById('viewerZoomLevel').textContent); return eval(test); }",
        arg=test,
    )


_APP_ZOOM = "window.visualViewport.scale"

FILES = [
    ("code.py", ".code-view"),
    ("notes.md", ".rendered-md"),
    ("table.csv", ".viewer-table"),
    ("drawing.svg", ".viewer-image"),
    ("page.html", ".viewer-frame"),
    ("paper.pdf", ".pdf-scroll .textLayer span"),
]


@pytest.mark.parametrize("name, ready", FILES)
def test_a_pinch_zooms_the_open_file_and_never_the_app(workspace, name, ready):
    with _page(workspace) as page:
        if name == "paper.pdf":
            _use_pdf_library(page)
        x, y = _open(page, name, ready)
        page.wait_for_timeout(200)
        before = page.locator(f"#viewerContent {ready}").first.bounding_box()
        _pinch(page, x, y, 1.6)
        _wait_level(page, "z > 130")
        assert page.evaluate(_APP_ZOOM) == pytest.approx(1), name
        if name in {"drawing.svg", "code.py"}:
            after = page.locator(f"#viewerContent {ready}").first.bounding_box()
            assert after["height"] > before["height"] * 1.3, name

        # The browser's own shortcuts do the same while the pointer is there.
        page.mouse.move(x, y)
        page.wait_for_timeout(200)
        page.keyboard.press("Control+0")
        _wait_level(page, "z === 100")
        page.keyboard.press("Control+Equal")
        _wait_level(page, "z === 110")
        page.locator('#viewerZoom [data-zoom="-1"]').click()
        _wait_level(page, "z === 100")

        # Nothing to zoom under the pointer: the pinch is swallowed.
        for selector in ("#sidebar", "#messagesContainer", "#messageInput"):
            box = page.locator(selector).bounding_box()
            _pinch(page, box["x"] + box["width"] / 2, box["y"] + box["height"] / 2, 1.8)
            page.wait_for_timeout(200)
            assert page.evaluate(_APP_ZOOM) == pytest.approx(1), selector
        assert _level(page) == 100


def test_shortcuts_stay_with_the_browser_away_from_a_file(workspace):
    with _page(workspace) as page:
        _open(page, "code.py", ".code-view")
        page.evaluate("""() => {
            window.__held = [];
            window.addEventListener('keydown', event => window.__held.push(event.defaultPrevented));
        }""")
        page.locator("#messageInput").click()
        page.keyboard.press("Control+Minus")
        assert page.evaluate("window.__held.pop()") is False
        assert _level(page) == 100

        # The same once the pointer has left a previewed page.
        x, y = _open(page, "page.html", ".viewer-frame")
        page.wait_for_timeout(300)
        page.mouse.move(x, y)
        page.wait_for_timeout(200)
        page.keyboard.press("Control+Minus")
        _wait_level(page, "z === 90")
        assert page.evaluate("window.__held.pop()") is True
        page.locator("#messageInput").hover()
        page.wait_for_timeout(200)
        page.keyboard.press("Control+Minus")
        assert page.evaluate("window.__held.pop()") is False
        assert _level(page) == 90


def test_each_tab_keeps_its_zoom_and_a_pdf_its_page(workspace):
    with _page(workspace) as page:
        _use_pdf_library(page)
        x, y = _open(page, "paper.pdf", ".pdf-scroll .textLayer span")
        assert page.locator("#viewerPage").text_content() == "Page 1 of 6"
        # How far 2400 px reaches depends on the panel's width.
        page.wait_for_timeout(300)
        # As wide as the panel, and no wider.
        assert page.evaluate("(s => s.scrollWidth <= s.clientWidth)(document.querySelector('.pdf-scroll'))")
        page.evaluate("document.querySelector('.pdf-scroll').scrollTop = 2400")
        page.wait_for_function("document.getElementById('viewerPage').textContent === 'Page 4 of 6'")
        _pinch(page, x, y, 1.5)
        _wait_level(page, "z > 130")
        level = _level(page)

        _open(page, "code.py", ".code-view")
        assert _level(page) == 100
        _open(page, "paper.pdf", ".pdf-scroll .textLayer span")
        page.wait_for_function("document.getElementById('viewerPage').textContent === 'Page 4 of 6'")
        assert _level(page) == level
        # The library's class names must not reach the app.
        assert page.evaluate("document.getElementById('sidebar').offsetWidth") == 252


def test_a_pdf_that_cannot_be_drawn_falls_back(workspace):
    with _page(workspace) as page:
        _use_pdf_library(page)
        _open(page, "broken.pdf", ":is(iframe.viewer-frame, .viewer-offer)")
        assert page.locator(".pdf-view").count() == 0
        assert page.locator("#viewerZoom").is_hidden()


@pytest.mark.parametrize("answer", ["none", "another script"])
def test_a_pdf_opens_without_the_library(workspace, answer):
    with _page(workspace) as page:
        if answer == "none":
            page.route(f"{PDF_CDN}**", lambda route: route.abort())
        else:
            page.route(f"{PDF_CDN}**", lambda route: route.fulfill(
                body="window.__ran = true; export default 1;", content_type="text/javascript",
                headers={"access-control-allow-origin": "*"},
            ))
        _open(page, "paper.pdf", ":is(iframe.viewer-frame, .viewer-offer)")
        assert page.locator(".pdf-view").count() == 0
        assert page.evaluate("window.__ran === undefined"), "a script with another hash ran"


def test_only_the_panel_gets_the_added_lines(workspace):
    client = TestClient(server.create_app())
    plain = client.get("/workspace/raw/page.html")
    assert plain.content == (workspace / "page.html").read_bytes()

    for response in (
        client.get("/workspace/raw/page.html?panel=1"),
        client.get("/workspace/raw/page.html", headers={"Sec-Fetch-Dest": "iframe"}),
    ):
        assert response.content.startswith(plain.content) and PINCH in response.text
        assert response.headers["content-security-policy"] == PREVIEW_SANDBOX_CSP
        assert response.headers["cache-control"] == "no-store"
        assert "etag" not in response.headers

    # Text the lines would garble or break, and everything that is no page.
    (workspace / "wide.html").write_bytes("<h1>宽</h1>".encode("utf-16"))
    (workspace / "strict.xhtml").write_text('<html xmlns="http://www.w3.org/1999/xhtml"/>')
    for name in ("wide.html", "strict.xhtml", "drawing.svg", "code.py", "paper.pdf"):
        response = client.get(f"/workspace/raw/{name}?panel=1")
        assert response.content == (workspace / name).read_bytes(), name
