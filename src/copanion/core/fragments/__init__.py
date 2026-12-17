"""Typed, bounded framework-context fragments.

Public surface for producers (attach identifying metadata, bound a body) and
consumers (ask what a message is instead of parsing its text).
"""

from copanion.core.fragments.budget import apply_budget
from copanion.core.fragments.catalog import HINT_PREFIX, HINT_SUFFIX, REGISTRY
from copanion.core.fragments.recognize import (
    fragment_kind_of,
    is_framework_context,
    is_framework_only,
    is_real_user_turn,
    preserve_in_compaction,
    spec_of,
)
from copanion.core.fragments.types import (
    UNBOUNDED,
    FragmentBudget,
    FragmentKind,
    FragmentLifetime,
    FragmentPlacement,
    FragmentSpec,
    TruncationStrategy,
)

__all__ = [
    "HINT_PREFIX",
    "HINT_SUFFIX",
    "REGISTRY",
    "UNBOUNDED",
    "FragmentBudget",
    "FragmentKind",
    "FragmentLifetime",
    "FragmentPlacement",
    "FragmentSpec",
    "TruncationStrategy",
    "apply_budget",
    "fragment_kind_of",
    "is_framework_context",
    "is_framework_only",
    "is_real_user_turn",
    "preserve_in_compaction",
    "spec_of",
]
