"""Phase 6 — framework layer map (logical reorg behind an import shim).

The codebase keeps its existing physical package layout (`core/`, `llm/`,
`memory/`, `tools/`, `channels/`, …). Physically moving ~30 directories to
mirror the architecture layers is high-churn, high-risk, and changes no
behavior — the refactor spec explicitly says to do it *behind import shims, or
skip it*. This module is that shim: a **declarative, lazily-resolved map** from
each layer to its concrete components, so the three-layer + spine structure is
*navigable and importable* without relocating a single file.

Layers (see ``docs/architecture.md`` → "Framework Layering"):

- **platform** (A) — surfaces, channels, sessions, scheduler: *where/when/who*.
- **harness**  (B) — the agent loop, prompts, tool runtime, skills, planning,
  budget, completion: *how it thinks & acts*.
- **substrate** (C) — model gateway, memory store, tool backends, MCP:
  *what it runs on*. (Provider classification follows ``copanion.contracts`` —
  e.g. ``MemoryManager`` is a ``MemoryProvider``, hence substrate.)
- **spine** (⟂) — composition root, observability, event contract, security:
  cross-cutting, owned by none.

Usage::

    from copanion.layers import OpenAIClient          # lazy import by name
    from copanion.layers import resolve, import_layer, layer_of, members

    resolve("MemoryStore")          # -> copanion.memory.store.ChromaMemoryStore
    layer_of("Agent")               # -> "harness"
    members("substrate")            # -> {symbol: "module:symbol", ...}
    import_layer("substrate")       # -> {symbol: <class>, ...}  (best-effort)

Nothing is imported at module load — the map is pure data, so importing
``copanion.layers`` has zero side effects and never pulls in optional
third-party dependencies until a symbol is actually resolved.
"""

from __future__ import annotations

import importlib
from typing import Any, Dict, Optional

# ── The layer map: layer -> {public symbol: "module[:symbol]"} ───────────
# Values are import targets. ``"pkg.mod:Name"`` resolves to that attribute;
# ``"pkg.mod"`` resolves to the module itself (used for surface modules that
# expose functions rather than one canonical class).
LAYER_MAP: Dict[str, Dict[str, str]] = {
    # A · Platform Infrastructure — where / when / who
    "platform": {
        "cli_main": "copanion.cli.entry:main",
        "acp_routes": "copanion.api.acp_routes",
        "api_server": "copanion.api.server",
        "BaseChannel": "copanion.channels.base:BaseChannel",
        "ChannelManager": "copanion.channels.manager:ChannelManager",
        "AccessController": "copanion.channels.access:AccessController",
        "session_runtime": "copanion.core.session_runtime",
        "WorkspaceResolution": "copanion.core.workspace_resolver:WorkspaceResolution",
        "SchedulerManager": "copanion.scheduler.manager:SchedulerManager",
    },
    # B · Agent Harness — how it thinks & acts
    "harness": {
        "Agent": "copanion.core.agent:Agent",
        "AgentLoop": "copanion.core.agent_loop:AgentLoop",
        "LoopStrategy": "copanion.core.agent_loop:LoopStrategy",
        "ReActLoop": "copanion.core.agent_loop:ReActLoop",
        "BoundedConversationLoop": "copanion.core.agent_loop:BoundedConversationLoop",
        "FixedWorkflowLoop": "copanion.core.agent_loop:FixedWorkflowLoop",
        "AgentProfile": "copanion.core.runtime:AgentProfile",
        "ToolPack": "copanion.core.runtime:ToolPack",
        "RunRequest": "copanion.core.runtime:RunRequest",
        "RunState": "copanion.core.runtime:RunState",
        "RunRuntime": "copanion.core.runtime:RunRuntime",
        "LoopServices": "copanion.core.runtime:LoopServices",
        "RuntimeGuards": "copanion.core.runtime:RuntimeGuards",
        "AgentRuntimeGuards": "copanion.core.runtime:AgentRuntimeGuards",
        "RunFactory": "copanion.core.runtime:RunFactory",
        "AgentRunFactory": "copanion.core.runtime:AgentRunFactory",
        "RunLifecycle": "copanion.core.runtime:RunLifecycle",
        "AgentRunLifecycle": "copanion.core.runtime:AgentRunLifecycle",
        "CompletionService": "copanion.core.runtime:CompletionService",
        "AgentCompletionService": "copanion.core.runtime:AgentCompletionService",
        "ToolRuntime": "copanion.core.runtime:ToolRuntime",
        "AgentToolRuntime": "copanion.core.runtime:AgentToolRuntime",
        "WorkflowRuntime": "copanion.core.runtime:WorkflowRuntime",
        "PromptFrame": "copanion.core.runtime:PromptFrame",
        "PromptComposer": "copanion.core.prompt_composer:PromptComposer",
        "PlanningMixin": "copanion.core.agent_planning_mixin:PlanningMixin",
        "PromptMixin": "copanion.core.agent_prompt_mixin:PromptMixin",
        "ToolRunner": "copanion.core.tool_runner:ToolRunner",
        "SkillRegistry": "copanion.skills.registry:SkillRegistry",
        "SkillExecutor": "copanion.skills.executor:SkillExecutor",
        "SkillLoader": "copanion.skills.loader:SkillLoader",
        "TaskPlan": "copanion.core.plan:TaskPlan",
        "BudgetPolicy": "copanion.core.budget_policy:BudgetPolicy",
        "TaskBudget": "copanion.core.budget:TaskBudget",
        "CompletionController": "copanion.core.completion.controller:CompletionController",
    },
    # C · Substrate — what it runs on (provider classification per contracts)
    "substrate": {
        "OpenAIClient": "copanion.llm.openai_client:OpenAIClient",
        "LLMClient": "copanion.llm.base:LLMClient",
        "OpenAIEmbedder": "copanion.memory.embedder:OpenAIEmbedder",
        "MemoryManager": "copanion.memory.manager:MemoryManager",
        "ChromaMemoryStore": "copanion.memory.store:ChromaMemoryStore",
        "BaseTool": "copanion.tools.base:BaseTool",
        "MCPManager": "copanion.mcp.manager:MCPManager",
        "MCPProxyTool": "copanion.mcp.proxy_tool:MCPProxyTool",
    },
    # ⟂ Spine — cross-cutting: composition, observability, events, security
    "spine": {
        "bootstrap_agent": "copanion.core.bootstrap:bootstrap_agent",
        "CompositionOverrides": "copanion.core.bootstrap:CompositionOverrides",
        "AgentComponents": "copanion.core.bootstrap:AgentComponents",
        "Event": "copanion.contracts.events:Event",
        "EventObserver": "copanion.contracts.events:EventObserver",
        "AGENT_EVENT_TYPES": "copanion.contracts.events:AGENT_EVENT_TYPES",
        "TokenTracker": "copanion.utils.token_tracker:TokenTracker",
        "setup_logging": "copanion.utils.logger:setup_logging",
        "WritePolicy": "copanion.core.write_permission:WritePolicy",
    },
}

#: The four logical layers, in dependency order (A → B → C, spine ⟂ all).
LAYERS = tuple(LAYER_MAP.keys())


def members(layer: str) -> Dict[str, str]:
    """Return a copy of the ``{symbol: target}`` map for *layer*."""
    if layer not in LAYER_MAP:
        raise KeyError(f"unknown layer {layer!r}; expected one of {LAYERS}")
    return dict(LAYER_MAP[layer])


def layer_of(symbol: str) -> Optional[str]:
    """Return the layer that owns *symbol*, or ``None`` if unmapped."""
    for layer, syms in LAYER_MAP.items():
        if symbol in syms:
            return layer
    return None


def _resolve_target(target: str) -> Any:
    """Import a ``"module"`` or ``"module:symbol"`` target lazily."""
    module_path, _, symbol = target.partition(":")
    module = importlib.import_module(module_path)
    return getattr(module, symbol) if symbol else module


def resolve(symbol: str) -> Any:
    """Lazily import and return the component registered as *symbol*.

    Searches all layers. Raises ``KeyError`` if the symbol is not mapped.
    """
    for syms in LAYER_MAP.values():
        target = syms.get(symbol)
        if target is not None:
            return _resolve_target(target)
    raise KeyError(f"unknown layer symbol {symbol!r}")


def import_layer(layer: str, *, strict: bool = False) -> Dict[str, Any]:
    """Eagerly resolve every symbol in *layer*.

    Best-effort by default: a symbol whose module needs an uninstalled optional
    dependency is skipped. Pass ``strict=True`` to surface import errors.
    """
    out: Dict[str, Any] = {}
    for symbol, target in LAYER_MAP[layer].items():
        try:
            out[symbol] = _resolve_target(target)
        except Exception:
            if strict:
                raise
    return out


def __getattr__(name: str) -> Any:
    """PEP 562 lazy attribute access: ``from copanion.layers import Agent``."""
    if layer_of(name) is not None:
        return resolve(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list:
    base = ["LAYER_MAP", "LAYERS", "members", "layer_of", "resolve", "import_layer"]
    for syms in LAYER_MAP.values():
        base.extend(syms.keys())
    return sorted(base)
