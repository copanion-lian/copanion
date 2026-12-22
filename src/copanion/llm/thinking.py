"""Reasoning / extended-thinking policy abstraction.

Provider differences:

- OpenAI reasoning models accept a ``reasoning_effort`` request parameter
  (``low`` / ``medium`` / ``high`` and, for supported deployments, ``xhigh``).
  The returned usage includes a ``reasoning_tokens`` count that is
  charged against ``max_output_tokens``.
- Anthropic Claude 3.7+ with extended thinking: accept a ``thinking``
  block (``{"type": "enabled", "budget_tokens": N}``). Response contains
  ``thinking`` content blocks that MUST be preserved across the
  tool_use → tool_result → next assistant exchange.
- Non-reasoning models: reject the parameter; the client detects this at
  runtime and disables it for that model id (see "Capability detection").

Capability detection
--------------------
Model NAMES cannot reliably indicate whether a given deployment accepts the
reasoning-effort parameter — Azure deployment aliases are arbitrary and new
providers ship constantly. Rather than a name regex, the policy emits the
parameter optimistically and relies on the client to DISABLE it for a model
id the first time the provider rejects it with a parameter-specific 400
(cached for the process via ``mark_model_reasoning_unsupported``). An explicit
``agent_reasoning_effort_supported`` override (``auto|true|false``) takes
precedence over the runtime probe.

``ThinkingPolicy`` encapsulates the per-provider translation so the agent
loop stays provider-agnostic.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, Literal, Optional


ThinkingMode = Literal["disabled", "enabled", "adaptive"]
ReasoningEffort = Literal["low", "medium", "high", "xhigh"]

# An effort name as a provider spells it (``none``, ``minimal``, ``max``, ...).
# Providers add levels over time and differ per model, so a run may ask for
# any name its model's own list offers; the shape is all that is checked here.
_PROVIDER_EFFORT = re.compile(r"[a-z][a-z0-9_-]{0,23}")
# Names with a meaning of their own in ``AGENT_REASONING_EFFORT``.
_RESERVED_EFFORTS = frozenset({"disabled", "off", "adaptive"})


def is_provider_effort(value: Any) -> bool:
    """True for a string that can be sent as a provider effort value."""
    return (
        isinstance(value, str)
        and value not in _RESERVED_EFFORTS
        and _PROVIDER_EFFORT.fullmatch(value) is not None
    )


# ── Runtime capability cache ───────────────────────────────────────────
# Model NAMES cannot reliably indicate whether a deployment accepts the
# reasoning-effort parameter (Azure deployment aliases are arbitrary, and new
# providers appear constantly). Instead of a name regex, the parameter is
# emitted optimistically; the client disables it for a model id the first time
# the provider rejects it with a parameter-specific 400 and records that here,
# so the probe is paid at most once per model per process.
_REASONING_UNSUPPORTED_MODELS: set = set()


def mark_model_reasoning_unsupported(model: str) -> None:
    """Record that ``model`` rejected the reasoning-effort parameter."""
    if model:
        _REASONING_UNSUPPORTED_MODELS.add(model)


def model_reasoning_known_unsupported(model: str) -> bool:
    """True iff ``model`` previously rejected the reasoning-effort parameter."""
    return bool(model) and model in _REASONING_UNSUPPORTED_MODELS


# A model may take the parameter and refuse one level of it. Only that level
# is remembered, so a run that asks for another one still gets it.
_REJECTED_EFFORTS: set = set()


def mark_reasoning_effort_rejected(model: str, effort: str) -> None:
    """Record that ``model`` takes reasoning efforts, but not ``effort``."""
    if model and effort:
        _REJECTED_EFFORTS.add((model, effort))


def clear_reasoning_support_cache() -> None:
    """Forget all cached reasoning-capability probes (mainly for tests)."""
    _REASONING_UNSUPPORTED_MODELS.clear()
    _REJECTED_EFFORTS.clear()


def _parse_support_override(value: Any) -> Optional[bool]:
    """Map the ``agent_reasoning_effort_supported`` setting to a tri-state.

    ``auto``/unknown → ``None`` (probe at runtime); truthy → ``True`` (always
    emit, skip the probe); falsy → ``False`` (never emit — known non-reasoning
    deployment).
    """
    s = str(value if value is not None else "auto").strip().lower()
    if s in ("true", "yes", "on", "1", "enabled", "supported"):
        return True
    if s in ("false", "no", "off", "0", "unsupported"):
        return False
    return None


@dataclass
class ThinkingPolicy:
    """Configuration for reasoning-mode LLM calls.

    Attributes:
        mode: ``disabled`` (default) / ``enabled`` / ``adaptive``. Adaptive
            is provider-driven (Anthropic chooses); elsewhere behaves like
            ``enabled``.
        openai_reasoning_effort: ``reasoning_effort`` value (``low`` default)
            forwarded to OpenAI/Azure reasoning models and OpenRouter slugs.
            From settings it is one of ``low|medium|high|xhigh``; a per-run
            choice may be any level the run's model offers (``max``, ...).
        max_thinking_tokens: Anthropic ``budget_tokens`` for thinking
            blocks. ``None`` → provider default.
        support_override: Capability override for the reasoning-effort
            parameter — ``None`` (auto: emit + probe), ``True`` (always emit),
            ``False`` (never emit).
    """

    mode: ThinkingMode = "disabled"
    openai_reasoning_effort: str = "low"
    max_thinking_tokens: Optional[int] = None
    # Capability override for the reasoning-effort parameter:
    #   None  → auto (emit optimistically; disable on a param-specific 400)
    #   True  → always emit (skip the runtime probe)
    #   False → never emit (known non-reasoning deployment)
    support_override: Optional[bool] = None

    # ── Constructors ────────────────────────────────────────────────────

    @classmethod
    def from_config(cls, settings: Any, effort: Optional[str] = None) -> "ThinkingPolicy":
        """Build from the project's ``Settings`` instance.

        Looks for ``agent_reasoning_effort``
        (``disabled|low|medium|high|xhigh|adaptive``) and
        ``agent_thinking_max_tokens``. Human-readable extra-high aliases are
        normalized to the OpenAI API's canonical ``xhigh`` value. Unknown
        values fall back to ``disabled``.

        ``effort`` replaces ``agent_reasoning_effort`` for this policy (a
        per-run choice); the other settings still apply. A per-run choice was
        checked against the model's own list, so it may also be a provider
        level the setting does not know (``minimal``, ``max``, ...), and
        ``none`` then asks the model for no reasoning; in the setting,
        ``none`` keeps its old meaning of "send nothing".
        """
        per_run = effort is not None
        if effort is None:
            effort = getattr(settings, "agent_reasoning_effort", "disabled")
        raw = str(effort or "disabled").lower()
        max_thinking = getattr(settings, "agent_thinking_max_tokens", None)
        support_override = _parse_support_override(
            getattr(settings, "agent_reasoning_effort_supported", "auto")
        )

        if raw in ("disabled", "off", "") or (raw == "none" and not per_run):
            return cls(mode="disabled")
        if raw == "adaptive":
            return cls(
                mode="adaptive",
                max_thinking_tokens=max_thinking,
                support_override=support_override,
            )
        if raw in ("extra high", "extra-high", "extra_high"):
            raw = "xhigh"
        if raw in ("low", "medium", "high", "xhigh") or (per_run and is_provider_effort(raw)):
            return cls(
                mode="enabled",
                openai_reasoning_effort=raw,
                max_thinking_tokens=max_thinking,
                support_override=support_override,
            )
        # Unrecognized — safest default is disabled.
        return cls(mode="disabled")

    # ── Provider checks ─────────────────────────────────────────────────

    def applies_to_model(
        self,
        model: str,
        *,
        capability_key: Optional[str] = None,
    ) -> bool:
        """True iff the policy would emit a reasoning hint for ``model``.

        Capability is no longer guessed from the model name. The policy applies
        whenever it is enabled and not explicitly/known-to-be unsupported:

        - ``support_override is False`` → never (operator force-off).
        - otherwise ``True``, unless the model is in the runtime
          "known-unsupported" cache (populated when the provider 400s on the
          parameter) and the operator has not forced it on.
        """
        if self.mode == "disabled":
            return False
        if self.support_override is False:
            return False
        cache_key = capability_key or model
        return self.support_override is True or not self._known_rejected(cache_key)

    def _known_rejected(self, cache_key: str) -> bool:
        """True once the provider refused the parameter or this level of it."""
        return model_reasoning_known_unsupported(cache_key) or (
            self.mode == "enabled"
            and (cache_key, self.openai_reasoning_effort) in _REJECTED_EFFORTS
        )

    # ── Provider param translations ─────────────────────────────────────

    def to_openai_params(
        self,
        model: str,
        *,
        openrouter: Optional[bool] = None,
        capability_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Return the kwargs to merge into ``chat.completions.create``.

        Empty dict when the policy is disabled, force-disabled via
        ``support_override``, or the model is known (from a prior 400) not to
        accept the parameter. Otherwise two provider shapes apply:

        - OpenRouter aggregator slugs (``provider/model``) take the unified
          ``reasoning`` object, which must travel in ``extra_body`` because it
          is not a native OpenAI SDK parameter. OpenRouter forwards it to the
          upstream provider (Anthropic ``thinking``, Gemini thinking levels,
          DeepSeek/GLM reasoning effort) and ignores it for non-reasoning
          models, so emitting it is always safe.
        - Any other (native OpenAI / Azure) endpoint takes the first-class
          ``reasoning_effort`` parameter. It is emitted OPTIMISTICALLY — the
          model name is not inspected — and the client disables + caches it for
          this model id if the provider rejects it (see
          ``mark_model_reasoning_unsupported``).

        ``adaptive`` maps to ``{"enabled": true}`` for OpenRouter (let the
        provider choose); for a native OpenAI endpoint there is nothing to send
        (the model reasons at its own default), so it returns ``{}``.
        """
        if self.mode == "disabled":
            return {}
        if self.support_override is False:
            return {}
        cache_key = capability_key or model
        if self.support_override is not True and self._known_rejected(cache_key):
            return {}
        # Preserve slash-based inference for external callers that do not know
        # their endpoint; the OpenAI client passes an explicit endpoint hint.
        is_openrouter = "/" in (model or "") if openrouter is None else openrouter
        if is_openrouter:
            reasoning = self.to_openrouter_reasoning()
            if reasoning:
                return {"extra_body": {"reasoning": reasoning}}
            return {}
        # Native OpenAI / Azure endpoint: first-class ``reasoning_effort``.
        if self.mode == "enabled":
            return {"reasoning_effort": self.openai_reasoning_effort}
        return {}

    def to_openrouter_reasoning(self) -> Dict[str, Any]:
        """Return the OpenRouter unified ``reasoning`` object (provider-neutral).

        Shape (https://openrouter.ai/docs/use-cases/reasoning-tokens):
            ``{"effort": "low|medium|high|xhigh"}`` and/or ``{"max_tokens": N}``,
            or ``{"enabled": true}`` to let the provider pick its default.
        Empty dict when disabled.
        """
        if self.mode == "disabled":
            return {}
        if self.mode == "adaptive":
            block: Dict[str, Any] = {"enabled": True}
            if self.max_thinking_tokens:
                block = {"max_tokens": int(self.max_thinking_tokens)}
            return block
        # OpenRouter treats effort and an explicit token budget as alternative
        # ways to allocate reasoning. Prefer the concrete budget when supplied.
        if self.max_thinking_tokens:
            return {"max_tokens": int(self.max_thinking_tokens)}
        return {"effort": self.openai_reasoning_effort}

    def to_anthropic_params(self) -> Dict[str, Any]:
        """Return the ``thinking`` kwarg for Anthropic's Messages API.

        Empty dict when disabled. ``adaptive`` lets the provider choose
        and is encoded as ``{"type": "enabled"}`` without a budget so the
        model falls back to its own default.
        """
        if self.mode == "disabled":
            return {}
        block: Dict[str, Any] = {"type": "enabled"}
        if self.mode == "enabled" and self.max_thinking_tokens:
            block["budget_tokens"] = int(self.max_thinking_tokens)
        return {"thinking": block}
