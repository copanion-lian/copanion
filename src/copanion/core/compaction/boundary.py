"""Shared boundary / scaffold logic for the compaction pipeline.

``apply_autocompact`` is the only caller today, but the boundary-finding
and rebuild primitives are kept here as a separate module because (a)
they are independently unit-testable and (b) they'll be reusable if a
second elision tier (e.g. an LLM-summariser variant) is added later.

Structural work done here:

1. Pick a tail boundary far enough back to free up budget, but not so
   far that it strands a tool_result from its parent assistant.
2. Identify any existing summary scaffold at the head of the history
   (a prior ``Compact Boundary``) so we can carry it forward rather
   than re-elide.
3. Split the elidable middle into "preserve in place" (framework context
   frames / hints like ``Cached Context Frame``) and "actually elide" parts.
4. Guarantee the rebuilt history never starts with a ``role="tool"``
   message — OpenAI-compatible APIs reject that shape.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, List, Optional, Set, TYPE_CHECKING

from copanion.core.fragments import preserve_in_compaction


if TYPE_CHECKING:
    from copanion.core.context import Message


# ── Scaffold-recognition prefixes ─────────────────────────────────────


COMPACT_BOUNDARY_HINT = "[[AGENT_HINT: Compact Boundary]]"


def _message_content(msg: Any) -> Any:
    return msg.get("content", "") if isinstance(msg, dict) else getattr(msg, "content", "")


def _message_metadata(msg: Any) -> dict[str, Any]:
    metadata = msg.get("metadata", {}) if isinstance(msg, dict) else getattr(msg, "metadata", {})
    return metadata if isinstance(metadata, dict) else {}


def _message_role(msg: Any) -> str:
    role = msg.get("role", "") if isinstance(msg, dict) else getattr(msg, "role", "")
    return str(getattr(role, "value", role) or "")


def is_compact_boundary(msg: Any) -> bool:
    """True for the Compact Boundary scaffold produced by autocompact."""
    content = _message_content(msg)
    return isinstance(content, str) and content.startswith(COMPACT_BOUNDARY_HINT)


def is_compact_summary(msg: "Message") -> bool:
    """True for any scaffold carrying an accumulated summary.

    Currently only Compact Boundary qualifies; kept as a separate
    predicate because future tiers (e.g. an LLM-summariser variant)
    would produce their own scaffold kind and plug in here.
    """
    return is_compact_boundary(msg)


def is_per_turn_hint(msg: "Message") -> bool:
    """True for framework context scaffolds that should preserve in place."""
    return preserve_in_compaction(msg)


# ── Tail-boundary search ──────────────────────────────────────────────


def find_tail_start(history: List["Message"], keep_tail_turns: int) -> int:
    """Return the index at which the kept tail begins.

    Walks from the end counting turns. Tool results found during the
    walk are paired with their parent assistant before that assistant
    is counted as a turn boundary. After the count is reached we pull
    the boundary back past any stranded tool messages so the tail
    never starts with ``role="tool"``.
    """
    if keep_tail_turns <= 0:
        return len(history)

    pending_tool_ids: Set[str] = set()
    turns_found = 0
    idx = len(history)

    for i in range(len(history) - 1, -1, -1):
        msg = history[i]
        role = _message_role(msg)

        if role == "tool":
            tcid = _message_metadata(msg).get("tool_call_id")
            if tcid:
                pending_tool_ids.add(tcid)
            continue

        if role == "assistant":
            tool_calls = _message_metadata(msg).get("tool_calls") or []
            for tc in tool_calls:
                pending_tool_ids.discard(tc.get("id"))
            idx = i
            turns_found += 1
            if turns_found >= keep_tail_turns:
                break
            continue

        # user / system / other — also a turn boundary.
        idx = i
        turns_found += 1
        if turns_found >= keep_tail_turns:
            break

    # Corrective pass: if the chosen boundary lands on an orphaned tool
    # (its parent assistant sits earlier in the history), walk back
    # until we find user / assistant / system.
    while 0 < idx < len(history) and _message_role(history[idx]) == "tool":
        idx -= 1
    return max(0, idx)


# ── Head scaffold / snippable split ──────────────────────────────────


@dataclass
class CompactionSlice:
    """The result of splitting history for compaction.

    Layout after compaction will be::

        [head_preserved...] [new placeholder] [preserved_inside...] [tail...]

    Attributes:
        head_preserved: Messages at the head of the original history we
            keep verbatim. Includes any prior ``Compact Boundary`` /
            Compact Boundary placeholder *unless* ``existing_summary``
            is set — in that case the caller will merge it into the
            new placeholder instead of re-emitting it.
        existing_summary: Prior summary placeholder to merge into the
            new one, or ``None`` when there's nothing to carry forward.
        elidable: Messages between head and tail that should be
            summarised by the caller.
        preserved_inside: Per-turn hints (Memory / Plan Status) that
            appeared inside the snippable range. Pass through unchanged
            so the model still sees them between the placeholder and
            the tail.
        tail: Messages from ``tail_start`` onward — untouched.
        head_end: Index where the head scaffold ends in the original
            history.
        tail_start: Index where the tail begins in the original history.
    """

    head_preserved: List["Message"] = field(default_factory=list)
    existing_summary: Optional["Message"] = None
    elidable: List["Message"] = field(default_factory=list)
    preserved_inside: List["Message"] = field(default_factory=list)
    tail: List["Message"] = field(default_factory=list)
    head_end: int = 0
    tail_start: int = 0

    def has_work(self) -> bool:
        return bool(self.elidable)


def split_history_for_compaction(
    history: List["Message"],
    *,
    keep_tail_turns: int,
    consume_existing_summary: bool = True,
) -> Optional[CompactionSlice]:
    """Partition ``history`` for a compaction pass.

    Returns ``None`` when nothing meaningful can be elided (history too
    short, or tail already covers everything).

    Args:
        history: The full conversation history.
        keep_tail_turns: How many trailing "turns" (user / assistant
            messages) to preserve verbatim.
        consume_existing_summary: When True, any ``Compact Boundary`` placeholder at the top of the history
            is returned in ``existing_summary`` for the caller to merge
            into a fresh placeholder (avoiding duplicate summaries).
            When False, such placeholders are kept in ``head_preserved``
            unchanged.
    """
    if len(history) <= keep_tail_turns + 2:
        return None

    tail_start = find_tail_start(history, keep_tail_turns)
    if tail_start <= 0:
        return None

    head_preserved: List["Message"] = []
    existing_summary: Optional["Message"] = None
    scan = 0
    while scan < tail_start:
        msg = history[scan]
        if consume_existing_summary and existing_summary is None and is_compact_summary(msg):
            existing_summary = msg
            scan += 1
            continue
        if is_compact_summary(msg) or is_per_turn_hint(msg):
            head_preserved.append(msg)
            scan += 1
            continue
        break
    head_end = scan

    snippable = history[head_end:tail_start]
    preserved_inside: List["Message"] = []
    elidable: List["Message"] = []
    for msg in snippable:
        if is_per_turn_hint(msg) or is_compact_boundary(msg):
            # Compact Boundary inside snippable (can happen if history
            # was merged from multiple sources) stays put — it's an
            # authoritative LLM-written summary we don't want to lose.
            preserved_inside.append(msg)
        else:
            elidable.append(msg)

    if not elidable:
        return None

    return CompactionSlice(
        head_preserved=head_preserved,
        existing_summary=existing_summary,
        elidable=elidable,
        preserved_inside=preserved_inside,
        tail=list(history[tail_start:]),
        head_end=head_end,
        tail_start=tail_start,
    )


# ── Rebuild ──────────────────────────────────────────────────────────


def rebuild_history(
    slice_: CompactionSlice,
    placeholder: "Message",
) -> List["Message"]:
    """Assemble the post-compaction conversation history.

    Guarantees the result never starts with ``role="tool"``. Returns
    the new history list — caller is responsible for assigning it back
    to ``context.conversation_history`` atomically.
    """
    new_history = (
        list(slice_.head_preserved)
        + [placeholder]
        + list(slice_.preserved_inside)
        + list(slice_.tail)
    )
    if new_history and _message_role(new_history[0]) == "tool":
        # Shouldn't trigger because placeholder is user-role, but guard
        # against future changes.
        raise ValueError(
            "rebuild_history produced a tool-first conversation; refusing to return"
        )
    return new_history


def render_chunk_for_llm(messages: List["Message"]) -> str:
    """Render a chunk of messages as labelled plain text for an LLM
    summariser (used by autocompact's subagent)."""
    from copanion.core.multimodal import content_text

    lines: List[str] = []
    for m in messages:
        role = _message_role(m)
        content = content_text(_message_content(m)).strip()
        tag = role.upper()
        if role == "tool":
            tag = f"TOOL[{_message_metadata(m).get('tool_name', '?')}]"
        lines.append(f"### {tag}\n{content}")
    return "\n\n".join(lines)
