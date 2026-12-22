"""Gateway HTTP proxy: what a browser sends for a workspace file must reach the
worker unchanged, and what the worker answers must come back unchanged and
without being read into memory first.

The worker is either the real API app or a stub transport, reached in-process;
no ports are opened.
"""

from __future__ import annotations

import asyncio
import gzip
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

import copanion.gateway as gateway
from copanion.api import server
from copanion.api.workspace_preview import PREVIEW_SANDBOX_CSP, workspace_raw_url

PDF_BYTES = b"%PDF-1.7\n" + bytes(range(256)) * 8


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


def test_worker_url_keeps_reserved_characters_inside_the_path():
    url = gateway._worker_url(8123, "workspace/raw/a b/c#d?e%20f/报告.html", "x=1&y=a%20b")

    assert url == (
        "http://127.0.0.1:8123/workspace/raw/a%20b/c%23d%3Fe%2520f/"
        "%E6%8A%A5%E5%91%8A.html?x=1&y=a%20b"
    )
    assert gateway._worker_url(8123, "api/models") == "http://127.0.0.1:8123/api/models"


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


def test_range_head_and_revalidation_pass_through(workspace, gateway_app):
    _write(workspace, "papers/draft #2.pdf", PDF_BYTES)
    client = TestClient(gateway_app)
    url = workspace_raw_url("papers/draft #2.pdf")

    partial = client.get(url, headers={"Range": "bytes=10-19"})
    head = client.head(url)
    unchanged = client.get(url, headers={"If-None-Match": head.headers["etag"]})

    assert partial.status_code == 206
    assert partial.content == PDF_BYTES[10:20]
    assert partial.headers["content-range"] == f"bytes 10-19/{len(PDF_BYTES)}"
    assert partial.headers["content-type"] == "application/pdf"
    assert (head.status_code, head.content) == (200, b"")
    assert head.headers["content-length"] == str(len(PDF_BYTES))
    assert (unchanged.status_code, unchanged.content) == (304, b"")


def test_content_endpoint_urls_work_through_the_gateway(workspace, gateway_app):
    rel = "figs/plot a&b #2.png"
    _write(workspace, rel, b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
    client = TestClient(gateway_app)

    payload = client.get("/workspace/content", params={"path": rel}).json()

    assert payload["raw_url"] == workspace_raw_url(rel)
    assert client.get(payload["raw_url"]).headers["content-type"] == "image/png"
    assert client.get(payload["download_url"]).status_code == 200


async def test_names_containing_percent_escapes_survive_the_gateway(workspace, gateway_app):
    # Requested with httpx's ASGI transport: Starlette's TestClient unquotes
    # the path twice, a real server (and this transport) once.
    rel = "odd/literal%20escape %41.txt"
    _write(workspace, rel, "exact name")
    transport = httpx.ASGITransport(app=gateway_app)

    async with httpx.AsyncClient(transport=transport, base_url="http://gateway.test") as http:
        response = await http.get(workspace_raw_url(rel))

    assert response.status_code == 200
    assert response.text == "exact name"


def test_routes_the_gateway_does_not_know_reach_the_worker(monkeypatch):
    worker = FastAPI()

    @worker.get("/api/models")
    async def models(provider: str = ""):
        response = JSONResponse({"models": [{"id": "m-1"}], "provider": provider})
        response.headers["x-model-source"] = "endpoint"
        return response

    _route_gateway_to(monkeypatch, httpx.ASGITransport(app=worker))
    client = TestClient(gateway.create_gateway_app())

    response = client.get("/api/models", params={"provider": "a b&c"})

    assert response.status_code == 200
    assert response.json() == {"models": [{"id": "m-1"}], "provider": "a b&c"}
    assert response.headers["x-model-source"] == "endpoint"
    assert response.headers["content-type"] == "application/json"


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


def _headers(messages) -> list:
    return [(k.decode(), v.decode()) for k, v in messages[0]["headers"]]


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


async def test_worker_headers_and_encoded_bytes_are_passed_on_unmodified(monkeypatch):
    compressed = gzip.compress(b"body " * 400)
    body = _WorkerBody([compressed[:40], compressed[40:]])
    worker = _StubWorker(lambda request: httpx.Response(
        200,
        headers=[
            ("Content-Type", "text/plain; charset=utf-8"),
            ("Content-Encoding", "gzip"),
            ("Content-Length", str(len(compressed))),
            ("Link", "<a.css>; rel=preload"),
            ("Link", "<b.js>; rel=preload"),
            ("Content-Security-Policy", PREVIEW_SANDBOX_CSP),
            ("Connection", "keep-alive"),
            ("Keep-Alive", "timeout=5"),
            ("Transfer-Encoding", "chunked"),
        ],
        stream=body,
    ))
    _route_gateway_to(monkeypatch, worker)

    messages = await _request_gateway(gateway.create_gateway_app(), "/workspace/raw/big.log")

    headers = _headers(messages)
    assert messages[0]["status"] == 200
    # Still compressed, so the worker's length and encoding remain true.
    assert _body(messages) == compressed
    assert ("content-encoding", "gzip") in headers
    assert ("content-length", str(len(compressed))) in headers
    assert [v for k, v in headers if k == "link"] == ["<a.css>; rel=preload", "<b.js>; rel=preload"]
    assert ("content-security-policy", PREVIEW_SANDBOX_CSP) in headers
    assert not {"connection", "keep-alive", "transfer-encoding"} & {k for k, _ in headers}


async def test_worker_connection_is_released_when_the_client_leaves(monkeypatch):
    never = asyncio.Event()
    body = _WorkerBody([b"first", b"never sent"], gate=never)
    worker = _StubWorker(lambda request: httpx.Response(200, stream=body))
    clients = _route_gateway_to(monkeypatch, worker)
    client_gone = asyncio.Event()

    def on_send(message):
        if message["type"] == "http.response.body" and message.get("body"):
            client_gone.set()

    messages = await asyncio.wait_for(
        _request_gateway(
            gateway.create_gateway_app(), "/workspace/raw/video.mp4",
            on_send=on_send, disconnect=client_gone,
        ),
        timeout=5,
    )
    await asyncio.sleep(0)

    assert _body(messages) == b"first"
    assert body.closed and clients[-1].is_closed


async def test_broken_worker_stream_fails_the_request_and_is_cleaned_up(monkeypatch):
    body = _WorkerBody([b"partial"], fail=httpx.ReadError("worker went away"))
    worker = _StubWorker(lambda request: httpx.Response(
        200, headers=[("content-length", "1000")], stream=body,
    ))
    clients = _route_gateway_to(monkeypatch, worker)
    sent: list = []

    with pytest.raises(httpx.ReadError):
        await _request_gateway(
            gateway.create_gateway_app(), "/workspace/raw/big.bin", on_send=sent.append,
        )

    # Fewer bytes than the declared length went out, which the server and the
    # browser both treat as a failed transfer.
    assert _body(sent) == b"partial"
    assert ("content-length", "1000") in _headers(sent)
    assert body.closed and clients[-1].is_closed


def test_unreachable_worker_is_a_502_and_leaks_no_client(monkeypatch):
    def refuse(request):
        raise httpx.ConnectError("connection refused")

    clients = _route_gateway_to(monkeypatch, _StubWorker(refuse))

    response = TestClient(gateway.create_gateway_app()).get("/workspace/raw/a.txt")

    assert response.status_code == 502
    assert response.json() == {"error": "Worker is not reachable"}
    assert clients[-1].is_closed


def test_user_without_a_ready_worker_gets_503():
    response = TestClient(gateway.create_gateway_app()).get("/workspace/raw/a.txt")

    assert response.status_code == 503
    assert response.json() == {"error": "Worker not ready", "status": "not_started"}
