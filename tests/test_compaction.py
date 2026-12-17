"""Tests for two-tier compaction (autocompact + microcompact)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List

import pytest

from copanion.core.compaction.autocompact import apply_autocompact
from copanion.core.compaction.boundary import (
    find_tail_start,
    is_per_turn_hint,
)
from copanion.core.compaction.microcompact import apply_microcompact
from copanion.core.context import Context, Message, MessageRole


pytestmark = pytest.mark.asyncio


def _user(content: str, meta: Dict[str, Any] | None = None) -> Message:
    return Message(
        role=MessageRole.USER,
        content=content,
        timestamp=datetime.now(),
        metadata=meta or {},
    )


def _assistant(content: str = "", tool_calls: List[Dict[str, Any]] | None = None) -> Message:
    meta: Dict[str, Any] = {}
    if tool_calls is not None:
        meta["tool_calls"] = tool_calls
    return Message(
        role=MessageRole.ASSISTANT,
        content=content,
        timestamp=datetime.now(),
        metadata=meta,
    )


def _tool(tool_call_id: str, tool_name: str, content: str = "") -> Message:
    return Message(
        role=MessageRole.TOOL,
        content=content,
        timestamp=datetime.now(),
        metadata={"tool_call_id": tool_call_id, "tool_name": tool_name},
    )


# ── Autocompact (LLM-based) ─────────────────────────────────────────────


class _SummarizerLLM:
    """Stub compressor that returns a predictable summary and records what
    chunk text it was asked to compress — lets us assert that prior
    Compact Boundary placeholders are folded into the new input."""

    def __init__(self, summary: str = "<task_context>compressed brief</task_context>") -> None:
        self._summary = summary
        self.received_user_content: List[str] = []

    async def call(self, **kwargs: Any) -> Dict[str, Any]:
        msgs = kwargs.get("messages") or []
        for m in msgs:
            if m.get("role") == "user":
                self.received_user_content.append(str(m.get("content", "")))
        return {"content": self._summary, "tool_calls": None, "usage": {}}

    async def call_with_vision(self, **_: Any) -> Dict[str, Any]:  # pragma: no cover
        return {"content": "", "tool_calls": None, "usage": {}}

    def validate_config(self) -> bool:
        return True


async def test_autocompact_noop_for_short_history() -> None:
    ctx = Context()
    ctx.conversation_history = [_user("hi"), _assistant("hello")]
    result = await apply_autocompact(ctx, llm_client=_SummarizerLLM(), keep_tail_turns=6)
    assert result.applied is False


async def test_autocompact_compresses_oldest_half() -> None:
    """The compressor's LLM summary replaces the oldest half of the
    conversation; the placeholder is a user-role Compact Boundary."""
    ctx = Context()
    history: List[Message] = [_user("original task")]
    for i in range(10):
        history.append(_user(f"turn {i}"))
        history.append(_assistant(f"reply {i}"))
    ctx.conversation_history = history

    llm = _SummarizerLLM(summary="<task_context>fake summary</task_context>")
    result = await apply_autocompact(ctx, llm_client=llm)
    assert result.applied is True

    head = ctx.conversation_history[0]
    assert head.metadata.get("compact_marker") == "boundary"
    assert head.role.value == "user"
    assert "[[AGENT_HINT: Compact Boundary]]" in head.content
    assert "fake summary" in head.content

    # Exactly one Compact Boundary placeholder.
    markers = [m for m in ctx.conversation_history if m.metadata.get("compact_marker") == "boundary"]
    assert len(markers) == 1

    # The compressor was handed content from the elidable range, not
    # just "summarise nothing".
    assert any("original task" in chunk for chunk in llm.received_user_content)


async def test_autocompact_folds_prior_boundary_into_chunk() -> None:
    """When a Compact Boundary already sits at the head, the compressor
    must receive it alongside the new elidable range so the fresh
    summary consolidates both rather than dropping the prior one."""
    ctx = Context()
    ctx.conversation_history = [
        _user(
            "[[AGENT_HINT: Compact Boundary]]\n"
            "### Session summary up to this boundary\n"
            "PRIOR summary content goes here\n"
            "[[/AGENT_HINT]]"
        ),
    ]
    for i in range(12):
        ctx.conversation_history.append(_user(f"q{i}"))
        ctx.conversation_history.append(_assistant(f"a{i}"))

    llm = _SummarizerLLM(summary="<task_context>merged summary</task_context>")
    result = await apply_autocompact(ctx, llm_client=llm)
    assert result.applied

    # The compressor's input chunk must include the prior summary so
    # the fresh summary can consolidate it.
    assert any("PRIOR summary content" in chunk for chunk in llm.received_user_content)

    # After the pass there is exactly one Compact Boundary at the head,
    # not two (the old one was folded, not kept).
    scaffolds = [
        m for m in ctx.conversation_history
        if m.metadata.get("compact_marker") == "boundary"
    ]
    assert len(scaffolds) == 1
    assert "merged summary" in scaffolds[0].content


async def test_autocompact_pulls_back_past_tool_orphans() -> None:
    """If the naive tail boundary would place a tool message at index 0
    of the kept tail (orphaning it from its parent assistant), the
    boundary must be pulled earlier so tool_use/tool_result pairs stay
    together."""
    ctx = Context()
    ctx.conversation_history = [
        _user("task"),
        _user("a"),
        _user("b"),
        _user("c"),
        _assistant("", tool_calls=[{"id": "t1", "name": "x", "input": {}}]),
        _tool("t1", "x", "tool output"),
        _user("final"),
        _assistant("done"),
    ]
    await apply_autocompact(ctx, llm_client=_SummarizerLLM(), keep_tail_turns=3)
    # Any tool message in the new history must have a preceding
    # assistant with a matching tool_call id.
    pending: set = set()
    for m in ctx.conversation_history:
        if m.role.value == "assistant":
            for tc in m.metadata.get("tool_calls", []) or []:
                pending.add(tc.get("id"))
        elif m.role.value == "tool":
            assert m.metadata.get("tool_call_id") in pending


async def test_autocompact_never_starts_with_tool_role() -> None:
    """Post-autocompact history must never begin with a tool message —
    OpenAI APIs reject that shape."""
    ctx = Context()
    ctx.conversation_history = [_user("task")]
    for i in range(10):
        ctx.conversation_history.append(
            _assistant("", tool_calls=[{"id": f"t{i}", "name": "x", "input": {}}])
        )
        ctx.conversation_history.append(_tool(f"t{i}", "x", f"output {i}"))
    await apply_autocompact(ctx, llm_client=_SummarizerLLM(), keep_tail_turns=3)
    assert ctx.conversation_history[0].role.value in {"user", "assistant", "system"}


async def test_autocompact_preserves_protected_hints() -> None:
    ctx = Context()
    memory_msg = _user("[[AGENT_HINT: Memory]]\nfoo\n[[/AGENT_HINT]]")
    plan_msg = _user("[[AGENT_HINT: Plan Status]]\nbar\n[[/AGENT_HINT]]")
    history: List[Message] = [_user("task"), memory_msg, plan_msg]
    for i in range(8):
        history.append(_assistant(f"{i}"))
    ctx.conversation_history = history

    await apply_autocompact(ctx, llm_client=_SummarizerLLM(), keep_tail_turns=2)
    # Memory + Plan hints survive even when they sit in the "snippable"
    # region.
    assert any("[[AGENT_HINT: Memory]]" in m.content for m in ctx.conversation_history)
    assert any("[[AGENT_HINT: Plan Status]]" in m.content for m in ctx.conversation_history)


async def test_autocompact_noop_on_llm_failure() -> None:
    """If the compressor LLM raises, history is left untouched so the
    caller (the runner) can fall back to its emergency tier."""
    class _BrokenLLM:
        async def call(self, **_: Any) -> Dict[str, Any]:
            raise RuntimeError("simulated LLM failure")

        async def call_with_vision(self, **_: Any) -> Dict[str, Any]:  # pragma: no cover
            return {}

        def validate_config(self) -> bool:
            return True

    ctx = Context()
    ctx.conversation_history = [_user("task")] + [
        _assistant(f"a{i}") for i in range(12)
    ]
    before = list(ctx.conversation_history)
    result = await apply_autocompact(ctx, llm_client=_BrokenLLM(), keep_tail_turns=3)
    assert result.applied is False
    assert ctx.conversation_history == before


async def test_autocompact_noop_on_empty_summary() -> None:
    """Guard against a compressor that silently returns nothing."""
    class _EmptyLLM:
        async def call(self, **_: Any) -> Dict[str, Any]:
            return {"content": "", "tool_calls": None, "usage": {}}

        async def call_with_vision(self, **_: Any) -> Dict[str, Any]:  # pragma: no cover
            return {}

        def validate_config(self) -> bool:
            return True

    ctx = Context()
    ctx.conversation_history = [_user("task")] + [
        _assistant(f"a{i}") for i in range(12)
    ]
    before = list(ctx.conversation_history)
    result = await apply_autocompact(ctx, llm_client=_EmptyLLM(), keep_tail_turns=3)
    assert result.applied is False
    assert ctx.conversation_history == before


async def test_is_per_turn_hint() -> None:
    assert is_per_turn_hint(_user("[[AGENT_HINT: Memory]]\nx\n[[/AGENT_HINT]]"))
    assert is_per_turn_hint(_user("[[AGENT_HINT: Plan Status]]\nx\n[[/AGENT_HINT]]"))
    assert not is_per_turn_hint(_user("[[AGENT_HINT: Abort]]\nx\n[[/AGENT_HINT]]"))
    assert not is_per_turn_hint(_user("plain text"))


# ── Boundary search (never splits tool_use/tool_result pair) ───────────


async def test_find_tail_start_respects_tool_pairs() -> None:
    """The assistant holding the tool_calls must never be stranded
    without its tool responses."""
    history: List[Message] = [
        _user("task"),
        _assistant("", tool_calls=[{"id": "a", "name": "x", "input": {}}]),
        _tool("a", "x", "result a"),
        _user("next"),
        _assistant("", tool_calls=[
            {"id": "b", "name": "x", "input": {}},
            {"id": "c", "name": "x", "input": {}},
        ]),
        _tool("b", "x", "result b"),
        _tool("c", "x", "result c"),
        _user("more"),
        _assistant("reply"),
    ]
    # With keep_tail_turns=2, we expect the last 2 user/assistant turns
    # and their tool responses. The boundary must NOT land between
    # assistant+tool messages.
    boundary = find_tail_start(history, keep_tail_turns=2)
    tail = history[boundary:]
    # Verify: every "tool" role in the tail has an assistant ahead of it
    # with a matching tool_call id.
    pending = set()
    for m in tail:
        if m.role.value == "assistant":
            for tc in m.metadata.get("tool_calls") or []:
                pending.add(tc["id"])
        elif m.role.value == "tool":
            # The matching assistant must have preceded it (in the tail).
            assert m.metadata["tool_call_id"] in pending


# ── Microcompact ───────────────────────────────────────────────────────


class _CompressorLLM:
    """Stub that returns a canned compression."""

    async def call(self, **kwargs: Any) -> Dict[str, Any]:
        return {"content": "compressed: key_finding=42", "tool_calls": None, "usage": {}}

    async def call_with_vision(self, **_: Any) -> Dict[str, Any]: # pragma: no cover
        return {"content": "", "tool_calls": None, "usage": {}}

    def validate_config(self) -> bool:
        return True


async def test_microcompact_skips_small_outputs() -> None:
    ctx = Context()
    ctx.conversation_history = [
        _user("task"),
        _tool("a", "t", "small output"), # well below 2000 chars
    ]
    result = await apply_microcompact(
        ctx, llm_client=_CompressorLLM(), min_size_chars=2_000, target_chars=500
    )
    assert result.applied is False


async def test_microcompact_replaces_large_outputs() -> None:
    ctx = Context()
    big = "X" * 5_000
    ctx.conversation_history = [
        _user("task"),
        _tool("a", "t", big),
        _tool("b", "t", big),
    ]
    result = await apply_microcompact(
        ctx,
        llm_client=_CompressorLLM(),
        min_size_chars=2_000,
        target_chars=500,
    )
    assert result.applied is True
    assert result.compressed_count == 2
    for m in ctx.conversation_history:
        if m.role.value == "tool":
            assert "[microcompacted from" in m.content
            assert "compressed: key_finding=42" in m.content


async def test_microcompact_compresses_all_oversize_tool_results() -> None:
    """Compressibility is no longer a per-tool opt-out — every
    oversized tool result is a candidate for paraphrase. The
    compressor prompt preserves load-bearing fragments verbatim, and
    the model re-reads the original source (file, web page, etc.) when
    it needs exact content later."""
    ctx = Context()
    ctx.conversation_history = [
        _user("task"),
        # Both tool outputs are well over the size threshold.
        _tool("r", "read_file", "F" * 5_000),
        _tool("w", "web_search", "W" * 5_000),
    ]

    result = await apply_microcompact(
        ctx,
        llm_client=_CompressorLLM(),
        min_size_chars=2_000,
        target_chars=500,
    )

    assert result.applied is True
    assert result.compressed_count == 2
    for name in ("read_file", "web_search"):
        msg = next(m for m in ctx.conversation_history if m.metadata.get("tool_name") == name)
        assert "[microcompacted from" in msg.content


async def test_microcompact_noop_when_all_candidates_below_threshold() -> None:
    """Exact contract from the config: when the microcompact ratio is
    hit but no tool result exceeds ``min_size_chars`` (or all of them
    have already been compressed), the pass is a no-op — zero LLM
    calls, zero mutations."""
    counting_llm = _CompressorLLM()
    # Wrap so we can count how many times the LLM was invoked.
    calls_made: List[int] = [0]

    async def _counting_call(**kwargs: Any) -> Dict[str, Any]:
        calls_made[0] += 1
        return {"content": "x", "tool_calls": None, "usage": {}}

    counting_llm.call = _counting_call  # type: ignore[assignment]

    ctx = Context()
    ctx.conversation_history = [
        _user("task"),
        _tool("a", "t", "small"),               # well under threshold
        _tool("b", "t", "also small"),
        _tool(
            "c",
            "t",
            f"[microcompacted from 5000 chars]\n{'X' * 4_000}",  # already compressed
        ),
    ]
    before = [m.content for m in ctx.conversation_history]

    result = await apply_microcompact(
        ctx, llm_client=counting_llm, min_size_chars=2_000, target_chars=500
    )

    assert result.applied is False
    assert calls_made[0] == 0, "no LLM call should be made when no candidates qualify"
    assert [m.content for m in ctx.conversation_history] == before


async def test_microcompact_skips_persisted_tool_result_projection() -> None:
    calls_made = 0

    class CountingLLM(_CompressorLLM):
        async def call(self, **kwargs: Any) -> Dict[str, Any]:
            nonlocal calls_made
            calls_made += 1
            return await super().call(**kwargs)

    persisted = (
        "[Tool output saved to: /tmp/result.txt]\n"
        "[Total size: 100000 chars. Showing a bounded projection below.]\n"
        + ("projected evidence\n" * 200)
    )
    ctx = Context()
    projected = _tool("a", "t", persisted)
    projected.metadata["tool_result_projected"] = True
    ctx.conversation_history = [_user("task"), projected]

    result = await apply_microcompact(
        ctx,
        llm_client=CountingLLM(),
        min_size_chars=100,
        target_chars=50,
    )

    assert result.applied is False
    assert calls_made == 0
    assert ctx.conversation_history[-1].content == persisted


async def test_microcompact_idempotent() -> None:
    """A second pass must not re-compress already-marked messages."""
    ctx = Context()
    big = "Y" * 3_000
    ctx.conversation_history = [_user("task"), _tool("a", "t", big)]
    await apply_microcompact(ctx, llm_client=_CompressorLLM(), min_size_chars=2_000)
    first = ctx.conversation_history[1].content
    await apply_microcompact(ctx, llm_client=_CompressorLLM(), min_size_chars=100)
    assert ctx.conversation_history[1].content == first


class _DelayedCompressorLLM:
    """Stub that sleeps before responding — lets us measure parallel fan-out."""

    def __init__(self, delay_s: float) -> None:
        self._delay = delay_s

    async def call(self, **kwargs: Any) -> Dict[str, Any]:
        import asyncio
        await asyncio.sleep(self._delay)
        return {"content": "compressed", "tool_calls": None, "usage": {}}

    async def call_with_vision(self, **_: Any) -> Dict[str, Any]:  # pragma: no cover
        return {"content": "", "tool_calls": None, "usage": {}}

    def validate_config(self) -> bool:
        return True


async def test_microcompact_runs_candidates_in_parallel() -> None:
    """Five 200ms compression calls must finish in ~200ms, not ~1s."""
    import time

    ctx = Context()
    big = "Z" * 3_000
    ctx.conversation_history = [_user("task")]
    for i in range(5):
        ctx.conversation_history.append(_tool(f"tc_{i}", f"t_{i}", big))

    llm = _DelayedCompressorLLM(delay_s=0.2)
    t0 = time.perf_counter()
    result = await apply_microcompact(
        ctx,
        llm_client=llm,
        min_size_chars=2_000,
        target_chars=500,
        max_concurrency=10,
    )
    elapsed = time.perf_counter() - t0

    # Serial would be 5 × 0.2 = 1.0s; parallel should finish in ~0.2s plus
    # scheduling overhead. Allow comfortable headroom.
    assert elapsed < 0.6, f"parallel microcompact took {elapsed:.2f}s, expected < 0.6s"
    assert result.compressed_count == 5


async def test_recent_user_context_single_turn() -> None:
    """With one user message, no label is added."""
    from copanion.core.compaction.runner import _recent_user_context

    class _A:
        def __init__(self, ctx: Context) -> None:
            self.context = ctx

    ctx = Context()
    ctx.conversation_history = [_user("find top 5 ML conferences")]
    out = _recent_user_context(_A(ctx))  # type: ignore[arg-type]
    assert out == "find top 5 ML conferences"
    # Critically: no `[Previous user message]` scaffolding when there's
    # only one real turn — keeps the compressor prompt minimal.
    assert "[Previous user message]" not in out


async def test_recent_user_context_follow_up_captures_prior_turns() -> None:
    """Follow-up queries like 'more options?' only make sense alongside
    the prior user turn. ``_recent_user_context`` must carry that along."""
    from copanion.core.compaction.runner import _recent_user_context

    class _A:
        def __init__(self, ctx: Context) -> None:
            self.context = ctx

    ctx = Context()
    # Realistic trace: user asks, assistant answers, user follows up.
    ctx.conversation_history = [
        _user("find top 5 ML conferences"),
        _assistant("Here are 5: NeurIPS, ICML, ICLR, AAAI, CVPR."),
        _user("how about more options?"),
    ]
    out = _recent_user_context(_A(ctx))  # type: ignore[arg-type]
    # Both turns present, chronological, labelled.
    assert "[Previous user message] find top 5 ML conferences" in out
    assert "[Current user message] how about more options?" in out
    # Chronological order preserved.
    assert out.index("find top 5") < out.index("how about more options")


async def test_recent_user_context_skips_injected_hints() -> None:
    """`[[AGENT_HINT: ...]]` messages are framework scaffolding, not user
    intent — they must never contaminate the task_context."""
    from copanion.core.compaction.runner import _recent_user_context

    class _A:
        def __init__(self, ctx: Context) -> None:
            self.context = ctx

    ctx = Context()
    ctx.conversation_history = [
        _user("real task"),
        _user("[[AGENT_HINT: Plan Status]]\n1. do stuff\n[[/AGENT_HINT]]"),
        _user("[[AGENT_HINT: Memory]]\nsome memory\n[[/AGENT_HINT]]"),
        _user("follow up"),
    ]
    out = _recent_user_context(_A(ctx))  # type: ignore[arg-type]
    assert "[[AGENT_HINT:" not in out
    assert "real task" in out
    assert "follow up" in out


async def test_recent_user_context_caps_total_chars() -> None:
    """The concatenated output is bounded so the compressor prompt stays cheap."""
    from copanion.core.compaction.runner import _recent_user_context

    class _A:
        def __init__(self, ctx: Context) -> None:
            self.context = ctx

    ctx = Context()
    ctx.conversation_history = [_user("X" * 10_000), _user("Y" * 10_000)]
    out = _recent_user_context(
        _A(ctx),  # type: ignore[arg-type]
        max_turns=4,
        per_turn_chars=2_000,
        total_chars=4_000,
    )
    assert len(out) <= 4_000


async def test_boundary_splitter_surfaces_existing_summary() -> None:
    """``split_history_for_compaction`` extracts a leading Compact
    Boundary as ``existing_summary`` so the caller can merge it into a
    fresh digest rather than re-eliding."""
    from copanion.core.compaction.boundary import split_history_for_compaction

    history: List[Message] = [
        _user(
            "[[AGENT_HINT: Compact Boundary]]\n"
            "total_elided_messages: 5\n"
            "total_elided_tool_calls: 0\n"
            "[[/AGENT_HINT]]"
        ),
    ]
    for i in range(8):
        history.append(_user(f"q{i}"))
        history.append(_assistant(f"a{i}"))

    slice_ = split_history_for_compaction(history, keep_tail_turns=3)
    assert slice_ is not None
    assert slice_.existing_summary is not None
    assert "total_elided_messages: 5" in slice_.existing_summary.content
    # The existing summary was consumed, not kept in head_preserved.
    assert slice_.head_preserved == []
    assert slice_.elidable  # middle must still have content to elide


async def test_boundary_splitter_accepts_dict_message_inside_history() -> None:
    from copanion.core.compaction.boundary import (
        render_chunk_for_llm,
        split_history_for_compaction,
    )

    history = [_user("task"), _assistant("first answer")]
    history.append(
        {
            "role": "user",
            "content": "dictionary-shaped conversation message",
            "metadata": {},
        }
    )
    for i in range(5):
        history.extend([_user(f"q{i}"), _assistant(f"a{i}")])

    slice_ = split_history_for_compaction(history, keep_tail_turns=3)  # type: ignore[arg-type]

    assert slice_ is not None
    assert any(isinstance(message, dict) for message in slice_.elidable)
    assert "dictionary-shaped conversation message" in render_chunk_for_llm(
        slice_.elidable
    )


async def test_boundary_splitter_accepts_dict_message_in_kept_tail() -> None:
    from copanion.core.compaction.boundary import split_history_for_compaction

    history = [_user("task")]
    for i in range(5):
        history.extend([_assistant(f"a{i}"), _user(f"q{i}")])
    history.append(
        {
            "role": "assistant",
            "content": "dictionary-shaped tail message",
            "metadata": {},
        }
    )

    slice_ = split_history_for_compaction(history, keep_tail_turns=2)  # type: ignore[arg-type]

    assert slice_ is not None
    assert any(isinstance(message, dict) for message in slice_.tail)


async def test_autocompact_accepts_mixed_message_and_dict_history() -> None:
    from copanion.core.compaction.autocompact import apply_autocompact

    ctx = Context()
    ctx.conversation_history = [_user("task")]
    for i in range(5):
        ctx.conversation_history.extend([_assistant(f"a{i}"), _user(f"q{i}")])
    ctx.conversation_history.insert(
        4,
        {
            "role": "assistant",
            "content": "dictionary-shaped middle message",
            "metadata": {
                "tool_calls": [
                    {"id": "dict-call", "function": {"name": "read_file"}}
                ]
            },
        },
    )

    result = await apply_autocompact(
        ctx,  # type: ignore[arg-type]
        llm_client=_CompressorLLM(),
        keep_tail_turns=2,
    )

    assert result.applied is True
    assert result.tool_calls_elided == 1
    assert "Compact Boundary" in ctx.conversation_history[0].content


# ``test_autocompact_folds_prior_boundary_into_chunk`` (above) already
# verifies the recursive-accumulation contract — the compressor sees
# the prior Compact Boundary alongside the new elidable range and the
# post-pass history has exactly one scaffold. No additional merge test
# needed here.


async def test_microcompact_respects_max_concurrency() -> None:
    """With max_concurrency=2, five 200ms calls should take ~3 × 0.2 = 0.6s."""
    import time

    ctx = Context()
    big = "Z" * 3_000
    ctx.conversation_history = [_user("task")]
    for i in range(5):
        ctx.conversation_history.append(_tool(f"tc_{i}", f"t_{i}", big))

    llm = _DelayedCompressorLLM(delay_s=0.2)
    t0 = time.perf_counter()
    await apply_microcompact(
        ctx,
        llm_client=llm,
        min_size_chars=2_000,
        target_chars=500,
        max_concurrency=2,
    )
    elapsed = time.perf_counter() - t0

    # ceil(5/2) × 0.2 = 0.6s. Sanity bounds below and above.
    assert 0.45 < elapsed < 0.85, f"concurrency=2 microcompact took {elapsed:.2f}s"


async def test_microcompact_retains_verbatim_skill_instructions_only():
    from copanion.skills.instructions import instruction_block
    ctx = Context()
    body = instruction_block("Exact rule. " * 1000)
    ctx.conversation_history = [
        _tool("a", "activate_skill", body),
        _tool("b", "deactivate_skill", body),
        _tool("c", "read_file", "X" * 5000),
    ]
    result = await apply_microcompact(ctx, llm_client=_CompressorLLM())
    assert result.compressed_count == 1
    assert ctx.conversation_history[0].content == body
    assert ctx.conversation_history[1].content == body
    assert "[microcompacted from" in ctx.conversation_history[2].content
