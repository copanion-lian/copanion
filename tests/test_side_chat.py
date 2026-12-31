"""The side chat: a question about a conversation that leaves it as it was."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from copanion.cli.chat import ChatREPL, _build_command_registry, _parse_chat_args
from copanion.core.agent import Agent
from copanion.core.context import MessageRole
from tests.test_ask_human_session import ask_app  # noqa: F401
from tests.test_context_resume import _Model, isolated_settings  # noqa: F401


@pytest.mark.asyncio
async def test_it_reads_the_conversation_and_leaves_it_alone(isolated_settings):  # noqa: F811
    model = _Model()
    agent = Agent(model, session_id="A")
    agent.context.add_message(MessageRole.USER, "remember blue")
    agent.context.add_message(MessageRole.ASSISTANT, "noted")
    before = agent.context.to_snapshot()

    # A run holds the lock: the side chat does not wait for it.
    async with agent._run_lock:
        answer = await asyncio.wait_for(agent.side_chat("which colour?", [{"role": "user", "content": "hi"}]), 5)
    assert answer == "continued answer"
    assert agent.context.to_snapshot() == before
    call = model.calls[-1]
    assert call["tools"] is None
    assert [message["content"] for message in call["messages"]] == [
        "remember blue", "noted", agent._SIDE_CHAT_BOUNDARY, "hi", "which colour?"]

    # Another conversation: read from its file, and not opened.
    restarted = Agent(model, session_id="B")
    await restarted.side_chat("which colour?", session_id="A")
    assert model.calls[-1]["messages"][0]["content"] == "remember blue"
    assert restarted._session_id == "B" and "A" not in restarted._session_contexts


def test_the_server_answers_and_reports_a_failure(ask_app):  # noqa: F811
    async def side_chat(question, earlier, **options):
        if question == "fail":
            raise RuntimeError("no such luck")
        return f"{options['session_id']}: {earlier[0]['content']}"

    ask_app.agent.side_chat = side_chat
    done = ask_app.client.post("/sessions/one/side-chat", json={
        "question": "why?", "earlier": [{"role": "user", "content": "hi"}]})
    assert done.json() == {"answer": "one: hi"}
    failed = ask_app.client.post("/sessions/one/side-chat", json={"question": "fail"})
    assert (failed.status_code, failed.json()["detail"]) == (502, "no such luck")


@pytest.mark.asyncio
async def test_btw_answers_during_a_turn_and_is_no_steering(monkeypatch):
    repl = ChatREPL(_parse_chat_args([]))
    repl.renderer, repl.command_registry = Mock(), _build_command_registry()
    asked = []

    async def side_chat(question, earlier, **options):
        asked.append((question, list(earlier)))
        return f"answer to {question}"

    repl.agent = SimpleNamespace(side_chat=side_chat, _session_id="A", steer=Mock())
    lines = ["/btw first", "/btw second"]

    async def read(prompt):
        await asyncio.sleep(0.01)
        return lines.pop(0) if lines else await asyncio.Future()

    repl._read_prompt_input = read
    loop = asyncio.create_task(repl._live_steer_prompt_loop(asyncio.Event()))
    await asyncio.sleep(0.2)
    loop.cancel()
    repl.agent.steer.assert_not_called()
    assert asked == [("first", []), ("second", [
        {"role": "user", "content": "first"}, {"role": "assistant", "content": "answer to first"}])]
    repl.renderer.render_history_message.assert_called_with("assistant", "answer to second")
