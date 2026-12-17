"""Regression coverage for provider overload and original error evidence."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from openai import APIError, AuthenticationError, AsyncOpenAI

from copanion.llm import openai_client as module


MESSAGE = "The server is overloaded or not ready yet. Please try again later."
REQUEST = httpx.Request("POST", "https://example.test/responses")


@pytest.mark.parametrize("body,message,expected", [
    (None, MESSAGE, True),
    ({"code": "server_error"}, "temporary failure", True),
    ({"error": {"code": "service_unavailable"}}, "temporary failure", True),
    ({"code": "invalid_request_error"}, MESSAGE, False),
    ({"code": "insufficient_quota"}, MESSAGE, False),
    ({"code": "content_filter"}, MESSAGE, False),
    (None, "invalid input", False),
])
def test_stream_error_classification(body, message, expected):
    exc = APIError(message, request=REQUEST, body=body)
    assert module.OpenAIClient._is_retryable(exc) is expected


def test_http_authentication_does_not_retry_even_with_overload_message():
    response = httpx.Response(401, request=REQUEST)
    exc = AuthenticationError(MESSAGE, response=response, body={})
    assert not module.OpenAIClient._is_retryable(exc)


@pytest.mark.asyncio
async def test_real_sdk_stream_overload_retries_and_retains_evidence(monkeypatch):
    responses = []

    async def handle(request):
        responses.append(request)
        if len(responses) == 1:
            event = {"error": {"code": "server_error", "message": MESSAGE}}
        else:
            event = {"type": "response.completed", "response": {"id": "resp_ok", "status": "completed"}}
        return httpx.Response(200, headers={"content-type": "text/event-stream",
                                           "x-request-id": "request-overload",
                                           "set-cookie": "secret-cookie"},
                              content="data: " + json.dumps(event) + "\n\n", request=request)

    sdk = AsyncOpenAI(api_key="test-secret", base_url="https://example.test",
                      http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
                      max_retries=0)
    client = object.__new__(module.OpenAIClient)
    client.model = "test-model"
    client.base_url = "https://example.test"
    client.max_retries = 2
    client._ensure_auth_ready_async = AsyncMock()
    client._hard_deadline_seconds = lambda: 1800
    client._hard_deadline_attempt_limit = lambda: 2
    monkeypatch.setattr(module.asyncio, "sleep", AsyncMock())
    logs = []
    sink = module.logger.add(lambda message: logs.append(str(message)), format="{message}")
    try:
        result = await client._call_with_retry(
            lambda: client._receive_responses_stream(sdk.responses.create, {"model": "test-model", "input": "test"}))
        assert result.id == "resp_ok"
        assert len(responses) == 2
        details = next(json.loads(line.split("Provider error details: ", 1)[1])
                       for line in logs if "Provider error details:" in line)
        assert details["exception_type"] == "APIError"
        assert details["status_code"] is None
        assert details["response_http_status"] == 200
        assert details["error_body"]["code"] == "server_error"
        assert details["headers"]["x-request-id"] == "request-overload"
        assert "secret-cookie" not in "".join(logs)
        assert "test-secret" not in "".join(logs)
    finally:
        module.logger.remove(sink)
        await sdk.close()


@pytest.mark.parametrize("status", [400, 401, 403, 429])
def test_provider_diagnostics_exclude_echoed_credentials(status):
    key = "test-provider-credential"
    body = {"error": {"message": f"Rejected credential {key}", "code": "invalid_request_error"}}
    response = httpx.Response(status, json=body, request=REQUEST)
    exc = APIError(body["error"]["message"], REQUEST, body=body)
    exc.status_code = status
    exc.response = response
    logs = []
    sink = module.logger.add(lambda message: logs.append(str(message)), format="{message}")
    try:
        module._log_provider_error(exc, label="chat", api_key=key)
    finally:
        module.logger.remove(sink)
    assert key not in "".join(logs)
    assert "raw_response" not in "".join(logs)
    public = module._public_provider_error(exc, key)
    assert key not in public
    if status in (401, 403):
        assert "denied access" in public


def test_endpoint_logs_only_show_origin():
    assert module._endpoint_origin(
        "https://demo:password@example.test:8443/v1?api_key=private"
    ) == "https://example.test:8443/"


@pytest.mark.asyncio
async def test_response_failed_event_preserves_body_and_closes_stream():
    body = {"type": "response.failed", "response": {
        "id": "resp_failed", "error": {"code": "server_error", "message": MESSAGE}}}
    event = SimpleNamespace(type="response.failed", model_dump=lambda **kw: body.copy())

    class Stream:
        response = httpx.Response(200, request=REQUEST)
        close = AsyncMock()

        async def __aiter__(self):
            yield event

    stream = Stream()
    client = object.__new__(module.OpenAIClient)
    client.model = "test-model"
    with pytest.raises(APIError) as caught:
        await client._receive_responses_stream(AsyncMock(return_value=stream), {})
    assert caught.value.body["response"]["id"] == "resp_failed"
    assert module.OpenAIClient._is_retryable(caught.value)
    stream.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_persistent_overload_uses_configured_attempt_limit(monkeypatch):
    client = object.__new__(module.OpenAIClient)
    client.max_retries = 3
    client._ensure_auth_ready_async = AsyncMock()
    client._hard_deadline_seconds = lambda: 1800
    client._hard_deadline_attempt_limit = lambda: 2
    monkeypatch.setattr(module.asyncio, "sleep", AsyncMock())
    request = AsyncMock(side_effect=APIError(MESSAGE, request=REQUEST, body=None))
    with pytest.raises(APIError):
        await client._call_with_retry(request)
    assert request.await_count == 3
