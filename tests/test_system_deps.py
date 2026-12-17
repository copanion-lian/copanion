from copanion import system_deps


class _Page:
    def set_content(self, content: str) -> None:
        self.content = content

    def title(self) -> str:
        return "copanion-browser-smoke"


class _Browser:
    version = "test-browser"

    def new_page(self) -> _Page:
        return _Page()

    def close(self) -> None:
        pass


class _Playwright:
    class _Chromium:
        def launch(self, *, headless: bool) -> _Browser:
            assert headless is True
            return _Browser()

    chromium = _Chromium()


class _PlaywrightContext:
    def __enter__(self) -> _Playwright:
        return _Playwright()

    def __exit__(self, *args: object) -> None:
        pass


def test_check_playwright_launches_browser(capsys) -> None:
    assert system_deps.check_playwright(_PlaywrightContext) is True
    assert "launched version test-browser" in capsys.readouterr().out


def test_check_playwright_reports_launch_failure(capsys) -> None:
    def fail() -> _PlaywrightContext:
        raise RuntimeError("browser payload missing")

    assert system_deps.check_playwright(fail) is False
    output = capsys.readouterr().out
    assert "browser payload missing" in output
    assert "playwright install chromium" in output
