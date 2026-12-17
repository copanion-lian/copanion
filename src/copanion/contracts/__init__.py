"""Copanion framework seam contracts.

This package pins the *seams* that previously existed only informally in the
codebase. It introduces **no behavior** — it is a vocabulary of
``typing.Protocol`` interfaces that the existing concrete classes already
satisfy structurally (see ``tests/test_contracts.py``).

The contracts are organized by architectural layer (see
``docs/architecture.md`` → "Framework Layering"):

- **Layer C · Substrate providers** (``providers``): ``ModelProvider``,
  ``EmbeddingProvider``, ``MemoryProvider``, ``ExperienceProvider``,
  ``IdentityProvider``, ``ToolProvider``, ``CapabilityAdapter``.
- **Layer B · Harness runtime** (``runtime``): ``WorkflowRegistry``,
  ``CompletionPolicy``, ``LoopRuntime``, ``BudgetResolver``.
- **Spine · Event contract** (``events``): ``Event``, ``AGENT_EVENT_TYPES``,
  ``EventObserver``.
- **Spine · Observability + Security** (``spine``): ``UsageObserver`` (token/
  cost sink, conformed by ``TokenTracker``) and ``WriteGuard`` (write-permission
  policy, conformed by ``DefaultWriteGuard``).

Why this matters: a stable seam lets us replace a component (memory store,
LLM vendor, channel, agent-loop strategy) without editing the rest of the
framework, and lets an automated harness mutate/test one component at a time.

These protocols are intentionally written to match the *current* public method
names of the implementations, so adopting them is additive — no implementation
edits are required to conform.
"""

from copanion.contracts.events import (
    AGENT_EVENT_TYPES,
    ALL_AGENT_EVENT_TYPES,
    SIDE_CHANNEL_EVENT_TYPES,
    TERMINAL_EVENT_TYPES,
    Event,
    EventObserver,
    is_terminal_event,
)
from copanion.contracts.providers import (
    CapabilityAdapter,
    EmbeddingProvider,
    ExperienceProvider,
    IdentityProvider,
    MemoryProvider,
    MemoryStore,
    ModelProvider,
    ToolProvider,
)
from copanion.contracts.runtime import (
    BudgetResolver,
    CompletionPolicy,
    LoopRuntime,
    WorkflowRegistry,
)
from copanion.contracts.spine import (
    UsageObserver,
    WriteGuard,
)

__all__ = [
    # events / spine
    "Event",
    "EventObserver",
    "AGENT_EVENT_TYPES",
    "SIDE_CHANNEL_EVENT_TYPES",
    "ALL_AGENT_EVENT_TYPES",
    "TERMINAL_EVENT_TYPES",
    "is_terminal_event",
    # substrate providers (Layer C)
    "ModelProvider",
    "EmbeddingProvider",
    "MemoryProvider",
    "MemoryStore",
    "ExperienceProvider",
    "IdentityProvider",
    "ToolProvider",
    "CapabilityAdapter",
    # harness runtime (Layer B)
    "WorkflowRegistry",
    "CompletionPolicy",
    "LoopRuntime",
    "BudgetResolver",
    # spine · observability + security
    "UsageObserver",
    "WriteGuard",
]
