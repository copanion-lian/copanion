"""Tests for typed, bounded context fragments."""

from __future__ import annotations

from datetime import datetime

import pytest

from copanion.core.compaction.boundary import is_per_turn_hint
from copanion.core.context import Context, Message, MessageRole
from copanion.core.fragments import (
    REGISTRY,
    FragmentBudget,
    FragmentKind,
    FragmentPlacement,
    FragmentSpec,
    FragmentLifetime,
    TruncationStrategy,
    apply_budget,
    fragment_kind_of,
    is_framework_context,
    is_framework_only,
    is_real_user_turn,
    preserve_in_compaction,
    spec_of,
)


def _msg(content, metadata=None, role=MessageRole.USER) -> Message:
    return Message(
        role=role,
        content=content,
        timestamp=datetime.now(),
        metadata=metadata or {},
    )


# ── Registry ──────────────────────────────────────────────────────────


def test_every_registered_kind_is_reachable() -> None:
    """A spec nothing can resolve is dead weight: it must be recognizable by a
    marker prefix or by legacy metadata."""
    for spec in REGISTRY.all():
        assert REGISTRY.get(spec.kind) is spec
        assert spec.legacy_prefixes or spec.legacy_metadata, (
            f"{spec.kind.value} can never be resolved; wire a producer or drop it"
        )


def test_registry_rejects_duplicate_kind_and_is_frozen() -> None:
    with pytest.raises(RuntimeError):
        REGISTRY.register(
            FragmentSpec(
                kind=FragmentKind.ABORT_MARKER,
                label="dup",
                placement=FragmentPlacement.HISTORY_EVENT,
                lifetime=FragmentLifetime.APPEND,
            )
        )


def test_longest_marker_prefix_wins() -> None:
    """``DeepThinkMemo`` must not be shadowed by the ``DeepThink`` prefix."""
    assert fragment_kind_of(_msg("[[AGENT_HINT: DeepThinkMemo]] note")) == (
        FragmentKind.DEEP_THINK_MEMO
    )
    assert fragment_kind_of(_msg("[[AGENT_HINT: DeepThink]] pause")) == (
        FragmentKind.DEEP_THINK_PROMPT
    )


def test_interpolated_failure_label_resolves() -> None:
    assert fragment_kind_of(
        _msg("[[AGENT_HINT: SAME FAILURE 3x — STRATEGY MUST CHANGE]] retry")
    ) == FragmentKind.FAILURE_ESCALATION


# ── Recognition ───────────────────────────────────────────────────────


def test_metadata_beats_content() -> None:
    msg = _msg("looks like an ordinary answer", {"source": "scheduler"})
    assert fragment_kind_of(msg) == FragmentKind.SCHEDULED_DELIVERY
    assert is_framework_context(msg)


def test_plain_user_text_is_a_real_turn() -> None:
    msg = _msg("what is the weather in Beijing?")
    assert spec_of(msg) is None
    assert is_real_user_turn(msg)
    assert not is_framework_only(msg)


def test_hydration_replay_counts_as_human_intent() -> None:
    """Replayed dialogue is framework-produced but carries real user intent."""
    msg = _msg("earlier question", {"source": "hydration"})
    assert fragment_kind_of(msg) == FragmentKind.HYDRATION_REPLAY
    assert is_real_user_turn(msg)


def test_runtime_steering_counts_as_human_intent() -> None:
    """Mid-task steering is the user's own words wrapped in framework text; it
    must keep reaching planners, reflection, and compaction context."""
    msg = _msg(
        "Runtime human input during active task:\nInput 1 (user): also add tests",
        {"source": "live_steer"},
    )
    assert fragment_kind_of(msg) == FragmentKind.STEERING_UPDATE
    assert is_real_user_turn(msg)


def test_steering_survives_the_interaction_log() -> None:
    context = Context()
    context.add_message(
        MessageRole.USER,
        "Runtime human input during active task:\nInput 1 (user): also add tests",
        metadata={"source": "live_steer"},
    )
    assert len(context.interaction_history) == 1


def test_prepended_hint_is_not_framework_only() -> None:
    msg = _msg(
        "[[AGENT_HINT: UserContext]]\nnow: 2026\n[[/AGENT_HINT]]\n\nreal request"
    )
    assert not is_framework_only(msg)
    # The historical prefix test still treats it as framework context.
    assert is_framework_context(msg)


def test_unterminated_hint_is_framework_only() -> None:
    assert is_framework_only(_msg("[[AGENT_HINT: System]] do the thing"))


def test_multimodal_content_is_handled() -> None:
    msg = _msg([{"type": "text", "text": "describe"}, {"type": "image_url"}])
    assert is_real_user_turn(msg)


def test_unknown_future_kind_degrades_to_framework_context() -> None:
    msg = _msg("[[AGENT_HINT: SomethingNew]] body", {"fragment_kind": "not_a_kind"})
    assert spec_of(msg) is None
    assert is_framework_context(msg)


# ── Compaction parity ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    "content,expected",
    [
        ("[[AGENT_HINT: Cached Context Frame: Plan]]\nx", True),
        ("[[AGENT_HINT: Memory]]\nx\n[[/AGENT_HINT]]", True),
        ("[[AGENT_HINT: Plan Status]]\nx\n[[/AGENT_HINT]]", True),
        ("[[AGENT_HINT: Active Context]]\nx", True),
        ("[[AGENT_HINT: Abort]]\nx\n[[/AGENT_HINT]]", False),
        ("plain text", False),
    ],
)
def test_is_per_turn_hint_matches_legacy_prefix_behavior(content, expected) -> None:
    assert is_per_turn_hint(_msg(content)) is expected
    assert preserve_in_compaction(_msg(content)) is expected


# ── Interaction log ───────────────────────────────────────────────────


def test_interaction_history_excludes_framework_context() -> None:
    context = Context()
    context.add_message(MessageRole.USER, "real question")
    context.add_message(MessageRole.USER, "[[AGENT_HINT: System]] nudge")
    context.add_message(
        MessageRole.USER, "screenshot", metadata={"source": "visual_observation"}
    )
    context.add_message(MessageRole.ASSISTANT, "real answer")

    assert [m.content for m in context.interaction_history] == [
        "real question",
        "real answer",
    ]


# ── Budget ────────────────────────────────────────────────────────────


def _spec_with_budget(**kwargs) -> FragmentSpec:
    return FragmentSpec(
        kind=FragmentKind.ACTIVE_CONTEXT,
        label="Active Context",
        placement=FragmentPlacement.TRAILING_HINT,
        lifetime=FragmentLifetime.EPHEMERAL,
        budget=FragmentBudget(**kwargs),
    )


def test_body_within_budget_is_untouched() -> None:
    spec = _spec_with_budget(max_tokens=1_000)
    text = "short body"
    assert apply_budget(text, spec, estimate_tokens=len) == (text, False)


def test_oversized_body_is_clamped_and_keeps_both_ends() -> None:
    spec = _spec_with_budget(max_tokens=400)
    text = "HEAD" + ("x" * 5_000) + "TAIL"
    bounded, truncated = apply_budget(text, spec, estimate_tokens=len)
    assert truncated
    assert len(bounded) <= 400
    assert "HEAD" in bounded and "TAIL" in bounded
    assert "truncated" in bounded


def test_head_strategy_keeps_the_beginning() -> None:
    spec = _spec_with_budget(max_tokens=300, strategy=TruncationStrategy.HEAD)
    text = "HEAD" + ("y" * 5_000) + "TAIL"
    bounded, truncated = apply_budget(text, spec, estimate_tokens=len)
    assert truncated
    assert bounded.startswith("HEAD")
    assert "TAIL" not in bounded
    # The truncation note counts against the budget too.
    assert len(bounded) <= 300


def test_unbounded_family_is_never_truncated() -> None:
    spec = _spec_with_budget()
    text = "z" * 100_000
    assert apply_budget(text, spec, estimate_tokens=len) == (text, False)


def test_window_fraction_scales_with_context_window() -> None:
    spec = _spec_with_budget(max_tokens=100_000, window_fraction=0.01)
    assert spec.budget.resolve(200_000) == 2_000
    assert spec.budget.resolve(0) == 100_000


def test_budget_failure_is_non_fatal() -> None:
    """A broken estimator must never break prompt assembly."""

    def boom(_text: str) -> int:
        raise RuntimeError("estimator down")

    spec = _spec_with_budget(max_tokens=10)
    text = "some body"
    assert apply_budget(text, spec, estimate_tokens=boom) == (text, False)


def _approx_tokens(text: str) -> int:
    """Stand-in for a provider estimator, at the usual ~3 chars per token."""
    return len(text) // 3


def test_active_context_ceiling_leaves_headroom_for_a_normal_hint() -> None:
    """The ceiling is a runaway guard, not a shaping budget.

    The hint is a concatenation of fixed instruction blocks, so clamping it
    corrupts a directive instead of trimming filler. A ceiling set near the
    natural size fires on almost every turn; production hints have been
    observed around 4.3k characters, so a body well above that must pass
    untouched.
    """
    spec = REGISTRY.get(FragmentKind.ACTIVE_CONTEXT)
    assert spec is not None
    generous_hint = "x" * 6_000
    assert apply_budget(
        generous_hint, spec, estimate_tokens=_approx_tokens
    ) == (generous_hint, False)


def test_active_context_still_clamps_runaway_growth() -> None:
    """The guard must still bound a body that grows pathologically."""
    spec = REGISTRY.get(FragmentKind.ACTIVE_CONTEXT)
    assert spec is not None
    bounded, truncated = apply_budget(
        "x" * 500_000, spec, estimate_tokens=_approx_tokens
    )
    assert truncated
    assert _approx_tokens(bounded) <= spec.budget.max_tokens


def test_cached_frame_spec_carries_metadata() -> None:
    spec = REGISTRY.get(FragmentKind.CACHED_FRAME)
    assert spec is not None
    meta = spec.metadata(key="plan", step=3)
    assert meta["fragment_kind"] == "cached_frame"
    assert meta["fragment"]["key"] == "plan"
    assert meta["fragment"]["step"] == 3
    assert fragment_kind_of(_msg("body", meta)) == FragmentKind.CACHED_FRAME
