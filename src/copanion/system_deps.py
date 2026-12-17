"""Executable checks for Copanion's non-Python runtime dependencies."""

from __future__ import annotations

import argparse
import platform
import subprocess
from collections.abc import Callable, Sequence
from typing import Any


def check_fonts() -> bool | None:
    """Check whether CJK fonts are available on the current platform."""
    system = platform.system()
    if system == "Linux":
        try:
            result = subprocess.run(
                ["fc-list", ":lang=zh"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired):
            print("WARN CJK fonts: cannot check (fontconfig unavailable)")
            return None
        if result.stdout.strip():
            print("OK   CJK fonts: installed")
            return True
        print("FAIL CJK fonts: not found")
        print("     Install: sudo apt-get install -y fonts-noto-cjk fonts-wqy-zenhei")
        return False
    if system in {"Darwin", "Windows"}:
        print(f"OK   CJK fonts: provided by {system}")
        return True
    print(f"WARN CJK fonts: unsupported platform check ({system})")
    return None


def check_playwright(
    playwright_factory: Callable[[], Any] | None = None,
) -> bool:
    """Launch Chromium to verify that package, payload, and system libs match."""
    if playwright_factory is None:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            print("FAIL Playwright: Python package is not installed")
            return False
        playwright_factory = sync_playwright

    try:
        with playwright_factory() as playwright:
            browser = playwright.chromium.launch(headless=True)
            try:
                page = browser.new_page()
                page.set_content("<title>copanion-browser-smoke</title>")
                if page.title() != "copanion-browser-smoke":
                    raise RuntimeError("Chromium page smoke returned an unexpected title")
                version = browser.version
            finally:
                browser.close()
    except Exception as exc:
        first_line = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
        print(f"FAIL Playwright Chromium: {first_line}")
        print("     Install payload: python -m playwright install chromium")
        print("     Install Linux libs: python -m playwright install-deps chromium")
        return False

    print(f"OK   Playwright Chromium: launched version {version}")
    return True


def main(argv: Sequence[str] | None = None) -> int:
    """Run dependency checks and return a shell-compatible status code."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skip-fonts", action="store_true")
    parser.add_argument("--skip-browser", action="store_true")
    args = parser.parse_args(argv)

    checks: list[bool | None] = []
    if not args.skip_fonts:
        checks.append(check_fonts())
    if not args.skip_browser:
        checks.append(check_playwright())

    failed = any(result is False for result in checks)
    print("Environment checks failed." if failed else "Environment checks passed.")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
