from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

import copanion.gateway as gateway


def test_worker_websocket_circuit_opens_and_recovers(monkeypatch) -> None:
    monkeypatch.setattr(gateway, "WORKER_WS_FAILURE_THRESHOLD", 2)
    monkeypatch.setattr(gateway, "WORKER_WS_CIRCUIT_COOLDOWN", 30.0)
    worker = gateway.WorkerInfo("user", 8123)

    worker.record_ws_connect_failure()
    assert worker.ws_circuit_retry_after() == 0

    worker.record_ws_connect_failure()
    assert worker.ws_circuit_retry_after() > 0

    worker.record_ws_connect_success()
    assert worker.ws_connect_failures == 0
    assert worker.ws_circuit_retry_after() == 0


@pytest.mark.asyncio
async def test_gateway_send_queue_times_out_slow_peer(monkeypatch) -> None:
    monkeypatch.setattr(gateway, "WS_SEND_TIMEOUT", 0.01)
    queue: asyncio.Queue = asyncio.Queue(maxsize=1)
    queue.put_nowait("message")

    async def slow_send(_message) -> None:
        await asyncio.sleep(10)

    with pytest.raises(TimeoutError, match="timed out sending to client"):
        await gateway._send_queue_worker(queue, slow_send, "client")


def test_gateway_send_queue_is_bounded() -> None:
    queue: asyncio.Queue = asyncio.Queue(maxsize=1)
    gateway._queue_message(queue, "first", "client")

    with pytest.raises(RuntimeError, match="reached 1 messages"):
        gateway._queue_message(queue, "second", "client")


def test_gateway_disables_frontend_asset_cache() -> None:
    with TestClient(gateway.create_gateway_app()) as client:
        response = client.get("/chat-static/app.js")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-cache, no-store, must-revalidate"


def test_gateway_announces_backend_ready_after_worker_handshake(monkeypatch) -> None:
    worker = gateway.WorkerInfo("user", 8123, status="ready")
    connect_kwargs = {}
    connect_urls = []

    async def get_or_create(_raw_user_id: str):
        return worker

    class FakeBackend:
        async def send(self, _message) -> None:
            return None

        async def close(self) -> None:
            return None

        def __aiter__(self):
            return self

        async def __anext__(self):
            await asyncio.Future()

    async def connect(url: str, **kwargs):
        connect_urls.append(url)
        connect_kwargs.update(kwargs)
        return FakeBackend()

    monkeypatch.setattr(gateway.manager, "get_or_create", get_or_create)
    monkeypatch.setattr("websockets.connect", connect)

    with TestClient(gateway.create_gateway_app()) as client:
        with client.websocket_connect("/ws?user_id=user") as websocket:
            assert websocket.receive_json() == {"type": "backend_ready"}

    assert connect_kwargs["open_timeout"] == 60
    assert connect_kwargs["ping_timeout"] == 60
    assert connect_kwargs["ping_interval"] == 20
    assert connect_urls[0].startswith("ws://127.0.0.1:8123/ws?proxy_connection_id=")


def test_gateway_drains_final_backend_message_before_normal_close(monkeypatch) -> None:
    worker = gateway.WorkerInfo("user", 8123, status="ready")
    original_send_worker = gateway._send_queue_worker

    async def get_or_create(_raw_user_id: str):
        return worker

    class FakeBackend:
        def __init__(self) -> None:
            self.messages = iter(["final-result"])

        async def send(self, _message) -> None:
            return None

        async def close(self) -> None:
            return None

        def __aiter__(self):
            return self

        async def __anext__(self):
            try:
                return next(self.messages)
            except StopIteration:
                raise StopAsyncIteration

    async def connect(_url: str, **_kwargs):
        return FakeBackend()

    async def delayed_send_worker(queue, send, peer):
        if peer == "client":
            await asyncio.sleep(0.05)
        await original_send_worker(queue, send, peer)

    monkeypatch.setattr(gateway.manager, "get_or_create", get_or_create)
    monkeypatch.setattr(gateway, "_send_queue_worker", delayed_send_worker)
    monkeypatch.setattr("websockets.connect", connect)

    with TestClient(gateway.create_gateway_app()) as client:
        with client.websocket_connect("/ws?user_id=user") as websocket:
            assert websocket.receive_json() == {"type": "backend_ready"}
            assert websocket.receive_text() == "final-result"
