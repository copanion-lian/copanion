"""A parameter the provider rejects is dropped at once, and remembered.

Some gateways report an upstream 400 with status 500. Offline: no network
calls and no real sleeps.
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from openai import InternalServerError, RateLimitError

from copanion.llm import openai_client as module
from tests.stream_helpers import FakeStream

NO_TEMPERATURE = (
    "Copilot API error (400): Unsupported parameter: 'temperature' is not "
    "supported with this model."
)


def gateway_error(message, status=500):
    """An upstream verdict as a gateway passes it on, with a 5xx status."""
    response = httpx.Response(status, request=httpx.Request("POST", "https://example.test/v1/responses"))
    body = {"error": {"message": message, "type": "server_error", "code": "internal_error"}}
    return InternalServerError(f"Error code: {status} - {body}", response=response, body=body)


@pytest.fixture
def client(monkeypatch):
    sleeps = []

    async def sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(module.asyncio, "sleep", sleep)
    client = object.__new__(module.OpenAIClient)
    client.model = "house-model"
    client.api_key = "test-key"
    client.max_retries = 3
    client._ensure_auth_ready_async = AsyncMock()
    client._hard_deadline_seconds = lambda: 600
    client._hard_deadline_attempt_limit = lambda: 2
    client._supports_custom_temperature = True
    client._reasoning_capability_key = "https://example.test|house-model|parameter-rejection"
    client._record_usage = lambda _response: None
    client.sleeps = sleeps
    yield client
    module.clear_temperature_support_cache()


@pytest.mark.parametrize("message, retried", [
    (NO_TEMPERATURE, False),
    ("Copilot API error (400): Unsupported value: 'none' is not supported with the 'house-model' model.", False),
    ("Unknown parameter: 'reasoning_effort'.", False),
    ("Unrecognized request argument supplied: reasoning_effort", False),
    ("The server had an error while processing your request.", True),
    ("upstream connect error or disconnect/reset before headers", True),
    ("Internal error: unexpected value in the upstream response", True),
])
def test_a_rejected_parameter_is_not_a_transient_server_error(message, retried):
    assert module.OpenAIClient._is_retryable(gateway_error(message)) is retried


def test_rate_limits_stay_retryable_whatever_they_say():
    response = httpx.Response(429, request=httpx.Request("POST", "https://example.test"))
    limited = RateLimitError(NO_TEMPERATURE, response=response, body={"message": NO_TEMPERATURE})
    assert module.OpenAIClient._is_retryable(limited) is True


@pytest.mark.asyncio
async def test_responses_drops_a_rejected_temperature_once_and_remembers(client):
    sent = []
    done = SimpleNamespace(
        id="resp_1", status="completed", output_text="ok", output=[],
        usage=SimpleNamespace(input_tokens=1, output_tokens=1, total_tokens=2),
    )

    class _Responses:
        async def create(self, **kwargs):
            sent.append(dict(kwargs))
            if "temperature" in kwargs:
                raise gateway_error(NO_TEMPERATURE)
            return FakeStream([SimpleNamespace(type="response.completed", response=done)])

    client.async_client = SimpleNamespace(responses=_Responses())
    messages = [{"role": "system", "content": "system"}, {"role": "user", "content": "go"}]

    async def ask():
        return await client._call_responses_api(
            messages, tools=None, temperature=0.0, response_format=None, thinking_policy=None,
        )

    await ask()
    # One rejected attempt, then the same call without the parameter: the
    # rejection is not waited out as if the server had been overloaded.
    assert ["temperature" in kwargs for kwargs in sent] == [True, False]
    assert client.sleeps == []
    assert client._supports_custom_temperature is False
    assert client._reasoning_capability_key in module._TEMPERATURE_UNSUPPORTED_ENDPOINTS

    await ask()
    assert len(sent) == 3 and "temperature" not in sent[-1]

    # Another client for the same endpoint and model does not ask again.
    client._supports_custom_temperature = True
    await ask()
    assert len(sent) == 4 and "temperature" not in sent[-1]


@pytest.mark.asyncio
async def test_responses_does_not_remember_a_bad_temperature_value(client):
    sent = []
    done = SimpleNamespace(
        id="resp_1", status="completed", output_text="ok", output=[],
        usage=SimpleNamespace(input_tokens=1, output_tokens=1, total_tokens=2),
    )

    class _Responses:
        async def create(self, **kwargs):
            sent.append(dict(kwargs))
            if "temperature" in kwargs:
                raise gateway_error("Invalid value for temperature: must be between 0 and 2", status=500)
            return FakeStream([SimpleNamespace(type="response.completed", response=done)])

    client.async_client = SimpleNamespace(responses=_Responses())
    await client._call_responses_api(
        [{"role": "user", "content": "go"}], tools=None, temperature=7.0,
        response_format=None, thinking_policy=None,
    )
    assert ["temperature" in kwargs for kwargs in sent] == [True, False]
    assert client._supports_custom_temperature is True
    assert client._reasoning_capability_key not in module._TEMPERATURE_UNSUPPORTED_ENDPOINTS


@pytest.mark.asyncio
async def test_chat_drops_a_rejected_temperature_without_backoff(client):
    sent = []

    async def receive(kwargs):
        sent.append(dict(kwargs))
        if "temperature" in kwargs:
            raise gateway_error(NO_TEMPERATURE)
        return "reply"

    client._receive_chat_stream = receive
    result = await client._call_with_compatibility(
        {"model": "house-model", "temperature": 0.0}, label="test",
    )
    assert result == "reply"
    assert ["temperature" in kwargs for kwargs in sent] == [True, False]
    assert client.sleeps == []
    assert client._supports_custom_temperature is False


@pytest.mark.asyncio
async def test_a_plain_server_error_is_still_retried(client):
    attempts = []

    async def receive(kwargs):
        attempts.append(1)
        if len(attempts) < 3:
            raise gateway_error("The server had an error while processing your request.")
        return "reply"

    client._receive_chat_stream = receive
    assert await client._call_with_compatibility({"model": "house-model"}, label="test") == "reply"
    assert len(attempts) == 3 and len(client.sleeps) == 2
