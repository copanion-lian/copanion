"""Autocompact: LLM-driven boundary-elision tier.

Compresses the oldest half of the conversation into a single
``[[AGENT_HINT: Compact Boundary]]`` placeholder produced by one LLM
call. Recursive: if a Compact Boundary already sits at the head, its
body is folded into the chunk sent to the compressor so the returned
summary accumulates across successive passes.

Runs late (only when the context is already tight) because every call
costs one LLM round-trip and invalidates the prompt-cache prefix.

Structural invariants — tail pairing, non-tool head, scaffold
preservation — live in ``boundary.py`` and are shared with the rest of
the compaction pipeline.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, List, Optional, TYPE_CHECKING

from loguru import logger

from copanion.core.compaction.boundary import (
    COMPACT_BOUNDARY_HINT,
    rebuild_history,
    render_chunk_for_llm,
    split_history_for_compaction,
)


if TYPE_CHECKING:
    from copanion.core.context import Context, Message


# Default "compress ~half the conversation" sizing. Actual keep_tail is
# computed per call from the current turn count, bounded below so we
# always leave at least a couple of turns verbatim for the model.
_MIN_KEEP_TAIL = 2
_DEFAULT_COMPRESS_HALF = 0.5

# How long the compressed summary may be. The compressor is told to
# target this; we clip generously past it as a safety net against
# overshoot.
_DEFAULT_TARGET_CHARS = 2_000
_OVERSHOOT_CLIP_FACTOR = 2


@dataclass
class AutocompactResult:
    """What an autocompact pass changed."""

    applied: bool = False
    elided_count: int = 0
    tool_calls_elided: int = 0
    summary_chars: int = 0


async def apply_autocompact(
    context: "Context",
    *,
    llm_client: Any,
    task_context: str = "",
    target_chars: int = _DEFAULT_TARGET_CHARS,
    compress_fraction: float = _DEFAULT_COMPRESS_HALF,
    keep_tail_turns: Optional[int] = None,
    min_keep_tail_turns: int = 0,
) -> AutocompactResult:
    """LLM-compress the oldest turns into one Compact Boundary placeholder.

    Args:
        context: The agent context whose ``conversation_history`` will
            be mutated in place.
        llm_client: Any async LLM client exposing ``.call(system_prompt,
            messages, ...)`` — the main agent's client is usually passed.
        task_context: Multi-turn user-intent string (see
            ``runner._recent_user_context``) so the compressor knows
            what the user is currently trying to do; avoids discarding
            information relevant to a follow-up like "continue".
        target_chars: Soft size target handed to the compressor.
        compress_fraction: Fraction of the conversation to fold into the
            summary. Default 0.5 ("compress the oldest half"). Override
            for an emergency-more-aggressive second pass.
        keep_tail_turns: Explicit turn count to keep verbatim. When
            ``None`` we derive it from ``compress_fraction``.

    Returns a no-op ``AutocompactResult(applied=False)`` when the
    history is too short to compact, the LLM call fails, or the
    returned summary is empty / trivial.
    """
    history = context.conversation_history
    if keep_tail_turns is None:
        total_turns = _count_turns(history)
        keep_tail_turns = max(_MIN_KEEP_TAIL, min_keep_tail_turns, int(total_turns * (1.0 - compress_fraction)))

    slice_ = split_history_for_compaction(
        history,
        keep_tail_turns=keep_tail_turns,
    )
    if slice_ is None:
        return AutocompactResult(applied=False)

    # Build the chunk: any existing Compact Boundary at the head feeds
    # in alongside the newly-elidable range so the compressor produces
    # one consolidated summary rather than dropping the prior one.
    pieces: List["Message"] = []
    if slice_.existing_summary is not None:
        pieces.append(slice_.existing_summary)
    pieces.extend(slice_.elidable)

    if not pieces:
        return AutocompactResult(applied=False)

    rendered_chunk = render_chunk_for_llm(pieces)

    try:
        summary_text = await _llm_compress(
            llm_client=llm_client,
            chunk_text=rendered_chunk,
            task_context=task_context,
            target_chars=target_chars,
        )
    except Exception:
        logger.bind(subsystem="compact", tier="autocompact", event="error").exception(
            "autocompact LLM call failed; leaving history untouched"
        )
        return AutocompactResult(applied=False)

    if not summary_text or len(summary_text.strip()) < 20:
        logger.bind(subsystem="compact", tier="autocompact", event="no_summary").warning(
            "autocompact compressor returned empty/trivial summary; aborting"
        )
        return AutocompactResult(applied=False)

    placeholder = _make_placeholder(summary_text)
    tool_calls_elided = _count_tool_calls(slice_.elidable)

    before_len = len(history)
    try:
        new_history = rebuild_history(slice_, placeholder)
    except ValueError:
        logger.bind(subsystem="compact", tier="autocompact", event="bug").error(
            "autocompact produced a tool-first history; aborting"
        )
        return AutocompactResult(applied=False)

    context.conversation_history = new_history
    logger.bind(subsystem="compact", tier="autocompact", event="applied").info(
        f"autocompact folded {len(slice_.elidable)} messages "
        f"({tool_calls_elided} tool_calls) into one boundary "
        f"(summary {len(summary_text)} chars); "
        f"history {before_len} → {len(new_history)}"
    )
    return AutocompactResult(
        applied=True,
        elided_count=len(slice_.elidable),
        tool_calls_elided=tool_calls_elided,
        summary_chars=len(summary_text),
    )


# ── LLM compressor ────────────────────────────────────────────────────


_COMPRESSOR_SYSTEM_PROMPT = """You compress conversation history into a dense structured summary.

The chunk below contains:
- possibly a prior ``Compact Boundary`` summary from an earlier compaction pass (fold it in, do not repeat it verbatim)
- recent USER turns, ASSISTANT replies, and TOOL results

Produce one consolidated summary under the current user task context. Structure EXACTLY:

<task_context>
Original and current user goals, plus any constraints stated so far.
</task_context>
<decisions_made>
- Key decisions / conclusions reached. Drop reasoning that led to superseded decisions.
</decisions_made>
<artifacts>
- Files read / modified, URLs fetched, commands run. Preserve paths and URLs verbatim.
</artifacts>
<open_questions>
- Unresolved items, blockers, or pending follow-ups.
</open_questions>

Rules:
- Target length: ≤ {target_chars} characters. Be terse.
- Preserve file paths, URLs, command names, error messages, numerical results verbatim.
- Discard: verbose tool output, small talk, exploratory reasoning that led nowhere.
- Return the summary only — no preamble, no meta-commentary, no triple backticks."""


async def _llm_compress(
    *,
    llm_client: Any,
    chunk_text: str,
    task_context: str,
    target_chars: int,
) -> Optional[str]:
    """Call the LLM to compress ``chunk_text`` into a single summary."""
    system_prompt = _COMPRESSOR_SYSTEM_PROMPT.format(target_chars=target_chars)
    user_msg = {
        "role": "user",
        "content": (
            f"Current user task context:\n{task_context or '(not specified)'}\n\n"
            f"Conversation history chunk to compress ({len(chunk_text)} chars):\n\n"
            f"{chunk_text[:200_000]}"  # belt-and-braces cap so we don't overflow
        ),
    }

    resp = await llm_client.call(
        system_prompt=system_prompt,
        messages=[user_msg],
        tools=None,
        temperature=0.0,
    )
    text = (resp.get("content") or "").strip()
    if not text:
        return None

    clip = target_chars * _OVERSHOOT_CLIP_FACTOR
    if len(text) > clip:
        text = text[:clip].rstrip() + " …"
    return text


# ── Helpers ──────────────────────────────────────────────────────────


def _count_turns(history: List["Message"]) -> int:
    """Count user/assistant messages (ignoring tool results, which don't
    form independent turns)."""
    def role_of(message: Any) -> str:
        role = (
            message.get("role", "")
            if isinstance(message, dict)
            else getattr(message, "role", "")
        )
        return str(getattr(role, "value", role) or "")

    return sum(1 for message in history if role_of(message) in {"user", "assistant"})


def _count_tool_calls(messages: List["Message"]) -> int:
    total = 0
    for message in messages:
        role = (
            message.get("role", "")
            if isinstance(message, dict)
            else getattr(message, "role", "")
        )
        role = str(getattr(role, "value", role) or "")
        metadata = (
            message.get("metadata", {})
            if isinstance(message, dict)
            else getattr(message, "metadata", {})
        )
        if role == "assistant" and isinstance(metadata, dict):
            total += len(metadata.get("tool_calls") or [])
    return total


def _make_placeholder(summary: str) -> "Message":
    from copanion.core.context import Message, MessageRole

    body = (
        f"{COMPACT_BOUNDARY_HINT}\n"
        f"### Session summary up to this boundary\n"
        f"{summary.strip()}\n"
        f"[[/AGENT_HINT]]"
    )
    return Message(
        role=MessageRole.USER,
        content=body,
        timestamp=datetime.now(),
        metadata={"compact_marker": "boundary"},
    )
