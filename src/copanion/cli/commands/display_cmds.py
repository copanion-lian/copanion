"""Display commands: /help, /verbose, /debug, /multiline, /context."""

from __future__ import annotations

from typing import Any

from copanion.cli.commands.base import SlashCommand, SlashResult


class HelpCommand(SlashCommand):
    name = "help"
    aliases = ["h", "?"]
    description = "List all commands or describe one"
    usage = "/help [cmd]"
    category = "Help"

    async def execute(self, args: str, ctx: dict[str, Any]) -> SlashResult:
        registry = ctx.get("command_registry")
        if not registry:
            return SlashResult(text="Command registry unavailable.", is_error=True)
        text = registry.format_help(args.strip() if args.strip() else None)
        return SlashResult(text=text)


class VerboseCommand(SlashCommand):
    name = "verbose"
    aliases = ["v"]
    description = "Toggle verbose mode (show thinking + full tool output)"
    usage = "/verbose"
    category = "Display"

    async def execute(self, args: str, ctx: dict[str, Any]) -> SlashResult:
        renderer = ctx.get("renderer")
        if renderer and hasattr(renderer, "verbose"):
            renderer.verbose = not renderer.verbose
            state = "on" if renderer.verbose else "off"
            return SlashResult(text=f"✓ Verbose mode {state}.")
        return SlashResult(text="Verbose toggle not available in this renderer.")


class DebugCommand(SlashCommand):
    name = "debug"
    description = "Toggle debug logging"
    category = "Display"

    async def execute(self, args: str, ctx: dict[str, Any]) -> SlashResult:
        from copanion.cli.chat import _chat_console_log_config
        from copanion.utils.config import get_settings
        from copanion.utils.logger import setup_logging

        current = ctx.get("debug", False)
        new_val = not current
        ctx["debug"] = new_val
        level, sink = _chat_console_log_config(new_val)
        settings = get_settings()
        setup_logging(
            level=level,
            format_type=settings.log_format,
            log_file=settings.log_file,
            sink=sink,
            file_level="DEBUG" if new_val else settings.log_level,
        )
        return SlashResult(text=f"✓ Debug logging {'enabled' if new_val else 'disabled'}.")


class MultilineCommand(SlashCommand):
    name = "multiline"
    aliases = ["ml"]
    description = "Toggle multi-line input mode"
    category = "Display"

    async def execute(self, args: str, ctx: dict[str, Any]) -> SlashResult:
        handler = ctx.get("input_handler")
        if handler and hasattr(handler, "toggle_multiline"):
            new_val = handler.toggle_multiline()
            mode = (
                "on (Enter inserts line breaks; Alt+Enter submits)"
                if new_val
                else "off (Enter submits; Alt+Enter inserts a line break)"
            )
            return SlashResult(text=f"✓ Multi-line mode {mode}.")
        return SlashResult(text="Multi-line toggle not available.", is_error=True)


class ContextCommand(SlashCommand):
    name = "context"
    description = "Show token usage and context window stats"
    category = "Display"

    async def execute(self, args: str, ctx: dict[str, Any]) -> SlashResult:
        agent = ctx.get("agent")
        if not agent or not hasattr(agent, "context"):
            return SlashResult(text="No agent context available.", is_error=True)

        history = agent.context.conversation_history
        actions = agent.context.action_history
        # Rough token estimate
        total_chars = sum(len(m.content) for m in history)
        est_tokens = total_chars // 4

        lines = [
            f"Conversation messages: {len(history)}",
            f"Tool calls: {len(actions)}",
            f"Estimated tokens: ~{est_tokens:,}",
        ]
        return SlashResult(text="\n".join(lines))


class EnvCommand(SlashCommand):
    name = "env"
    description = "Show loaded config summary"
    category = "Info"

    async def execute(self, args: str, ctx: dict[str, Any]) -> SlashResult:
        from copanion.utils.config import get_settings
        s = get_settings()
        lines = [
            f"Model: {s.openai_model}",
            f"API type: {s.api_type}",
            f"Memory: {'enabled' if s.memory_enabled else 'disabled'}",
            f"File base: {s.file_base_path}",
            f"Max steps: {s.agent_max_steps}",
        ]
        return SlashResult(text="\n".join(lines))


class VersionCommand(SlashCommand):
    name = "version"
    description = "Show version information"
    category = "Info"

    async def execute(self, args: str, ctx: dict[str, Any]) -> SlashResult:
        try:
            from importlib.metadata import version
            v = version("copanion")
        except Exception:
            v = "unknown"
        return SlashResult(text=f"copanion {v}")
