"""Offline checks for restart-safe, session-isolated conversation resume."""

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from copanion.core.context import Context, Message, MessageRole
from copanion.core.context_store import ContextSnapshotStore


def test_effective_history_roundtrip_preserves_compaction_and_metadata(tmp_path):
    context = Context()
    context.add_message(MessageRole.USER, "original long request")
    context.add_message(MessageRole.ASSISTANT, "original long answer")
    context.conversation_history = [Message(
        MessageRole.USER, "compressed summary", metadata={"compacted": True},
    )]
    context.add_message(MessageRole.ASSISTANT, "", metadata={
        "tool_calls": [{"id": "call1", "name": "read_file", "input": {"path": "a.md"}}],
        "reasoning_details": [{"encrypted_content": "opaque-provider-replay"}],
    })
    context.add_message(MessageRole.TOOL, "contents", metadata={"tool_call_id": "call1"})
    context.set_environment_state("active_workspace", "/original/workspace")
    context.set_memory("fact", "important")
    context.update_state(current_task="previous task", is_running=True)
    context.record_server_token_usage(input_tokens=123, local_tokens=100)
    store = ContextSnapshotStore(tmp_path, "A")
    store.save(context)
    loaded = store.load()
    assert loaded.get_conversation_history() == context.get_conversation_history()
    assert loaded.interaction_history == context.interaction_history
    assert loaded.environment_state == context.environment_state
    assert loaded.long_term_memory == context.long_term_memory
    assert loaded.active_context_tokens(110) == 133
    assert not loaded.state.is_running
    raw = store.path.read_text()
    assert "original long request" not in json.loads(raw)["context"]["conversation_history"][0]["content"]
    assert "_full_history" not in raw


def test_unfinished_tools_are_closed_without_reexecution(tmp_path):
    context = Context()
    context.add_message(MessageRole.ASSISTANT, "", metadata={"tool_calls": [
        {"id": "done", "name": "read_file", "input": {}},
        {"id": "unknown", "name": "execute_command", "input": {}},
    ]})
    context.add_message(MessageRole.TOOL, "real result", metadata={"tool_call_id": "done"})
    context.add_message(MessageRole.USER, "follow-up received during tool execution")
    store = ContextSnapshotStore(tmp_path, "A")
    store.save(context)
    loaded = store.load()
    messages = loaded.conversation_history
    assert [m.role for m in messages] == [
        MessageRole.ASSISTANT, MessageRole.TOOL, MessageRole.TOOL, MessageRole.USER,
    ]
    assert messages[1].content == "real result"
    assert messages[2].metadata["tool_call_id"] == "unknown"
    assert "unknown" in messages[2].content
    assert not loaded._pending_tool_call_ids
    loaded.add_message(MessageRole.USER, "new question")
    assert loaded.conversation_history[-1].content == "new question"


def test_corrupt_snapshot_falls_back_and_wrong_session_is_rejected(tmp_path):
    store = ContextSnapshotStore(tmp_path, "A")
    context = Context()
    context.add_message(MessageRole.USER, "first")
    store.save(context)
    context.add_message(MessageRole.ASSISTANT, "second")
    store.save(context)
    store.path.write_text("{broken")
    loaded = ContextSnapshotStore(tmp_path, "A").load()
    assert [m.content for m in loaded.conversation_history] == ["first"]
    # A snapshot copied into another session must not leak its conversation.
    other = ContextSnapshotStore(tmp_path, "B")
    other.path.parent.mkdir(parents=True)
    other.path.write_bytes(store.backup.read_bytes())
    assert other.load() is None


def test_serialization_or_atomic_write_failure_preserves_latest(tmp_path, monkeypatch):
    store = ContextSnapshotStore(tmp_path, "A")
    context = Context()
    context.add_message(MessageRole.USER, "first")
    store.save(context)
    old = store.path.read_bytes()
    context.state.metadata["unsupported"] = object()
    with pytest.raises(TypeError):
        store.save(context)
    assert store.path.read_bytes() == old
    context.state.metadata.clear()
    context.add_message(MessageRole.USER, "second")
    import copanion.core.context_store as module
    def fail_replace(*args):
        raise OSError("disk error")
    monkeypatch.setattr(module.os, "replace", fail_replace)
    with pytest.raises(OSError):
        store.save(context)
    assert store.path.read_bytes() == old
    assert not list(store.root.glob(".context*.json.*"))


def test_inline_media_is_deduplicated_and_restored(tmp_path):
    context = Context()
    image = "data:image/png;base64," + "A" * 10000
    content = [{"type": "image_url", "image_url": {"url": image, "detail": "high"}}]
    context.add_message(MessageRole.USER, content)
    context.add_message(MessageRole.USER, content)
    store = ContextSnapshotStore(tmp_path, "A")
    store.save(context)
    assert image not in store.path.read_text()
    assert len(list(store.media.iterdir())) == 1
    loaded = store.load()
    assert loaded.conversation_history[0].content == content
    # A damaged media sidecar must not silently change what the model sees.
    next(store.media.iterdir()).write_text("broken")
    assert ContextSnapshotStore(tmp_path, "A").load() is None


def test_clearing_context_removes_inline_media_and_backup(tmp_path):
    context = Context()
    store = ContextSnapshotStore(tmp_path, "A")
    store.attach(context)
    context.add_message(MessageRole.USER, [{"type": "image_url", "image_url": {
        "url": "data:image/png;base64,AAAA",
    }}])
    context.add_message(MessageRole.ASSISTANT, "image read")
    assert store.backup.exists()
    context.clear_history()
    assert not store.backup.exists()
    assert list(store.media.iterdir()) == []


@pytest.fixture
def isolated_settings(tmp_path, monkeypatch):
    from copanion.utils.config import get_settings
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    monkeypatch.setenv("AGENT_CONTEXT_PERSISTENCE_ENABLED", "true")
    settings = get_settings()
    return settings


class _Model:
    max_context_tokens = 128000
    def __init__(self):
        self.calls = []
    async def call(self, **kwargs):
        self.calls.append(kwargs)
        return {"content": "continued answer", "usage": {}}
    def estimate_tokens(self, text):
        return len(text) // 4


def test_agent_restart_and_switch_restore_only_matching_session(isolated_settings, tmp_path):
    from copanion.core.agent import Agent
    first = Agent(_Model(), session_id="A")
    first.context.add_message(MessageRole.USER, "remember this")
    first.context.add_message(MessageRole.ASSISTANT, "remembered")
    first.set_session_id("B")
    assert first.context.conversation_history == []
    first.context.add_message(MessageRole.USER, "separate conversation")
    restarted = Agent(_Model(), session_id="A")
    assert [m.content for m in restarted.context.conversation_history] == ["remember this", "remembered"]
    assert restarted.context.snapshot_restored
    restarted.set_session_id("B")
    assert [m.content for m in restarted.context.conversation_history] == ["separate conversation"]
    restarted.set_session_id("A")
    assert restarted.context.conversation_history[0].content == "remember this"


def test_separate_process_loads_saved_agent_context(isolated_settings, tmp_path):
    from copanion.core.agent import Agent
    agent = Agent(_Model(), session_id="cold-process")
    agent.context.add_message(MessageRole.USER, "remember across processes")
    agent.context.add_message(MessageRole.ASSISTANT, "saved answer")
    code = """
import json
from copanion.core.agent import Agent
class Model: pass
agent = Agent(Model(), session_id='cold-process')
print(json.dumps([m.content for m in agent.context.conversation_history]))
"""
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True,
        env=dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src")),
        timeout=30,
    )
    assert json.loads(result.stdout) == ["remember across processes", "saved answer"]


def test_clear_and_reset_persist_without_resurrecting_backup(isolated_settings, tmp_path):
    from copanion.core.agent import Agent
    agent = Agent(_Model(), session_id="A")
    agent.context.add_message(MessageRole.USER, "old")
    agent.context.add_message(MessageRole.ASSISTANT, "reply")
    agent.clear_context()
    assert not (tmp_path / "sessions/A/context.previous.json").exists()
    restarted = Agent(_Model(), session_id="A")
    assert restarted.context.snapshot_restored
    assert restarted.context.conversation_history == []
    restarted.context.set_environment_state("active_workspace", "/old")
    restarted.context.set_memory("secret", "old")
    restarted.context.reset()
    fresh = Agent(_Model(), session_id="A")
    assert fresh.context.get_environment_state("active_workspace") is None
    assert fresh.context.long_term_memory == {}


def test_subagent_does_not_load_or_overwrite_parent_snapshot(isolated_settings, tmp_path):
    from copanion.core.agent import Agent
    from copanion.core.agent_types import build_subagent_config
    parent = Agent(_Model(), session_id="A")
    parent.context.add_message(MessageRole.USER, "parent context")
    path = tmp_path / "sessions/A/context.json"
    original = path.read_bytes()
    child = parent.clone_for_subagent(build_subagent_config(), parent._exec_ctx)
    assert child.context.conversation_history == []
    child.context.add_message(MessageRole.USER, "child-private context")
    child.save_context_snapshot()
    assert path.read_bytes() == original


def test_model_receives_restored_history_and_checkpoints_compaction(isolated_settings, tmp_path):
    from copanion.core.agent import Agent
    first = Agent(_Model(), session_id="A")
    first.context.add_message(MessageRole.USER, "first question")
    first.context.add_message(MessageRole.ASSISTANT, "first answer")
    model = _Model()
    restarted = Agent(model, session_id="A")
    restarted.context.add_message(MessageRole.USER, "follow-up")
    asyncio.run(restarted._call_llm("current system instructions", restarted._prepare_llm_messages()))
    sent = model.calls[0]["messages"]
    assert any(m.get("content") == "first answer" for m in sent)
    # In-place compaction is captured before the next actual provider call.
    restarted.context.conversation_history = [Message(MessageRole.USER, "only summary")]
    asyncio.run(restarted._call_llm("current system instructions", restarted._prepare_llm_messages()))
    restored = ContextSnapshotStore(tmp_path, "A").load()
    assert [m.content for m in restored.conversation_history] == ["only summary"]


def test_web_style_followup_after_restart_uses_old_conversation(isolated_settings, tmp_path, monkeypatch):
    from copanion.core.agent import Agent
    monkeypatch.setenv("AGENT_PROFILE", "social_companion")
    first = Agent(_Model(), session_id="web-session")
    assert asyncio.run(first.run("initial question", session_id="web-session")) == "continued answer"
    model = _Model()
    backend = Agent(model)
    assert asyncio.run(backend.run("follow-up question", session_id="web-session")) == "continued answer"
    contents = [m["content"] for m in model.calls[0]["messages"]]
    assert "initial question" in contents
    assert "continued answer" in contents
    assert "follow-up question" in contents
    loaded = ContextSnapshotStore(tmp_path, "web-session").load()
    assert loaded.conversation_history[-1].content == "continued answer"


def test_unused_default_session_is_not_materialized(isolated_settings, tmp_path):
    from copanion.core.agent import Agent
    agent = Agent(_Model())
    unused_id = agent._session_id
    agent.set_session_id("explicit")
    assert not (tmp_path / "sessions" / unused_id).exists()


def test_legacy_cli_hydration_is_session_filtered(tmp_path):
    from copanion.cli.hydration import hydrate_context_from_logs
    from types import SimpleNamespace
    folder = tmp_path / "agent-logs/2026-10-12"
    folder.mkdir(parents=True)
    for sid in ("A", "B", None):
        (folder / f"task_{sid}.json").write_text(json.dumps({
            "session_id": sid,
            "messages": [{"role": "user", "content": f"user-{sid}"},
                         {"role": "assistant", "content": f"answer-{sid}"}],
        }))
    agent = SimpleNamespace(context=Context())
    assert hydrate_context_from_logs(agent, str(tmp_path), session_id="A") == 1
    assert [m.content for m in agent.context.conversation_history] == ["user-A", "answer-A"]


def test_persistence_can_be_disabled(isolated_settings, tmp_path, monkeypatch):
    from copanion.core.agent import Agent
    original = Agent(_Model(), session_id="A")
    original.context.add_message(MessageRole.USER, "saved")
    path = tmp_path / "sessions/A/context.json"
    previous = path.read_bytes()
    monkeypatch.setenv("AGENT_CONTEXT_PERSISTENCE_ENABLED", "false")
    agent = Agent(_Model(), session_id="A")
    assert agent.context.conversation_history == []
    agent.context.add_message(MessageRole.USER, "unsaved")
    agent.set_session_id("B")
    assert path.read_bytes() == previous
