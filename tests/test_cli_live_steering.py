"""Interactive steering defaults and input ownership at turn boundaries."""
import asyncio
from unittest.mock import Mock

import pytest

from copanion.cli.chat import ChatREPL, _parse_chat_args


@pytest.mark.parametrize(
    "flags,env,tty,json_events,expected",
    [([], None, True, False, True),
     ([], "0", True, False, False),
     (["--live-steer"], "0", True, False, True),
     (["--no-live-steer"], "1", True, False, False),
     ([], None, False, False, False),
     ([], None, True, True, False)],
)
def test_live_steering_defaults(monkeypatch, flags, env, tty, json_events, expected):
    monkeypatch.delenv("COPANION_CLI_LIVE_STEER", raising=False)
    if env is not None:
        monkeypatch.setenv("COPANION_CLI_LIVE_STEER", env)
    monkeypatch.setattr("sys.stdin.isatty", lambda: tty)
    monkeypatch.setattr("sys.stdout.isatty", lambda: tty)
    repl = ChatREPL(_parse_chat_args(flags))
    repl.args.json_events = json_events
    repl.input_handler = Mock()
    assert repl._supports_live_steer_prompt() is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("submit_before_completion", [False, True])
async def test_input_survives_turn_completion(submit_before_completion):
    repl = ChatREPL(_parse_chat_args([]))
    started = asyncio.Event()
    submitted = asyncio.get_running_loop().create_future()
    reads = []

    async def read(prompt):
        reads.append(prompt)
        started.set()
        return await submitted

    repl._read_prompt_input = read
    consumer = asyncio.create_task(repl._next_prompt_input("› "))
    await started.wait()
    if submit_before_completion:
        submitted.set_result("keep this guidance")
    consumer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await consumer
    if not submit_before_completion:
        submitted.set_result("keep this guidance")
    assert await repl._next_prompt_input("› ") == "keep this guidance"
    assert len(reads) == 1
    assert repl._prompt_task is None


@pytest.mark.asyncio
async def test_eof_during_work_keeps_reading_without_spinning():
    """Ctrl-D ends no turn: a later question still needs a reader."""
    repl = ChatREPL(_parse_chat_args([]))
    repl.renderer = Mock()
    reads = []

    async def read(prompt):
        reads.append(prompt)
        raise EOFError

    repl._read_prompt_input = read
    done = asyncio.Event()
    loop = asyncio.create_task(repl._live_steer_prompt_loop(done))
    await asyncio.sleep(0.35)
    assert not loop.done()
    assert 2 <= len(reads) <= 5  # one read every 0.1 s, not a busy loop
    done.set()
    await asyncio.wait_for(loop, timeout=1)


@pytest.mark.asyncio
async def test_ctrl_c_at_live_prompt_cancels_turn():
    repl = ChatREPL(_parse_chat_args([]))
    repl.renderer = Mock()
    repl.agent = Mock(tools={})
    repl._active_turn_task = Mock()

    async def read(prompt):
        raise KeyboardInterrupt

    repl._read_prompt_input = read
    await repl._live_steer_prompt_loop(asyncio.Event())
    assert repl._cancel_event.is_set()
    repl.agent.abort.assert_called_once()
    repl._active_turn_task.cancel.assert_called_once()


@pytest.mark.asyncio
async def test_working_prompt_uses_idle_decoration():
    from copanion.cli.rendering.rich_renderer import RichRenderer

    repl = ChatREPL(_parse_chat_args([]))
    repl.renderer = RichRenderer()
    seen = []
    done = asyncio.Event()

    async def read(prompt):
        seen.append(prompt)
        done.set()
        raise EOFError

    repl._read_prompt_input = read
    await asyncio.wait_for(repl._live_steer_prompt_loop(done), timeout=1)
    assert seen == [repl._format_input_prompt()]
    assert "─" in seen[0]


def test_status_is_rendered_above_composer_without_terminal_writes(capsys):
    from copanion.cli.rendering.rich_renderer import RichRenderer

    renderer = RichRenderer()
    renderer.enable_prompt_status()
    capsys.readouterr()
    renderer._last_plan_steps = [("▶", "1", "Working on task")]
    renderer._plan_goal = "Example plan"
    renderer._redraw_ephemeral("working", "example.py")
    status = renderer.prompt_status()
    assert "Example plan" in status
    assert "Working on task" in status
    assert "example.py" in status
    assert status.endswith("\n")
    assert "\033[K" not in status
    assert capsys.readouterr().out == ""
    assert not renderer._spinner_active
    renderer._erase_ephemeral()
    assert renderer.prompt_status() == ""


@pytest.mark.asyncio
async def test_real_composer_keeps_draft_when_status_and_turn_change(tmp_path, monkeypatch):
    monkeypatch.setenv("TERM", "xterm-256color")
    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput
    from prompt_toolkit.formatted_text import fragment_list_to_text
    from copanion.cli.input_handler import InputHandler

    with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
        handler = InputHandler(history_file=str(tmp_path / "history"))
        status = ["working\n"]
        handler.status_provider = lambda: status[0]
        repl = ChatREPL(_parse_chat_args([]))
        repl.input_handler = handler
        # Exercise the actual prompt and key handling without patching pytest's stdout.
        repl._read_prompt_input = handler.read_input
        consumer = asyncio.create_task(repl._next_prompt_input("<grey>────</grey>\n› "))

        async def wait_until(predicate):
            async with asyncio.timeout(2):
                while not predicate():
                    if consumer.done():
                        await consumer
                    await asyncio.sleep(0.01)

        try:
            await wait_until(lambda: handler._prompt_session.app.is_running)
            pipe.send_text("my draft")
            await wait_until(lambda: handler._prompt_session.default_buffer.text == "my draft")
            assert fragment_list_to_text(handler._prompt_session.message()) == "working\n────\n› "
            consumer.cancel()
            with pytest.raises(asyncio.CancelledError):
                await consumer
            status[0] = ""
            handler._prompt_session.app.invalidate()
            assert fragment_list_to_text(handler._prompt_session.message()) == "────\n› "
            assert handler._prompt_session.default_buffer.text == "my draft"
            pipe.send_text(" message\r")
            assert await asyncio.wait_for(repl._next_prompt_input("unused"), 2) == "my draft message"
        finally:
            if repl._prompt_task:
                repl._prompt_task.cancel()
                await asyncio.gather(repl._prompt_task, return_exceptions=True)
