"""Per-run model and reasoning-effort selection.

One agent run can target a different model and reasoning effort than the
server default. The choice is task-local state (a ``ContextVar``) instead of
a field on the shared ``Agent`` or LLM client:

- every holder of the shared model client (main loop, compaction, completion
  checks, planner, memory, tools, sub-agents) resolves the model at call time
  through ``AccountedModelClient``, so they all follow the run without being
  rewired;
- asyncio copies the context into child tasks and ``asyncio.to_thread``
  workers, so work spawned by the run follows it too;
- other tasks (channels, the scheduler, a later run) never see the override,
  and nothing on the shared objects has to be restored when the run ends.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Iterator, Optional, Sequence

from copanion.llm.thinking import is_provider_effort
from copanion.utils.token_tracker import resolve_model_capabilities


# Ordered lowest first. ``disabled`` sends no reasoning parameter, so the
# model applies its own default; it does not force reasoning off.
REASONING_EFFORTS: tuple[str, ...] = ("disabled", "low", "medium", "high", "xhigh")
# Provider-chosen budget. Accepted, but only advertised when it is the
# configured server default (it is not a point on the low → xhigh scale).
ADAPTIVE_REASONING_EFFORT = "adaptive"
# Levels an endpoint may list for one of its models, lowest first. ``none``
# asks the model for no reasoning at all, which ``disabled`` does not.
PROVIDER_EFFORT_ORDER: tuple[str, ...] = (
    "none", "minimal", "low", "medium", "high", "xhigh", "max",
)

# Fallbacks for a model no source knows; the same values
# ``bootstrap._resolve_token_limits`` uses for the configured model.
DEFAULT_MAX_CONTEXT_TOKENS = 128_000
DEFAULT_MAX_OUTPUT_TOKENS = 4_096

_EFFORT_ALIASES = {
    "": "disabled",
    "off": "disabled",
    "none": "disabled",
    "extra high": "xhigh",
    "extra-high": "xhigh",
    "extra_high": "xhigh",
}


def normalize_reasoning_effort(value: Any) -> Optional[str]:
    """Return the canonical effort name, or ``None`` when unrecognised.

    Accepts the spellings ``ThinkingPolicy.from_config`` accepts.
    """
    raw = str(value if value is not None else "").strip().lower()
    raw = _EFFORT_ALIASES.get(raw, raw)
    if raw in REASONING_EFFORTS or raw == ADAPTIVE_REASONING_EFFORT:
        return raw
    return None


def provider_reasoning_efforts(reported: Any) -> Optional[tuple[str, ...]]:
    """One model's effort levels as its endpoint listed them, lowest first.

    ``None`` when the listing does not say (anything but a list); an empty
    tuple when it says the model takes no effort. Entries that could not be
    sent as an effort value are left out; a level this module has not heard
    of is kept, after the known ones.
    """
    if not isinstance(reported, (list, tuple)):
        return None
    names: list[str] = []
    for value in reported:
        name = value.strip().lower() if isinstance(value, str) else ""
        if is_provider_effort(name) and name not in names:
            names.append(name)
    known = [name for name in PROVIDER_EFFORT_ORDER if name in names]
    return tuple(known + [name for name in names if name not in PROVIDER_EFFORT_ORDER])


def match_reasoning_effort(value: Any, offered: Sequence[str]) -> Optional[str]:
    """The entry of ``offered`` that a requested effort names, or ``None``.

    ``offered`` is the list one model can be run with. The spellings the
    setting accepts work here too (``off``, ``extra high``). ``none`` is the
    model's own "no reasoning" level when it has one, and otherwise the old
    alias for ``disabled``.
    """
    raw = str(value if value is not None else "").strip().lower()
    if raw in offered:
        return raw
    alias = _EFFORT_ALIASES.get(raw, raw)
    return alias if alias in offered else None


@dataclass(frozen=True)
class ModelSelection:
    """Model / reasoning effort for one run; ``None`` keeps the default."""

    model: Optional[str] = None
    reasoning_effort: Optional[str] = None

    def __bool__(self) -> bool:
        return bool(self.model or self.reasoning_effort)


_CURRENT_SELECTION: ContextVar[Optional[ModelSelection]] = ContextVar(
    "copanion_model_selection",
    default=None,
)


@contextmanager
def bind_model_selection(selection: Optional[ModelSelection]) -> Iterator[None]:
    """Apply ``selection`` to model calls made in this context.

    An empty selection leaves the current one in place, so a sub-agent run
    started without a choice of its own follows the run that spawned it.
    """
    if not selection:
        yield
        return
    token = _CURRENT_SELECTION.set(selection)
    try:
        yield
    finally:
        _CURRENT_SELECTION.reset(token)


def current_model_selection() -> Optional[ModelSelection]:
    return _CURRENT_SELECTION.get()


def current_model_override() -> Optional[str]:
    selection = _CURRENT_SELECTION.get()
    return (selection.model or None) if selection is not None else None


def current_reasoning_effort_override() -> Optional[str]:
    selection = _CURRENT_SELECTION.get()
    return (selection.reasoning_effort or None) if selection is not None else None


def known_token_limits(
    model: str,
    requested_context: int = 0,
    requested_output: int = 0,
) -> tuple[Optional[int], Optional[int]]:
    """Token limits for a model other than the configured default.

    ``LLM_MAX_CONTEXT_TOKENS`` / ``LLM_MAX_OUTPUT_TOKENS`` were sized for the
    configured model, so here they act as a ceiling rather than an override:
    the smaller of the explicit value and the bundled capability hint wins.
    A limit neither source knows comes back as ``None``.
    """
    capabilities = resolve_model_capabilities(model)

    def _pick(capability: Optional[int], requested: int) -> Optional[int]:
        known = [int(value) for value in (capability, requested) if value and value > 0]
        return min(known) if known else None

    return (
        _pick(capabilities.get("context"), requested_context),
        _pick(capabilities.get("max_output"), requested_output),
    )
