"""Provider authentication and tool streaming; no external requests or credentials."""

import importlib.util
import json
from pathlib import Path
import threading
import time
from types import SimpleNamespace

import httpx
import pytest
from azure.core.credentials import AccessToken
from openai import AsyncOpenAI, OpenAI

from copanion.llm import openai_client


@pytest.fixture
def settings(monkeypatch):
    monkeypatch.delenv("AZURE_OPENAI_TOKEN", raising=False)
    value = SimpleNamespace(openai_use_responses_api=False, agent_temperature=None)
    monkeypatch.setattr(openai_client, "get_settings", lambda: value)
    return value


def transports(monkeypatch, handler):
    monkeypatch.setattr(openai_client, "OpenAI", lambda **kw: OpenAI(
        **kw, http_client=httpx.Client(transport=httpx.MockTransport(handler))))
    monkeypatch.setattr(openai_client, "AsyncOpenAI", lambda **kw: AsyncOpenAI(
        **kw, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))))


@pytest.mark.asyncio
async def test_trapi_v1_refreshes_credentials_without_blocking(settings, monkeypatch):
    import azure.identity

    calls, headers = [], []
    main_thread = threading.get_ident()

    class Credential:
        def get_token(self, scope, **kwargs):
            calls.append((scope, threading.get_ident()))
            # Inside the refresh window so the next request must get a fresh token.
            return AccessToken(f"fake-token-{len(calls)}", int(time.time()) + 30)

    monkeypatch.setattr(azure.identity, "ChainedTokenCredential", lambda *args: Credential())

    def respond(request):
        assert request.url.path == "/gcr/shared/openai/v1/models"
        assert not request.url.query
        headers.append(request.headers["authorization"])
        return httpx.Response(200, json={"object": "list", "data": []})

    transports(monkeypatch, respond)
    client = openai_client.OpenAIClient(
        base_url="https://trapi.research.microsoft.com/gcr/shared/openai/v1",
        api_type="EntraID", model="example-model")
    try:
        await client.async_client.models.list()
        await client.async_client.models.list()
        assert headers == ["Bearer fake-token-1", "Bearer fake-token-2"]
        assert all(scope == "api://trapi/.default" for scope, _ in calls)
        assert all(thread != main_thread for _, thread in calls)
        client.client.models.list()
        assert headers[-1] == "Bearer fake-token-3"
    finally:
        await client.async_client.close()
        client.client.close()


@pytest.mark.asyncio
async def test_injected_trapi_token_stays_static(settings, monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_TOKEN", "fake-injected-token")

    def respond(request):
        assert request.headers["authorization"] == "Bearer fake-injected-token"
        return httpx.Response(200, json={"object": "list", "data": []})

    transports(monkeypatch, respond)
    client = openai_client.OpenAIClient(
        base_url="https://trapi.research.microsoft.com/gcr/shared/openai/v1", api_type="EntraID")
    try:
        assert client._entra_credential is None
        await client.async_client.models.list()
    finally:
        await client.async_client.close()
        client.client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("responses", [False, True], ids=["chat", "responses"])
async def test_local_proxy_preserves_tools_and_streaming(settings, monkeypatch, responses):
    settings.openai_use_responses_api = responses
    model = "gpt-5.6-sol" if responses else "proxy-chat-model"
    tool = {"type": "function", "function": {"name": "ping", "description": "Connection test",
            "parameters": {"type": "object", "properties": {}}}}

    def respond(request):
        assert request.url.path == ("/v1/responses" if responses else "/v1/chat/completions")
        assert request.headers["authorization"] == "Bearer local-proxy"
        body = json.loads(request.content)
        assert body["stream"] is True
        assert body["model"] == model
        if responses:
            assert body["store"] is False
            assert body["tools"] == [{"type": "function", **tool["function"]}]
            event = {"type": "response.completed", "sequence_number": 0, "response": {
                "id": "resp-test", "object": "response", "created_at": 0,
                "status": "completed", "model": model,
                "output": [{"type": "function_call", "id": "fc-test", "call_id": "call-test",
                            "name": "ping", "arguments": "{}", "status": "completed"}]}}
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                                  content=f"event: response.completed\ndata: {json.dumps(event)}\n\n".encode())
        assert body["tools"] == [tool]
        event = {"id": "test", "object": "chat.completion.chunk", "created": 0,
                 "model": body["model"], "choices": [{"index": 0, "finish_reason": "tool_calls",
                 "delta": {"tool_calls": [{"index": 0, "id": "call-test", "type": "function",
                 "function": {"name": "ping", "arguments": "{}"}}]}}]}
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                              content=f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n".encode())

    transports(monkeypatch, respond)
    client = openai_client.OpenAIClient(api_key="local-proxy", api_type="APIKey",
        base_url="http://127.0.0.1:5000/v1", model=model)
    try:
        result = await client.call("Connection check", [{"role": "user", "content": "Call ping"}], tools=[tool])
        assert result["finish_reason"] == ("completed" if responses else "tool_calls")
        assert result["tool_calls"][0]["name"] == "ping"
        assert result["tool_calls"][0]["input"] == "{}"
    finally:
        await client.async_client.close()
        client.client.close()


def test_diagnostic_endpoint_omits_credentials():
    path = Path(__file__).resolve().parents[1] / "scripts/check_llm_provider.py"
    spec = importlib.util.spec_from_file_location("provider_check", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.display_endpoint("https://user:secret@host.example/v1?api_key=secret#secret") == "https://host.example/v1"
