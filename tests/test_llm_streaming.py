"""Streaming assembly and deadline tests; no external API calls."""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from openai import AsyncOpenAI
from openai.types.chat import ChatCompletionChunk

from copanion.llm.openai_client import OpenAIClient
from copanion.utils.config import Settings
from tests.stream_helpers import FakeStream


def chunk(delta=None, finish=None, usage=None):
    return ChatCompletionChunk.model_validate({
        "id": "test", "object": "chat.completion.chunk", "created": 0,
        "model": "gpt-5.4", "usage": usage,
        "choices": [] if delta is None else [
            {"index": 0, "delta": delta, "finish_reason": finish}
        ],
    })


def client_for(*streams):
    client = object.__new__(OpenAIClient)
    client.model = "gpt-5.4"
    client.max_retries = 3
    client._ensure_auth_ready_async = AsyncMock()
    client._hard_deadline_seconds = lambda: 1
    client._hard_deadline_attempt_limit = lambda: 2
    client.async_client = SimpleNamespace(chat=SimpleNamespace(
        completions=SimpleNamespace(create=AsyncMock(side_effect=streams))))
    return client


@pytest.mark.asyncio
async def test_stream_assembles_text_parallel_tools_reasoning_and_usage():
    stream = FakeStream([
        chunk({"content": "Hello", "reasoning_content": "Think",
               "tool_calls": [{"index": 0, "id": "a", "function": {"name": "read", "arguments": '{"path":'}},
                              {"index": 1, "id": "b", "function": {"name": "list", "arguments": "{"}}]}),
        chunk({"content": " world", "reasoning_content": " more",
               "tool_calls": [{"index": 1, "function": {"arguments": "}"}},
                              {"index": 0, "function": {"arguments": '"x"}'}}]}, "tool_calls"),
        chunk(usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}),
    ])
    client = client_for(stream)
    response = await client._receive_chat_stream({"model": client.model})
    msg = response.choices[0].message
    assert msg.content == "Hello world"
    assert msg.reasoning_content == "Think more"
    assert [(t.id, t.function.arguments) for t in msg.tool_calls] == [("a", '{"path":"x"}'), ("b", "{}")]
    assert response.usage.total_tokens == 15
    assert stream.closed
    assert client.async_client.chat.completions.create.call_args.kwargs["stream"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [httpx.ReadTimeout("idle"),
                                  httpx.RemoteProtocolError("incomplete chunked read")])
async def test_partial_stream_is_closed_and_discarded_before_retry(monkeypatch, error):
    broken = FakeStream([chunk({"content": "discard"}), error])
    good = FakeStream([chunk({"content": "complete"}, "stop")])
    client = client_for(broken, good)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    result = await client._call_with_retry(lambda: client._receive_chat_stream({}))
    assert result.choices[0].message.content == "complete"
    assert broken.closed and good.closed


@pytest.mark.asyncio
async def test_eof_without_finish_is_rejected():
    stream = FakeStream([chunk({"tool_calls": [{"index": 0, "id": "a", "function": {"name": "run", "arguments": "{"}}]})])
    with pytest.raises(httpx.ReadError, match="finish reason"):
        await client_for(stream)._receive_chat_stream({})
    assert stream.closed


@pytest.mark.asyncio
async def test_total_deadline_covers_stream_consumption_and_closes():
    class SlowStream(FakeStream):
        async def __aiter__(self):
            while True:
                yield chunk({"content": "still generating"})
                await asyncio.sleep(0.005)

    stream = SlowStream([])
    client = client_for(stream)
    client._hard_deadline_seconds = lambda: 0.03
    with pytest.raises(httpx.ReadTimeout, match="Provider deadline"):
        await client._call_with_retry(lambda: client._receive_chat_stream({}))
    assert stream.closed
    assert client.async_client.chat.completions.create.await_count == 1


@pytest.mark.asyncio
async def test_responses_stream_waits_for_final_event():
    final = SimpleNamespace(id="final", output=[])
    stream = FakeStream([SimpleNamespace(type="response.created"),
                         SimpleNamespace(type="response.completed", response=final)])
    create = AsyncMock(return_value=stream)
    assert await client_for()._receive_responses_stream(create, {}) is final
    assert create.call_args.kwargs["stream"] is True
    assert stream.closed


def test_default_idle_and_total_budgets():
    fields = Settings.model_fields
    assert fields["llm_timeout"].default == 600
    assert fields["llm_hard_deadline_seconds"].default == 1800
    assert fields["agent_timeout"].default == 0
    assert fields["agent_no_progress_timeout"].default > 1800


def test_explicit_deadline_is_independent_of_socket_timeout(monkeypatch):
    from copanion.llm import openai_client
    monkeypatch.setattr(openai_client, "get_settings", lambda: SimpleNamespace(llm_hard_deadline_seconds=1800))
    client = object.__new__(OpenAIClient)
    client.timeout = 120
    assert client._hard_deadline_seconds() == 1800


@pytest.mark.asyncio
@pytest.mark.parametrize("stall", [None, "first", "middle"])
async def test_real_http_read_timeout_is_idle_not_total(stall):
    """Local SSE server exercises HTTPX timeouts, not a mocked stream timer."""
    handlers = set()

    async def serve(reader, writer):
        handlers.add(asyncio.current_task())
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            length = next(int(line.split(b":", 1)[1]) for line in headers.split(b"\r\n")
                          if line.lower().startswith(b"content-length:"))
            await reader.readexactly(length)
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n")
            await writer.drain()
            for i in range(8):
                if (stall == "first" and i == 0) or (stall == "middle" and i == 1):
                    await asyncio.Event().wait()
                await asyncio.sleep(0.03)
                event = chunk({"content": "x"}, "stop" if i == 7 else None)
                writer.write(f"data: {event.model_dump_json()}\n\n".encode())
                await writer.drain()
            writer.write(b"data: [DONE]\n\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    sdk = AsyncOpenAI(api_key="test", base_url=f"http://127.0.0.1:{port}/v1",
                      max_retries=0, timeout=httpx.Timeout(1, read=0.15))
    client = client_for()
    client.async_client = sdk
    try:
        start = time.monotonic()
        if stall:
            with pytest.raises(httpx.ReadTimeout):
                await client._receive_chat_stream({"model": "test", "messages": []})
        else:
            result = await client._receive_chat_stream({"model": "test", "messages": []})
            assert result.choices[0].message.content == "xxxxxxxx"
            assert time.monotonic() - start > 0.15
    finally:
        await sdk.close()
        server.close()
        await server.wait_closed()
        for task in handlers:
            task.cancel()
        await asyncio.gather(*handlers, return_exceptions=True)


@pytest.mark.asyncio
async def test_responses_disconnect_discards_partial_output_and_retries(monkeypatch):
    broken = FakeStream([
        SimpleNamespace(type="response.function_call_arguments.delta", delta='{"path":'),
        httpx.RemoteProtocolError("peer closed connection (incomplete chunked read)"),
    ])
    final = SimpleNamespace(id="complete", output=[])
    good = FakeStream([SimpleNamespace(type="response.completed", response=final)])
    create = AsyncMock(side_effect=[broken, good])
    client = client_for()
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    result = await client._call_with_retry(
        lambda: client._receive_responses_stream(create, {}))
    assert result is final
    assert create.await_count == 2
    assert broken.closed and good.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type,expected_calls", [
    (httpx.RemoteProtocolError, 3), (httpx.LocalProtocolError, 1),
])
async def test_protocol_errors_respect_retry_policy(monkeypatch, error_type, expected_calls):
    streams = [FakeStream([error_type("protocol failure")]) for _ in range(3)]
    create = AsyncMock(side_effect=streams)
    client = client_for()
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    with pytest.raises(error_type):
        await client._call_with_retry(lambda: client._receive_responses_stream(create, {}))
    assert create.await_count == expected_calls
    assert all(stream.closed for stream in streams[:expected_calls])
