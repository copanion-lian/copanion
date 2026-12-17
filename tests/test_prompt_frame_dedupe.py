"""Append skill updates without rewriting sent history; dedupe other frames."""

from __future__ import annotations

import types

import pytest

from copanion.core.agent import Agent
from copanion.core.context import Context, MessageRole
from copanion.core.agent_prompt_mixin import PromptMixin
from copanion.utils.config import Settings


def _frame(key: str, body: str, *, step: int, cleared: bool = False) -> dict:
    return {
        "source": "dynamic_context_frame",
        "dynamic_context_frame_key": key,
        "dynamic_context_frame_hash": f"{key}:{step}",
        "dynamic_context_frame_label": f"Cached Context Frame: {key}",
        "dynamic_context_frame_step": step,
        "dynamic_context_frame_cleared": cleared,
    }


def _build_context() -> Context:
    ctx = Context()
    # Real user request.
    ctx.add_message(MessageRole.USER, "do the research task")
    # memory frame, three revisions (append-only) — only the newest is current.
    ctx.add_message(MessageRole.USER, "[[memory v1]]", metadata=_frame("task_memory", "v1", step=1))
    ctx.add_message(MessageRole.ASSISTANT, "thinking 1")
    ctx.add_message(MessageRole.USER, "[[memory v2]]", metadata=_frame("task_memory", "v2", step=2))
    ctx.add_message(MessageRole.ASSISTANT, "thinking 2")
    ctx.add_message(MessageRole.USER, "[[memory v3]]", metadata=_frame("task_memory", "v3", step=3))
    # skill frame, two revisions.
    ctx.add_message(MessageRole.USER, "[[skill A]]", metadata=_frame("skill", "A", step=2))
    ctx.add_message(MessageRole.USER, "[[skill B]]", metadata=_frame("skill", "B", step=4))
    return ctx


def _set_dedupe(monkeypatch: pytest.MonkeyPatch, enabled: bool) -> None:
    monkeypatch.setattr(
        "copanion.utils.config.get_settings",
        lambda: types.SimpleNamespace(prompt_frame_dedupe_enabled=enabled),
        raising=True,
    )


@pytest.mark.parametrize("settings_case", ["default", "missing", "unavailable"])
def test_skill_updates_and_clear_remain_chronological_by_default(monkeypatch, settings_case):
    def settings():
        if settings_case == "unavailable":
            raise RuntimeError("settings unavailable")
        if settings_case == "missing":
            return types.SimpleNamespace()
        return types.SimpleNamespace(
            prompt_frame_dedupe_enabled=Settings.model_fields["prompt_frame_dedupe_enabled"].default
        )

    monkeypatch.setattr("copanion.utils.config.get_settings", settings)

    class FrameAgent(PromptMixin):
        _prepare_llm_messages = Agent._prepare_llm_messages

    agent = FrameAgent()
    agent.context = Context()
    agent.context.add_message(MessageRole.USER, "do the research task")
    agent._persist_dynamic_context_frame("skill", "Active Skill", "skill A", step=1)
    agent._persist_dynamic_context_frame("task_memory", "Memory", "pending", step=1)
    before = agent._prepare_llm_messages()

    # Unchanged content must not add another frame, even on a later step.
    assert not agent._persist_dynamic_context_frame("task_memory", "Memory", "pending", step=2)
    assert agent._prepare_llm_messages() == before

    agent.context.add_message(MessageRole.ASSISTANT, "finished the first step")
    agent._persist_dynamic_context_frame("task_memory", "Memory", "complete", step=2)
    agent._persist_dynamic_context_frame("skill", "Active Skill", "skill B", step=2)
    after = agent._prepare_llm_messages()
    contents = [message["content"] for message in after]
    assert not any("pending" in content for content in contents)
    assert "skill A" in contents[1]
    assert contents[0] == "do the research task"
    assert contents[2] == "finished the first step"
    assert len(after) == 5
    assert "complete" in after[-2]["content"]
    assert "skill B" in after[-1]["content"]

    # A clear marker supersedes earlier skills without deleting sent history.
    assert agent._clear_dynamic_context_frame("skill", step=3)
    cleared = agent._prepare_llm_messages()
    assert cleared[:-1] == after
    assert "No `skill` context is currently active" in cleared[-1]["content"]
    assert not agent._clear_dynamic_context_frame("skill", step=4)
    assert agent._prepare_llm_messages() == cleared
    # Filtering requests must not erase the durable record of earlier frames.
    history = [message.content for message in agent.context.conversation_history]
    assert any("skill A" in content for content in history)
    assert any("skill B" in content for content in history)


def test_only_latest_frame_per_key_is_serialized(monkeypatch):
    _set_dedupe(monkeypatch, True)
    ctx = _build_context()
    stub = types.SimpleNamespace(context=ctx)

    messages = Agent._prepare_llm_messages(stub)

    contents = [m["content"] for m in messages]
    # Non-skill state is deduped; prior skill instructions stay in history.
    assert "[[memory v3]]" in contents
    assert "[[memory v1]]" not in contents
    assert "[[memory v2]]" not in contents
    assert "[[skill B]]" in contents
    assert "[[skill A]]" in contents
    # Non-frame messages are all preserved, in order.
    assert "do the research task" in contents
    assert contents.count("thinking 1") == 1
    assert contents.count("thinking 2") == 1
    # The persisted history itself is NOT mutated (append-only contract kept).
    assert len(ctx.conversation_history) == 8


def test_skill_revisions_keep_their_chronological_position(monkeypatch):
    _set_dedupe(monkeypatch, True)
    ctx = _build_context()
    stub = types.SimpleNamespace(context=ctx)

    contents = [m["content"] for m in Agent._prepare_llm_messages(stub)]

    # New skills follow older conversation content instead of moving in front.
    assert contents == [
        "do the research task",
        "thinking 1",
        "thinking 2",
        "[[memory v3]]",
        "[[skill A]]",
        "[[skill B]]",
    ]


def test_skill_activation_and_clear_extend_the_exact_provider_input_prefix(monkeypatch):
    import json
    from copanion.llm.openai_client import _responses_input

    _set_dedupe(monkeypatch, True)

    class FrameAgent(PromptMixin):
        _prepare_llm_messages = Agent._prepare_llm_messages

    agent = FrameAgent()
    agent.context = Context()
    agent.context.add_message(MessageRole.USER, "real research task")
    agent._persist_dynamic_context_frame("skills_registry", "Registry", "stable index", step=1)
    agent._clear_dynamic_context_frame("skill", step=1)

    def provider_input():
        return _responses_input([{k: v for k,v in m.items() if not k.startswith('_')}
                                 for m in agent._prepare_llm_messages()])

    before = provider_input()
    agent.context.add_message(MessageRole.ASSISTANT, "", metadata={"tool_calls": [
        {"id": "call_activate", "name": "activate_skill", "input": {"skill_name": "new"}}
    ]})
    agent.context.add_message(MessageRole.TOOL, "activated", metadata={"tool_call_id": "call_activate"})
    agent._persist_dynamic_context_frame("skill", "Active Skill", "new skill rules", step=2)
    after = provider_input()
    assert after[:len(before)] == before
    assert after[-1]['content'].endswith("new skill rules")
    call = next(i for i,m in enumerate(after) if m.get('type') == 'function_call')
    assert after[call+1]['type'] == 'function_call_output'
    assert call + 1 < len(after) - 1
    agent._clear_dynamic_context_frame("skill", step=3)
    cleared = provider_input()
    assert cleared[:-1] == after
    assert "No `skill` context is currently active" in cleared[-1]['content']
    assert json.dumps(cleared[:len(before)]) == json.dumps(before)


def test_dedupe_disabled_keeps_every_copy(monkeypatch):
    _set_dedupe(monkeypatch, False)
    ctx = _build_context()
    stub = types.SimpleNamespace(context=ctx)

    contents = [m["content"] for m in Agent._prepare_llm_messages(stub)]

    # Explicitly disabling dedupe keeps append-only serialization:
    # every stale frame copy is still sent.
    for marker in ("[[memory v1]]", "[[memory v2]]", "[[memory v3]]", "[[skill A]]", "[[skill B]]"):
        assert marker in contents
    assert len(contents) == 8


def test_frame_without_key_is_not_dropped(monkeypatch):
    _set_dedupe(monkeypatch, True)
    ctx = Context()
    ctx.add_message(MessageRole.USER, "real task")
    # Malformed frame (missing key) must be passed through untouched, not eaten.
    ctx.add_message(
        MessageRole.USER,
        "[[orphan frame]]",
        metadata={"source": "dynamic_context_frame"},
    )
    stub = types.SimpleNamespace(context=ctx)

    contents = [m["content"] for m in Agent._prepare_llm_messages(stub)]
    assert contents == ["real task", "[[orphan frame]]"]
