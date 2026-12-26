"""The agent's question in ``copanion chat`` is answered at the open prompt."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

import copanion.tools.human_ai_coo.ask_human as ask_human_module
from copanion.cli.chat import ChatREPL
from copanion.cli.rendering.plain_renderer import PlainRenderer
from copanion.tools.human_ai_coo.ask_human import AskHumanTool, ask_human_input_fn_var


class AskingAgent:
    """Runs a turn that asks ``questions`` at once, and takes steering."""

    def __init__(self, questions):
        self.context = SimpleNamespace(channel_info=None)
        self.questions = questions
        self.asked = asyncio.Event()
        self.steered = []
        self.answers = None

    async def run_stream(self, task, context=None, on_tool_event=None):
        yield {"type": "start", "task": task}
        tool = AskHumanTool()
        self.asked.set()
        self.answers = await asyncio.gather(*(tool.execute(question=q) for q in self.questions))
        yield {"type": "final_result", "content": "done"}

    def steer(self, text, source=""):
        self.steered.append(text)

    def abort(self):
        pass

    def reset_abort(self):
        pass


def make_repl(monkeypatch, agent, lines):
    settings = SimpleNamespace(bypass_approvals=False)
    monkeypatch.setattr(ask_human_module, "get_settings", lambda: settings)

    def no_stdin(*args):
        raise AssertionError("the answer was read from stdin beside the prompt")

    monkeypatch.setattr("builtins.input", no_stdin)
    repl = ChatREPL(SimpleNamespace())
    repl.agent = agent
    repl.renderer = PlainRenderer()
    repl._supports_live_steer_prompt = lambda: True
    repl._format_input_prompt = lambda: "> "
    typed = iter(lines)

    async def next_input(prompt):
        await agent.asked.wait()
        await asyncio.sleep(0.01)
        line = next(typed, None)
        if line is None:
            await asyncio.Event().wait()
        if line is EOFError:
            raise EOFError
        return line

    repl._next_prompt_input = next_input
    return repl


@pytest.mark.asyncio
async def test_typed_line_answers_the_open_question(monkeypatch, capsys):
    agent = AskingAgent(["Which city?"])
    repl = make_repl(monkeypatch, agent, ["", "Beijing please"])
    await asyncio.wait_for(repl._run_turn("weather"), 5)

    assert agent.answers == ["Beijing please"] and agent.steered == []
    shown = capsys.readouterr().out
    assert "Copanion needs your answer:\nWhich city?" in shown and "Answer sent" in shown
    assert repl._question is None and ask_human_input_fn_var.get() is None


@pytest.mark.asyncio
async def test_two_questions_are_asked_one_after_the_other(monkeypatch, capsys):
    agent = AskingAgent(["First?", "Second?"])
    repl = make_repl(monkeypatch, agent, ["answer one", "answer two"])
    await asyncio.wait_for(repl._run_turn("go"), 5)

    assert agent.answers == ["answer one", "answer two"]
    shown = capsys.readouterr().out
    assert shown.index("Answer sent") < shown.index("Second?")


@pytest.mark.asyncio
async def test_stop_ends_a_turn_that_waits_for_an_answer(monkeypatch):
    agent = AskingAgent(["Which city?"])
    repl = make_repl(monkeypatch, agent, ["/stop"])
    await asyncio.wait_for(repl._run_turn("weather"), 5)
    assert agent.answers is None and agent.steered == [] and repl._question is None


@pytest.mark.asyncio
async def test_typed_line_steers_when_no_question_is_open(monkeypatch):
    agent = AskingAgent([])
    repl = make_repl(monkeypatch, agent, ["use metric units"])
    agent.asked.set()

    async def slow_run(task, context=None, on_tool_event=None):
        await asyncio.sleep(0.1)
        yield {"type": "final_result", "content": "done"}

    agent.run_stream = slow_run
    await asyncio.wait_for(repl._run_turn("weather"), 5)
    assert agent.steered == ["use metric units"]


@pytest.mark.asyncio
async def test_end_of_input_leaves_a_question_unanswered_and_later_ones_open(monkeypatch):
    agent = AskingAgent(["First?", "Second?"])
    repl = make_repl(monkeypatch, agent, [EOFError, "answer two"])
    await asyncio.wait_for(repl._run_turn("go"), 5)
    assert "no answer was given" in agent.answers[0] and agent.answers[1] == "answer two"
