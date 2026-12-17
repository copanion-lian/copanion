"""Typed contracts for framework-generated context fragments.

Copanion injects synthetic messages (context frames, plan status, loop alerts,
system directives, …) into the conversation and later has to tell them apart
from genuine human turns. Historically that was done by prefix-matching
``"[[AGENT_HINT:"`` in nine places with three different definitions.

These types let a fragment declare what it *is* — its kind, where it sits in the
prompt, how long it lives, and how many tokens it may occupy — so recognition is
a registry lookup instead of text parsing.

This package is a leaf: it must not import the agent loop, compaction, or any
provider module.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, Optional, Tuple


class FragmentKind(str, Enum):
    """Stable wire identifiers. Never rename a value once shipped."""

    USER_CONTEXT = "user_context"
    ACTIVE_CONTEXT = "active_context"
    CACHED_FRAME = "cached_frame"
    COMPACT_BOUNDARY = "compact_boundary"
    DEEP_THINK_PROMPT = "deep_think_prompt"
    DEEP_THINK_MEMO = "deep_think_memo"
    LOOP_ALERT = "loop_alert"
    FAILURE_ESCALATION = "failure_escalation"
    SYSTEM_DIRECTIVE = "system_directive"
    ABORT_MARKER = "abort_marker"
    STEERING_UPDATE = "steering_update"
    SCHEDULED_DELIVERY = "scheduled_delivery"
    STALE_FILE_NOTICE = "stale_file_notice"
    VISUAL_OBSERVATION = "visual_observation"
    TOOL_RESULT_PROJECTION = "tool_result_projection"
    HYDRATION_REPLAY = "hydration_replay"


class FragmentLifetime(str, Enum):
    REPLACE = "replace"  # one live instance per key; newer supersedes older
    APPEND = "append"  # every instance is part of the record
    EPHEMERAL = "ephemeral"  # rebuilt per turn, never persisted in history
    PINNED = "pinned"  # survives compaction unconditionally


class FragmentPlacement(str, Enum):
    CACHED_DYNAMIC = "cached_dynamic"  # persisted, cache-prefix friendly
    HISTORY_EVENT = "history_event"  # ordinary appended message
    TRAILING_HINT = "trailing_hint"  # volatile last message
    TOOL_ANNOTATION = "tool_annotation"  # prefixed onto a tool result


class TruncationStrategy(str, Enum):
    HEAD = "head"
    HEAD_TAIL = "head_tail"  # keep both setup and terminal evidence


#: ``max_tokens`` sentinel meaning "not bounded by this layer".
UNBOUNDED = 0


@dataclass(frozen=True)
class FragmentBudget:
    """Token ceiling for one fragment family.

    ``window_fraction`` lets a family scale with the model's context window;
    the effective budget is the smaller of the two when both are set.
    """

    max_tokens: int = UNBOUNDED
    window_fraction: float = 0.0
    strategy: TruncationStrategy = TruncationStrategy.HEAD_TAIL

    def resolve(self, context_window: int) -> int:
        """Effective ceiling in tokens; ``UNBOUNDED`` when not enforced."""
        if self.window_fraction > 0 and context_window > 0:
            scaled = int(context_window * self.window_fraction)
            if self.max_tokens == UNBOUNDED:
                return scaled
            return min(self.max_tokens, scaled)
        return self.max_tokens


@dataclass(frozen=True)
class FragmentSpec:
    """Declarative description of one framework-context family."""

    kind: FragmentKind
    label: str
    placement: FragmentPlacement
    lifetime: FragmentLifetime
    budget: FragmentBudget = field(default_factory=FragmentBudget)
    preserve_in_compaction: bool = False
    #: ``False`` marks content that should still count as human intent.
    is_framework_context: bool = True
    #: Requires a caller-supplied key to identify the live instance.
    keyed: bool = False
    #: Recognition fallback for messages written before this package existed.
    legacy_prefixes: Tuple[str, ...] = ()
    #: ``Message.metadata`` values that identify this kind in older histories.
    legacy_metadata: Tuple[Tuple[str, Any], ...] = ()

    def metadata(
        self,
        *,
        key: str = "",
        step: Optional[int] = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Build the ``Message.metadata`` entries that identify this fragment.

        Producers merge this into the metadata they already pass to
        ``Context.add_message`` — the rendered text is untouched, so prompt
        wording and prompt-cache prefixes are unaffected.
        """
        meta: Dict[str, Any] = {
            "fragment_kind": self.kind.value,
            "fragment": {
                "kind": self.kind.value,
                "schema_version": 1,
                "key": key,
                "label": self.label,
                "lifetime": self.lifetime.value,
                "placement": self.placement.value,
                "step": step,
            },
        }
        if extra:
            meta.update(extra)
        return meta
