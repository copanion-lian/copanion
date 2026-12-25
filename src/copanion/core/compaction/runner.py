"""Two-tier compaction orchestrator.

Called at the top of every agent-loop iteration. Tiers fire in order:

    1. Entry gate:   tokens > entry_ratio (85 %) × max_context_tokens
    2. microcompact: loop — compress 10 oldest eligible tool results per
       pass until tokens ≤ exit_ratio (60 %) × max_context_tokens or no
       eligible tool results remain.
    3. autocompact:  if tokens still > exit_ratio after microcompact is
       exhausted, LLM-summarise the oldest ~50 % of turns.
    4. emergency:    if tokens still > max_context_tokens − headroom,
       run autocompact again keeping only the last 2 turns.

microcompact is surgical (per-output LLM); autocompact is broad
(conversation summarisation). autocompact only fires when
microcompact cannot bring context below the exit threshold.

All tiers are no-ops when ``agent_compaction_enabled`` is False.

Persistence note: compaction only mutates ``conversation_history`` (the
working copy the LLM sees). ``Context._full_history`` is never touched
and is persisted to disk at task end via ``save_full_history_to_log``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, TYPE_CHECKING

from loguru import logger

from copanion.core.compaction.autocompact import apply_autocompact
from copanion.core.compaction.microcompact import apply_microcompact
from copanion.core.compaction.poll_collapse import apply_poll_collapse
from copanion.core.budget import cost_of_usage
from copanion.core.fragments import is_real_user_turn
from copanion.core.multimodal import content_text
from copanion.llm.model_selection import current_compact_at
from copanion.utils.config import get_settings


if TYPE_CHECKING:
    from copanion.core.agent import Agent


_IMAGE_TOKEN_ESTIMATES = {
    "low": 512,
    "auto": 2_048,
    "high": 4_096,
}


@dataclass
class CompactionReport:
    """What each tier did this turn."""

    poll_collapsed: bool = False
    microcompacted: bool = False
    autocompacted: bool = False
    tokens_before: int = 0
    tokens_after: int = 0
    # Number of stale poll messages collapsed this turn (tier 1a).
    # Exposed for telemetry / tests; ``poll_collapsed`` is the boolean
    # version most callers want.
    poll_collapsed_count: int = 0

    @property
    def any_applied(self) -> bool:
        return (
            self.poll_collapsed
            or self.microcompacted
            or self.autocompacted
        )


def context_window(agent: "Agent") -> int:
    """The context window in tokens that the thresholds are taken from."""
    # Prefer the *resolved* context window from the LLM client. The raw
    # ``llm_max_context_tokens`` setting may be 0, which is the
    # auto-resolve sentinel honored by ``bootstrap._resolve_token_limits``
    # — without this preference, every threshold collapses to 0 and
    # compaction fires on every turn.
    client_max = int(
        getattr(getattr(agent, "llm_client", None), "max_context_tokens", 0) or 0
    )
    settings_max = int(getattr(get_settings(), "llm_max_context_tokens", 0) or 0)
    return client_max or settings_max or 128_000


def highest_compaction_point(max_ctx: int) -> int:
    """The latest compaction may start in a window of this size."""
    return int(max_ctx * float(getattr(get_settings(), "agent_compaction_entry_ratio", 0.85)))


def picked_compaction_point(max_ctx: int) -> Optional[int]:
    """The point picked for this run; one the window has no room for is not used."""
    picked = current_compact_at()
    return picked if picked and picked <= highest_compaction_point(max_ctx) else None


def _entry_threshold(max_ctx: int) -> int:
    settings = get_settings()
    entry_tokens = int(
        getattr(settings, "agent_compaction_entry_tokens", 320_000) or 0
    )
    threshold = highest_compaction_point(max_ctx)
    return min(threshold, entry_tokens) if entry_tokens > 0 else threshold


def compaction_point(agent: "Agent", *, picked: bool = True) -> Optional[int]:
    """Tokens at which :func:`apply_compaction` starts, ``None`` when it is off.

    ``picked=False`` leaves out what was picked for this run.
    """
    settings = get_settings()
    if not getattr(settings, "agent_compaction_enabled", True):
        return None
    max_ctx = context_window(agent)
    choice = picked_compaction_point(max_ctx) if picked else None
    if choice:
        return choice
    threshold = _entry_threshold(max_ctx)
    # A priced model also compacts once sending the context again costs this much.
    max_cost = float(
        getattr(settings, "agent_compaction_max_replay_cost_usd", 0.35) or 0.0
    )
    model = str(getattr(getattr(agent, "llm_client", None), "model", "") or "")
    million = cost_of_usage(
        {"input_tokens": 1_000_000, "output_tokens": 0}, model=model
    )
    if max_cost > 0 and million > 0:
        threshold = min(threshold, int(max_cost / million * 1_000_000))
    return threshold


async def apply_compaction(
    agent: "Agent",
    *,
    system_prompt: str = "",
) -> CompactionReport:
    """Run the two-tier pipeline once on ``agent.context``.

    Safe to call every turn — nothing fires until the entry threshold
    (85 % of max context) is crossed. Returns a :class:`CompactionReport`
    for telemetry.
    """
    settings = get_settings()
    if not getattr(settings, "agent_compaction_enabled", True):
        return CompactionReport()

    max_ctx = context_window(agent)
    max_replay_cost = float(
        getattr(settings, "agent_compaction_max_replay_cost_usd", 0.35) or 0.0
    )
    exit_ratio = float(getattr(settings, "agent_compaction_exit_ratio", 0.60))
    exit_tokens = int(
        getattr(settings, "agent_compaction_exit_tokens", 180_000) or 0
    )
    micro_target = int(getattr(settings, "agent_compaction_micro_target_chars", 500))
    recent_turns = max(0, int(getattr(settings, "agent_compaction_protected_tail_turns", 3)))
    micro_min_size = int(getattr(settings, "agent_compaction_micro_min_size_chars", 2_000))
    micro_batch = int(getattr(settings, "agent_compaction_micro_batch_size", 10))
    micro_concurrency = int(getattr(settings, "agent_compaction_micro_concurrency", 10))
    autocompact_fraction = float(getattr(settings, "agent_compaction_autocompact_compress_fraction", 0.5))
    autocompact_target = int(getattr(settings, "agent_compaction_autocompact_target_chars", 2_000))
    emergency_headroom = int(getattr(settings, "agent_compaction_emergency_headroom", 13_000))
    emergency_keep_tail = int(getattr(settings, "agent_compaction_emergency_keep_tail", 2))

    entry_threshold = _entry_threshold(max_ctx)
    picked = picked_compaction_point(max_ctx)
    exit_candidates = [int(max_ctx * exit_ratio)]
    if exit_tokens > 0:
        exit_candidates.append(exit_tokens)
    exit_threshold = min(exit_candidates)
    if picked:
        # The user's choice stands in for the configured size and cost limits.
        # It leaves the same room before the next pass as the default ratios do.
        entry_threshold = picked
        exit_threshold = int(picked * exit_ratio * max_ctx / highest_compaction_point(max_ctx))
        max_replay_cost = 0.0
    emergency_threshold = max(1, max_ctx - emergency_headroom)

    report = CompactionReport()
    report.tokens_before = _estimate_tokens(agent, system_prompt=system_prompt)

    # Tier 1a — poll-collapse: deterministic, free, runs EVERY turn
    # (no entry-gate). Older watchdog / heartbeat tool messages get
    # their content swapped for a one-line marker so they stop
    # consuming attention. Designed to handle the dominant pathology
    # for long-running background jobs (batch-judgment watchdog, ML
    # training monitors), where the LLM-based microcompact is the
    # wrong tool: per-message LLM calls are expensive and the poll
    # responses are usually under microcompact's 2 KB size floor
    # anyway. See ``poll_collapse.py`` for the bucketing scheme.
    if getattr(settings, "agent_compaction_poll_collapse_enabled", True):
        try:
            pc = apply_poll_collapse(
                agent.context,
                keep_recent=int(
                    getattr(settings, "agent_compaction_poll_collapse_keep_recent", 2)
                ),
                min_collapse_chars=int(
                    getattr(settings, "agent_compaction_poll_collapse_min_chars", 200)
                ),
            )
            if pc.applied:
                report.poll_collapsed = True
                report.poll_collapsed_count = pc.collapsed_count
                # Refresh the trigger-point token estimate so the
                # entry-gate check below sees the savings and may now
                # skip the LLM-cost tiers entirely.
                report.tokens_before = _estimate_tokens(
                    agent,
                    system_prompt=system_prompt,
                )
        except Exception:
            # Belt-and-braces: a bug in tier 1a must never block the
            # rest of the pipeline. Tier 1a is purely opportunistic.
            logger.bind(
                subsystem="compact", tier="poll_collapse", event="error"
            ).exception("poll_collapse pass failed; continuing without it")

    model = str(getattr(getattr(agent, "llm_client", None), "model", "") or "")
    def replay_cost_for(tokens: int) -> float:
        return cost_of_usage(
            {"input_tokens": tokens, "output_tokens": 0},
            model=model,
        )

    def needs_more_compaction() -> bool:
        tokens = _estimate_tokens(agent, system_prompt=system_prompt)
        return tokens > exit_threshold or (
            max_replay_cost > 0
            and replay_cost_for(tokens) >= max_replay_cost
        )

    replay_cost = replay_cost_for(report.tokens_before)
    cost_triggered = max_replay_cost > 0 and replay_cost >= max_replay_cost

    # Nothing to do while every configured replay bound remains healthy.
    if report.tokens_before <= entry_threshold and not cost_triggered:
        report.tokens_after = report.tokens_before
        return report


    # Tier 1 — microcompact: compress the 10 oldest eligible tool
    # results per pass, loop until both token and replay-cost targets
    # are healthy or no eligible candidates remain.
    micro_pass = 0
    while needs_more_compaction():
        mr = await apply_microcompact(
            agent.context,
            llm_client=agent.llm_client,
            task_context=_recent_user_context(agent),
            target_chars=micro_target,
            min_size_chars=micro_min_size,
            max_compressions=micro_batch,
            max_concurrency=micro_concurrency,
            keep_tail_turns=recent_turns,
        )
        micro_pass += 1
        if mr.applied:
            report.microcompacted = True
        if not mr.applied:
            # No eligible candidates left — stop looping.
            break
        logger.bind(subsystem="compact", tier="microcompact", event="pass").debug(
            f"microcompact pass {micro_pass}: compressed {mr.compressed_count} "
            f"results (~{mr.chars_saved} chars saved)"
        )

    # Tier 2 — autocompact: fires when microcompact could not satisfy
    # either configured replay bound.
    if needs_more_compaction():
        ar = await apply_autocompact(
            agent.context,
            llm_client=agent.llm_client,
            task_context=_recent_user_context(agent),
            target_chars=autocompact_target,
            compress_fraction=autocompact_fraction,
            min_keep_tail_turns=recent_turns,
        )
        report.autocompacted = ar.applied

    # Emergency fallback — if we're still dangerously close to the hard
    # limit, run autocompact once more with a minimal kept tail. The
    # agent's ``_call_llm`` retry path also calls
    # ``_emergency_compact_and_retry_setup`` (which invokes autocompact
    # directly with a minimal tail) when the LLM returns
    # ContextLengthExceeded or times out — that is the final safety net.
    if _estimate_tokens(agent, system_prompt=system_prompt) > emergency_threshold:
        logger.bind(subsystem="compact", tier="autocompact", event="emergency").warning(
            f"context still > {emergency_threshold} tokens after both tiers; "
            f"running aggressive autocompact (keep_tail={emergency_keep_tail})"
        )
        ar2 = await apply_autocompact(
            agent.context,
            llm_client=agent.llm_client,
            task_context=_recent_user_context(agent),
            target_chars=autocompact_target,
            keep_tail_turns=emergency_keep_tail,
        )
        report.autocompacted = report.autocompacted or ar2.applied

    report.tokens_after = _estimate_tokens(agent, system_prompt=system_prompt)
    if report.any_applied:
        # Suffix the most-recently-observed API ``input_tokens`` so an
        # operator can correlate the compaction-trigger counter (a
        # char-based estimate of ``conversation_history`` only) with
        # the API counter (which also includes system prompt + tool
        # schemas, and can be tens of thousands of tokens larger).
        # Suffix is omitted when the cache tracker has no observation
        # yet (e.g. compaction firing before the first LLM call).
        api_in_suffix = ""
        try:
            tracker = getattr(agent, "_cache_tracker", None)
            api_in_last = getattr(tracker, "last_input_tokens", 0) if tracker else 0
            if api_in_last:
                api_in_suffix = f" (api_in_last={api_in_last})"
        except Exception:
            api_in_suffix = ""
        logger.bind(subsystem="compact", event="summary").info(
            f"compaction applied: "
            f"poll_collapse={report.poll_collapsed_count} "
            f"micro={report.microcompacted} (passes={micro_pass}) "
            f"auto={report.autocompacted} "
            f"tokens {report.tokens_before} → {report.tokens_after}"
            f"{api_in_suffix}"
        )
    return report


# ── Helpers ────────────────────────────────────────────────────────────


def _estimate_tokens(agent: "Agent", *, system_prompt: str = "") -> int:
    """Estimate active context from provider usage plus local prompt changes.

    Before the first provider observation, this is a deterministic local
    estimate. Afterwards, provider-reported input tokens remain the baseline
    while appended or compacted model-visible messages contribute only their
    estimated delta.
    """
    local_tokens = _estimate_local_prompt_tokens(
        agent,
        system_prompt=system_prompt,
    )
    return agent.context.active_context_tokens(local_tokens)


def _estimate_local_prompt_tokens(
    agent: "Agent",
    *,
    system_prompt: str = "",
    messages: Optional[List[Dict[str, Any]]] = None,
    tools: Optional[List[Dict[str, Any]]] = None,
) -> int:
    """Estimate the stable, side-effect-free portion of provider input.

    Volatile trailing hints stay represented by the provider-observed baseline;
    rebuilding them here could consume one-shot runtime guidance.
    """
    provider_shaped_messages = messages is not None
    if messages is None:
        prepare_messages = getattr(agent, "_prepare_llm_messages", None)
        if callable(prepare_messages):
            try:
                messages = list(prepare_messages() or [])
                provider_shaped_messages = True
            except Exception:
                messages = None
        if messages is None:
            messages = list(agent.context.get_conversation_history() or [])

    serialized_messages = [
        {
            key: value
            for key, value in message.items()
            if not key.startswith("_") and key not in {"timestamp", "metadata"}
        }
        for message in messages
    ]
    if provider_shaped_messages:
        serialized_messages = _provider_visible_messages(serialized_messages)
    if tools is None:
        get_tools = getattr(agent, "get_tools", None)
        if callable(get_tools) and getattr(agent, "tools", None):
            try:
                tools = list(get_tools() or [])
            except Exception:
                tools = None
    payload = {
        "system_prompt": system_prompt,
        "messages": serialized_messages,
        "tools": tools or [],
    }
    payload, media_tokens = _normalize_media_for_estimation(payload)
    serialized = json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        default=str,
    )
    estimator = getattr(agent.llm_client, "estimate_tokens", None)
    if callable(estimator):
        try:
            return max(0, int(estimator(serialized))) + media_tokens
        except Exception:
            pass
    return len(serialized) // 3 + media_tokens


def _normalize_media_for_estimation(value: Any) -> tuple[Any, int]:
    """Replace media bytes/URLs with stable markers and estimated token cost."""
    if isinstance(value, list):
        normalized = []
        media_tokens = 0
        for item in value:
            normalized_item, item_tokens = _normalize_media_for_estimation(item)
            normalized.append(normalized_item)
            media_tokens += item_tokens
        return normalized, media_tokens

    if not isinstance(value, dict):
        return value, 0

    media_type = str(value.get("type") or "")
    if media_type in {"image_url", "input_image", "image"}:
        image_value = value.get("image_url")
        detail = value.get("detail")
        if isinstance(image_value, dict):
            detail = image_value.get("detail") or detail
        normalized = {"type": media_type, "image": "[media omitted]"}
        if detail:
            normalized["detail"] = str(detail)
        return normalized, _IMAGE_TOKEN_ESTIMATES.get(str(detail or "auto"), 2_048)

    normalized_dict = {}
    media_tokens = 0
    for key, item in value.items():
        normalized_item, item_tokens = _normalize_media_for_estimation(item)
        normalized_dict[key] = normalized_item
        media_tokens += item_tokens
    return normalized_dict, media_tokens


def _provider_visible_messages(
    messages: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Mirror the OpenAI-compatible client's defensive orphan-tool pruning."""
    answered_ids = {
        message.get("tool_call_id")
        for message in messages
        if message.get("role") == "tool"
    }
    answered_assistants = []
    for message in messages:
        tool_calls = message.get("tool_calls")
        if message.get("role") == "assistant" and tool_calls:
            ids = [call.get("id") for call in tool_calls]
            if any(tool_call_id not in answered_ids for tool_call_id in ids):
                if message.get("content"):
                    answered_assistants.append(
                        {"role": "assistant", "content": message["content"]}
                    )
                continue
        answered_assistants.append(message)

    seen_tool_call_ids = set()
    visible = []
    for message in answered_assistants:
        tool_calls = message.get("tool_calls")
        if message.get("role") == "assistant" and tool_calls:
            seen_tool_call_ids.update(call.get("id") for call in tool_calls)
            visible.append(message)
        elif message.get("role") == "tool":
            if message.get("tool_call_id") in seen_tool_call_ids:
                visible.append(message)
        else:
            visible.append(message)
    return visible


def _recent_user_context(
    agent: "Agent",
    *,
    max_turns: int = 4,
    per_turn_chars: int = 2_000,
    total_chars: int = 4_000,
) -> str:
    """Build a multi-turn task-context string for the compressors.

    Follow-up queries like "continue", "more options?", or "same for Y"
    are meaningless in isolation — the compressor can only judge which
    bytes to preserve if it sees what the user is actually trying to
    do across recent turns. We collect up to ``max_turns`` non-injected
    user messages in chronological order, label them so the compressor
    understands the sequence, and cap the total size so the compression
    prompt itself stays cheap.

    Output format::

        [Previous user message] <earlier turn>
        [Previous user message] <earlier turn>
        [Current user message] <most recent turn>

    Returns the empty string when there are no real user messages yet.
    """
    parts: List[str] = []  # newest-first, reversed below
    for m in reversed(agent.context.conversation_history):
        if m.role.value != "user":
            continue
        if not is_real_user_turn(m):
            continue
        content = content_text(m.content).strip()
        if not content:
            continue
        parts.append(content[:per_turn_chars])
        if len(parts) >= max_turns:
            break

    if not parts:
        return ""

    parts.reverse()  # chronological order
    if len(parts) == 1:
        return parts[0][:total_chars]

    labelled = [f"[Previous user message] {p}" for p in parts[:-1]]
    labelled.append(f"[Current user message] {parts[-1]}")
    return "\n".join(labelled)[:total_chars]
