"""Robust JSON parsing for LLM output.

LLMs frequently emit JSON that is wrapped in markdown fences, prefixed with
prose, contains trailing commas, or is truncated mid-token when the response
hits the output token limit. ``robust_json_parse`` recovers from these
common failure modes; ``json.loads`` does not.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Optional

logger = logging.getLogger(__name__)

_FENCE_OPEN = re.compile(r"^\s*```(?:json|JSON)?\s*\n?")
_FENCE_CLOSE = re.compile(r"\n?```\s*$")
_TRAILING_COMMA = re.compile(r",(\s*[\]}])")


def _strip_fences_and_prose(text: str, expect: str) -> str:
    """Remove markdown fences and isolate the top-level JSON value.

    LLMs often wrap their JSON in narrative prose on both sides
    (``"Here are the facts: [...] End."``). The leading prose is
    handled by skipping to the first opening delimiter; the trailing
    prose is handled by walking the bracket structure and trimming at
    the matching outer close. When the value is unbalanced (truncated
    output), the trailing slice is left untouched so the downstream
    truncation-recovery passes can still operate.
    """
    text = _FENCE_OPEN.sub("", text)
    text = _FENCE_CLOSE.sub("", text)
    text = text.strip()
    open_char = "[" if expect == "array" else "{"
    close_char = "]" if expect == "array" else "}"
    idx = text.find(open_char)
    if idx > 0:
        text = text[idx:]
    if not text.startswith(open_char):
        return text

    # Walk the structure to find the matching outer close so we can
    # trim trailing prose. Tracks string/escape state so brackets
    # inside strings don't fool the depth counter.
    depth = 0
    in_string = False
    escape = False
    end_idx = -1
    for i, ch in enumerate(text):
        if escape:
            escape = False
            continue
        if in_string:
            if ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
            continue
        if ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
            if depth == 0:
                end_idx = i
                break
    if end_idx >= 0 and ch == close_char:
        return text[: end_idx + 1]
    return text


def _truncate_to_last_complete_item(text: str, expect: str) -> Optional[str]:
    """Find the longest valid prefix ending at a top-level item boundary.

    Walks the string tracking bracket depth and string state. Returns the
    text trimmed to the last position where depth was 1 and the previous
    non-whitespace char was ``}`` or ``]`` (a complete item), with the
    matching outer closer appended. Returns None if no such prefix exists.
    """
    if not text:
        return None
    open_char = "[" if expect == "array" else "{"
    close_char = "]" if expect == "array" else "}"
    if not text.startswith(open_char):
        return None

    depth = 0
    in_string = False
    escape = False
    last_safe_end = -1  # index AFTER the last completed top-level item
    for i, ch in enumerate(text):
        if escape:
            escape = False
            continue
        if in_string:
            if ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
            continue
        if ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
            if depth == 1:
                # Just closed a top-level item.
                last_safe_end = i + 1
            elif depth == 0:
                # Already balanced — no truncation needed.
                return None

    if last_safe_end <= 1:
        return None
    return text[:last_safe_end].rstrip().rstrip(",") + close_char


def _truncate_to_last_quote_boundary(text: str, expect: str) -> Optional[str]:
    """Recover from an unterminated string by trimming back to a safe point."""
    close_char = "]" if expect == "array" else "}"
    # Find the last `"` followed (after optional whitespace) by , } ] : — i.e.
    # a string that closed cleanly. Trim to the matching item boundary.
    candidates = [m.end() for m in re.finditer(r'"\s*[,\]}:]', text)]
    if not candidates:
        return None
    cut = max(candidates) - 1  # keep up to the punctuation
    trimmed = text[:cut].rstrip().rstrip(",")
    # Best-effort: append matching closer; the bracket-walk path will catch
    # depth issues when re-parsed.
    return trimmed + close_char


def robust_json_parse(
    text: str,
    expect: str = "array",
    *,
    log_label: str = "json",
    warn_on_failure: bool = True,
) -> Optional[Any]:
    """Parse JSON from LLM output, repairing common failure modes.

    Args:
        text: Raw LLM response text.
        expect: ``"array"`` or ``"object"`` — the top-level shape.
        log_label: Prefix for warning logs (helps distinguish call sites).
        warn_on_failure: When False, parse failures are logged at debug level.

    Returns:
        The parsed Python object, or ``None`` if all recovery attempts fail.
    """
    if not text or not text.strip():
        return None
    if expect not in ("array", "object"):
        raise ValueError(f"expect must be 'array' or 'object', got {expect!r}")

    cleaned = _strip_fences_and_prose(text, expect)

    # Attempt 1: parse as-is.
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError as err:
        first_err = err

    # Attempt 2: strip trailing commas.
    no_trailing = _TRAILING_COMMA.sub(r"\1", cleaned)
    if no_trailing != cleaned:
        try:
            return json.loads(no_trailing)
        except json.JSONDecodeError:
            pass

    # Attempt 3: truncation recovery — trim to last complete item.
    truncated = _truncate_to_last_complete_item(cleaned, expect)
    if truncated:
        try:
            result = json.loads(truncated)
            logger.info(
                f"{log_label}: recovered truncated JSON "
                f"({len(cleaned)} -> {len(truncated)} chars)"
            )
            return result
        except json.JSONDecodeError:
            pass

    # Attempt 4: unterminated-string recovery.
    requoted = _truncate_to_last_quote_boundary(cleaned, expect)
    if requoted:
        try:
            result = json.loads(requoted)
            logger.info(
                f"{log_label}: recovered after unterminated string "
                f"({len(cleaned)} -> {len(requoted)} chars)"
            )
            return result
        except json.JSONDecodeError:
            pass

    # All attempts failed — log a useful sample and give up.
    pos = first_err.pos
    snippet_start = max(0, pos - 100)
    snippet_end = min(len(cleaned), pos + 100)
    log = logger.warning if warn_on_failure else logger.debug
    log(
        f"{log_label}: JSON parse failed at char {pos} of {len(cleaned)} "
        f"({first_err.msg}); snippet around error: "
        f"...{cleaned[snippet_start:snippet_end]!r}..."
    )
    return None
