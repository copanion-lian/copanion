import asyncio

import pytest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from copanion.core.bootstrap import create_browser_context
from copanion.core.exceptions import BrowserError
from copanion.tools.browser.tools import (
    FillTool,
    GetTextTool,
    ListInteractiveElementsTool,
    NavigateTool,
    ScreenshotTool,
)


@pytest.mark.asyncio
async def test_browser_creation_cancellation_cleans_partial_resources(monkeypatch):
    import playwright.async_api

    stopped = []
    closed = []

    class FakeBrowser:
        async def new_context(self, **_kwargs):
            raise asyncio.CancelledError()

        async def close(self):
            closed.append(True)

    class FakeChromium:
        async def launch(self, **_kwargs):
            return FakeBrowser()

    class FakePlaywright:
        chromium = FakeChromium()

        async def stop(self):
            stopped.append(True)

    class FakeStarter:
        async def start(self):
            return FakePlaywright()

    monkeypatch.setattr(
        playwright.async_api,
        "async_playwright",
        lambda: FakeStarter(),
    )

    with pytest.raises(asyncio.CancelledError):
        await create_browser_context()

    assert closed == [True]
    assert stopped == [True]


class _FakeContext:
    def __init__(self, pages):
        self.pages = pages
        self.created_pages = []

    async def new_page(self):
        page = _FakePage("", text="freshly navigated text")
        self.pages.append(page)
        self.created_pages.append(page)
        return page


class _FakePage:
    def __init__(self, url: str, text: str = "page text"):
        self.url = url
        self._text = text
        self.viewport_size = {"width": 1280, "height": 720}
        self.screenshot_kwargs = None
        self.fills = []

    async def title(self):
        return "OK"

    async def wait_for_load_state(self, *_args, **_kwargs):
        return None

    async def goto(self, url, *_args, **_kwargs):
        self.url = url
        return None

    async def inner_text(self, *_args, **_kwargs):
        return self._text

    async def fill(self, selector, text):
        self.fills.append((selector, text))

    def is_closed(self):
        return False

    async def set_viewport_size(self, viewport):
        self.viewport_size = viewport

    async def screenshot(self, **kwargs):
        self.screenshot_kwargs = kwargs
        Path(kwargs["path"]).write_bytes(b"fake png")

    async def evaluate(self, _js, _args):
        return [
            {
                "role": "link",
                "name": "Business",
                "css": "a[href='/business']",
                "href": "https://example.com/business",
                "kind": "link",
            }
        ]


class _BlockedPage(_FakePage):
    async def title(self):
        return "Access Denied"

    async def goto(self, url, *_args, **_kwargs):
        self.url = url
        return SimpleNamespace(status=403)


@pytest.fixture(autouse=True)
def reset_browser_tracking():
    NavigateTool._httpx_content_cache.clear()
    NavigateTool._last_navigated_url = None
    NavigateTool._url_to_page.clear()
    NavigateTool._current_browser_context = None
    yield
    NavigateTool._httpx_content_cache.clear()
    NavigateTool._last_navigated_url = None
    NavigateTool._url_to_page.clear()
    NavigateTool._current_browser_context = None


@pytest.mark.asyncio
async def test_get_text_navigates_when_requested_url_is_not_open():
    context = _FakeContext([])
    tool = GetTextTool(context)

    result = await tool.execute(selector="body", url="https://example.com/missing")

    assert result == "freshly navigated text"
    assert context.created_pages[0].url == "https://example.com/missing"
    assert NavigateTool._url_to_page["https://example.com/missing"] is context.created_pages[0]


@pytest.mark.asyncio
async def test_navigation_403_access_denied_is_not_reported_as_success():
    url = "https://example.com/blocked"
    page = _BlockedPage(url)
    NavigateTool._url_to_page[url] = page
    tool = NavigateTool(_FakeContext([page]))
    tool._fetch_with_httpx = AsyncMock(return_value=(False, "HTTP 403", ""))

    with pytest.raises(BrowserError, match="Blocked browser response"):
        await tool.execute(url=url)

    tool._fetch_with_httpx.assert_awaited_once_with(url)


@pytest.mark.asyncio
async def test_httpx_access_denied_title_is_not_cached(monkeypatch):
    response = SimpleNamespace(
        status_code=200,
        text="<html><title>Access Denied</title></html>",
    )
    client = AsyncMock()
    client.get.return_value = response
    client.__aenter__.return_value = client
    client.__aexit__.return_value = False
    monkeypatch.setattr("httpx.AsyncClient", lambda **_kwargs: client)

    success, error, content = await NavigateTool()._fetch_with_httpx(
        "https://example.com/blocked"
    )

    assert success is False
    assert error == "Blocked response: Access Denied"
    assert content == ""
    assert NavigateTool._httpx_content_cache == {}


@pytest.mark.parametrize(
    "title",
    ["Just a moment...", "CAPTCHA", "Verify you are human"],
)
def test_common_challenge_titles_are_blocked(title):
    assert NavigateTool._is_blocked_response(200, title)


@pytest.mark.asyncio
async def test_get_text_uses_recovered_shared_browser_context():
    url = "https://example.com/recovered"
    page = _FakePage(url, text="recovered page text")
    stale_context = _FakeContext([])
    recovered_context = _FakeContext([page])
    NavigateTool._current_browser_context = recovered_context
    NavigateTool._url_to_page[url] = page

    result = await GetTextTool(stale_context).execute(selector="body", url=url)

    assert result == "recovered page text"


@pytest.mark.asyncio
async def test_list_interactive_elements_uses_recovered_shared_browser_context():
    url = "https://example.com/recovered"
    page = _FakePage(url)
    stale_context = _FakeContext([])
    recovered_context = _FakeContext([page])
    NavigateTool._current_browser_context = recovered_context
    NavigateTool._last_navigated_url = url
    NavigateTool._url_to_page[url] = page

    result = await ListInteractiveElementsTool(stale_context).execute()

    assert "Interactive elements on https://example.com/recovered" in result
    assert "Business" in result


@pytest.mark.asyncio
async def test_fill_uses_recovered_shared_browser_context():
    url = "https://example.com/recovered-form"
    page = _FakePage(url)
    stale_context = _FakeContext([])
    recovered_context = _FakeContext([page])
    NavigateTool._current_browser_context = recovered_context
    NavigateTool._last_navigated_url = url
    NavigateTool._url_to_page[url] = page

    result = await FillTool(stale_context).execute(
        selector="input[name='q']",
        text="business news",
    )

    assert page.fills == [("input[name='q']", "business news")]
    assert result == "Successfully filled element: input[name='q']"


@pytest.mark.asyncio
async def test_screenshot_defaults_to_full_page_and_expands_viewport(tmp_path):
    url = "https://example.com/students"
    page = _FakePage(url)
    NavigateTool._last_navigated_url = url
    NavigateTool._url_to_page[url] = page

    result = await ScreenshotTool(
        _FakeContext([page]),
        output_dir=str(tmp_path),
    ).execute(filename="students.png")

    assert page.viewport_size == {"width": 1920, "height": 1080}
    assert page.screenshot_kwargs["full_page"] is True
    assert page.screenshot_kwargs["path"] == str(tmp_path / "students.png")
    assert "Capture mode: full page" in result


@pytest.mark.asyncio
async def test_screenshot_uses_recovered_shared_browser_context(tmp_path):
    url = "https://example.com/recovered-screenshot"
    page = _FakePage(url)
    stale_context = _FakeContext([])
    recovered_context = _FakeContext([page])
    NavigateTool._current_browser_context = recovered_context
    NavigateTool._last_navigated_url = url
    NavigateTool._url_to_page[url] = page

    result = await ScreenshotTool(
        stale_context,
        output_dir=str(tmp_path),
    ).execute(filename="recovered.png")

    assert page.screenshot_kwargs["path"] == str(tmp_path / "recovered.png")
    assert (tmp_path / "recovered.png").is_file()
    assert "Capture mode: full page" in result


@pytest.mark.asyncio
async def test_screenshot_absolute_filename_is_not_nested_under_tmp(tmp_path):
    url = "https://example.com/repo"
    page = _FakePage(url)
    NavigateTool._last_navigated_url = url
    NavigateTool._url_to_page[url] = page
    requested_path = tmp_path / "workspace" / "deliverables" / "repo.png"

    result = await ScreenshotTool(
        _FakeContext([page]),
        output_dir=str(tmp_path / "tmp"),
    ).execute(filename=str(requested_path))

    assert page.screenshot_kwargs["path"] == str(requested_path)
    assert requested_path.is_file()
    assert f"Local disk path (use this for follow-up tools like image2text): {requested_path}" in result
    assert "/download?path=" in result
    assert "/agent-files//" not in result


@pytest.mark.asyncio
async def test_screenshot_allows_viewport_only_override(tmp_path):
    url = "https://example.com/current-fold"
    page = _FakePage(url)
    NavigateTool._last_navigated_url = url
    NavigateTool._url_to_page[url] = page

    result = await ScreenshotTool(
        _FakeContext([page]),
        output_dir=str(tmp_path),
    ).execute(filename="fold.png", full_page="false")

    assert page.screenshot_kwargs["full_page"] is False
    assert "Capture mode: viewport only" in result


def test_screenshot_trims_trailing_blank_area(tmp_path):
    from PIL import Image, ImageDraw

    path = tmp_path / "blank_tail.png"
    img = Image.new("RGB", (400, 900), "white")
    draw = ImageDraw.Draw(img)
    draw.rectangle((40, 40, 360, 340), fill=(240, 240, 240), outline=(0, 120, 215))
    draw.text((60, 180), "Students", fill=(0, 0, 0))
    img.save(path)

    trimmed, size = ScreenshotTool._trim_trailing_blank_area(
        str(path),
        enabled=True,
        margin_px=64,
        min_blank_px=160,
    )

    assert trimmed is True
    assert size is not None
    assert size[0] == 400
    assert 360 <= size[1] <= 430


def test_screenshot_does_not_trim_viewport_only_image(tmp_path):
    from PIL import Image

    path = tmp_path / "viewport.png"
    Image.new("RGB", (400, 900), "white").save(path)

    trimmed, size = ScreenshotTool._trim_trailing_blank_area(
        str(path),
        enabled=False,
    )

    assert trimmed is False
    assert size is None


@pytest.mark.asyncio
async def test_browser_context_does_not_force_document_headers_for_subresources(monkeypatch):
    captured = {}

    class _FakeChromium:
        async def launch(self, **kwargs):
            return _FakeBrowser()

    class _FakeBrowser:
        async def new_context(self, **kwargs):
            captured.update(kwargs)
            return object()

    class _FakePlaywright:
        def __init__(self):
            self.chromium = _FakeChromium()

    class _FakeStarter:
        async def start(self):
            return _FakePlaywright()

    import playwright.async_api as playwright_async_api

    monkeypatch.setattr(
        playwright_async_api,
        "async_playwright",
        lambda: _FakeStarter(),
    )

    playwright, browser, context = await create_browser_context(
        headless=True,
        viewport_width=1920,
        viewport_height=1080,
    )

    headers = captured["extra_http_headers"]
    assert headers == {"Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"}
    assert "Sec-Fetch-Dest" not in headers
    assert "Accept" not in headers
    assert "Accept-Encoding" not in headers
    assert captured["viewport"] == {"width": 1920, "height": 1080}
