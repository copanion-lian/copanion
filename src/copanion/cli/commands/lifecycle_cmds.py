"""Lifecycle commands: /exit, /clear, /reset, /history, /save."""

from __future__ import annotations

import os
from typing import Any

from copanion.cli.commands.base import SlashCommand, SlashResult


class ExitCommand(SlashCommand):
    name = "exit"
    aliases = ["quit", "q"]
    description = "End conversation and exit"
    category = "Lifecycle"

    async def execute(self, args: str, ctx: dict[str, Any]) -> SlashResult:
        return SlashResult(text="", should_exit=True)


class ClearCommand(SlashCommand):
    name = "clear"
    description = "Clear conversation history (keep long-term memory)"
    category = "Lifecycle"

    async def execute(self, args: str, ctx: dict[str, Any]) -> SlashResult:
        agent = ctx.get("agent")
        if agent and hasattr(agent, "context"):
            agent.context.clear_history()
        return SlashResult(text="✓ Conversation history cleared.")


class ResetCommand(SlashCommand):
    name = "reset"
    description = "Clear history + unload skills + reset tool state"
    category = "Lifecycle"

    async def execute(self, args: str, ctx: dict[str, Any]) -> SlashResult:
        agent = ctx.get("agent")
        if agent and hasattr(agent, "context"):
            agent.context.reset()
        skill_exec = ctx.get("skill_executor")
        if skill_exec and hasattr(skill_exec, "deactivate"):
            try:
                await skill_exec.deactivate()
            except Exception:
                pass
        return SlashResult(text="✓ Context reset. Skills deactivated.")


class NewSessionCommand(SlashCommand):
    name = "new_session"
    aliases = ["new-session"]
    description = "Create a fresh session and make it current for this REPL"
    category = "Lifecycle"

    async def execute(self, args: str, ctx: dict[str, Any]) -> SlashResult:
        agent = ctx.get("agent")
        if not agent:
            return SlashResult(text="No agent is available.", is_error=True)
        try:
            from copanion.core.session_runtime import new_session_id, set_current_session_id
            from copanion.utils.config import get_settings

            sid = new_session_id()
            agent.set_session_id(sid)
            if hasattr(agent, "context"):
                agent.context.reset()
            settings = get_settings()
            set_current_session_id(
                settings.file_base_path or "/tmp",
                sid,
                updated_by="cli",
                reason="/new_session",
            )
            return SlashResult(text=f"✓ New session: {sid}")
        except Exception as e:
            return SlashResult(text=f"Failed to create session: {e}", is_error=True)


class HistoryCommand(SlashCommand):
    name = "history"
    description = "Show last n turns in the current conversation"
    usage = "/history [n|all]"
    category = "Lifecycle"

    async def execute(self, args: str, ctx: dict[str, Any]) -> SlashResult:
        agent = ctx.get("agent")
        if not agent or not hasattr(agent, "context"):
            return SlashResult(text="No conversation history.", is_error=True)

        from copanion.cli.history import dialogue_text, recent_dialogue, render_dialogue

        value = args.strip().lower()
        if value and value != "all" and (not value.isdigit() or int(value) <= 0):
            return SlashResult(text="Usage: /history [positive number of turns|all]", is_error=True)
        n = None if value == "all" else int(value) if value else 20
        history = recent_dialogue(agent.context, n)
        if not history:
            return SlashResult(text="No messages in current conversation.")
        renderer = ctx.get("renderer")
        if renderer is not None:
            render_dialogue(agent.context, renderer, n)
            return SlashResult(text="")
        lines = []
        for msg in history:
            role = msg.role.value if hasattr(msg.role, "value") else str(msg.role)
            content = dialogue_text(msg.content)
            lines.append(f"[{role}] {content}")
        return SlashResult(text="\n".join(lines))


class SaveCommand(SlashCommand):
    name = "save"
    description = "Export current conversation to a Markdown file"
    usage = "/save <file>"
    category = "Lifecycle"

    async def execute(self, args: str, ctx: dict[str, Any]) -> SlashResult:
        filepath = args.strip()
        if not filepath:
            return SlashResult(text="Usage: /save <filename.md>", is_error=True)

        agent = ctx.get("agent")
        if not agent or not hasattr(agent, "context"):
            return SlashResult(text="No conversation to save.", is_error=True)

        history = agent.context.conversation_history
        lines = [f"# Copanion Conversation\n"]
        for msg in history:
            role = msg.role.value if hasattr(msg.role, "value") else str(msg.role)
            lines.append(f"## {role.title()}\n\n{msg.content}\n")

        try:
            path = os.path.expanduser(filepath)
            with open(path, "w", encoding="utf-8") as f:
                f.write("\n".join(lines))
            return SlashResult(text=f"✓ Saved conversation to {path} ({len(history)} messages).")
        except Exception as e:
            return SlashResult(text=f"Failed to save: {e}", is_error=True)
