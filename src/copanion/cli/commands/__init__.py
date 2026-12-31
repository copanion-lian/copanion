"""Slash command registry and dispatch."""

from __future__ import annotations

from typing import Any

from copanion.cli.commands.base import SlashCommand, SlashResult


class SlashCommandRegistry:
    """Stores and dispatches slash commands."""

    def __init__(self) -> None:
        self._commands: dict[str, SlashCommand] = {}
        self._alias_map: dict[str, str] = {}

    def register(self, command: SlashCommand) -> None:
        self._commands[command.name] = command
        for alias in getattr(command, "aliases", []):
            self._alias_map[alias] = command.name

    def _resolve_name(self, raw_input: str) -> str:
        """Extract and alias-resolve the leading command name from raw input."""
        raw = raw_input.lstrip("/").strip()
        parts = raw.split(None, 1)
        name = parts[0].lower() if parts else ""
        return self._alias_map.get(name, name)

    def is_known_command(self, raw_input: str) -> bool:
        """Return True only if the leading ``/word`` maps to a registered command.

        Used to distinguish real slash commands from text that merely starts
        with ``/`` (e.g. an absolute filesystem path like ``/home/...``), which
        should be treated as a normal message instead of an unknown command.
        """
        return self._resolve_name(raw_input) in self._commands

    def works_while_running(self, raw_input: str) -> bool:
        command = self._commands.get(self._resolve_name(raw_input))
        return command is not None and command.while_running

    def completes_argument(self, line: str) -> bool:
        """True when ``line`` is a command name, a space and at most one word."""
        return self._argument_command(line) is not None

    def _argument_command(self, line: str) -> SlashCommand | None:
        text = line.lstrip()
        name, space, argument = text.partition(" ")
        if not text.startswith("/") or not space or " " in argument.strip():
            return None
        command = self._commands.get(self._resolve_name(name))
        return command if command is not None and command.completes_argument else None

    async def argument_choices(self, line: str, context: dict[str, Any]) -> list[tuple[str, str]]:
        command = self._argument_command(line)
        return await command.argument_choices(context) if command is not None else []

    async def dispatch(self, raw_input: str, context: dict[str, Any]) -> SlashResult:
        """Parse and execute a ``/command args`` string."""
        raw = raw_input.lstrip("/").strip()
        parts = raw.split(None, 1)
        name = parts[0].lower() if parts else ""
        args = parts[1] if len(parts) > 1 else ""

        # Resolve alias
        name = self._alias_map.get(name, name)

        cmd = self._commands.get(name)
        if not cmd:
            return SlashResult(text=f"Unknown command: /{name}. Type /help for a list.", is_error=True)
        return await cmd.execute(args, context)

    def command_names(self) -> list[str]:
        return sorted(self._commands.keys())

    def get_description(self, name: str) -> str:
        cmd = self._commands.get(name)
        return cmd.description if cmd else ""

    def format_help(self, specific_cmd: str | None = None) -> str:
        if specific_cmd:
            name = self._alias_map.get(specific_cmd, specific_cmd)
            cmd = self._commands.get(name)
            if not cmd:
                return f"Unknown command: /{specific_cmd}"
            usage = cmd.usage or f"/{cmd.name}"
            aliases = ", ".join(f"/{a}" for a in getattr(cmd, "aliases", []))
            alias_str = f"  (aliases: {aliases})" if aliases else ""
            return f"{usage}{alias_str}\n  {cmd.description}"

        # Group by category
        by_cat: dict[str, list[SlashCommand]] = {}
        for cmd in self._commands.values():
            by_cat.setdefault(cmd.category, []).append(cmd)

        lines = ["Available commands:\n"]
        for cat in sorted(by_cat):
            lines.append(f"  {cat}")
            for cmd in sorted(by_cat[cat], key=lambda c: c.name):
                usage = cmd.usage or f"/{cmd.name}"
                lines.append(f"    {usage:<28s} {cmd.description}")
            lines.append("")
        return "\n".join(lines)
