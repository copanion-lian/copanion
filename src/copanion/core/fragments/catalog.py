"""The registry of framework-context fragment families.

One module owns the full list so "is this framework context?" has a single
answer, and so adding a new synthetic message is a deliberate act (register a
spec) rather than an accident (invent another prefix).
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, Optional, Tuple

from copanion.core.fragments.types import (
    FragmentBudget,
    FragmentKind,
    FragmentLifetime,
    FragmentPlacement,
    FragmentSpec,
)


#: Marker that opens every ``[[AGENT_HINT: ...]]`` block.
HINT_PREFIX = "[[AGENT_HINT:"
#: Closing tag used by block-style fragments.
HINT_SUFFIX = "[[/AGENT_HINT]]"


class FragmentRegistry:
    """Lookup by kind, by label prefix, or by legacy metadata."""

    def __init__(self) -> None:
        self._by_kind: Dict[FragmentKind, FragmentSpec] = {}
        self._frozen = False

    def register(self, spec: FragmentSpec) -> None:
        if self._frozen:
            raise RuntimeError("fragment registry is frozen")
        if spec.kind in self._by_kind:
            raise ValueError(f"duplicate fragment kind: {spec.kind}")
        self._by_kind[spec.kind] = spec

    def freeze(self) -> None:
        self._frozen = True

    def get(self, kind: FragmentKind) -> Optional[FragmentSpec]:
        return self._by_kind.get(kind)

    def all(self) -> Tuple[FragmentSpec, ...]:
        return tuple(self._by_kind.values())

    def by_content_prefix(self, content: str) -> Optional[FragmentSpec]:
        """Resolve a legacy message by its rendered marker.

        Longest prefix wins so ``DeepThinkMemo`` is not shadowed by
        ``DeepThink``.
        """
        best: Optional[FragmentSpec] = None
        best_len = -1
        for spec in self._by_kind.values():
            for prefix in spec.legacy_prefixes:
                if len(prefix) > best_len and content.startswith(prefix):
                    best = spec
                    best_len = len(prefix)
        return best

    def by_legacy_metadata(self, metadata: Dict[str, Any]) -> Optional[FragmentSpec]:
        for spec in self._by_kind.values():
            for key, value in spec.legacy_metadata:
                if metadata.get(key) == value:
                    return spec
        return None


def _hint(label: str) -> str:
    return f"{HINT_PREFIX} {label}"


REGISTRY = FragmentRegistry()


def _register_all(specs: Iterable[FragmentSpec]) -> None:
    for spec in specs:
        REGISTRY.register(spec)


_register_all(
    [
        # Volatile per-turn hint, rebuilt in full on every request.
        # The ceiling is a runaway guard, NOT a shaping budget: the body is a
        # concatenation of fixed instruction blocks, so truncating it mid-block
        # corrupts a directive rather than trimming filler. Keep it far above
        # what the producer normally emits  - a ceiling near the natural size
        # clamps almost every turn and silently damages the prompt.
        FragmentSpec(
            kind=FragmentKind.ACTIVE_CONTEXT,
            label="Active Context",
            placement=FragmentPlacement.TRAILING_HINT,
            lifetime=FragmentLifetime.EPHEMERAL,
            budget=FragmentBudget(max_tokens=8_000),
            # Normally rebuilt per turn rather than stored, but compaction has
            # always passed a stored copy through untouched; keep that.
            preserve_in_compaction=True,
            legacy_prefixes=(_hint("Active Context"),),
        ),
        FragmentSpec(
            kind=FragmentKind.USER_CONTEXT,
            label="UserContext",
            placement=FragmentPlacement.TRAILING_HINT,
            lifetime=FragmentLifetime.EPHEMERAL,
            legacy_prefixes=(_hint("UserContext"),),
        ),
        # Bulky semi-stable context. Append-only on purpose: rewriting these
        # would invalidate the provider prompt-cache prefix, which is also why
        # they declare no budget: truncating a plan or skill frame would corrupt
        # it, and rewriting one to fit would defeat the caching it exists for.
        FragmentSpec(
            kind=FragmentKind.CACHED_FRAME,
            label="Cached Context Frame",
            placement=FragmentPlacement.CACHED_DYNAMIC,
            lifetime=FragmentLifetime.REPLACE,
            preserve_in_compaction=True,
            keyed=True,
            legacy_prefixes=(
                _hint("Cached Context Frame"),
                _hint("Memory"),
                _hint("Plan Status"),
            ),
            legacy_metadata=(("source", "dynamic_context_frame"),),
        ),
        FragmentSpec(
            kind=FragmentKind.COMPACT_BOUNDARY,
            label="Compact Boundary",
            placement=FragmentPlacement.HISTORY_EVENT,
            lifetime=FragmentLifetime.PINNED,
            preserve_in_compaction=True,
            legacy_prefixes=(_hint("Compact Boundary"),),
            legacy_metadata=(("compact_marker", "boundary"),),
        ),
        FragmentSpec(
            kind=FragmentKind.DEEP_THINK_MEMO,
            label="DeepThinkMemo",
            placement=FragmentPlacement.HISTORY_EVENT,
            lifetime=FragmentLifetime.APPEND,
            legacy_prefixes=(_hint("DeepThinkMemo"),),
        ),
        FragmentSpec(
            kind=FragmentKind.DEEP_THINK_PROMPT,
            label="DeepThink",
            placement=FragmentPlacement.HISTORY_EVENT,
            lifetime=FragmentLifetime.APPEND,
            legacy_prefixes=(_hint("DeepThink"),),
        ),
        # Loop detectors emit one label per detector; they are one family.
        FragmentSpec(
            kind=FragmentKind.LOOP_ALERT,
            label="Loop Detected",
            placement=FragmentPlacement.HISTORY_EVENT,
            lifetime=FragmentLifetime.APPEND,
            legacy_prefixes=(
                _hint("ForcedDeepThink"),
                _hint("Skill Validation Loop Detected"),
                _hint("Read Loop Detected"),
                _hint("Repeated Artifact Rewrite Detected"),
                _hint("Stage Transition Loop Detected"),
                _hint("Artifact Validation Loop Detected"),
                _hint("Validation-Gated Execution Loop Detected"),
                _hint("Stuck Loop Detected"),
            ),
        ),
        # Three label variants, one of them interpolated with a run count.
        FragmentSpec(
            kind=FragmentKind.FAILURE_ESCALATION,
            label="Repeated Failure",
            placement=FragmentPlacement.HISTORY_EVENT,
            lifetime=FragmentLifetime.APPEND,
            legacy_prefixes=(
                _hint("REPEATED FAILURE"),
                _hint("SAME FAILURE"),
                _hint("same failure repeated"),
            ),
        ),
        FragmentSpec(
            kind=FragmentKind.SYSTEM_DIRECTIVE,
            label="System",
            placement=FragmentPlacement.HISTORY_EVENT,
            lifetime=FragmentLifetime.APPEND,
            legacy_prefixes=(_hint("System"),),
        ),
        FragmentSpec(
            kind=FragmentKind.ABORT_MARKER,
            label="Abort",
            placement=FragmentPlacement.HISTORY_EVENT,
            lifetime=FragmentLifetime.APPEND,
            legacy_prefixes=(_hint("Abort"),),
        ),
        # Mid-task human messages. Framework-formatted, but the content is the
        # user's own words, so planners and reflection must still see it.
        FragmentSpec(
            kind=FragmentKind.STEERING_UPDATE,
            label="Runtime Input",
            placement=FragmentPlacement.HISTORY_EVENT,
            lifetime=FragmentLifetime.APPEND,
            is_framework_context=False,
            legacy_metadata=(("source", "live_steer"),),
        ),
        # Injected as ASSISTANT, unlike every other family.
        FragmentSpec(
            kind=FragmentKind.SCHEDULED_DELIVERY,
            label="Scheduled Delivery",
            placement=FragmentPlacement.HISTORY_EVENT,
            lifetime=FragmentLifetime.APPEND,
            legacy_prefixes=(_hint("Scheduled Delivery"),),
            legacy_metadata=(("source", "scheduler"),),
        ),
        FragmentSpec(
            kind=FragmentKind.STALE_FILE_NOTICE,
            label="StaleFile",
            placement=FragmentPlacement.TOOL_ANNOTATION,
            lifetime=FragmentLifetime.EPHEMERAL,
            legacy_prefixes=(_hint("StaleFile"),),
        ),
        FragmentSpec(
            kind=FragmentKind.VISUAL_OBSERVATION,
            label="Visual Observation",
            placement=FragmentPlacement.HISTORY_EVENT,
            lifetime=FragmentLifetime.APPEND,
            legacy_metadata=(("source", "visual_observation"),),
        ),
        FragmentSpec(
            kind=FragmentKind.TOOL_RESULT_PROJECTION,
            label="Tool Result Projection",
            placement=FragmentPlacement.HISTORY_EVENT,
            lifetime=FragmentLifetime.APPEND,
            legacy_metadata=(("tool_result_projected", True),),
        ),
        # Replayed dialogue: reconstructed by the framework, but it carries real
        # human intent, so planners and reflection must still see it as a turn.
        FragmentSpec(
            kind=FragmentKind.HYDRATION_REPLAY,
            label="Hydration Replay",
            placement=FragmentPlacement.HISTORY_EVENT,
            lifetime=FragmentLifetime.APPEND,
            is_framework_context=False,
            legacy_metadata=(("source", "hydration"),),
        ),
    ]
)

REGISTRY.freeze()
