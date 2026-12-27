"""What fills the context window, part by part.

The total is the provider's own count for the last model call. Providers do
not say how that total splits up. The parts that stay the same from call to
call are estimated from their length, and the messages are what is left.
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any, Dict, List, Optional

if TYPE_CHECKING:
    from copanion.core.agent import Agent

# Every part, in the order it is shown.
PARTS = ("system_prompt", "tools", "mcp_tools", "skills", "memory", "messages")

# Context frames that belong to a part of their own; the others are messages.
_FRAME_PARTS = {
    "skills_registry": "skills",
    "skill": "skills",
    "task_memory": "memory",
    "preferences": "memory",
}


def _message_part(message: Dict[str, Any]) -> str:
    source = message.get("_source_msg")
    metadata = getattr(source, "metadata", None) or message.get("metadata") or {}
    if metadata.get("source") == "dynamic_context_frame":
        return _FRAME_PARTS.get(metadata.get("dynamic_context_frame_key"), "messages")
    # The instructions of a skill arrive as the result of activating it.
    tool = message.get("name") or metadata.get("tool_name")
    return "skills" if tool == "activate_skill" else "messages"


# Characters per token, measured on GPT models. Tool schemas are sent in a form
# shorter than their JSON, so they take fewer tokens than their length suggests.
_TEXT_CHARS = 4.5
_TOOL_CHARS = 5.6
_CJK = re.compile("[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af]")
_CJK_TOKENS = 0.8


def _tokens(value: Any, chars_per_token: float = _TEXT_CHARS) -> int:
    text = value if isinstance(value, str) else json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), default=str
    )
    cjk = len(_CJK.findall(text))
    return round(cjk * _CJK_TOKENS + (len(text) - cjk) / chars_per_token)


def _split(estimates: Dict[str, int], total: int) -> Dict[str, int]:
    """Turn the estimates into whole numbers that add up to ``total``."""
    fixed = sum(estimates.values()) - estimates["messages"]
    # Messages carry things whose length says little about their tokens
    # (images, encrypted reasoning), so their own estimate is only a lower bound.
    if total - fixed >= estimates["messages"] / 2:
        return {**estimates, "messages": total - fixed}
    # The estimates do not fit this model: keep their proportions.
    whole = fixed + estimates["messages"]
    parts = {part: tokens * total // whole for part, tokens in estimates.items()}
    parts["messages"] += total - sum(parts.values())
    return parts


def measure_context(
    agent: "Agent",
    *,
    system_prompt: str,
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]],
    input_tokens: int,
) -> Dict[str, Any]:
    """Describe the context of one model call that used ``input_tokens``."""
    from copanion.core.compaction.runner import (
        compaction_point,
        context_window,
        highest_compaction_point,
        picked_compaction_point,
    )
    from copanion.core.multimodal import content_text
    from copanion.mcp.proxy_tool import MCPProxyTool
    from copanion.llm.model_selection import context_window_known, current_context_window

    estimates = dict.fromkeys(PARTS, 0)
    estimates["system_prompt"] = _tokens(system_prompt)
    registered = agent.tools or {}
    for tool in tools or []:
        name = (tool.get("function") or tool).get("name")
        proxied = isinstance(registered.get(name), MCPProxyTool)
        estimates["mcp_tools" if proxied else "tools"] += _tokens(tool, _TOOL_CHARS)
    for message in messages:
        part = _message_part(message)
        text = content_text(message.get("content"))
        if part == "messages" and message.get("tool_calls"):
            text += json.dumps(message["tool_calls"], ensure_ascii=False, default=str)
        estimates[part] += _tokens(text)

    model = str(getattr(agent.llm_client, "model", "") or "")
    parts = _split(estimates, input_tokens)
    window = context_window(agent)
    if context_window_known(model):
        source = "known"
    else:
        # "assumed": nothing says how large it is, and a default is used.
        source = "chosen" if current_context_window(model) else "assumed"
    return {
        "model": model,
        "used": input_tokens,
        "window": window,
        "window_source": source,
        "compact_at": compaction_point(agent),
        # What the setting offers: automatic, the pick in use, the latest possible.
        "compact_auto": compaction_point(agent, picked=False),
        "compact_pick": picked_compaction_point(window),
        "compact_max": highest_compaction_point(window),
        "parts": [{"id": part, "tokens": parts[part]} for part in PARTS],
    }
