"""Context hydration — replay recent task logs into the agent on startup.

On each ``copanion chat`` launch, we read recent task-log JSON files
from ``$FILE_BASE_PATH/agent-logs/`` and replay their user/assistant
messages into the agent's ``Context.conversation_history``.  This gives
the LLM verbatim recall of the last N turns without relying solely on
semantic memory retrieval.

The task-log files are already produced by the existing
``context.save_full_history_to_log()`` at the end of every turn — no
new persistence is needed.
"""

from __future__ import annotations

import glob
import json
import os
from datetime import datetime, timedelta
from typing import Any

from loguru import logger


# ── Defaults ────────────────────────────────────────────────────────

DEFAULT_HYDRATE_TURNS = 20       # max turns to replay
DEFAULT_HYDRATE_HOURS = 24       # max age of logs to consider
MAX_HYDRATE_CHARS = 200_000      # rough cap ≈ 50k tokens


def hydrate_context_from_logs(
    agent: Any,
    log_dir: str,
    *,
    max_turns: int = DEFAULT_HYDRATE_TURNS,
    max_hours: int = DEFAULT_HYDRATE_HOURS,
    max_chars: int = MAX_HYDRATE_CHARS,
    session_id: str | None = None,
) -> int:
    """Read recent task logs and inject them into the agent's context.

    Returns the number of turns (user+assistant pairs) replayed.
    """
    if not log_dir or not os.path.isdir(log_dir):
        logger.debug(f"Hydration skipped: log dir not found ({log_dir})")
        return 0

    logs_base = os.path.join(log_dir, "agent-logs")
    if not os.path.isdir(logs_base):
        logger.debug("Hydration skipped: no agent-logs/ directory")
        return 0

    cutoff = datetime.now() - timedelta(hours=max_hours)

    # Collect all task log files sorted by modification time (oldest first)
    log_files: list[tuple[float, str]] = []
    for date_dir in sorted(glob.glob(os.path.join(logs_base, "????-??-??"))):
        for fpath in sorted(glob.glob(os.path.join(date_dir, "task_*.json"))):
            mtime = os.path.getmtime(fpath)
            if datetime.fromtimestamp(mtime) >= cutoff:
                log_files.append((mtime, fpath))

    if not log_files:
        logger.debug("Hydration: no recent task logs found")
        return 0

    # Sort by time and take the most recent ones
    log_files.sort(key=lambda x: x[0])

    # Read logs from newest backward, collecting (user, assistant) pairs
    turns: list[tuple[str, str]] = []  # (user_content, assistant_content)
    total_chars = 0

    for _, fpath in reversed(log_files):
        if len(turns) >= max_turns:
            break
        try:
            with open(fpath, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            logger.debug(f"Hydration: skipping corrupt log {fpath}: {e}")
            continue

        if session_id is not None and data.get("session_id") != session_id:
            continue

        messages = data.get("messages", [])
        if not messages:
            continue

        # Extract the user prompt and final assistant response
        user_content = None
        assistant_content = None
        for msg in messages:
            role = msg.get("role", "")
            content = msg.get("content", "")
            if role == "user" and user_content is None:
                user_content = content
            elif role == "assistant" and content:
                assistant_content = content  # take the last one

        if not user_content or not assistant_content:
            continue

        pair_chars = len(user_content) + len(assistant_content)
        if total_chars + pair_chars > max_chars:
            break

        turns.append((user_content, assistant_content))
        total_chars += pair_chars

    if not turns:
        logger.debug("Hydration: no valid turn pairs found")
        return 0

    # Replay in chronological order (turns were collected newest-first)
    turns.reverse()

    context = agent.context
    from copanion.core.context import MessageRole

    for user_content, assistant_content in turns:
        context.add_message(
            MessageRole.USER, user_content,
            metadata={"source": "hydration"},
        )
        context.add_message(
            MessageRole.ASSISTANT, assistant_content,
            metadata={"source": "hydration"},
        )

    logger.info(
        f"Hydrated {len(turns)} recent turns into context "
        f"(~{total_chars // 4:,} tokens, from agent-logs/)"
    )
    return len(turns)
