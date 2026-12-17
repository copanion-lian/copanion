from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from tests.stream_helpers import FakeStream

from copanion.llm.openai_client import (
    OpenAIClient,
    _parse_responses_output,
    _responses_input,
    _responses_tool,
)
from copanion.llm.thinking import ThinkingPolicy


def test_responses_tool_and_history_translation() -> None:
    tool = {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a file.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
            "strict": True,
        },
    }
    assert _responses_tool(tool) == {
        "type": "function",
        "name": "read_file",
        "description": "Read a file.",
        "parameters": tool["function"]["parameters"],
        "strict": True,
    }

    reasoning = {
        "type": "reasoning",
        "id": "rs_1",
        "encrypted_content": "opaque",
        "summary": [],
    }
    messages = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "inspect"},
        {
            "role": "assistant",
            "content": "",
            "reasoning_details": [reasoning],
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {
                        "name": "read_file",
                        "arguments": '{"path":"README.md"}',
                    },
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_1",
            "name": "read_file",
            "content": "contents",
        },
    ]
    assert _responses_input(messages) == [
        {"role": "user", "content": "inspect"},
        reasoning,
        {
            "type": "function_call",
            "call_id": "call_1",
            "name": "read_file",
            "arguments": '{"path":"README.md"}',
        },
        {
            "type": "function_call_output",
            "call_id": "call_1",
            "output": "contents",
        },
    ]


def test_parse_responses_output_preserves_function_call() -> None:
    call = SimpleNamespace(
        type="function_call",
        call_id="call_1",
        id="fc_1",
        name="read_file",
        arguments='{"path":"README.md"}',
    )
    response = SimpleNamespace(
        id="resp_1",
        status="completed",
        output_text="",
        output=[call],
        usage=SimpleNamespace(
            input_tokens=12,
            output_tokens=7,
            total_tokens=19,
            input_tokens_details=SimpleNamespace(cached_tokens=3),
            output_tokens_details=SimpleNamespace(reasoning_tokens=5),
        ),
    )
    parsed = _parse_responses_output(response)
    assert parsed["tool_calls"] == [
        {
            "id": "call_1",
            "name": "read_file",
            "input": '{"path":"README.md"}',
        }
    ]
    assert parsed["usage"]["reasoning_tokens"] == 5


def test_responses_call_sends_forced_xhigh_with_tools() -> None:
    captured = {}
    call = SimpleNamespace(
        type="function_call",
        call_id="call_1",
        id="fc_1",
        name="noop",
        arguments="{}",
    )
    response = SimpleNamespace(
        id="resp_1",
        status="completed",
        output_text="",
        output=[call],
        usage=SimpleNamespace(input_tokens=1, output_tokens=1, total_tokens=2),
    )

    class _Responses:
        async def create(self, **kwargs):
            captured.update(kwargs)
            return FakeStream([SimpleNamespace(type="response.completed", response=response)])

    client = object.__new__(OpenAIClient)
    client.model = "gpt-5.5"
    client.async_client = SimpleNamespace(responses=_Responses())
    client._supports_custom_temperature = True
    client._reasoning_capability_key = "azure|gpt-5.5"
    client._record_usage = lambda _response: None

    async def direct(factory, *, label):
        return await factory()

    client._call_with_retry = direct
    policy = ThinkingPolicy(mode="enabled", openai_reasoning_effort="xhigh", support_override=True)
    result = asyncio.run(
        client._call_responses_api(
            [{"role": "system", "content": "system"}, {"role": "user", "content": "go"}],
            tools=[
                {
                    "type": "function",
                    "function": {
                        "name": "noop",
                        "description": "Do nothing.",
                        "parameters": {"type": "object", "properties": {}},
                    },
                }
            ],
            temperature=1,
            response_format=None,
            thinking_policy=policy,
        )
    )
    assert captured["reasoning"] == {"effort": "xhigh"}
    assert captured["include"] == ["reasoning.encrypted_content"]
    assert captured["tools"][0]["name"] == "noop"
    assert captured["store"] is False
    assert result["tool_calls"][0]["id"] == "call_1"


def test_forced_reasoning_does_not_silently_fallback() -> None:
    calls = 0

    class _Chat:
        async def create(self, **kwargs):
            nonlocal calls
            calls += 1
            raise ValueError("reasoning_effort is not supported")

    client = object.__new__(OpenAIClient)
    client.model = "gpt-5.5"
    client.async_client = SimpleNamespace(chat=SimpleNamespace(completions=_Chat()))
    client._supports_custom_temperature = True
    client._reasoning_capability_key = "azure|gpt-5.5"

    async def direct(factory, *, label):
        return await factory()

    client._call_with_retry = direct
    with pytest.raises(ValueError, match="not supported"):
        asyncio.run(
            client._call_with_compatibility(
                {"model": "gpt-5.5", "reasoning_effort": "xhigh"},
                label="test",
                allow_reasoning_fallback=False,
            )
        )
    assert calls == 1
