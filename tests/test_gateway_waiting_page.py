"""The page the multi-user gateway shows while a user's worker starts."""

from __future__ import annotations

import re
from pathlib import Path

from copanion.gateway import make_waiting_page

FRONTEND = Path(__file__).resolve().parents[1] / "frontend"


def test_name_and_error_are_shown_as_text():
    page = make_waiting_page(
        "<img src=x onerror=alert(1)>",
        status="error",
        error_msg="<script>alert(2)</script> worker exited",
    )
    assert "<img src=x" not in page
    assert "Hi, &lt;img src=x onerror=alert(1)&gt;" in page
    assert "<script>alert(2)" not in page
    assert "&lt;script&gt;alert(2)&lt;/script&gt; worker exited" in page


def test_error_text_only_appears_when_startup_failed():
    assert "Startup ran into a problem" not in make_waiting_page("Alice", status="starting", error_msg="boom")
    assert "Startup ran into a problem" in make_waiting_page("Alice", status="error", error_msg="boom")


def test_page_uses_files_the_app_ships():
    page = make_waiting_page("Alice Bob")
    assert "Hi, Alice Bob" in page
    # Same theme choice as the app: the saved one, else the system's.
    assert "localStorage.getItem('theme')" in page and "prefers-color-scheme: dark" in page
    used = set(re.findall(r"/chat-static/([\w./-]+)", page))
    assert {"assets/logo-black.png", "assets/logo-white.png"} <= used
    assert any(name.endswith(".woff2") for name in used)
    for name in used:
        assert (FRONTEND / name).is_file(), name
