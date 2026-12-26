"""Display commands: /help, /verbose, /debug, /multiline, /context."""

from __future__ import annotations

import re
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


_CONTEXT_PARTS = {
    "system_prompt": "System prompt",
    "tools": "Built-in tools",
    "mcp_tools": "MCP tools",
    "skills": "Skills",
    "memory": "Memory",
    "messages": "Messages",
}


def _context_lines(usage: dict[str, Any]) -> list[str]:
    """The context window as of the last model call, one line per part."""
    used, window = usage["used"], usage["window"]
    rows = [
        (_CONTEXT_PARTS.get(part["id"], part["id"]), part["tokens"])
        for part in usage["parts"]
        if part["tokens"]
    ]
    rows.append(("Free space", max(0, window - used)))
    source = usage["window_source"]
    assumed = " (assumed: this model's size is not known)" if source == "assumed" else ""
    lines = [
        f"Context: {used:,} of {window:,} tokens, {used / window:.0%} used{assumed}",
        *(f"  {name:<14}  {tokens:>9,}  {tokens / window:>5.1%}" for name, tokens in rows),
    ]
    if usage["compact_at"]:
        lines.append(f"Older messages are summarized at {usage['compact_at']:,} tokens.")
    lines.append("The total is from the last model call; the parts are estimates.")
    return lines


def _parse_tokens(text: str) -> int | None:
    """``200k`` -> 200000, ``1m`` -> 1000000, ``auto`` -> ``None``."""
    raw = text.strip().lower().replace(",", "").replace("_", "")
    if raw == "auto":
        return None
    match = re.fullmatch(r"(\d+(?:\.\d+)?)([km]?)", raw)
    if not match:
        raise ValueError(f"'{text}' is not a number of tokens. Use something like 200k, or auto.")
    return round(float(match[1]) * {"": 1, "k": 1_000, "m": 1_000_000}[match[2]])


class ContextCommand(SlashCommand):
    name = "context"
    description = "Show what fills the context, or set its limits"
    usage = "/context [compact|window] [tokens|auto]"
    category = "Display"
    completes_argument = True

    async def argument_choices(self, ctx: dict[str, Any]) -> list[tuple[str, str]]:
        choice = ctx.get("model_choice")
        if choice is None:
            return []
        choices = [("compact auto", "summarize older messages at the usual point")]
        choices += [(f"compact {size}", "") for size in ("80k", "100k", "150k", "200k", "300k", "400k")]
        if not choice.window_is_known:
            choices.append(("window auto", f"how much {choice.model} takes is not known"))
            choices += [(f"window {size}", "") for size in ("200k", "272k", "400k", "1m")]
        return choices

    def _set(self, args: str, choice: Any) -> SlashResult:
        what, _, value = args.strip().partition(" ")
        what = what.lower()
        if choice is None:
            return SlashResult(text="The context settings are not available here.", is_error=True)
        if what not in ("compact", "window") or not value.strip():
            return SlashResult(text=f"Usage: {self.usage}", is_error=True)
        if what == "window" and choice.window_is_known:
            return SlashResult(text=f"The window size of {choice.model} is known and cannot be set.", is_error=True)
        try:
            tokens = _parse_tokens(value)
            (choice.pick_compact_at if what == "compact" else choice.pick_context_window)(tokens)
        except ValueError as error:
            return SlashResult(text=str(error), is_error=True)
        shown = f"{tokens:,} tokens" if tokens else "auto"
        label = "Auto-compact point" if what == "compact" else f"Window size of {choice.model}"
        return SlashResult(text=f"✓ {label} set to {shown} (takes effect on next turn).")

    async def execute(self, args: str, ctx: dict[str, Any]) -> SlashResult:
        choice = ctx.get("model_choice")
        if args.strip():
            return self._set(args, choice)
        agent = ctx.get("agent")
        if not agent or not hasattr(agent, "context"):
            return SlashResult(text="No agent context available.", is_error=True)

        history = agent.context.conversation_history
        actions = agent.context.action_history
        lines = [
            f"Conversation messages: {len(history)}",
            f"Tool calls: {len(actions)}",
        ]
        usage = getattr(agent.context, "usage", None)
        if usage:
            lines += ["", *_context_lines(usage)]
        else:
            # Nothing sent to the model yet: a rough estimate of what is there.
            est_tokens = sum(len(m.content) for m in history) // 4
            lines.append(f"Estimated tokens: ~{est_tokens:,}")
        if choice is not None:
            for label, tokens in (("Auto-compact point", choice.compact_at), ("Window size", choice.context_window)):
                if tokens:
                    lines.append(f"{label} set to {tokens:,} tokens.")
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
