"""Tests for the Phase 6 framework layer map (``copanion.layers``).

Validates the declarative layer shim:
  * structure (four layers, no symbol owned by two layers),
  * every mapped target actually resolves (guards the map against drift),
  * the lazy accessors (``resolve`` / ``__getattr__`` / ``layer_of`` /
    ``members`` / ``import_layer``) behave,
  * consistency with ``copanion.contracts``: the seam classes are placed in
    the layer their contract belongs to.
"""

import importlib

import pytest

import copanion.layers as layers
from copanion.layers import (
    LAYER_MAP,
    LAYERS,
    import_layer,
    layer_of,
    members,
    resolve,
)


# ── Structure ────────────────────────────────────────────────────────────

def test_layers_are_the_four_expected():
    assert LAYERS == ("platform", "harness", "substrate", "spine")
    assert set(LAYER_MAP) == set(LAYERS)


def test_no_symbol_owned_by_two_layers():
    seen = {}
    for layer, syms in LAYER_MAP.items():
        for s in syms:
            assert s not in seen, f"{s!r} in both {seen.get(s)!r} and {layer!r}"
            seen[s] = layer


def test_importing_layers_has_no_side_effects():
    # The map is pure data; importing the package resolves nothing.
    import sys
    # llm.openai_client is only pulled in when a symbol is resolved, not at
    # ``import copanion.layers`` time. (It may already be imported by another
    # test; this only asserts the map values are strings, i.e. unresolved.)
    for syms in LAYER_MAP.values():
        for target in syms.values():
            assert isinstance(target, str) and target.startswith("copanion.")


# ── Every target resolves (drift guard) ──────────────────────────────────

def test_every_mapped_target_resolves():
    failures = []
    for layer, syms in LAYER_MAP.items():
        for symbol, target in syms.items():
            module_path, _, attr = target.partition(":")
            try:
                module = importlib.import_module(module_path)
            except ModuleNotFoundError as e:
                # Tolerate a genuinely-optional third-party dependency, but a
                # missing *copanion* module is a real breakage.
                missing = (e.name or "")
                if missing.startswith("copanion"):
                    failures.append((layer, symbol, f"missing copanion module: {e}"))
                else:
                    pytest.skip(f"optional dependency missing for {target}: {e}")
                continue
            if attr and not hasattr(module, attr):
                failures.append((layer, symbol, f"missing symbol {attr!r} in {module_path}"))
    assert not failures, f"layer-map targets did not resolve: {failures}"


# ── Accessors ────────────────────────────────────────────────────────────

def test_layer_of_and_members():
    assert layer_of("Agent") == "harness"
    assert layer_of("OpenAIClient") == "substrate"
    assert layer_of("ChannelManager") == "platform"
    assert layer_of("bootstrap_agent") == "spine"
    assert layer_of("does_not_exist") is None
    assert "Agent" in members("harness")
    with pytest.raises(KeyError):
        members("nope")


def test_resolve_returns_the_class():
    from copanion.core.agent import Agent
    from copanion.memory.store import ChromaMemoryStore

    assert resolve("Agent") is Agent
    assert resolve("ChromaMemoryStore") is ChromaMemoryStore
    with pytest.raises(KeyError):
        resolve("not_a_symbol")


def test_pep562_getattr_lazy_import():
    from copanion.contracts.events import Event

    # `from copanion.layers import Event` style access.
    assert layers.Event is Event
    with pytest.raises(AttributeError):
        _ = layers.NoSuchThing


def test_import_layer_best_effort_and_strict():
    # Substrate symbols are all core deps → all resolve.
    resolved = import_layer("substrate")
    assert "OpenAIClient" in resolved and "ChromaMemoryStore" in resolved
    # Strict mode on a clean layer must not raise.
    import_layer("spine", strict=True)


# ── Consistency with the contracts seam ──────────────────────────────────

def test_contract_classes_are_in_expected_layers():
    # Provider contracts → substrate; runtime/loop/budget → harness.
    substrate_syms = set(LAYER_MAP["substrate"])
    harness_syms = set(LAYER_MAP["harness"])
    spine_syms = set(LAYER_MAP["spine"])

    # Layer C providers (these satisfy copanion.contracts.providers protocols).
    for s in ("OpenAIClient", "OpenAIEmbedder", "MemoryManager",
              "ChromaMemoryStore", "BaseTool", "MCPManager"):
        assert s in substrate_syms

    # Layer B harness mechanism.
    for s in ("Agent", "AgentLoop", "ReActLoop", "BoundedConversationLoop",
              "FixedWorkflowLoop", "AgentProfile", "ToolPack", "RunRequest",
              "RunState", "RunRuntime", "LoopServices", "RuntimeGuards",
              "RunLifecycle", "AgentRuntimeGuards", "RunFactory",
              "AgentRunFactory", "AgentRunLifecycle", "CompletionService",
              "AgentCompletionService", "ToolRuntime", "AgentToolRuntime",
              "WorkflowRuntime", "PromptFrame", "SkillRegistry",
              "CompletionController", "TaskBudget"):
        assert s in harness_syms

    # Spine.
    for s in ("bootstrap_agent", "Event", "EventObserver"):
        assert s in spine_syms
