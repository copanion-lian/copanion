"""Tests for the per-model capability lookup + bootstrap auto-resolve.

Two layers:
  * ``resolve_model_capabilities(model)`` reads the bundled
    ``model_rates.json`` and returns the published context / max-output
    for known models. Unknown models or models without capability
    fields return ``None`` for those fields.
  * ``_resolve_token_limits(...)`` in bootstrap composes the env-var
    override, the auto-resolve hint, and the fallback default into the
    final limits used to construct the LLM client.
"""

from __future__ import annotations

import pytest

from copanion.core.bootstrap import (
    _DEFAULT_MAX_CONTEXT,
    _DEFAULT_MAX_OUTPUT,
    _resolve_token_limits,
)
from copanion.utils.token_tracker import resolve_model_capabilities


# ── resolve_model_capabilities ─────────────────────────────────────


@pytest.mark.parametrize(
    "model, expected_context, expected_max_output",
    [
        ("anthropic/claude-opus-4.6", 1_000_000, 128_000),
        ("openai/gpt-5.4", 1_050_000, 128_000),
        ("openai/gpt-5.4-mini", 400_000, 128_000),
        ("xiaomi/mimo-v2.5-pro", 1_048_576, 131_072),
        ("deepseek/deepseek-v4-pro", 1_048_576, 384_000),
        # Native bare names also carry capability fields where known.
        ("gpt-5.4", 1_050_000, 128_000),
        ("claude-opus-4-6", 1_000_000, 128_000),
    ],
)
def test_resolve_known_models(model: str, expected_context, expected_max_output):
    caps = resolve_model_capabilities(model)
    assert caps["context"] == expected_context, f"{model}: got {caps['context']}"
    assert caps["max_output"] == expected_max_output


def test_resolve_unknown_model_returns_none():
    caps = resolve_model_capabilities("unknown/never-released-model")
    assert caps == {"context": None, "max_output": None}


def test_resolve_empty_model_returns_none():
    caps = resolve_model_capabilities("")
    assert caps["context"] is None
    assert caps["max_output"] is None


def test_resolve_uses_longest_prefix():
    """Specific entry (gpt-5.4-mini) wins over the generic gpt-5.4 prefix."""
    mini = resolve_model_capabilities("openai/gpt-5.4-mini")
    full = resolve_model_capabilities("openai/gpt-5.4")
    assert mini["context"] == 400_000
    assert full["context"] == 1_050_000


# ── _resolve_token_limits ──────────────────────────────────────────


def test_explicit_env_override_wins():
    """Positive env-var values bypass the auto-resolve entirely."""
    ctx, out, ctx_src, out_src = _resolve_token_limits(
        "anthropic/claude-opus-4.6",
        requested_context=200_000,
        requested_output=16_384,
    )
    assert ctx == 200_000 and ctx_src == "env"
    assert out == 16_384 and out_src == "env"


def test_zero_env_triggers_auto_resolve():
    """The sentinel ``0`` falls through to the bundled capability hints."""
    ctx, out, ctx_src, out_src = _resolve_token_limits(
        "anthropic/claude-opus-4.6",
        requested_context=0,
        requested_output=0,
    )
    assert ctx == 1_000_000 and ctx_src == "auto"
    assert out == 128_000 and out_src == "auto"


def test_unknown_model_falls_back_to_defaults():
    """No env override, no model entry → conservative defaults."""
    ctx, out, ctx_src, out_src = _resolve_token_limits(
        "unknown/never-released",
        requested_context=0,
        requested_output=0,
    )
    assert ctx == _DEFAULT_MAX_CONTEXT and ctx_src == "default"
    assert out == _DEFAULT_MAX_OUTPUT and out_src == "default"


def test_partial_capability_uses_default_for_missing_field():
    """A model with only ``context`` (no ``max_output``) still resolves —
    output falls back to default while context auto-resolves."""
    # gpt-5-nano in the bundled file has context=400_000 but no max_output.
    ctx, out, ctx_src, out_src = _resolve_token_limits(
        "openai/gpt-5-nano",
        requested_context=0,
        requested_output=0,
    )
    assert ctx == 400_000 and ctx_src == "auto"
    assert out == _DEFAULT_MAX_OUTPUT and out_src == "default"


def test_mixed_env_and_auto():
    """Env override on context, auto-resolve on output (or vice versa)."""
    ctx, out, ctx_src, out_src = _resolve_token_limits(
        "anthropic/claude-opus-4.6",
        requested_context=64_000,  # explicit
        requested_output=0,         # auto
    )
    assert ctx == 64_000 and ctx_src == "env"
    assert out == 128_000 and out_src == "auto"
