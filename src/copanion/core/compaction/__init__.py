"""Two-tier context compaction.

Tiers fire in escalation order once context exceeds the entry
threshold (85 % of max context):

1. ``microcompact`` — one small LLM call per oversized tool result,
    compressing them in place. Loops over the 10 oldest eligible
    results per pass until tokens drop below the exit threshold
    (60 %) or no eligible tool results remain.
2. ``autocompact`` — one LLM call that folds the oldest half of the
    conversation into a single ``[[AGENT_HINT: Compact Boundary]]``
    placeholder carrying a structured digest of user intents, decisions,
    tool usage, and file / URL artefacts. Fires only when microcompact
    could not bring the context below the exit threshold. Re-runs
    accumulate recursively into the same placeholder.

The agent loop calls :func:`apply_compaction` at the top of each
iteration. Nothing fires until the entry threshold is crossed.
"""

from copanion.core.compaction.autocompact import apply_autocompact
from copanion.core.compaction.microcompact import apply_microcompact
from copanion.core.compaction.runner import CompactionReport, apply_compaction

__all__ = [
    "CompactionReport",
    "apply_autocompact",
    "apply_compaction",
    "apply_microcompact",
]
