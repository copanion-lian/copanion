"""Token-budget enforcement for context fragments.

A fragment family declares its ceiling once; this module applies it. Bounding
happens where the text is built, so a large plan, skill body, or hint cannot
silently inflate every later request.
"""

from __future__ import annotations

from typing import Callable, Optional, Tuple

from copanion.core.fragments.types import (
    UNBOUNDED,
    FragmentSpec,
    TruncationStrategy,
)


def _default_estimate(text: str) -> int:
    """Char/3 fallback, matching the heuristic used by compaction."""
    return len(text) // 3


def _head_tail(text: str, keep_chars: int, note: str) -> str:
    if keep_chars <= 0:
        return note.strip()
    head = keep_chars // 2
    tail = keep_chars - head
    return f"{text[:head]}{note}{text[-tail:]}" if tail else f"{text[:head]}{note}"


def apply_budget(
    text: str,
    spec: FragmentSpec,
    *,
    context_window: int = 0,
    estimate_tokens: Optional[Callable[[str], int]] = None,
) -> Tuple[str, bool]:
    """Return ``(text, truncated)`` bounded by ``spec``'s budget.

    Returns the input unchanged when the family declares no ceiling or already
    fits. Truncation keeps a marker so the model knows content was elided and
    can retrieve the source when one exists.
    """
    max_tokens = spec.budget.resolve(context_window)
    if max_tokens == UNBOUNDED or not text:
        return text, False

    estimate = estimate_tokens or _default_estimate
    try:
        if estimate(text) <= max_tokens:
            return text, False
    except Exception:
        return text, False

    note = f"\n\n... [{spec.kind.value} truncated to its {max_tokens}-token budget] ...\n\n"
    head_only = spec.budget.strategy == TruncationStrategy.HEAD

    def build(keep_chars: int) -> str:
        if head_only:
            return text[:keep_chars].rstrip() + note.rstrip()
        return _head_tail(text, keep_chars, note)

    # Binary search on character count: candidate length grows monotonically
    # with ``keep_chars``, and this keeps the result deterministic across runs.
    lo, hi = 0, len(text)
    best = 0
    while lo <= hi:
        mid = (lo + hi) // 2
        try:
            fits = estimate(build(mid)) <= max_tokens
        except Exception:
            return text, False
        if fits:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1

    return build(best), True
