from typing import Any, Dict, List

import pytest

from copanion.core.compaction.runner import (
    _estimate_local_prompt_tokens,
    _estimate_tokens,
    _provider_visible_messages,
    apply_compaction,
)
from copanion.core.context import Context
from copanion.core.context import MessageRole
from copanion.core.runtime.model import AgentBackboneModelRuntime


def test_server_token_observation_tracks_local_prompt_delta() -> None:
    context = Context()

    assert context.record_server_token_usage(input_tokens=900, local_tokens=100)
    assert context.active_context_tokens(150) == 950
    assert context.active_context_tokens(40) == 840

    context.record_server_token_usage(input_tokens=80, local_tokens=100)
    assert context.active_context_tokens(40) == 40


def test_server_token_observation_ignores_missing_usage_and_resets() -> None:
    context = Context()

    assert not context.record_server_token_usage(input_tokens=0, local_tokens=100)
    assert context.active_context_tokens(125) == 125

    assert context.record_server_token_usage(input_tokens=900, local_tokens=100)
    context.mark_task_start()
    assert context.server_token_observation is None
    assert context.active_context_tokens(25) == 25


class _CountingLLM:
    def __init__(self, usage: Dict[str, int] | None = None) -> None:
        self.usage = usage or {}

    def estimate_tokens(self, text: str) -> int:
        return len(text)

    async def call(self, **_: Any) -> Dict[str, Any]:
        return {"content": "ok", "tool_calls": None, "usage": self.usage}


class _Agent:
    def __init__(self, usage: Dict[str, int] | None = None) -> None:
        self.context = Context()
        self.llm_client = _CountingLLM(usage)
        self.tools: Dict[str, Any] = {}
        self.temperature = 0.0
        self._cache_tracker = None
        self.dynamic_hint = ""
        self.tool_schemas: List[Dict[str, Any]] = []
        self.resume_status = {"advisory": "continue this workspace"}

    def _prepare_llm_messages(self) -> List[Dict[str, Any]]:
        return [
            {"role": message.role.value, "content": message.content}
            for message in self.context.conversation_history
        ]

    def _rebuild_provider_input(
        self,
        system_prompt: str,
    ) -> tuple[str, List[Dict[str, Any]]]:
        self.resume_status.pop("advisory", None)
        messages = self._prepare_llm_messages()
        if self.dynamic_hint:
            messages.append({"role": "user", "content": self.dynamic_hint})
        return system_prompt, messages

    def _should_degrade_images_proactively(self) -> bool:
        return False

    def _account_llm_cost(self, _: Dict[str, Any]) -> None:
        return None

    def get_tools(self) -> List[Dict[str, Any]]:
        return self.tool_schemas


def test_active_estimate_uses_server_baseline_plus_local_delta() -> None:
    agent = _Agent()
    agent.context.add_message(MessageRole.USER, "a" * 20)
    observed_local = _estimate_local_prompt_tokens(agent)
    agent.context.record_server_token_usage(
        input_tokens=900,
        local_tokens=observed_local,
    )

    agent.context.add_message(MessageRole.TOOL, "b" * 50)
    current_local = _estimate_local_prompt_tokens(agent)

    assert _estimate_tokens(agent) == 900 + current_local - observed_local


@pytest.mark.asyncio
async def test_backbone_runtime_records_provider_input_usage() -> None:
    agent = _Agent(
        {
            "input_tokens": 900,
            "cached_input_tokens": 300,
            "reasoning_tokens": 100,
        }
    )
    agent.context.add_message(MessageRole.USER, "hello")
    messages = agent._prepare_llm_messages()
    runtime = AgentBackboneModelRuntime(agent)
    runtime.build_cache_policy = lambda: None
    runtime.build_thinking_policy = lambda: None

    await runtime.call_with_tools("system", messages)

    observation = agent.context.server_token_observation
    assert observation is not None
    assert observation.input_tokens == 900
    assert observation.local_tokens == _estimate_local_prompt_tokens(
        agent,
        system_prompt="system",
        messages=messages,
        tools=[],
    )


@pytest.mark.asyncio
async def test_backbone_usage_falls_back_from_malformed_standard_field() -> None:
    agent = _Agent({"input_tokens": "invalid", "prompt_tokens": 700})
    agent.context.add_message(MessageRole.USER, "hello")
    runtime = AgentBackboneModelRuntime(agent)
    runtime.build_cache_policy = lambda: None
    runtime.build_thinking_policy = lambda: None

    await runtime.call_with_tools("system", agent._prepare_llm_messages())

    assert agent.context.server_token_observation is not None
    assert agent.context.server_token_observation.input_tokens == 700


def test_active_estimate_tracks_full_provider_payload_changes() -> None:
    agent = _Agent()
    agent.tools = {"search": object()}
    agent.tool_schemas = [{"type": "function", "name": "search"}]
    agent.dynamic_hint = "old hint"
    agent.context.add_message(MessageRole.USER, "task")
    old_system, old_messages = agent._rebuild_provider_input("old system")
    observed_local = _estimate_local_prompt_tokens(
        agent,
        system_prompt=old_system,
        messages=old_messages,
        tools=agent.get_tools(),
    )
    agent.context.record_server_token_usage(
        input_tokens=900,
        local_tokens=observed_local,
    )

    agent.dynamic_hint = "new and substantially longer hint"
    agent.tool_schemas.append({"type": "function", "name": "fetch"})
    current_local = _estimate_local_prompt_tokens(
        agent,
        system_prompt="new system with more policy text",
    )

    assert _estimate_tokens(
        agent,
        system_prompt="new system with more policy text",
    ) == 900 + current_local - observed_local


def test_local_estimation_does_not_consume_dynamic_prompt_state() -> None:
    agent = _Agent()
    agent.context.add_message(MessageRole.USER, "continue")

    _estimate_local_prompt_tokens(agent, system_prompt="system")

    assert agent.resume_status == {"advisory": "continue this workspace"}


def test_image_payload_uses_bounded_media_delta() -> None:
    agent = _Agent()
    agent.context.add_message(
        MessageRole.USER,
        [
            {"type": "text", "text": "inspect this"},
            {
                "type": "image_url",
                "image_url": {
                    "url": "data:image/png;base64," + "A" * 900_000,
                    "detail": "auto",
                },
            },
        ],
    )
    with_image = _estimate_local_prompt_tokens(agent, system_prompt="system")
    agent.context.record_server_token_usage(
        input_tokens=5_000,
        local_tokens=with_image,
    )

    agent.context.conversation_history.clear()
    agent.context.add_message(MessageRole.USER, "inspect this")
    without_image = _estimate_local_prompt_tokens(agent, system_prompt="system")

    assert with_image < 10_000
    assert 0 < agent.context.active_context_tokens(without_image) < 5_000


def test_provider_payload_estimate_prunes_orphaned_tool_messages() -> None:
    messages = [
        {"role": "user", "content": "task"},
        {"role": "tool", "content": "orphan", "tool_call_id": "missing"},
        {
            "role": "assistant",
            "content": "reasoning",
            "tool_calls": [{"id": "pending"}],
        },
    ]

    assert _provider_visible_messages(messages) == [
        {"role": "user", "content": "task"},
        {"role": "assistant", "content": "reasoning"},
    ]


@pytest.mark.asyncio
async def test_provider_observation_controls_compaction_threshold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LLM_MAX_CONTEXT_TOKENS", "10000")
    monkeypatch.setenv("AGENT_COMPACTION_ENTRY_RATIO", "0.85")
    agent = _Agent()
    agent.llm_client.max_context_tokens = 10_000
    agent.context.add_message(MessageRole.USER, "small local prompt")
    local_tokens = _estimate_local_prompt_tokens(agent, system_prompt="system")
    agent.context.record_server_token_usage(
        input_tokens=9_000,
        local_tokens=local_tokens,
    )

    report = await apply_compaction(agent, system_prompt="system")

    assert report.tokens_before == 9_000