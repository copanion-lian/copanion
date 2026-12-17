"""Tests for Anthropic prompt-cache marker injection in the OpenAI client."""

from __future__ import annotations

from copanion.llm.openai_client import (
    _apply_anthropic_cache_control,
    _model_is_anthropic,
)


# ── model detection ────────────────────────────────────────────────────────

def test_model_is_anthropic_detects_slugs_and_bare_names() -> None:
    assert _model_is_anthropic("anthropic/claude-opus-4.8")
    assert _model_is_anthropic("anthropic/claude-sonnet-4.6")
    assert _model_is_anthropic("claude-opus-4-7")
    assert _model_is_anthropic("CLAUDE-3-5-SONNET")  # case-insensitive


def test_model_is_anthropic_rejects_others() -> None:
    assert not _model_is_anthropic("openai/gpt-5.2")
    assert not _model_is_anthropic("gpt-5.4")
    assert not _model_is_anthropic("google/gemini-3.1-pro-preview")
    assert not _model_is_anthropic("deepseek/deepseek-v4-pro")
    assert not _model_is_anthropic("z-ai/glm-5.1")
    assert not _model_is_anthropic("")
    assert not _model_is_anthropic(None)  # type: ignore[arg-type]


# ── marker placement ───────────────────────────────────────────────────────

def _cc(part: dict) -> dict | None:
    return part.get("cache_control") if isinstance(part, dict) else None


def test_marks_system_and_last_message() -> None:
    msgs = [
        {"role": "system", "content": "BIG STABLE PROMPT"},
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
        {"role": "user", "content": "newest"},
    ]
    out = _apply_anthropic_cache_control(msgs)

    # System breakpoint.
    sys_parts = out[0]["content"]
    assert isinstance(sys_parts, list)
    assert _cc(sys_parts[-1]) == {"type": "ephemeral"}
    assert sys_parts[-1]["text"] == "BIG STABLE PROMPT"

    # Last-message breakpoint.
    last_parts = out[-1]["content"]
    assert isinstance(last_parts, list)
    assert _cc(last_parts[-1]) == {"type": "ephemeral"}
    assert last_parts[-1]["text"] == "newest"

    # The middle assistant message is untouched (still a plain string).
    assert out[2]["content"] == "hello"


def test_ttl_hint_1h_forwarded() -> None:
    out = _apply_anthropic_cache_control(
        [{"role": "system", "content": "X"}], ttl_hint="1h"
    )
    assert _cc(out[0]["content"][-1]) == {"type": "ephemeral", "ttl": "1h"}


def test_does_not_mutate_input() -> None:
    msgs = [
        {"role": "system", "content": "S"},
        {"role": "user", "content": "U"},
    ]
    snapshot = [dict(m) for m in msgs]
    _apply_anthropic_cache_control(msgs)
    assert msgs == snapshot  # original list/dicts unchanged


def test_skips_empty_assistant_marks_real_content() -> None:
    msgs = [
        {"role": "system", "content": "S"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "1"}]},
        {"role": "tool", "content": "result", "tool_call_id": "1"},
    ]
    out = _apply_anthropic_cache_control(msgs)
    # The empty assistant turn is skipped; the tool result carries the marker.
    assert out[1]["content"] == ""
    assert _cc(out[2]["content"][-1]) == {"type": "ephemeral"}


def test_existing_content_part_list_marks_last_part() -> None:
    msgs = [
        {"role": "system", "content": "S"},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "look"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}},
            ],
        },
    ]
    out = _apply_anthropic_cache_control(msgs)
    last = out[1]["content"]
    # Marker lands on the final (image) part; text part stays clean.
    assert _cc(last[-1]) == {"type": "ephemeral"}
    assert "cache_control" not in last[0]


def test_empty_system_not_marked() -> None:
    out = _apply_anthropic_cache_control(
        [{"role": "system", "content": "   "}, {"role": "user", "content": "U"}]
    )
    # Whitespace-only system stays a string (nothing worth caching).
    assert out[0]["content"] == "   "
    # The user message still gets the breakpoint.
    assert _cc(out[1]["content"][-1]) == {"type": "ephemeral"}


def test_skips_volatile_trailing_hint_and_marks_last_real_message() -> None:
    # The framework appends a per-turn [[AGENT_HINT: ...]] message whose content
    # changes every turn (live clock, plan/skill status). It must NOT anchor the
    # incremental-history cache breakpoint, otherwise the large stable history
    # in front of it gets no breakpoint and the cache hit ratio collapses.
    msgs = [
        {"role": "system", "content": "BIG STABLE PROMPT"},
        {"role": "user", "content": "real task"},
        {"role": "assistant", "content": "doing work"},
        {"role": "tool", "content": "tool result that should be cached", "tool_call_id": "1"},
        {"role": "user", "content": "[[AGENT_HINT: Active Context]]\nnow=2026-06-16T03:00"},
    ]
    out = _apply_anthropic_cache_control(msgs)

    # System breakpoint present.
    assert _cc(out[0]["content"][-1]) == {"type": "ephemeral"}

    # The volatile trailing hint is NOT marked (stays a plain string).
    assert out[-1]["content"] == "[[AGENT_HINT: Active Context]]\nnow=2026-06-16T03:00"

    # The last STABLE message (the tool result) carries the breakpoint.
    assert _cc(out[3]["content"][-1]) == {"type": "ephemeral"}
    assert out[3]["content"][-1]["text"] == "tool result that should be cached"


def test_volatile_hint_as_content_part_list_is_skipped() -> None:
    msgs = [
        {"role": "system", "content": "S"},
        {"role": "user", "content": "anchor me"},
        {
            "role": "user",
            "content": [{"type": "text", "text": "[[AGENT_HINT: Active Context]]\ndate=x"}],
        },
    ]
    out = _apply_anthropic_cache_control(msgs)
    # Hint (list form) skipped; the real user message gets the breakpoint.
    assert "cache_control" not in out[2]["content"][0]
    assert _cc(out[1]["content"][-1]) == {"type": "ephemeral"}


def test_only_active_context_hint_is_treated_as_volatile() -> None:
    # Other [[AGENT_HINT: ...]] messages (StaleFile notice prepended to a tool
    # result, Scheduled Delivery, System nudge) PERSIST in conversation history
    # and are stable cache anchors. They must NOT be skipped — only the
    # per-turn [[AGENT_HINT: Active Context]] hint is volatile.
    persisted_hint = "[[AGENT_HINT: StaleFile]]\nfile changed since last read; here is the result"
    msgs = [
        {"role": "system", "content": "BIG STABLE PROMPT"},
        {"role": "user", "content": "real task"},
        {"role": "assistant", "content": "let me read the file"},
        {"role": "tool", "content": persisted_hint, "tool_call_id": "1"},
        {"role": "user", "content": "[[AGENT_HINT: Active Context]]\nnow=2026-06-16T03:00"},
    ]
    out = _apply_anthropic_cache_control(msgs)

    # The volatile Active Context hint is skipped (stays a plain string).
    assert out[-1]["content"] == "[[AGENT_HINT: Active Context]]\nnow=2026-06-16T03:00"
    # The persisted StaleFile tool result IS the anchor (gets the breakpoint).
    assert _cc(out[3]["content"][-1]) == {"type": "ephemeral"}
    assert out[3]["content"][-1]["text"] == persisted_hint


def test_persisted_system_nudge_hint_is_valid_anchor() -> None:
    # A [[AGENT_HINT: System]] reflection nudge that persisted in history is a
    # stable trailing message and should anchor the breakpoint.
    msgs = [
        {"role": "system", "content": "S"},
        {"role": "user", "content": "task"},
        {"role": "user", "content": "[[AGENT_HINT: System]] please continue and finish."},
    ]
    out = _apply_anthropic_cache_control(msgs)
    assert _cc(out[2]["content"][-1]) == {"type": "ephemeral"}
    assert out[2]["content"][-1]["text"].startswith("[[AGENT_HINT: System]]")


def test_cached_context_frame_is_stable_anchor_before_volatile_tail() -> None:
    msgs = [
        {"role": "system", "content": "S"},
        {"role": "user", "content": "task"},
        {
            "role": "user",
            "content": (
                "[[AGENT_HINT: Cached Context Frame: Active Skill]]\n"
                "frame_key: skill\n\nLONG SKILL BODY"
            ),
        },
        {
            "role": "user",
            "content": "[[AGENT_HINT: Active Context]]\nnow=2026-06-16T03:00",
        },
    ]
    out = _apply_anthropic_cache_control(msgs)
    assert out[-1]["content"] == "[[AGENT_HINT: Active Context]]\nnow=2026-06-16T03:00"
    assert _cc(out[2]["content"][-1]) == {"type": "ephemeral"}
    assert out[2]["content"][-1]["text"].endswith("LONG SKILL BODY")

