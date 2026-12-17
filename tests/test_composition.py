"""Tests for Phase 2 (event observer fan-out) and Phase 3 (composition overrides).

Phase 2 — the spine ``EventObserver`` hook:
  * ``Agent.register_event_observer`` accepts callables and ``on_event`` objects,
  * every event yielded by ``run_events`` is fanned out to observers,
  * a raising observer never breaks the run.

Phase 3 — config-driven composition:
  * ``CompositionOverrides`` is the swap-by-config lever,
  * an injected component is used verbatim (no default factory runs).

These are offline/structural tests — no network, no API keys.
"""

import asyncio

import pytest

from copanion.contracts import EventObserver


# ── Phase 2: event observer fan-out ──────────────────────────────────────

def test_register_event_observer_accepts_callable():
    from copanion.core.agent import Agent

    ag = Agent(llm_client=object(), tools=[])
    seen = []
    ag.register_event_observer(lambda ev: seen.append(ev))
    assert len(ag._event_observers) == 1


def test_register_event_observer_accepts_on_event_object():
    from copanion.core.agent import Agent

    class _Obs:
        def __init__(self):
            self.events = []

        def on_event(self, event):
            self.events.append(event)

    obs = _Obs()
    # The class satisfies the EventObserver protocol.
    assert isinstance(obs, EventObserver)

    ag = Agent(llm_client=object(), tools=[])
    ag.register_event_observer(obs)
    assert len(ag._event_observers) == 1


def test_register_event_observer_ignores_invalid():
    from copanion.core.agent import Agent

    ag = Agent(llm_client=object(), tools=[])
    ag.register_event_observer(None)
    ag.register_event_observer(object())  # no __call__, no on_event
    assert ag._event_observers == []


def test_notify_event_observers_fans_out_and_isolates_failures():
    from copanion.core.agent import Agent

    ag = Agent(llm_client=object(), tools=[])
    good = []

    def _boom(ev):
        raise RuntimeError("observer blew up")

    ag.register_event_observer(_boom)            # must not break anything
    ag.register_event_observer(lambda ev: good.append(ev))

    ev = {"type": "thinking", "content": "hi"}
    ag._notify_event_observers(ev)               # should not raise
    assert good == [ev]


def test_run_events_fans_out_to_observers(monkeypatch):
    """run_events forwards every event to observers and still yields them."""
    from copanion.core.agent import Agent

    ag = Agent(llm_client=object(), tools=[])

    fake_events = [
        {"type": "start", "task": "t"},
        {"type": "thinking", "content": "x"},
        {"type": "final_result", "content": "done"},
    ]

    async def _fake_loop_run_events(task, context=None, *, images=None):
        for ev in fake_events:
            yield ev

    # Patch the underlying loop so we don't need a real LLM.
    monkeypatch.setattr(ag._agent_loop, "run_events", _fake_loop_run_events)

    seen = []
    ag.register_event_observer(lambda ev: seen.append(ev["type"]))

    async def _drive():
        out = []
        async for ev in ag.run_events("t"):
            out.append(ev["type"])
        return out

    yielded = asyncio.run(_drive())
    assert yielded == ["start", "thinking", "final_result"]
    assert seen == ["start", "thinking", "final_result"]  # observer saw them all


# ── Phase 3: composition overrides ───────────────────────────────────────

def test_composition_overrides_defaults_are_empty():
    from copanion.core.bootstrap import CompositionOverrides

    ov = CompositionOverrides()
    assert ov.llm_client is None
    assert ov.memory_manager is None
    assert ov.tools is None
    assert ov.skill_executor is None
    assert ov.event_observers == []


def test_composition_overrides_is_constructible_with_fakes():
    from copanion.core.bootstrap import CompositionOverrides

    class _FakeMemory:
        pass

    obs_calls = []
    ov = CompositionOverrides(
        memory_manager=_FakeMemory(),
        tools=[],
        event_observers=[lambda ev: obs_calls.append(ev)],
    )
    assert isinstance(ov.memory_manager, _FakeMemory)
    assert ov.tools == []
    assert len(ov.event_observers) == 1


def test_bootstrap_agent_accepts_overrides_param():
    """The overrides parameter exists and is keyword-injectable (signature check)."""
    import inspect

    from copanion.core.bootstrap import bootstrap_agent

    sig = inspect.signature(bootstrap_agent)
    assert "overrides" in sig.parameters
    # Backward-compatible: it has a default so existing callers are unaffected.
    assert sig.parameters["overrides"].default is None


# ── Phase 2: channels consume run_events ─────────────────────────────────

class _FakeAgent:
    """Minimal agent exposing the run_events contract for channel tests."""

    def __init__(self, events):
        self._events = events
        self.context = None
        self.calls = []

    async def run_events(self, task, context=None, *, images=None):
        self.calls.append(task)
        for ev in self._events:
            yield ev

    # run() must NOT be used by the channel path anymore.
    async def run(self, task, context=None):  # pragma: no cover
        raise AssertionError("ChannelManager must consume run_events(), not run()")


def _channel_manager(agent):
    from copanion.channels.manager import ChannelManager
    from copanion.utils.config import get_settings

    return ChannelManager(agent=agent, settings=get_settings())


def test_channel_run_agent_events_returns_final_result():
    agent = _FakeAgent([
        {"type": "start", "task": "hi"},
        {"type": "thinking", "content": "..."},
        {"type": "final_result", "content": "the answer"},
    ])
    mgr = _channel_manager(agent)
    result = asyncio.run(mgr._run_agent_events(task="hi", context=None))
    assert result == "the answer"
    assert agent.calls == ["hi"]


def test_channel_run_agent_events_returns_aborted_message():
    agent = _FakeAgent([
        {"type": "start", "task": "hi"},
        {"type": "aborted", "message": "stopped by user"},
    ])
    mgr = _channel_manager(agent)
    result = asyncio.run(mgr._run_agent_events(task="hi", context=None))
    assert result == "stopped by user"


def test_channel_run_agent_events_raises_on_error():
    agent = _FakeAgent([
        {"type": "start", "task": "hi"},
        {"type": "error", "message": "boom"},
    ])
    mgr = _channel_manager(agent)
    with pytest.raises(RuntimeError, match="boom"):
        asyncio.run(mgr._run_agent_events(task="hi", context=None))


# ── Phase 3: bootstrap_agent override path (end-to-end, offline) ─────────

class _StubModel:
    """A deliberately minimal model provider — no token-limit attributes.

    Exercises the override path that must NOT crash on the log line in
    ``initialize_agent`` (regression guard for the defensive logging fix).
    """

    model = "stub-model"

    async def call(self, *args, **kwargs):  # pragma: no cover - never invoked here
        return {"content": "", "tool_calls": None, "usage": {}}


def _offline_settings(tmp_path):
    from copanion.utils.config import get_settings

    settings = get_settings()
    settings.file_base_path = str(tmp_path)
    settings.resolve_paths()
    # Disable every subsystem that would touch the network or a real model.
    settings.memory_enabled = False
    settings.scheduler_enabled = False
    settings.experience_enabled = False
    settings.mcp_enabled = False
    return settings


def test_bootstrap_with_overrides_is_offline_and_swaps_components(tmp_path, monkeypatch):
    """End-to-end: inject a stub model + fake tools; assert no default init runs.

    This is the swap-by-config smoke test from the refactor spec's
    definition-of-done: replace components with zero edits to the harness.
    """
    from copanion.core import bootstrap as bootstrap_mod
    from copanion.core.bootstrap import CompositionOverrides, bootstrap_agent

    # If the default tool factory or LLM init runs, fail loudly.
    def _boom_tools(*a, **k):
        raise AssertionError("initialize_tools must be skipped when tools overridden")

    async def _boom_llm(*a, **k):
        raise AssertionError("initialize_llm_client must be skipped when llm overridden")

    monkeypatch.setattr(bootstrap_mod, "initialize_tools", _boom_tools)
    monkeypatch.setattr(bootstrap_mod, "initialize_llm_client", _boom_llm)

    settings = _offline_settings(tmp_path)
    stub_model = _StubModel()
    observed = []

    overrides = CompositionOverrides(
        llm_client=stub_model,
        tools=[],
        event_observers=[lambda ev: observed.append(ev.get("type"))],
    )

    comps = asyncio.run(
        bootstrap_agent(settings=settings, overrides=overrides, validate_llm=True)
    )

    # The injected provider is retained as the composition-root accounting
    # proxy's delegate, shared by every bootstrapped model consumer.
    from copanion.core.model_usage import AccountedModelClient

    assert comps.agent is not None
    assert isinstance(comps.llm_client, AccountedModelClient)
    assert comps.llm_client.delegate is stub_model
    assert comps.agent.llm_client is comps.llm_client
    assert comps.tools == []
    # The observer was registered on the agent.
    assert len(comps.agent._event_observers) == 1
    # validate_llm=True must NOT have called validate_config on the stub
    # (the override path skips validation) — proven by the bootstrap
    # succeeding even though _StubModel has no validate_config.


# ── Phase 4: MemoryManager store/embedder injection ──────────────────────

class _FakeStore:
    """In-memory MemoryStore — implements exactly the manager's seam.

    Mirrors the ``copanion.contracts.MemoryStore`` protocol: the methods
    ``MemoryManager`` actually invokes. Records calls so tests can assert the
    manager really drives the injected backend.
    """

    def __init__(self):
        self.added = []
        self.cleared = False

    async def add(self, memory, embedding):
        self.added.append((memory, embedding))
        return "id"

    async def query(self, query_embedding, *a, **k):
        return []

    async def update(self, *a, **k):
        return True

    async def clear(self, memory_type=None):
        self.cleared = True

    async def get_all(self, *a, **k):
        return []

    def get_stats(self):
        return {"collections": {}}


class _FakeEmbedder:
    """EmbeddingProvider with NO clear_cache — proves clear_all guards it."""

    def __init__(self):
        self.embed_calls = 0

    async def embed(self, text):
        self.embed_calls += 1
        return [0.0, 0.0, 0.0]

    async def embed_batch(self, texts):
        return [[0.0, 0.0, 0.0] for _ in texts]


def test_memory_manager_accepts_injected_store_and_embedder():
    """MemoryManager uses injected store/embedder verbatim — no ChromaDB built.

    If the default ChromaMemoryStore were constructed it would create a
    persistent client on disk; injecting a fake proves the seam works and
    keeps this test fully offline.
    """
    from copanion.contracts import EmbeddingProvider, MemoryStore
    from copanion.memory.manager import MemoryManager

    store = _FakeStore()
    embedder = _FakeEmbedder()
    # Sanity: the fakes satisfy the protocols.
    assert isinstance(store, MemoryStore)
    assert isinstance(embedder, EmbeddingProvider)

    mgr = MemoryManager(
        llm_client=None,            # disables reflection (no network)
        store=store,
        embedder=embedder,
    )
    assert mgr.store is store
    assert mgr.embedder is embedder


def test_memory_manager_actually_drives_injected_backend():
    """Exercise the manager against the fakes — guards against protocol gaps.

    The wiring-only test above would pass even if the manager called a store
    method the protocol omits. This test runs real manager paths
    (``retrieve`` → embed+query, ``clear_all`` → clear + clear_cache guard)
    so a missing protocol method (e.g. ``get_stats``) or an ungarded
    ``clear_cache`` would fail here.
    """
    from copanion.memory.manager import MemoryManager
    from copanion.memory.types import MemoryType

    store = _FakeStore()
    embedder = _FakeEmbedder()
    mgr = MemoryManager(llm_client=None, store=store, embedder=embedder)

    # retrieve() must call embedder.embed then store.query and return [].
    out = asyncio.run(mgr.retrieve("a query", memory_type=MemoryType.SEMANTIC))
    assert out == []
    assert embedder.embed_calls == 1

    # clear_all() must call store.clear and must NOT crash even though the
    # injected embedder has no clear_cache method (defensive guard).
    asyncio.run(mgr.clear_all())
    assert store.cleared is True

    # get_stats() must call the (sync) store.get_stats — guards the protocol
    # method that the initial draft omitted.
    stats = asyncio.run(mgr.get_stats())
    assert stats.total_episodic == 0


def test_memory_manager_still_conforms_to_memory_provider():
    from copanion.contracts import MemoryProvider
    from copanion.memory.manager import MemoryManager

    assert issubclass(MemoryManager, MemoryProvider)


# ── Tool override is an EXACT set even when MCP is enabled (diagnose #4) ──

def test_tools_override_is_exact_set_and_skips_mcp(tmp_path, monkeypatch):
    """An explicit tools override disables MCP augmentation so the resulting
    tool set is exactly what the caller passed — even with mcp_enabled=True."""
    from copanion.core import bootstrap as bootstrap_mod
    from copanion.core.bootstrap import CompositionOverrides, bootstrap_agent

    settings = _offline_settings(tmp_path)
    settings.mcp_enabled = True  # MCP turned on at the settings level.

    async def _boom_mcp(*a, **k):
        raise AssertionError(
            "initialize_mcp must be skipped when tools are overridden"
        )

    monkeypatch.setattr(bootstrap_mod, "initialize_mcp", _boom_mcp)

    overrides = CompositionOverrides(llm_client=_StubModel(), tools=[])
    comps = asyncio.run(bootstrap_agent(settings=settings, overrides=overrides))

    # Exactly the injected set (empty); MCP neither ran nor appended tools.
    assert comps.tools == []
    assert comps.mcp_manager is None


# ── Injected memory provider lacking .embedder (diagnose #5) ─────────────

class _MemoryProviderNoEmbedder:
    """A memory provider that satisfies the consumer seam but exposes no
    concrete ``embedder`` attribute (unlike the default ``MemoryManager``)."""

    def __init__(self):
        self._experience_store = None
        self._experience_similarity_threshold = 0.0


def test_injected_memory_without_embedder_does_not_disable_experience(
    tmp_path, monkeypatch
):
    """Experience init must fall back to a fresh embedder (not crash and get
    silently disabled) when the injected memory provider has no ``embedder``."""
    from copanion.core.bootstrap import CompositionOverrides, bootstrap_agent

    settings = _offline_settings(tmp_path)
    settings.experience_enabled = True
    settings.experience_auto_extract = False  # don't run the updater

    created = {}

    class _FakeSyncReport:
        added = updated = removed = []

    class _FakeExperienceStore:
        def __init__(self, *, experience_dir, chroma_persist_dir, embedder):
            created["embedder"] = embedder

        async def sync_from_disk(self):
            return _FakeSyncReport()

        def count(self):
            return 0

    class _FakeOpenAIEmbedder:
        def __init__(self, *a, **k):
            created["fallback_built"] = True

    class _FakeUpdater:
        def __init__(self, *a, **k):
            pass

    # Local ``from X import Y`` inside bootstrap resolves Y from module X at
    # call time, so patch at the source modules.
    monkeypatch.setattr(
        "copanion.memory.experience.store.ExperienceStore", _FakeExperienceStore
    )
    monkeypatch.setattr(
        "copanion.memory.embedder.OpenAIEmbedder", _FakeOpenAIEmbedder
    )
    monkeypatch.setattr(
        "copanion.memory.experience.updater.ExperienceUpdateSubagent", _FakeUpdater
    )

    overrides = CompositionOverrides(
        llm_client=_StubModel(),
        memory_manager=_MemoryProviderNoEmbedder(),
        tools=[],
    )
    comps = asyncio.run(bootstrap_agent(settings=settings, overrides=overrides))

    # Experience was initialized (not silently disabled) using the fallback
    # embedder built because the injected provider had no ``.embedder``.
    assert comps.experience_store is not None
    assert created.get("fallback_built") is True


# ── Event observers are read-only (diagnose #6) ──────────────────────────

def test_event_observer_cannot_mutate_yielded_event():
    """A buggy observer that mutates its event must not corrupt the event the
    caller subsequently receives — observers get a shallow copy."""
    from copanion.core.agent import Agent

    ag = Agent(llm_client=_StubModel(), tools=[])

    def _mutating_observer(ev):
        ev["type"] = "TAMPERED"
        ev["injected"] = True

    ag.register_event_observer(_mutating_observer)

    original = {"type": "start", "task": "hi"}
    ag._notify_event_observers(original)

    # The caller's event object is untouched.
    assert original["type"] == "start"
    assert "injected" not in original



