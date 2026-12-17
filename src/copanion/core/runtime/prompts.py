"""Prompt-frame contracts for cache-aware prompt composition."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Union


PromptContent = Union[str, List[Dict[str, Any]]]


@dataclass(frozen=True)
class PromptPolicy:
    """Named prompt policy selected by an agent profile.

    Prompt policies describe the prompt family and cache/dynamic-context rules
    a profile expects. They are intentionally separate from profiles so two
    profiles can share prompt construction while differing in loop strategy or
    tool packs.
    """

    name: str
    compatible_loops: frozenset
    system_prompt_family: str
    prompt_contract: str
    dynamic_hint_policy: str
    memory_injection_policy: str
    tool_instruction_policy: str
    cache_policy: str = "stable_prefix"


@dataclass(frozen=True)
class PromptFrame:
    """A prompt fragment with placement and cache metadata.

    ``placement`` is deliberately stringly-typed for the first extraction PR so
    profiles can introduce new placements without forcing an enum migration.
    Expected initial values: ``stable_prefix``, ``cached_dynamic``, and
    ``trailing_hint``.
    """

    name: str
    content: PromptContent
    placement: str
    cache_scope: str = "none"
    refresh_key: str = ""
    refresh_reason: str = ""
    provider_cache_control: Mapping[str, Any] = field(default_factory=dict)
    metadata: Mapping[str, Any] = field(default_factory=dict)


def provider_cache_frame(
    *,
    name: str,
    content: PromptContent,
    placement: str,
    refresh_key: str = "",
    refresh_reason: str = "",
    provider_cache_control: Optional[Mapping[str, Any]] = None,
    metadata: Optional[Mapping[str, Any]] = None,
) -> PromptFrame:
    """Convenience constructor for cache-eligible prompt frames.

    Prompt composers use this when a fragment should be eligible for provider
    cache metadata. The returned frame still carries placement/cache data in
    Copanion's provider-agnostic shape so model clients can translate it later.
    """

    return PromptFrame(
        name=name,
        content=content,
        placement=placement,
        cache_scope="provider_cache",
        refresh_key=refresh_key,
        refresh_reason=refresh_reason,
        provider_cache_control=provider_cache_control or {},
        metadata=metadata or {},
    )
