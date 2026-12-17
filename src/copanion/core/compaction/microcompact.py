"""Tier 2 compaction: per-tool-output LLM compression.

When snipping has already run but the window is still tight, individual
tool responses are often the heaviest offenders. This pass identifies
the largest / oldest tool results and replaces each with a short LLM
summary that preserves identifying details (file paths, URLs, errors,
key findings relevant to the current task).

Interaction with caching: rewriting an old message invalidates the
cache prefix from that point forward. We accept the cost — at the
microcompact threshold (75% of context) the context-window savings beat
the cache-economy loss. The fingerprint tracker will flag the break.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, List, Optional, TYPE_CHECKING

from loguru import logger

from copanion.skills.instructions import ACTIVE_SKILL_HEADER
from copanion.core.compaction.boundary import find_tail_start


if TYPE_CHECKING:
    from copanion.core.context import Context, Message


_MICROCOMPACT_MARKER = "[microcompacted from"


@dataclass
class MicrocompactResult:
    applied: bool = False
    compressed_count: int = 0
    chars_saved: int = 0
    per_message: List[tuple] = field(default_factory=list) # (original_len, new_len)


async def apply_microcompact(
    context: "Context",
    *,
    llm_client: Any,
    task_context: str = "",
    target_chars: int = 500,
    min_size_chars: int = 2_000,
    max_compressions: int = 10,
    max_concurrency: int = 10,
    keep_tail_turns: int = 0,
) -> MicrocompactResult:
    """Compress oversized tool results in-place.

    Candidate selection — a tool message qualifies iff ALL of:
      * role is "tool"
      * content size ≥ ``min_size_chars``
      * not already marked with the microcompact marker

    Oldest+largest processed first. Stops when ``max_compressions`` hit
    or the candidate list is exhausted. The compressor prompt preserves
    load-bearing fragments verbatim (file paths, URLs, numerical
    results, citations). If the model needs exact content after a
    message has been paraphrased, it re-reads the source via the
    original tool.

    Per-candidate LLM calls run concurrently (up to ``max_concurrency``)
    via ``asyncio.gather`` — each candidate is an independent message, so
    there's no shared state to race on, and the asyncio.gather result is
    returned in input order regardless of completion order.
    """
    history = context.conversation_history
    candidates: List[tuple] = []
    tail_start = find_tail_start(history, keep_tail_turns)
    for idx, msg in enumerate(history[:tail_start]):
        if msg.role.value != "tool":
            continue
        content = msg.content or ""
        if _MICROCOMPACT_MARKER in content:
            continue
        # Skill instructions must remain verbatim while this tool result is
        # retained. Whole-history compaction may drop it; prompt assembly then
        # restores the active instructions in a recovery frame.
        if (msg.metadata.get("tool_name") in {"activate_skill", "deactivate_skill"}
                and ACTIVE_SKILL_HEADER in content):
            continue
        if msg.metadata.get("tool_result_projected"):
            continue
        if len(content) < min_size_chars:
            continue
        candidates.append((idx, len(content), msg))

    if not candidates:
        return MicrocompactResult(applied=False)

    # Oldest first (smaller idx), then larger first within same idx.
    candidates.sort(key=lambda t: (t[0], -t[1]))
    candidates = candidates[:max_compressions]

    # Fan out concurrently under a semaphore so rate-limit bursts stay
    # bounded even if ``max_compressions`` is raised.
    sem = asyncio.Semaphore(max(1, max_concurrency))

    async def _run_one(msg: "Message") -> Optional[str]:
        async with sem:
            return await _compress_one(
                llm_client=llm_client,
                tool_name=msg.metadata.get("tool_name", "tool"),
                content=msg.content or "",
                task_context=task_context,
                target_chars=target_chars,
            )

    # gather preserves input order, so zip(candidates, results) still
    # maps each compressed string back to its source Message.
    compressed_results = await asyncio.gather(
        *(_run_one(msg) for _idx, _orig, msg in candidates),
    )

    result = MicrocompactResult()
    for (_idx, orig_len, msg), compressed in zip(candidates, compressed_results):
        if compressed is None:
            continue
        new_body = f"{_MICROCOMPACT_MARKER} {orig_len} chars]\n{compressed}"
        msg.content = new_body
        result.compressed_count += 1
        result.chars_saved += max(0, orig_len - len(new_body))
        result.per_message.append((orig_len, len(new_body)))

    result.applied = result.compressed_count > 0
    if result.applied:
        logger.bind(subsystem="compact", tier="microcompact", event="applied").info(
            f"microcompacted {result.compressed_count} tool results "
            f"(~{result.chars_saved} chars saved, {len(candidates)} parallel calls)"
        )
    return result


# ── Single-message compressor ──────────────────────────────────────────


_COMPRESS_PROMPT_TEMPLATE = """You compress verbose tool outputs into dense summaries without losing load-bearing information.

Preserve, verbatim where possible:
- File paths, URLs, command names
- Error messages and stack-trace first lines
- Numerical results, citations, keys
- Any finding directly relevant to: {task_context}

Discard:
- Boilerplate, HTTP headers, decorative separators
- Repeated entries in long lists (keep 3-5 exemplars + a count)
- Content superseded by later tool results in the same task

Target length: ≤ {target_chars} characters.

Return the compressed summary ONLY — no preamble, no meta-commentary."""


async def _compress_one(
    *,
    llm_client: Any,
    tool_name: str,
    content: str,
    task_context: str,
    target_chars: int,
) -> Optional[str]:
    system_prompt = _COMPRESS_PROMPT_TEMPLATE.format(
        task_context=task_context or "(not specified)",
        target_chars=target_chars,
    )
    user_msg = {
        "role": "user",
        "content": (
            f"Tool: {tool_name}\n"
            f"Original output ({len(content)} chars):\n\n{content}"
        ),
    }
    try:
        resp = await llm_client.call(
            system_prompt=system_prompt,
            messages=[user_msg],
            tools=None,
            temperature=0.0,
        )
    except Exception:
        logger.bind(subsystem="compact", tier="microcompact", event="llm_error").exception(
            "microcompact LLM call failed; leaving output untouched"
        )
        return None
    text = (resp.get("content") or "").strip()
    if not text:
        return None
    # Clip to target + a safety margin — LLM may overshoot.
    if len(text) > target_chars * 2:
        text = text[: target_chars * 2].rstrip() + " …"
    return text
