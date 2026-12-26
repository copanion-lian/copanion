"""Which of the page's files a browser may keep, in both ways of serving it."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from copanion import gateway
from copanion.api.server import create_app

FONT = "/chat-static/vendor/fonts/InstrumentSans-latin-wght-normal.woff2"
NO_STORE = "no-cache, no-store, must-revalidate"


@pytest.fixture(params=["server", "gateway"])
def client(request):
    # Without entering the client, the apps' startup work (browsers, workers)
    # is left out; the static routes do not need it.
    app = create_app() if request.param == "server" else gateway.create_gateway_app()
    return TestClient(app)


def test_bundled_fonts_may_be_kept_for_a_day(client):
    response = client.get(FONT)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "public, max-age=86400"
    assert "pragma" not in response.headers

    again = client.get(FONT, headers={"If-None-Match": response.headers["etag"]})
    assert again.status_code == 304
    assert again.headers["cache-control"] == "public, max-age=86400"


@pytest.mark.parametrize("path", ["/chat-static/app.js", "/chat-static/styles.css", "/chat-static/vendor/marked.min.js"])
def test_page_code_is_fetched_every_time(client, path):
    response = client.get(path)
    assert response.status_code == 200
    assert response.headers["cache-control"] == NO_STORE


def test_a_missing_font_is_not_remembered(client):
    response = client.get("/chat-static/vendor/fonts/missing.woff2")
    assert response.status_code == 404
    assert response.headers["cache-control"] == NO_STORE
