"""Tests for ThinkingPolicy."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from copanion.llm.thinking import (
    ThinkingPolicy,
    clear_reasoning_support_cache,
    mark_model_reasoning_unsupported,
    model_reasoning_known_unsupported,
)


@pytest.fixture(autouse=True)
def _reset_cache() -> None:
    """Each test starts with an empty runtime capability cache."""
    clear_reasoning_support_cache()
    yield
    clear_reasoning_support_cache()


def test_disabled_by_default() -> None:
    s = SimpleNamespace(agent_reasoning_effort="disabled", agent_thinking_max_tokens=None)
    policy = ThinkingPolicy.from_config(s)
    assert policy.mode == "disabled"
    assert policy.to_openai_params("o1-mini") == {}
    assert policy.to_anthropic_params() == {}


def test_enabled_low_passes_to_o_series() -> None:
    s = SimpleNamespace(agent_reasoning_effort="low", agent_thinking_max_tokens=None)
    policy = ThinkingPolicy.from_config(s)
    assert policy.mode == "enabled"
    assert policy.openai_reasoning_effort == "low"
    assert policy.to_openai_params("o3-mini") == {"reasoning_effort": "low"}
    assert policy.to_openai_params("o1") == {"reasoning_effort": "low"}


def test_enabled_emits_optimistically_for_any_native_model() -> None:
    # Capability is no longer guessed from the name: any native (no-slash)
    # endpoint gets the first-class param emitted optimistically. The client
    # disables it at runtime if the provider rejects it.
    s = SimpleNamespace(agent_reasoning_effort="high", agent_thinking_max_tokens=None)
    policy = ThinkingPolicy.from_config(s)
    assert policy.to_openai_params("gpt-4o") == {"reasoning_effort": "high"}
    assert policy.to_openai_params("gpt-5.4-jianxun") == {"reasoning_effort": "high"}


def test_support_override_false_never_emits() -> None:
    s = SimpleNamespace(
        agent_reasoning_effort="high",
        agent_thinking_max_tokens=None,
        agent_reasoning_effort_supported="false",
    )
    policy = ThinkingPolicy.from_config(s)
    assert policy.support_override is False
    assert policy.to_openai_params("o3-mini") == {}
    assert policy.to_openai_params("anthropic/claude-opus-4.8") == {}
    assert not policy.applies_to_model("o3-mini")


def test_runtime_cache_disables_known_unsupported_model() -> None:
    policy = ThinkingPolicy(mode="enabled", openai_reasoning_effort="low")
    assert policy.to_openai_params("gpt-4o") == {"reasoning_effort": "low"}
    # After the client records a rejection, the param is suppressed.
    mark_model_reasoning_unsupported("gpt-4o")
    assert model_reasoning_known_unsupported("gpt-4o")
    assert policy.to_openai_params("gpt-4o") == {}
    assert not policy.applies_to_model("gpt-4o")
    # A different, un-probed model is unaffected.
    assert policy.to_openai_params("gpt-5.4-jianxun") == {"reasoning_effort": "low"}


def test_support_override_true_beats_runtime_cache() -> None:
    s = SimpleNamespace(
        agent_reasoning_effort="medium",
        agent_thinking_max_tokens=None,
        agent_reasoning_effort_supported="true",
    )
    policy = ThinkingPolicy.from_config(s)
    assert policy.support_override is True
    mark_model_reasoning_unsupported("gpt-4o")
    # Force-on ignores the runtime cache.
    assert policy.to_openai_params("gpt-4o") == {"reasoning_effort": "medium"}


def test_applies_to_model() -> None:
    enabled = ThinkingPolicy(mode="enabled")
    assert enabled.applies_to_model("o1")
    assert enabled.applies_to_model("o3-mini")
    assert enabled.applies_to_model("o4-mini")
    # Optimistic: unknown / non-reasoning names also apply until probed.
    assert enabled.applies_to_model("gpt-4o")
    assert enabled.applies_to_model("gpt-5.4-jianxun")
    disabled = ThinkingPolicy(mode="disabled")
    assert not disabled.applies_to_model("o1")


def test_adaptive_mode() -> None:
    s = SimpleNamespace(agent_reasoning_effort="adaptive", agent_thinking_max_tokens=4096)
    policy = ThinkingPolicy.from_config(s)
    assert policy.mode == "adaptive"
    # Adaptive isn't an OpenAI concept: no params.
    assert policy.to_openai_params("o1") == {}
    # Anthropic: type=enabled, no budget (provider chooses).
    ant = policy.to_anthropic_params()
    assert ant == {"thinking": {"type": "enabled"}}


def test_anthropic_budget_forwarded() -> None:
    policy = ThinkingPolicy(mode="enabled", max_thinking_tokens=2048)
    assert policy.to_anthropic_params() == {
        "thinking": {"type": "enabled", "budget_tokens": 2048}
    }


def test_unknown_value_defaults_to_disabled() -> None:
    s = SimpleNamespace(agent_reasoning_effort="bogus", agent_thinking_max_tokens=None)
    policy = ThinkingPolicy.from_config(s)
    assert policy.mode == "disabled"


def test_openrouter_slug_gets_unified_reasoning_effort() -> None:
    policy = ThinkingPolicy(mode="enabled", openai_reasoning_effort="high")
    # Aggregator slugs ("provider/model") take the unified reasoning object in
    # extra_body, NOT the native o-series reasoning_effort param.
    for slug in (
        "anthropic/claude-opus-4.8",
        "google/gemini-3.1-pro-preview",
        "deepseek/deepseek-v4-pro",
        "z-ai/glm-5.2",
    ):
        assert policy.to_openai_params(slug) == {
            "extra_body": {"reasoning": {"effort": "high"}}
        }
        assert policy.applies_to_model(slug)


def test_openrouter_slug_reasoning_includes_max_tokens() -> None:
    policy = ThinkingPolicy(
        mode="enabled", openai_reasoning_effort="medium", max_thinking_tokens=8000
    )
    assert policy.to_openai_params("anthropic/claude-opus-4.8") == {
        "extra_body": {"reasoning": {"max_tokens": 8000}}
    }


def test_adaptive_openrouter_slug_enables_provider_default() -> None:
    policy = ThinkingPolicy(mode="adaptive")
    assert policy.to_openai_params("google/gemini-3.1-pro-preview") == {
        "extra_body": {"reasoning": {"enabled": True}}
    }
    # With a token budget, adaptive forwards max_tokens instead of enabled.
    policy_budget = ThinkingPolicy(mode="adaptive", max_thinking_tokens=4096)
    assert policy_budget.to_openai_params("deepseek/deepseek-v4-pro") == {
        "extra_body": {"reasoning": {"max_tokens": 4096}}
    }


def test_disabled_emits_no_reasoning_for_slug() -> None:
    policy = ThinkingPolicy(mode="disabled")
    assert policy.to_openai_params("anthropic/claude-opus-4.8") == {}
    assert policy.to_openrouter_reasoning() == {}
    assert not policy.applies_to_model("anthropic/claude-opus-4.8")


def test_native_o_series_still_uses_reasoning_effort_not_extra_body() -> None:
    # A native OpenAI reasoning model (no slash) must keep the first-class param.
    policy = ThinkingPolicy(mode="enabled", openai_reasoning_effort="low")
    assert policy.to_openai_params("o3-mini") == {"reasoning_effort": "low"}


def test_endpoint_hint_overrides_slash_model_name_inference() -> None:
    policy = ThinkingPolicy(mode="enabled", openai_reasoning_effort="medium")

    assert policy.to_openai_params(
        "custom/provider-deployment", openrouter=False
    ) == {"reasoning_effort": "medium"}
    assert policy.to_openai_params(
        "custom-deployment", openrouter=True
    ) == {"extra_body": {"reasoning": {"effort": "medium"}}}


@pytest.mark.parametrize("configured", ["xhigh", "extra high", "extra-high", "extra_high"])
def test_extra_high_is_normalized_to_openai_xhigh(configured: str) -> None:
    settings = SimpleNamespace(
        agent_reasoning_effort=configured,
        agent_thinking_max_tokens=None,
        agent_reasoning_effort_supported="true",
    )
    policy = ThinkingPolicy.from_config(settings)

    assert policy.mode == "enabled"
    assert policy.openai_reasoning_effort == "xhigh"
    assert policy.to_openai_params("gpt-5.5") == {"reasoning_effort": "xhigh"}
