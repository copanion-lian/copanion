"""Playwright browser launch helpers."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict

from loguru import logger


def chromium_launch_options(*, headless: bool, args: list[str] | None = None) -> Dict[str, Any]:
    """Return Playwright Chromium launch options.

    ``playwright install chromium`` is not always reliable on constrained
    Windows/ARM64 machines. Operators can point Copanion at an existing
    Chrome/Chromium executable with either ``BROWSER_EXECUTABLE_PATH`` or
    ``PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH``.
    """
    options: Dict[str, Any] = {
        "headless": headless,
        "args": args or [],
    }
    executable_path = (
        os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH")
        or os.environ.get("BROWSER_EXECUTABLE_PATH")
    )
    if executable_path:
        path = Path(executable_path)
        if path.exists():
            options["executable_path"] = str(path)
            logger.info(f"Using external Chromium executable: {path}")
        else:
            logger.warning(
                f"Configured Chromium executable does not exist: {executable_path}"
            )
    return options
