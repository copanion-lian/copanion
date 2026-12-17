"""Tier 1a compaction: deterministic poll-collapse.

Long-running background workflows (batch-judgment watchdog, ML training
heartbeats, orchestrator polling loops, …) cause the agent to call a
tiny set of *polling* tools repeatedly — ``check_background_command``,
``wait_for_background_command``, ``read_file`` on
``progress.json`` / ``orchestrator.log`` / ``.watchdog_state.json``,
``list_directory`` on a session's ``per_item/`` directory. For a 30 min
batch with a 60 s poll interval that is 30 near-identical tool messages;
for an hour-long ML training monitor it can be hundreds.

The information content of all earlier polls is **fully subsumed by the
latest one** — the agent only needs the current state, not the history
of states. Per-message LLM summarisation (tier 1 microcompact) is the
wrong tool here: it pays one LLM call per message, never fires below
its 2 KB size floor (most polls are smaller), and risks dropping a
genuine signal in summarisation.

This module deterministically collapses older noise-poll tool messages
in-place: every poll older than the last ``keep_recent`` of its kind
has its content replaced with a single-line marker. Cost is O(N) over
``conversation_history``, zero LLM calls, runs every turn, and is safe
to apply before any of the other compaction tiers.

Safety properties preserved:
  * tool_call_id linkage is untouched — the API contract that every
    ``assistant.tool_calls`` entry has a matching ``tool`` response by
    ``tool_call_id`` still holds.
  * ``_full_history`` is never mutated; the on-disk task log keeps
    every raw poll for post-mortem inspection.
  * Idempotent — re-running on already-collapsed messages is a no-op.
  * The latest ``keep_recent`` polls of each tool/path key remain
    verbatim, so the agent always sees current state.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, TYPE_CHECKING

from loguru import logger


if TYPE_CHECKING:
    from copanion.core.context import Context, Message


# Sentinel embedded in collapsed tool messages so subsequent passes
# (and tests) can recognise them and skip re-processing.
_POLL_COLLAPSE_MARKER = "[poll-collapsed:"


@dataclass
class PollCollapseResult:
    applied: bool = False
    collapsed_count: int = 0
    chars_saved: int = 0
    # Per-bucket breakdown for logging, ``{bucket_key: collapsed_count}``.
    per_bucket: Dict[str, int] = field(default_factory=dict)


# ── Noise-tool predicate ──────────────────────────────────────────────


def _read_file_basename(tool_input: Any) -> str:
    if not isinstance(tool_input, dict):
        return ""
    path_str = str(tool_input.get("path", ""))
    return path_str.rsplit("/", 1)[-1].lower()


def _list_directory_path(tool_input: Any) -> str:
    if not isinstance(tool_input, dict):
        return ""
    return str(tool_input.get("path", "")).rstrip("/")


def classify_noise_poll(
    tool_name: str,
    tool_input: Any,
) -> Optional[str]:
    """Return a stable bucket key when *(tool_name, tool_input)* names a
    known watchdog / polling call; return ``None`` otherwise.

    The bucket key is what makes collapse safe: only messages with the
    *same* key are deduplicated against each other. Two reads of two
    different files produce two distinct keys and are never merged.

    Patterns are intentionally narrow — same set as the WebUI's step
    stream filter — so non-watchdog tool calls are never touched.
    """
    if not tool_name:
        return None

    # ``check_background_command`` / ``wait_for_background_command``
    # exist purely for polling; the bucket includes the pid so two
    # concurrent background commands don't collide.
    if tool_name in ("check_background_command", "wait_for_background_command"):
        pid: Any = ""
        if isinstance(tool_input, dict):
            pid = tool_input.get("pid") or tool_input.get("command_id") or ""
        return f"{tool_name}:{pid}"

    if tool_name == "read_file":
        basename = _read_file_basename(tool_input)
        if not basename:
            return None
        if (
            basename == "progress.json"
            or basename.endswith(".log")
            or basename.endswith(".watchdog_state.json")
        ):
            # Bucket per full path so reads of two different logs are
            # tracked independently. Falls back to the basename when
            # path is missing (defensive — predicate already returned
            # for the empty case).
            path_str = ""
            if isinstance(tool_input, dict):
                path_str = str(tool_input.get("path", "")).lower()
            return f"read_file:{path_str or basename}"
        return None

    if tool_name == "list_directory":
        path = _list_directory_path(tool_input)
        if path.endswith("/per_item"):
            return f"list_directory:{path.lower()}"
        return None

    return None


# ── Tool-input recovery ───────────────────────────────────────────────


def _build_tool_input_index(history: "List[Message]") -> Dict[str, Any]:
    """Map ``tool_call_id`` → ``tool_input`` by walking every
    ``assistant`` message that issued tool calls.

    Tool *response* messages store ``tool_name`` and ``tool_call_id``
    but not the original ``tool_input``. The corresponding assistant
    message carries ``metadata["tool_calls"]`` with the input. We index
    once per pass; cost is O(history).
    """
    index: Dict[str, Any] = {}
    for msg in history:
        if msg.role.value != "assistant":
            continue
        meta = msg.metadata or {}
        tool_calls = meta.get("tool_calls")
        if not isinstance(tool_calls, list):
            continue
        for tc in tool_calls:
            if not isinstance(tc, dict):
                continue
            tc_id = tc.get("id")
            if not tc_id:
                continue
            # Tool-call shapes vary across provider adapters; cover the
            # two most common.
            tool_input = tc.get("input")
            if tool_input is None:
                fn = tc.get("function") or {}
                tool_input = fn.get("arguments")
            index[str(tc_id)] = tool_input
    return index


def _resolve_tool_input(msg: "Message", input_index: Dict[str, Any]) -> Any:
    """Best-effort recovery of the original ``tool_input`` for a tool
    response message.

    Preference order:
      1. ``msg.metadata["tool_input"]`` if the agent stamped it (fast path).
      2. Lookup via ``tool_call_id`` in the assistant-message index.
      3. ``None`` (caller treats as "no input known").
    """
    meta = msg.metadata or {}
    if "tool_input" in meta:
        return meta["tool_input"]
    tc_id = meta.get("tool_call_id")
    if not tc_id:
        return None
    return input_index.get(str(tc_id))


# ── The collapse pass ────────────────────────────────────────────────


def apply_poll_collapse(
    context: "Context",
    *,
    keep_recent: int = 2,
    min_collapse_chars: int = 200,
) -> PollCollapseResult:
    """Collapse older watchdog / polling tool responses in-place.

    Strategy
    --------
    1. Walk ``conversation_history`` left→right.
    2. For each ``tool`` message, ask :func:`classify_noise_poll`
       whether it belongs to a known poll bucket (e.g.
       ``"check_background_command:12345"`` or
       ``"read_file:/abs/path/progress.json"``).
    3. Group hits by bucket key.
    4. Within each bucket: leave the most recent ``keep_recent``
       messages untouched (so the agent always sees current state);
       shrink every older message's ``content`` to a one-line marker
       that records the bucket, the original char count, and the
       message's position within the bucket.

    Args
    ----
    context:
        The agent's :class:`Context`. Only
        ``conversation_history`` is mutated; ``_full_history`` is
        preserved.
    keep_recent:
        Number of latest polls per bucket to leave verbatim. Default 2
        — keeps the latest plus one for delta comparison.
    min_collapse_chars:
        Skip collapse when the message is already shorter than this.
        Avoids touching messages whose content is already cheaper than
        the marker we'd write in their place.

    Returns
    -------
    :class:`PollCollapseResult` with counts and per-bucket telemetry.
    Safe to ignore for control flow; useful for logging.
    """
    history = context.conversation_history
    if not history:
        return PollCollapseResult(applied=False)

    keep_recent = max(0, int(keep_recent))

    input_index: Optional[Dict[str, Any]] = None  # lazy

    # bucket_key → list[(history_idx, msg)] in order of appearance.
    buckets: Dict[str, List[tuple]] = {}
    for idx, msg in enumerate(history):
        if msg.role.value != "tool":
            continue
        content = msg.content or ""
        # Idempotency: skip already-collapsed messages so re-running
        # the pass is a no-op.
        if _POLL_COLLAPSE_MARKER in content:
            continue
        tool_name = (msg.metadata or {}).get("tool_name") or ""
        if not tool_name:
            continue
        # Cheap pre-filter: only resolve tool_input when the tool name
        # is one of the known noise candidates.
        if tool_name not in (
            "check_background_command",
            "wait_for_background_command",
            "read_file",
            "list_directory",
        ):
            continue
        if input_index is None:
            input_index = _build_tool_input_index(history)
        tool_input = _resolve_tool_input(msg, input_index)
        bucket_key = classify_noise_poll(tool_name, tool_input)
        if not bucket_key:
            continue
        buckets.setdefault(bucket_key, []).append((idx, msg))

    if not buckets:
        return PollCollapseResult(applied=False)

    result = PollCollapseResult()
    for bucket_key, entries in buckets.items():
        if len(entries) <= keep_recent:
            continue
        # Collapse everything except the trailing ``keep_recent`` polls
        # so the agent always sees current + (optionally) prior state.
        to_collapse = entries[: len(entries) - keep_recent] if keep_recent > 0 else entries
        bucket_collapsed = 0
        for position, (_idx, msg) in enumerate(to_collapse, start=1):
            content = msg.content or ""
            if len(content) < min_collapse_chars:
                # Skip tiny messages — collapsing buys nothing.
                continue
            orig_len = len(content)
            new_body = (
                f"{_POLL_COLLAPSE_MARKER} {bucket_key} "
                f"#{position} of {len(entries)}, "
                f"orig={orig_len} chars] "
                f"(superseded by a later poll in the same bucket; "
                f"see the most recent {keep_recent} poll(s) of this "
                f"bucket for current state)"
            )
            msg.content = new_body
            result.collapsed_count += 1
            result.chars_saved += max(0, orig_len - len(new_body))
            bucket_collapsed += 1
        if bucket_collapsed:
            result.per_bucket[bucket_key] = bucket_collapsed

    result.applied = result.collapsed_count > 0
    if result.applied:
        logger.bind(
            subsystem="compact", tier="poll_collapse", event="applied"
        ).info(
            f"poll_collapse: collapsed {result.collapsed_count} stale poll(s) "
            f"across {len(result.per_bucket)} bucket(s), "
            f"~{result.chars_saved} chars saved "
            f"(per_bucket={dict(result.per_bucket)})"
        )
    return result
