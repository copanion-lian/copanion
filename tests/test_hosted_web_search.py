from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from copanion.llm.openai_client import OpenAIClient, _extract_usage
from copanion.tools.search.tools import WebSearchTool


@pytest.mark.asyncio
async def test_web_search_hosted_backend_routes_without_local_fallback() -> None:
    hosted_search = AsyncMock(return_value="1. Result\n   URL: https://example.com")
    tool = WebSearchTool(backend="hosted", hosted_search=hosted_search)

    result = await tool.execute(query="test query", max_results=4)

    assert result.startswith("1. Result")
    hosted_search.assert_awaited_once_with("test query", 4)


@pytest.mark.asyncio
async def test_web_search_auto_prefers_serper_when_key_is_configured(monkeypatch) -> None:
    tool = WebSearchTool(serper_api_key="configured", backend="auto")
    serper = AsyncMock(return_value="serper result")
    ddg = AsyncMock(return_value="ddg result")
    monkeypatch.setattr(tool, "_search_serper", serper)
    monkeypatch.setattr(tool, "_search_ddg", ddg)

    assert await tool.execute(query="test") == "serper result"
    serper.assert_awaited_once_with("test", 5)
    ddg.assert_not_awaited()


@pytest.mark.asyncio
async def test_web_search_explicit_duckduckgo_skips_serper(monkeypatch) -> None:
    tool = WebSearchTool(serper_api_key="configured", backend="duckduckgo")
    serper = AsyncMock(return_value="serper result")
    ddg = AsyncMock(return_value="ddg result")
    monkeypatch.setattr(tool, "_search_serper", serper)
    monkeypatch.setattr(tool, "_search_ddg", ddg)

    assert await tool.execute(query="test") == "ddg result"
    serper.assert_not_awaited()
    ddg.assert_awaited_once_with("test", 5)


@pytest.mark.asyncio
async def test_web_search_explicit_serper_requires_key() -> None:
    tool = WebSearchTool(backend="serper")

    with pytest.raises(Exception, match="SERPER_API_KEY"):
        await tool.execute(query="test")


def test_web_search_hosted_backend_requires_callback() -> None:
    with pytest.raises(ValueError, match="hosted_search"):
        WebSearchTool(backend="hosted")


@pytest.mark.asyncio
async def test_openai_hosted_search_requires_responses_capability() -> None:
    client = OpenAIClient.__new__(OpenAIClient)
    client.async_client = SimpleNamespace()

    with pytest.raises(Exception, match="Responses API support"):
        await client.hosted_web_search("test query")


@pytest.mark.asyncio
async def test_openai_hosted_search_uses_responses_api_and_records_usage(monkeypatch) -> None:
    response = SimpleNamespace(
        output_text="A concise result.",
        output=[
            SimpleNamespace(
                content=[
                    SimpleNamespace(
                        annotations=[
                            SimpleNamespace(
                                type="url_citation",
                                title="Example source",
                                url="https://example.com/source",
                            )
                        ]
                    )
                ]
            )
        ],
        usage=SimpleNamespace(
            input_tokens=120,
            output_tokens=30,
            total_tokens=150,
            input_tokens_details=SimpleNamespace(cached_tokens=80),
            output_tokens_details=SimpleNamespace(reasoning_tokens=10),
        ),
    )
    create = AsyncMock(return_value=response)
    recorded = []
    client = OpenAIClient.__new__(OpenAIClient)
    client.model = "gpt-5.4"
    client.async_client = SimpleNamespace(
        responses=SimpleNamespace(create=create),
    )
    client._on_usage = lambda *args, **kwargs: recorded.append((args, kwargs))
    task_usage = []
    client._on_auxiliary_usage = task_usage.append
    monkeypatch.setattr(
        "copanion.llm.openai_client.get_settings",
        lambda: SimpleNamespace(agent_reasoning_effort="low"),
    )

    async def call_with_retry(factory, *, label):
        assert label == "OpenAI responses.web_search"
        return await factory()

    client._call_with_retry = call_with_retry

    result = await client.hosted_web_search("test query", 4)

    kwargs = create.await_args.kwargs
    assert kwargs["model"] == "gpt-5.4"
    assert kwargs["input"] == "test query"
    assert kwargs["tools"] == [
        {"type": "web_search", "external_web_access": True}
    ]
    assert kwargs["tool_choice"] == "required"
    assert kwargs["reasoning"] == {"effort": "low"}
    assert "A concise result." in result
    assert "Example source: https://example.com/source" in result
    assert recorded == [
        (
            (120, 30),
            {
                "cached_input_tokens": 80,
                "cache_creation_tokens": 0,
                "reasoning_tokens": 10,
                "model": "gpt-5.4",
            },
        )
    ]
    assert task_usage == [
        {
            "prompt_tokens": 120,
            "completion_tokens": 30,
            "total_tokens": 150,
            "input_tokens": 120,
            "output_tokens": 30,
            "cached_input_tokens": 80,
            "cache_creation_tokens": 0,
            "reasoning_tokens": 10,
        }
    ]


def test_extract_usage_supports_responses_api_shape() -> None:
    response = SimpleNamespace(
        usage=SimpleNamespace(
            input_tokens=12,
            output_tokens=5,
            total_tokens=17,
            input_tokens_details=SimpleNamespace(cached_tokens=8),
            output_tokens_details=SimpleNamespace(reasoning_tokens=2),
        )
    )

    assert _extract_usage(response) == {
        "prompt_tokens": 12,
        "completion_tokens": 5,
        "total_tokens": 17,
        "input_tokens": 12,
        "output_tokens": 5,
        "cached_input_tokens": 8,
        "cache_creation_tokens": 0,
        "reasoning_tokens": 2,
    }


@pytest.mark.asyncio
async def test_hosted_search_retries_without_rejected_reasoning(monkeypatch) -> None:
    response = SimpleNamespace(output_text="result", output=[], usage=None)
    create = AsyncMock(
        side_effect=[ValueError("Unsupported parameter: reasoning"), response]
    )
    client = OpenAIClient.__new__(OpenAIClient)
    client.model = "test-model"
    client.async_client = SimpleNamespace(
        responses=SimpleNamespace(create=create),
    )
    client._on_usage = None
    client._on_auxiliary_usage = None
    monkeypatch.setattr(
        "copanion.llm.openai_client.get_settings",
        lambda: SimpleNamespace(agent_reasoning_effort="low"),
    )

    async def call_with_retry(factory, *, label):
        return await factory()

    client._call_with_retry = call_with_retry

    assert await client.hosted_web_search("test query") == "result"
    assert create.await_count == 2
    assert create.await_args_list[0].kwargs["reasoning"] == {"effort": "low"}
    assert "reasoning" not in create.await_args_list[1].kwargs


@pytest.mark.asyncio
async def test_hosted_search_downgrades_automatic_xhigh(monkeypatch) -> None:
    response = SimpleNamespace(output_text="result", output=[], usage=None)
    create = AsyncMock(side_effect=[
        ValueError(
            "Unsupported value 'xhigh' for reasoning; supported values are high"
        ),
        response,
    ])
    client = OpenAIClient.__new__(OpenAIClient)
    client.model = "test-model"
    client.async_client = SimpleNamespace(
        responses=SimpleNamespace(create=create),
    )
    client._on_usage = None
    client._on_auxiliary_usage = None
    monkeypatch.setattr(
        "copanion.llm.openai_client.get_settings",
        lambda: SimpleNamespace(
            agent_reasoning_effort="extra high",
            agent_reasoning_effort_supported="auto",
            agent_thinking_max_tokens=None,
        ),
    )

    async def call_with_retry(factory, *, label):
        return await factory()

    client._call_with_retry = call_with_retry

    assert await client.hosted_web_search("test query") == "result"
    assert create.await_args_list[0].kwargs["reasoning"] == {"effort": "xhigh"}
    assert create.await_args_list[1].kwargs["reasoning"] == {"effort": "high"}


@pytest.mark.asyncio
async def test_hosted_search_can_remove_reasoning_after_xhigh_downgrade(
    monkeypatch,
) -> None:
    response = SimpleNamespace(output_text="result", output=[], usage=None)
    create = AsyncMock(side_effect=[
        ValueError(
            "Unsupported value 'xhigh' for reasoning; supported values are high"
        ),
        ValueError("reasoning is not supported"),
        response,
    ])
    client = OpenAIClient.__new__(OpenAIClient)
    client.model = "test-model"
    client.async_client = SimpleNamespace(
        responses=SimpleNamespace(create=create),
    )
    client._on_usage = None
    client._on_auxiliary_usage = None
    monkeypatch.setattr(
        "copanion.llm.openai_client.get_settings",
        lambda: SimpleNamespace(
            agent_reasoning_effort="xhigh",
            agent_reasoning_effort_supported="auto",
            agent_thinking_max_tokens=None,
        ),
    )

    async def call_with_retry(factory, *, label):
        return await factory()

    client._call_with_retry = call_with_retry

    assert await client.hosted_web_search("test query") == "result"
    assert create.await_args_list[0].kwargs["reasoning"] == {"effort": "xhigh"}
    assert create.await_args_list[1].kwargs["reasoning"] == {"effort": "high"}
    assert "reasoning" not in create.await_args_list[2].kwargs


@pytest.mark.asyncio
async def test_initialize_tools_wires_hosted_search_from_settings() -> None:
    from copanion.core.bootstrap import initialize_tools

    hosted_search = AsyncMock(return_value="hosted result")
    settings = SimpleNamespace(
        serper_api_key="",
        web_search_backend="hosted",
        s2_api_key="",
        openalex_email="",
        text2image_enabled=False,
        image2text_enabled=False,
        artifact_registry_enabled=False,
    )
    tools = initialize_tools(
        settings=settings,
        include_browser_tools=False,
        include_shell_tools=False,
        include_file_tools=False,
        include_search_tools=True,
        llm_client=SimpleNamespace(hosted_web_search=hosted_search),
    )
    search = next(tool for tool in tools if tool.name == "web_search")

    assert await search.execute(query="test") == "hosted result"
    hosted_search.assert_awaited_once_with("test", 5)

def test_bootstrap_binds_hosted_usage_to_task_budget() -> None:
    from copanion.core.bootstrap import _bind_auxiliary_usage_accounting

    callbacks = []
    client = SimpleNamespace(
        set_auxiliary_usage_callback=lambda callback: callbacks.append(callback)
    )
    accounted = []
    agent = SimpleNamespace(
        _account_llm_cost=lambda response: accounted.append(response)
    )

    _bind_auxiliary_usage_accounting(client, agent)
    callbacks[0]({"input_tokens": 10, "output_tokens": 2})

    assert accounted == [
        {"usage": {"input_tokens": 10, "output_tokens": 2}}
    ]