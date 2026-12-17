"""Text command handler for channel messages (/status, /reset, etc.)."""

from datetime import datetime
from typing import Optional

from copanion.channels.types import InboundMessage


# Commands that are handled internally (not forwarded to the agent)
CHANNEL_COMMANDS = {
    "/status",
    "/reset",
    "/new",
    "/compact",
    "/model",
    "/help",
}


def is_channel_command(text: str) -> bool:
    """Return ``True`` if *text* starts with a known command prefix."""
    cmd = text.strip().split()[0].lower() if text.strip() else ""
    return cmd in CHANNEL_COMMANDS


async def handle_command(message: InboundMessage, agent: "Agent") -> Optional[str]:
    """Process a command message and return the response text.

    Returns ``None`` if the command is not recognized (should not happen if
    :func:`is_channel_command` was checked first).

    Async because ``/compact`` runs the LLM-driven 2-tier compactor.
    """
    cmd = message.text.strip().split()[0].lower()

    if cmd in ("/reset", "/new"):
        return _cmd_reset(agent, message)
    if cmd == "/status":
        return _cmd_status(agent)
    if cmd == "/compact":
        return await _cmd_compact(agent)
    if cmd == "/model":
        return _cmd_model(agent)
    if cmd == "/help":
        return _cmd_help()
    return None


# ── Individual command handlers ────────────────────────────────────────


def _cmd_reset(agent: "Agent", message: InboundMessage) -> str:
    """Clear the current session context."""
    agent.context.reset()
    return "Session has been reset. How can I help you?"


def _cmd_status(agent: "Agent") -> str:
    model = getattr(agent.llm_client, "model", "unknown")
    mem = "enabled" if agent.memory_manager else "disabled"
    tools = len(agent.tools)
    ctx_msgs = len(agent.context.conversation_history)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    return (
        f"**Status** ({now})\n"
        f"- Model: {model}\n"
        f"- Memory: {mem}\n"
        f"- Tools: {tools}\n"
        f"- Context messages: {ctx_msgs}"
    )


async def _cmd_compact(agent: "Agent") -> str:
    """Manually run the LLM-driven 2-tier compactor regardless of
    token-budget threshold.

    The automatic ``apply_compaction`` runner gates microcompact and
    autocompact on the entry-threshold (default 85% of
    ``llm_max_context_tokens``); a user invoking ``/compact`` is
    explicitly asking for it now, so we bypass the gate and run both
    tiers on whatever the current context happens to look like.

    Tier 1 (microcompact) loops over oversized tool results and
    paraphrases each. If history is still large enough for tier 2
    to be useful (more than a few exchanges), tier 2 (autocompact)
    LLM-summarises the oldest ~half. Returns a status line with the
    before/after message count and whichever tiers reported activity.
    """
    from copanion.core.compaction.microcompact import apply_microcompact
    from copanion.core.compaction.autocompact import apply_autocompact
    from copanion.utils.config import get_settings

    settings = get_settings()
    micro_target = int(getattr(settings, "agent_compaction_micro_target_chars", 500))
    micro_min = int(getattr(settings, "agent_compaction_micro_min_size_chars", 2_000))
    micro_concurrency = int(getattr(settings, "agent_compaction_micro_concurrency", 10))
    # Explicit ``/compact`` invocation: compact EVERY eligible tool
    # result in the history, not just the oldest
    # ``agent_compaction_micro_batch_size`` of them. The batch cap exists
    # to bound the cost of the automatic per-turn compaction loop; a
    # user who typed ``/compact`` is asking for as much shrinkage as
    # possible right now, so we lift it.
    micro_unbounded_cap = max(1, len(agent.context.conversation_history))
    auto_target = int(getattr(settings, "agent_compaction_autocompact_target_chars", 2_000))
    auto_fraction = float(getattr(settings, "agent_compaction_autocompact_compress_fraction", 0.5))

    msgs_before = len(agent.context.conversation_history)
    chars_before = sum(len(m.content or "") for m in agent.context.conversation_history)

    # Recent user task seeds the compressor's "what to preserve" prompt.
    recent_task = ""
    try:
        from copanion.core.compaction.runner import _recent_user_context
        recent_task = _recent_user_context(agent)
    except Exception:
        pass

    micro_applied = False
    micro_compressed = 0
    try:
        mr = await apply_microcompact(
            agent.context,
            llm_client=agent.llm_client,
            task_context=recent_task,
            target_chars=micro_target,
            min_size_chars=micro_min,
            max_compressions=micro_unbounded_cap,
            max_concurrency=micro_concurrency,
        )
        micro_applied = mr.applied
        micro_compressed = getattr(mr, "compressed_count", 0)
    except Exception as e:  # noqa: BLE001
        return f"/compact failed during microcompact: {type(e).__name__}: {e}"

    auto_applied = False
    try:
        ar = await apply_autocompact(
            agent.context,
            llm_client=agent.llm_client,
            task_context=recent_task,
            target_chars=auto_target,
            compress_fraction=auto_fraction,
        )
        auto_applied = ar.applied
    except Exception as e:  # noqa: BLE001
        return (
            f"/compact: microcompact={micro_applied} ({micro_compressed} compressed); "
            f"autocompact failed: {type(e).__name__}: {e}"
        )

    msgs_after = len(agent.context.conversation_history)
    chars_after = sum(len(m.content or "") for m in agent.context.conversation_history)
    return (
        f"/compact done. messages {msgs_before}→{msgs_after}, "
        f"chars {chars_before:,}→{chars_after:,}. "
        f"micro={micro_applied} ({micro_compressed} tool results compressed); "
        f"auto={auto_applied}."
    )


def _cmd_model(agent: "Agent") -> str:
    model = getattr(agent.llm_client, "model", "unknown")
    return f"Current model: {model}"


def _cmd_help() -> str:
    return (
        "**Available commands:**\n"
        "- `/status` — Show agent status\n"
        "- `/reset` or `/new` — Clear session\n"
        "- `/compact` — Compact conversation history\n"
        "- `/model` — Show current model\n"
        "- `/help` — This message"
    )
