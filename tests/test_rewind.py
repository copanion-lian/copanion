"""Going back to an earlier message: what leaves the context, which workspaces
the next task may continue in, and how the CLI and the server ask for it."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from copanion.api import server
from copanion.cli.commands.edit_cmds import RewindCommand
from copanion.core.agent import Agent
from copanion.core.context import Context, Message, MessageRole
from copanion.core.session_runtime import (
    get_active_task_workspace,
    list_recent_task_workspaces,
    reserve_task_workspace,
    session_root,
)
from tests.test_ask_human_session import ask_app, receive_json  # noqa: F401
from tests.test_context_resume import _Model, isolated_settings  # noqa: F401


def _talk(context, *questions):
    for question in questions:
        context.add_message(MessageRole.USER, question)
        context.add_message(MessageRole.ASSISTANT, "", {"tool_calls": [{"id": question, "name": "read_file"}]})
        context.add_message(MessageRole.TOOL, "a file", {"tool_call_id": question})
        context.add_message(MessageRole.ASSISTANT, f"About {question}")


def _texts(context):
    return [message.content for message in context.conversation_history]


def test_the_message_and_what_followed_leave_the_context():
    context = Context()
    _talk(context, "one", "two")
    before = _texts(context)
    _talk(context, "three")
    context.usage = {"used": 5}

    turn = context.turns()[2]
    assert turn["text"] == "three"
    assert context.rewind(turn["id"]) is True
    assert _texts(context) == before
    assert [m.content for m in context.interaction_history] == ["one", "About one", "two", "About two"]
    assert context.usage is None and context.server_token_observation is None
    assert context.rewind(turn["id"]) is False      # already gone
    assert _texts(context) == before

    context.rewind(context.turns()[0]["id"])
    assert _texts(context) == []


def test_only_messages_that_started_a_task_can_be_picked():
    context = Context()
    context.add_message(MessageRole.USER, "[[AGENT_HINT: Compact Boundary]] earlier talk [[/AGENT_HINT]]",
                        {"compact_marker": "boundary"})
    context.add_message(MessageRole.USER, "skills", {"source": "dynamic_context_frame"})
    context.add_message(MessageRole.USER, [{"type": "text", "text": "Look at this"},
                                           {"type": "image_url", "image_url": {"url": "x"}}])
    context.add_message(MessageRole.USER, "Runtime human input", {"source": "live_steer"})
    assert [turn["text"] for turn in context.turns()] == ["Look at this"]


def test_a_message_can_be_picked_after_a_restart():
    context = Context()
    _talk(context, "one", "two")
    restored = Context.from_snapshot(json.loads(json.dumps(context.to_snapshot())))
    assert restored.turns() == context.turns()
    assert restored.rewind(context.turns()[1]["id"]) is True
    assert _texts(restored)[-1] == "About one"


def test_a_message_the_summary_was_written_from_cannot_be_picked():
    context = Context()
    _talk(context, "one")
    # Compaction keeps the end of the conversation as it is.
    context.conversation_history.insert(0, Message(
        role=MessageRole.USER, content="[[AGENT_HINT: Compact Boundary]] about one [[/AGENT_HINT]]",
        metadata={"compact_marker": "skill_transition"}))
    _talk(context, "two")
    assert [turn["text"] for turn in context.turns()] == ["two"]


def _made_at(workspace, when):
    path = f"{workspace.workspace_root}/task.json"
    task = json.loads(open(path, encoding="utf-8").read())
    task["created_at"] = when.astimezone().strftime("%Y-%m-%dT%H:%M:%S%z")
    open(path, "w", encoding="utf-8").write(json.dumps(task))


def test_the_next_task_does_not_continue_the_dropped_work(isolated_settings, tmp_path):  # noqa: F811
    base = tmp_path
    agent = Agent(_Model(), session_id="A")
    start = datetime.now() - timedelta(minutes=10)
    kept = reserve_task_workspace(base, "A", "first task")
    dropped = reserve_task_workspace(base, "A", "second task")
    _made_at(kept, start)
    _made_at(dropped, start + timedelta(minutes=5))
    _talk(agent.context, "first task", "second task")
    turns = [m for m in agent.context.conversation_history if m.role == MessageRole.USER]
    turns[0].timestamp, turns[1].timestamp = start, start + timedelta(minutes=5)
    agent.context.set_environment_state("active_workspace", dropped.workspace_root)
    agent._recent_tool_calls = ["something"]

    assert agent.rewind(agent.context.turns()[1]["id"])["text"] == "second task"

    assert [w.workspace_root for w in list_recent_task_workspaces(base, "A")] == [kept.workspace_root]
    assert get_active_task_workspace(base, "A").workspace_root == kept.workspace_root
    assert agent.context.get_environment_state("active_workspace") is None
    assert agent._recent_tool_calls == []
    # The files are still there, and their number is not used again.
    assert (session_root(base, "A") / "workspaces").exists()
    assert json.loads(open(f"{dropped.workspace_root}/task.json").read())["title"]
    assert reserve_task_workspace(base, "A", "third").task_id not in (kept.task_id, dropped.task_id)

    # Another session is read without being opened.
    other = Agent(_Model(), session_id="B")
    assert [turn["text"] for turn in other.session_turns("A")] == ["first task"]
    assert other._session_id == "B" and "A" not in other._session_contexts


@pytest.mark.asyncio
async def test_another_session_goes_back_while_one_runs(isolated_settings):  # noqa: F811
    agent = Agent(_Model(), session_id="B")
    _talk(agent.context, "one", "two")
    agent.set_session_id("A")
    _talk(agent.context, "of A")
    agent._recent_tool_calls = ["of A"]
    async with agent._run_lock:
        assert await agent.session_at_rest("B", timeout=0)
        assert not await agent.session_at_rest("A", timeout=0)
        assert agent.rewind(agent.session_turns("B")[1]["id"], "B")["text"] == "two"
        assert agent.rewind("unknown", "B") is None
        # A chat channel's run puts its own context in the agent.
        own, agent.context = agent.context, Context()
        assert [turn["text"] for turn in agent.session_turns("A")] == ["of A"]
        agent.context = own
    assert agent._recent_tool_calls == ["of A"] and _texts(agent.context)[0] == "of A"
    restarted = Agent(_Model(), session_id="C")
    assert [turn["text"] for turn in restarted.session_turns("B")] == ["one"]


@pytest.mark.asyncio
async def test_a_run_names_its_message(isolated_settings):  # noqa: F811
    agent = Agent(_Model(), session_id="A")
    async for _ in agent.run_stream("hello", session_id="A", turn_id="named"):
        pass
    assert [(turn["id"], turn["text"]) for turn in agent.session_turns("A")] == [("named", "hello")]


@pytest.mark.asyncio
async def test_command_puts_the_message_back_in_the_prompt():
    context = Context()
    _talk(context, "one", "contents of a.txt")
    agent = SimpleNamespace(context=context, rewind=context.rewind)
    prompt = SimpleNamespace(draft="")
    ctx = {"agent": agent, "input_handler": prompt,
           "repl": SimpleNamespace(typed_as={"contents of a.txt": "@a.txt"})}
    command = RewindCommand()

    listed = (await command.execute("", ctx)).text
    assert "1. @a.txt" in listed and "2. one" in listed
    assert await command.argument_choices(ctx) == [("1", "@a.txt"), ("2", "one")]
    for wrong in ("0", "3", "x"):
        assert (await command.execute(wrong, ctx)).is_error
    assert len(context.turns()) == 2

    assert not (await command.execute("1", ctx)).is_error
    assert prompt.draft == "@a.txt"
    assert _texts(context)[-1] == "About one"


def test_server_goes_back_before_it_says_so(ask_app, monkeypatch, tmp_path):  # noqa: F811
    turn = {"id": "2026-01-01T00:00:00", "text": "old", "sent_at": 5.0}
    runs = []

    async def run_stream(task, **kwargs):
        runs.append((task, kwargs.get("turn_id")))
        yield {"type": "final_result", "content": "Done.", "steps": 1, "tool_calls": 0}

    monkeypatch.setattr(ask_app.agent, "run_stream", run_stream)
    async def session_at_rest(session):
        return True

    def rewind(turn_id, session):
        assert runs == []
        return turn if turn_id == turn["id"] else None

    for name, value in (("session_turns", lambda session: [turn]), ("rewind", rewind),
                        ("session_at_rest", session_at_rest)):
        monkeypatch.setattr(ask_app.agent, name, value, raising=False)
    saved = server._TaskSession("one")
    for card in ("before", "after"):
        saved.append_event({"type": "human_response", "progress_card": {"id": card}})
        saved._progress_card_history[card]["shown_at"] = 4.0 if card == "before" else 6.0
    server._persist_progress_card_state_sync(saved, tmp_path)
    assert ask_app.client.get("/sessions/one/turns").json() == {"turns": [turn]}

    with ask_app.client.websocket_connect("/ws") as websocket:
        def send(rewind_to):
            websocket.send_json({
                "task": "new", "session_id": "one", "rewind_to": rewind_to, "message_at": "then"})
            events = []
            while not events or events[-1]["type"] not in ("final_result", "error", "rewind_refused"):
                events.append(receive_json(websocket))
            return events

        refused = send("another")
        assert [event["type"] for event in refused] == ["rewind_refused"] and runs == []
        events = send(turn["id"])
    started = next(event for event in events if event["type"] == "task_started")
    assert started["rewound"] == {**turn, "message_at": "then"}
    assert runs == [("new", started["turn_id"])]
    # The reports of the turns it went back over do not come back.
    left = server._TaskSession("one")
    server._load_progress_card_state_sync(left, tmp_path)
    assert list(left._progress_card_history) == ["before"]
