"""The page the multi-user gateway shows while a user's worker starts."""

from __future__ import annotations


from copanion.gateway import make_waiting_page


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
