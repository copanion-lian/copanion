"""Saved dialogue is displayed independently of the effective model history."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from copanion.cli.chat import ChatREPL, _parse_chat_args
from copanion.cli.commands.lifecycle_cmds import HistoryCommand
from copanion.cli.history import dialogue_text, recent_dialogue, render_dialogue
from copanion.cli.rendering.plain_renderer import PlainRenderer
from copanion.core.context import Context, Message, MessageRole
from copanion.core.context_store import ContextSnapshotStore


def make_context(turns=25):
    context = Context()
    for index in range(turns):
        context.add_message(MessageRole.USER, f"question {index}")
        context.add_message(MessageRole.ASSISTANT, f"answer {index}")
    return context


def test_recent_twenty_turns_survive_snapshot_and_compaction(tmp_path):
    context = make_context()
    context.conversation_history = [Message(MessageRole.USER, "compressed model summary")]
    ContextSnapshotStore(tmp_path, "history").save(context)
    restored = ContextSnapshotStore(tmp_path, "history").load()
    before = restored.to_snapshot()
    messages = recent_dialogue(restored)
    assert len(messages) == 40
    assert messages[0].content == "question 5"
    assert messages[-1].content == "answer 24"
    assert len(recent_dialogue(restored, None)) == 50
    assert restored.to_snapshot() == before


def test_tools_and_framework_messages_are_not_displayed():
    context = Context()
    context.conversation_history = [
        Message(MessageRole.USER, "real question"),
        Message(MessageRole.ASSISTANT, "internal", metadata={"tool_calls": []}),
        Message(MessageRole.TOOL, "tool output"),
        Message(MessageRole.USER, "[[AGENT_HINT: hidden framework context]]"),
        Message(MessageRole.ASSISTANT, "final reply"),
    ]
    assert [m.content for m in recent_dialogue(context)] == ["real question", "final reply"]


def test_multimodal_messages_display_text_without_inline_data():
    text = dialogue_text([
        {"type": "text", "text": "look at this"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,SECRET"}},
    ])
    assert text == "look at this\n[Image attachment]"


def test_plain_transcript_preserves_complete_reply(capsys):
    context = Context()
    context.add_message(MessageRole.USER, "question")
    reply = "long reply " * 100
    context.add_message(MessageRole.ASSISTANT, reply)
    render_dialogue(context, PlainRenderer())
    output = capsys.readouterr().out
    assert "[user] question" in output
    assert reply.strip() in output


def test_rich_history_does_not_create_live_turn_state():
    from rich.console import Console
    from copanion.cli.rendering.rich_renderer import RichRenderer

    renderer = RichRenderer()
    renderer.console = Console(record=True, width=80)
    renderer.render_history_message("user", "literal [bold]user text[/bold]")
    renderer.render_history_message("assistant", "**Saved answer**")
    output = renderer.console.export_text()
    assert "[bold]user text[/bold]" in output
    assert "Saved answer" in output
    assert not renderer._in_flight


@pytest.mark.parametrize("restored,hydrated,json_events,expected", [
    (True, 0, False, True), (False, 2, False, True),
    (False, 0, False, False), (True, 0, True, False),
])
def test_startup_displays_history_only_when_restored(monkeypatch, restored, hydrated, json_events, expected):
    from copanion.utils import config

    monkeypatch.setattr(config, "get_settings", lambda: SimpleNamespace(openai_model="test", memory_enabled=False))
    context = make_context()
    context.snapshot_restored = restored
    repl = ChatREPL(_parse_chat_args(["--json-events"] if json_events else []))
    repl.agent = SimpleNamespace(context=context, _session_id="history", tools={})
    repl.renderer = Mock()
    repl._hydrated_turns = hydrated
    repl._print_banner()
    assert repl.renderer.render_history_message.call_count == (40 if expected else 0)


@pytest.mark.asyncio
async def test_history_command_counts_turns_and_supports_all():
    context = make_context()
    ctx = {"agent": SimpleNamespace(context=context)}
    result = await HistoryCommand().execute("2", ctx)
    assert "question 22" not in result.text
    assert "question 23" in result.text and "answer 24" in result.text
    result = await HistoryCommand().execute("all", ctx)
    assert "question 0\n" in result.text
    assert (await HistoryCommand().execute("0", ctx)).is_error
    assert (await HistoryCommand().execute("bad", ctx)).is_error
