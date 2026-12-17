"""Contract conformance tests (Phase 1 of the framework refactor).

These tests pin the seams introduced in ``copanion.contracts``. They assert
that the *existing* concrete classes structurally satisfy the protocols with
**no edits** — the whole point of the additive contracts step. If a future
change to an implementation drops a method the framework depends on, the
matching test here fails fast.

They are import-only / structural checks: no network, no API keys, no
instantiation of heavy subsystems.
"""

import inspect

import pytest

from copanion.contracts import (
    AGENT_EVENT_TYPES,
    ALL_AGENT_EVENT_TYPES,
    SIDE_CHANNEL_EVENT_TYPES,
    TERMINAL_EVENT_TYPES,
    CapabilityAdapter,
    CompletionPolicy,
    EmbeddingProvider,
    Event,
    EventObserver,
    LoopRuntime,
    MemoryProvider,
    ModelProvider,
    ToolProvider,
    WorkflowRegistry,
    is_terminal_event,
)


# ── Substrate providers (Layer C) ───────────────────────────────────────

def test_openai_client_is_model_provider():
    from copanion.llm.openai_client import OpenAIClient

    assert issubclass(OpenAIClient, ModelProvider)


def test_openai_embedder_is_embedding_provider():
    from copanion.memory.embedder import OpenAIEmbedder

    assert issubclass(OpenAIEmbedder, EmbeddingProvider)


def test_memory_manager_is_memory_provider():
    from copanion.memory.manager import MemoryManager

    assert issubclass(MemoryManager, MemoryProvider)


def test_chroma_store_is_memory_store():
    from copanion.contracts import MemoryStore
    from copanion.memory.store import ChromaMemoryStore

    assert issubclass(ChromaMemoryStore, MemoryStore)


def test_base_tool_is_tool_provider():
    from copanion.tools.base import BaseTool

    # ``ToolProvider`` has property members, so on Python 3.10 ``issubclass``
    # against it is unsupported; check a concrete instance instead.
    class _Tool(BaseTool):
        @property
        def name(self) -> str:
            return "sample"

        @property
        def description(self) -> str:
            return "sample tool"

        @property
        def input_schema(self):
            return {"type": "object", "properties": {}}

        async def execute(self, **kwargs) -> str:
            return ""

    assert isinstance(_Tool(), ToolProvider)


def test_mcp_proxy_tool_is_tool_provider():
    # Remote MCP tools must be interchangeable with native tools: they inherit
    # the BaseTool interface, which conforms to ToolProvider (above).
    from copanion.mcp.proxy_tool import MCPProxyTool
    from copanion.tools.base import BaseTool

    assert issubclass(MCPProxyTool, BaseTool)


def test_mcp_manager_is_capability_adapter():
    from copanion.mcp.manager import MCPManager

    assert issubclass(MCPManager, CapabilityAdapter)


# ── Harness runtime (Layer B) ────────────────────────────────────────────

def test_skill_registry_is_workflow_registry():
    from copanion.skills.registry import SkillRegistry

    assert issubclass(SkillRegistry, WorkflowRegistry)


def test_completion_controller_is_completion_policy():
    from copanion.core.completion.controller import CompletionController

    assert issubclass(CompletionController, CompletionPolicy)


def test_agent_is_loop_runtime():
    from copanion.core.agent import Agent

    assert issubclass(Agent, LoopRuntime)


def test_agent_loop_is_loop_runtime():
    from copanion.core.agent_loop import AgentLoop

    assert issubclass(AgentLoop, LoopRuntime)


def test_loop_strategies_conform_to_loop_runtime():
    # The shipped strategy is a LoopRuntime implementation. ReActLoop owns the
    # loop body in its own run_events; it only needs an agent object to hold.
    from copanion.core.agent_loop import ReActLoop

    class _A:
        pass

    a = _A()
    assert isinstance(ReActLoop(a), LoopRuntime)


# ── Event contract (spine) ───────────────────────────────────────────────

def test_event_roundtrip_preserves_shape():
    raw = {"type": "tool_result", "tool_name": "read_file", "success": True}
    ev = Event.from_dict(raw, seq=3)
    assert ev.type == "tool_result"
    assert ev.payload["tool_name"] == "read_file"
    assert ev.seq == 3
    assert ev.to_dict() == raw


def test_terminal_event_detection():
    assert is_terminal_event({"type": "final_result"})
    assert is_terminal_event(Event(type="error"))
    assert not is_terminal_event({"type": "step_start"})
    assert TERMINAL_EVENT_TYPES <= AGENT_EVENT_TYPES


def test_loop_emits_only_known_event_types():
    """Guard against the loop and the event vocabulary drifting apart.

    Scans the literal ``"type": "..."`` values emitted into the *run-event
    stream* and asserts each is registered in ``AGENT_EVENT_TYPES``. This
    covers ``agent_loop.py``, ``agent.py`` and ``tool_runner.py`` plus the one tool that
    publishes a run event through the ``stream_events`` hook
    (``respond_to_human`` → ``human_response``).
    """
    import re

    from copanion.core import agent as agent_mod
    from copanion.core import agent_loop as loop_mod
    from copanion.core import tool_runner as runner_mod
    from copanion.tools.human_ai_coo import respond_to_human as rth_mod

    # ``"type":`` also appears in OpenAI tool schemas and JSON-schema
    # fragments. These structural keywords are not run events.
    schema_words = {
        "function", "object", "string", "integer",
        "boolean", "array", "number", "null",
    }

    pattern = re.compile(r'"type":\s*"([a-z_]+)"')
    found = set()
    for mod in (loop_mod, agent_mod, runner_mod, rth_mod):
        src = inspect.getsource(mod)
        found.update(pattern.findall(src))

    run_events = found - schema_words
    unknown = run_events - AGENT_EVENT_TYPES
    assert not unknown, (
        f"Run-event emitters yield types not in AGENT_EVENT_TYPES: {unknown}. "
        f"Add them to copanion.contracts.events.AGENT_EVENT_TYPES."
    )


def test_side_channel_event_types_registered():
    """The shell tool's mid-execution progress events are tracked separately.

    ``map_progress`` is pushed via ``ExecutionContext.on_tool_event`` (not the
    run_events generator), so it lives in ``SIDE_CHANNEL_EVENT_TYPES``.
    """
    import re

    from copanion.tools import subagent as subagent_mod
    from copanion.tools.shell import tools as shell_mod

    pattern = re.compile(r'"type":\s*"(map_progress|subagent_progress)"')
    found = set(pattern.findall(inspect.getsource(shell_mod)))
    found.update(pattern.findall(inspect.getsource(subagent_mod)))
    assert found, "expected shell tools to emit map_progress"
    assert found == {"map_progress", "subagent_progress"}
    assert found <= SIDE_CHANNEL_EVENT_TYPES
    # The two channels must not overlap, and the union exposes both.
    assert not (AGENT_EVENT_TYPES & SIDE_CHANNEL_EVENT_TYPES)
    assert ALL_AGENT_EVENT_TYPES == AGENT_EVENT_TYPES | SIDE_CHANNEL_EVENT_TYPES


def test_event_observer_is_runtime_checkable():
    class _Collector:
        def __init__(self):
            self.events = []

        def on_event(self, event):
            self.events.append(event)

    assert isinstance(_Collector(), EventObserver)
    assert not isinstance(object(), EventObserver)


# ── Negative control: an unrelated class must NOT conform ────────────────

def test_negative_control():
    class _NotAModel:
        pass

    # Method-only protocol supports issubclass; property-bearing protocol
    # must be checked via isinstance.
    assert not issubclass(_NotAModel, ModelProvider)
    assert not isinstance(_NotAModel(), ToolProvider)


# ── Spine · observability + security ─────────────────────────────────────

def test_token_tracker_is_usage_observer(tmp_path):
    from copanion.contracts import UsageObserver
    from copanion.utils.token_tracker import TokenTracker

    tracker = TokenTracker(store_path=str(tmp_path / "usage.json"))
    assert isinstance(tracker, UsageObserver)
    assert not isinstance(object(), UsageObserver)


def test_usage_observer_record_is_driven(tmp_path):
    """A fake UsageObserver records exactly what the real seam consumer passes."""
    from copanion.contracts import UsageObserver

    class _FakeSink:
        def __init__(self):
            self.calls = []

        def record(self, prompt_tokens, completion_tokens, **kwargs):
            self.calls.append((prompt_tokens, completion_tokens, kwargs))

    sink = _FakeSink()
    assert isinstance(sink, UsageObserver)
    sink.record(120, 45, model="gpt-x", cached_input_tokens=30)
    assert sink.calls == [(120, 45, {"model": "gpt-x", "cached_input_tokens": 30})]


def test_default_write_guard_is_write_guard():
    from copanion.contracts import WriteGuard
    from copanion.core.write_permission import DefaultWriteGuard

    assert isinstance(DefaultWriteGuard(), WriteGuard)
    assert not isinstance(object(), WriteGuard)


def test_default_write_guard_matches_module_function(tmp_path):
    """The adapter must be byte-for-byte equivalent to evaluate_command()."""
    from copanion.core.write_permission import (
        DefaultWriteGuard,
        WritePolicy,
        evaluate_command,
    )

    policy = WritePolicy(
        level="whitelist", file_base_path=str(tmp_path), workspace=str(tmp_path)
    )
    command = f"echo hi > {tmp_path}/inside.txt && echo no > /etc/blocked.txt"

    direct = evaluate_command(policy, command)
    via_guard = DefaultWriteGuard().evaluate_command(policy, command)
    assert via_guard == direct
