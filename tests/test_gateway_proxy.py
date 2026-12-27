"""Gateway HTTP proxy: what a browser sends for a workspace file must reach the
worker unchanged, and what the worker answers must come back unchanged and
without being read into memory first.

The worker is either the real API app or a stub transport, reached in-process;
no ports are opened.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

import copanion.gateway as gateway
from copanion.api import server
from copanion.api.workspace_preview import PREVIEW_SANDBOX_CSP, workspace_raw_url


def _route_gateway_to(monkeypatch, transport) -> list:
    """Give the default user a ready worker whose traffic goes to ``transport``."""
    real_client = httpx.AsyncClient
    clients: list = []

    def worker_client(**kwargs):
        if "transport" in kwargs:  # a client the test itself opens
            return real_client(**kwargs)
        client = real_client(transport=transport, **kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(gateway.httpx, "AsyncClient", worker_client)
    monkeypatch.setitem(
        gateway.manager.workers, "default", gateway.WorkerInfo("default", 8123, status="ready")
    )
    return clients


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch) -> Path:
    base = tmp_path / "base"
    base.mkdir()
    monkeypatch.setenv("FILE_BASE_PATH", str(base))
    return base


@pytest.fixture
def gateway_app(workspace, monkeypatch):
    """The gateway in front of the real worker app."""
    _route_gateway_to(monkeypatch, httpx.ASGITransport(app=server.create_app()))
    return gateway.create_gateway_app()


def _write(base: Path, rel: str, data: "bytes | str") -> None:
    target = base / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        target.write_text(data, encoding="utf-8")
    else:
        target.write_bytes(data)


# ── Through the gateway to the real worker ──────────────────────────────


@pytest.mark.parametrize(
    "rel", ["site/annual report.html", "数据/报告 #1.html", "odd/what? & why#2.html"]
)
def test_raw_file_reaches_the_worker_and_keeps_its_headers(workspace, gateway_app, rel):
    _write(workspace, rel, "<h1>Report</h1>")
    client = TestClient(gateway_app)

    direct = TestClient(server.create_app()).get(workspace_raw_url(rel))
    proxied = client.get(workspace_raw_url(rel))

    assert proxied.status_code == 200
    assert proxied.text == "<h1>Report</h1>"
    assert proxied.headers["content-security-policy"] == PREVIEW_SANDBOX_CSP
    for name in (
        "content-type", "content-disposition", "content-length", "content-security-policy",
        "x-content-type-options", "cache-control", "etag", "last-modified", "accept-ranges",
    ):
        assert proxied.headers[name] == direct.headers[name], name


# ── Relaying: streamed, unmodified, and cleaned up ──────────────────────


class _WorkerBody(httpx.AsyncByteStream):
    """A worker body that can pause after its first chunk or break off."""

    def __init__(self, chunks, *, gate: "asyncio.Event | None" = None, fail=None):
        self.chunks = chunks
        self.gate = gate
        self.fail = fail
        self.closed = False

    async def __aiter__(self):
        for index, chunk in enumerate(self.chunks):
            if index and self.gate is not None:
                await self.gate.wait()
            yield chunk
        if self.fail is not None:
            raise self.fail

    async def aclose(self):
        self.closed = True


class _StubWorker(httpx.AsyncBaseTransport):
    def __init__(self, respond):
        self.respond = respond
        self.requests: list = []

    async def handle_async_request(self, request):
        self.requests.append(request)
        return self.respond(request)


async def _request_gateway(app, path, *, headers=(), on_send=None, disconnect=None):
    """Drive the gateway the way a server would; return the messages it sent."""
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"gateway.test"), *headers],
        "client": ("127.0.0.1", 50000),
        "server": ("gateway.test", 80),
    }
    sent: list = []
    request_delivered = False
    gone = disconnect or asyncio.Event()

    async def receive():
        nonlocal request_delivered
        if not request_delivered:
            request_delivered = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await gone.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)
        if on_send is not None:
            on_send(message)

    await app(scope, receive, send)
    return sent


def _body(messages) -> bytes:
    return b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")


async def test_body_is_relayed_while_the_worker_is_still_sending(monkeypatch):
    more = asyncio.Event()
    body = _WorkerBody([b"first-", b"second"], gate=more)
    worker = _StubWorker(lambda request: httpx.Response(
        200, headers=[("content-type", "video/mp4"), ("content-length", "12")], stream=body,
    ))
    clients = _route_gateway_to(monkeypatch, worker)
    first_chunk = asyncio.Event()

    def on_send(message):
        if message["type"] == "http.response.body" and message.get("body"):
            first_chunk.set()

    call = asyncio.create_task(_request_gateway(
        gateway.create_gateway_app(), "/workspace/raw/a b/clip#1.mp4",
        headers=[(b"range", b"bytes=0-")], on_send=on_send,
    ))
    await asyncio.wait_for(first_chunk.wait(), timeout=5)

    # The first chunk is out although the worker has not finished.
    assert not call.done() and not body.closed
    more.set()
    messages = await asyncio.wait_for(call, timeout=5)

    assert _body(messages) == b"first-second"
    assert messages[-1] == {"type": "http.response.body", "body": b"", "more_body": False}
    assert body.closed and clients[-1].is_closed
    forwarded = worker.requests[0]
    assert str(forwarded.url) == "http://127.0.0.1:8123/workspace/raw/a%20b/clip%231.mp4"
    assert forwarded.headers["range"] == "bytes=0-"
    assert forwarded.headers["host"] == "127.0.0.1:8123"
