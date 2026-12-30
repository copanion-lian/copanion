"""Editing commands: /retry, /rewind, /copy, /btw."""

from __future__ import annotations

import asyncio
from typing import Any

from copanion.cli.commands.base import SlashCommand, SlashResult


class RetryCommand(SlashCommand):
    name = "retry"
    description = "Drop last assistant turn and re-run the last user prompt"
    category = "Editing"

    async def execute(self, args: str, ctx: dict[str, Any]) -> SlashResult:
        repl = ctx.get("repl")
        if not repl:
            return SlashResult(text="REPL context unavailable.", is_error=True)

        last_input = getattr(repl, "_last_user_input", None)
        if not last_input:
            return SlashResult(text="No previous turn to retry.", is_error=True)

        # Mark for retry — the REPL loop will pick this up
        repl._retry_input = last_input
        return SlashResult(text=f"↻ Retrying: {last_input[:80]}…")


class RewindCommand(SlashCommand):
    name = "rewind"
    description = "Go back to an earlier message, edit it and send it again"
    usage = "/rewind [number]"
    category = "Editing"
    completes_argument = True

    @staticmethod
    def _turns(ctx: dict[str, Any]) -> list[dict[str, Any]]:
        """The messages to go back to, the last one first, as they were typed."""
        context = getattr(ctx.get("agent"), "context", None)
        typed = getattr(ctx.get("repl"), "typed_as", {})
        turns = context.turns() if context is not None else []
        return [{**turn, "text": typed.get(turn["text"], turn["text"])} for turn in reversed(turns)]

    @staticmethod
    def _line(text: str, width: int = 70) -> str:
        line = " ".join(text.split())
        return line if len(line) <= width else line[: width - 1] + "…"

    async def argument_choices(self, ctx: dict[str, Any]) -> list[tuple[str, str]]:
        return [(str(n), self._line(turn["text"])) for n, turn in enumerate(self._turns(ctx), 1)]

    async def execute(self, args: str, ctx: dict[str, Any]) -> SlashResult:
        turns = self._turns(ctx)
        if not turns:
            return SlashResult(text="No message to go back to.", is_error=True)
        value = args.strip()
        if not value:
            lines = [f"  {n}. {self._line(turn['text'])}" for n, turn in enumerate(turns, 1)]
            return SlashResult(text="\n".join([
                "Your messages, the last one first:", *lines, "Go back to one with /rewind <number>.",
            ]))
        if not value.isdigit() or not 1 <= int(value) <= len(turns):
            return SlashResult(text=f"Usage: {self.usage}, from 1 to {len(turns)}", is_error=True)
        turn = turns[int(value) - 1]
        if not ctx["agent"].rewind(turn["id"]):
            return SlashResult(text="That message is no longer in the context.", is_error=True)
        prompt = ctx.get("input_handler")
        if prompt is not None:
            prompt.draft = turn["text"]
        return SlashResult(text=(
            "✓ Back to before that message. It is in the prompt to edit and send. "
            "Files stay as they are."
        ))


class SideQuestionCommand(SlashCommand):
    name = "btw"
    description = "Ask about this conversation without adding to it, also during a task"
    usage = "/btw <question>"
    category = "Editing"
    while_running = True

    def __init__(self) -> None:
        self._earlier: dict[str, list[dict[str, str]]] = {}  # by session
        self._tasks: set[asyncio.Task[None]] = set()

    async def execute(self, args: str, ctx: dict[str, Any]) -> SlashResult:
        if not args.strip():
            return SlashResult(text=f"Usage: {self.usage}", is_error=True)
        # The prompt stays usable while the answer is written.
        task = asyncio.create_task(self._answer(args.strip(), ctx))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return SlashResult(text="  Asking on the side…")

    async def _answer(self, question: str, ctx: dict[str, Any]) -> None:
        agent, choice, renderer = ctx["agent"], ctx.get("model_choice"), ctx["renderer"]
        session_id = agent._session_id
        earlier = self._earlier.setdefault(session_id, [])
        try:
            answer = await agent.side_chat(
                question, earlier[-40:], session_id=session_id,
                reasoning_effort=choice.run_effort() if choice else None,
            )
        except Exception as exc:
            renderer.render_slash_result(f"  /btw got no answer: {exc}", True)
            return
        earlier += [{"role": "user", "content": question}, {"role": "assistant", "content": answer}]
        renderer.render_slash_result(f"\n  /btw {question}")
        renderer.render_history_message("assistant", answer)


class CopyCommand(SlashCommand):
    name = "copy"
    description = "Copy last assistant message to clipboard"
    category = "Editing"

    async def execute(self, args: str, ctx: dict[str, Any]) -> SlashResult:
        agent = ctx.get("agent")
        if not agent or not hasattr(agent, "context"):
            return SlashResult(text="No conversation available.", is_error=True)

        # Find last assistant message
        for msg in reversed(agent.context.conversation_history):
            role = msg.role.value if hasattr(msg.role, "value") else str(msg.role)
            if role == "assistant":
                try:
                    import pyperclip
                    pyperclip.copy(msg.content)
                    preview = msg.content[:60] + "…" if len(msg.content) > 60 else msg.content
                    return SlashResult(text=f"✓ Copied to clipboard: {preview}")
                except ImportError:
                    return SlashResult(
                        text="pyperclip not installed. Run: pip install pyperclip",
                        is_error=True,
                    )
                except Exception as e:
                    return SlashResult(text=f"Clipboard error: {e}", is_error=True)

        return SlashResult(text="No assistant messages to copy.", is_error=True)
