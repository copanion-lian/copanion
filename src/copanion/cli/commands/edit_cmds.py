"""Editing commands: /retry, /edit, /copy."""

from __future__ import annotations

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
