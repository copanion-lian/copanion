"""Agent inspection commands: /model, /effort, /tools, /skills, /memory, /mcp."""

from __future__ import annotations

from difflib import get_close_matches
from typing import Any

from copanion.cli.commands.base import SlashCommand, SlashResult
from copanion.cli.model_choice import effort_name

# A gateway can list hundreds of models; completion reaches the rest.
MODELS_SHOWN = 40


def _tokens(count: int | None) -> str:
    """128000 -> ``128K context``, 1047576 -> ``1M context``."""
    if not count:
        return ""
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}".removesuffix(".0") + "M context"
    return f"{round(count / 1000)}K context"


def _model_entries(models: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """Ids with their context sizes: on every row or, as in the web UI, on none."""
    notes = [_tokens(model["context_window"]) for model in models]
    return [
        (model["id"], note if all(notes) else "") for model, note in zip(models, notes)
    ]


def _rows(entries: list[tuple[str, str]], current: str) -> list[str]:
    """One line per choice, the current one marked, notes in a column."""
    width = max((len(value) for value, _ in entries), default=0)
    return [
        f"  {'●' if value == current else ' '} {value:<{width}}  {note}".rstrip()
        for value, note in entries
    ]


class ModelCommand(SlashCommand):
    name = "model"
    aliases = ["m"]
    description = "Show or switch LLM model"
    usage = "/model [name]"
    category = "Agent"
    completes_argument = True

    async def argument_choices(self, ctx: dict[str, Any]) -> list[tuple[str, str]]:
        choice = ctx.get("model_choice")
        if choice is None:
            return []
        return _model_entries((await choice.catalog.get())["models"])

    async def execute(self, args: str, ctx: dict[str, Any]) -> SlashResult:
        from copanion.utils.config import get_settings

        # The live client is the source of truth: settings only seed it at
        # startup, so changing OPENAI_MODEL alone does not switch anything.
        llm_client = getattr(ctx.get("agent"), "llm_client", None)

        if not args.strip():
            current = getattr(llm_client, "model", None)
            if not isinstance(current, str) or not current:
                current = get_settings().openai_model
            lines = [f"Current model: {current}"]
            choice = ctx.get("model_choice")
            if choice is not None:
                lines += await self._list(choice, current)
            return SlashResult(text="\n".join(lines))

        # Switch model at runtime
        import os
        new_model, notes = await self._look_up(args.strip(), ctx.get("model_choice"))
        use_model = getattr(llm_client, "use_model", None)
        if not callable(use_model) or not use_model(new_model):
            return SlashResult(
                text="Cannot switch model: the active LLM client does not support it.",
                is_error=True,
            )
        # Keep settings-derived readers (and clients built later) in step.
        os.environ["OPENAI_MODEL"] = new_model
        choice = ctx.get("model_choice")
        if choice is not None and choice.picked_effort and not choice.run_effort():
            notes.append(
                f"It does not offer reasoning effort {effort_name(choice.picked_effort)}, "
                f"so it runs at {effort_name(choice.current_effort())}."
            )
        text = f"✓ Model switched to {new_model} (takes effect on next turn)."
        return SlashResult(text="\n  ".join([text, *notes]))

    async def _list(self, choice: Any, current: str) -> list[str]:
        listing = await choice.catalog.get()
        entries = _model_entries(listing["models"])
        lines = [f"Reasoning effort: {effort_name(choice.current_effort())}"]
        if listing["error"]:
            lines.append(f"{listing['error']}.")
        if len(entries) > 1:
            lines += ["", *_rows(entries[:MODELS_SHOWN], current)]
            if len(entries) > MODELS_SHOWN:
                lines.append(f"    and {len(entries) - MODELS_SHOWN} more: type /model and part of a name")
        return [*lines, "", "Switch with /model <name>, or /effort <level>."]

    async def _look_up(self, name: str, choice: Any) -> tuple[str, list[str]]:
        """The listed spelling of ``name``, with a note when it is not listed.

        An unlisted name is still used: an endpoint may serve more than it
        lists, and one that gives no list says nothing about the name.
        """
        if choice is None:
            return name, []
        listing = await choice.catalog.get()
        ids = [model["id"] for model in listing["models"]]
        listed = next((i for i in ids if i.lower() == name.lower()), None)
        if listed or listing["source"] != "endpoint":
            return listed or name, []
        close = get_close_matches(name, ids, n=1)
        hint = f" Did you mean {close[0]}?" if close else " /model shows the list."
        return name, [f"This name is not in the model list.{hint}"]


class EffortCommand(SlashCommand):
    name = "effort"
    description = "Show or set the reasoning effort"
    usage = "/effort [level]"
    category = "Agent"
    completes_argument = True

    @staticmethod
    def _takes_effort(choice: Any, listing: dict[str, Any]) -> bool:
        return not any(
            model["id"] == choice.model and model["reasoning"] == "unsupported"
            for model in listing["models"]
        )

    @staticmethod
    def _entries(choice: Any) -> list[tuple[str, str]]:
        notes = {"disabled": "the model's own default", "none": "no reasoning"}
        return [(effort_name(level), notes.get(level, "")) for level in choice.efforts()]

    async def argument_choices(self, ctx: dict[str, Any]) -> list[tuple[str, str]]:
        choice = ctx.get("model_choice")
        if choice is None or not self._takes_effort(choice, await choice.catalog.get()):
            return []
        return self._entries(choice)

    async def execute(self, args: str, ctx: dict[str, Any]) -> SlashResult:
        choice = ctx.get("model_choice")
        if choice is None:
            return SlashResult(text="Reasoning effort is not available here.", is_error=True)
        # The levels come with the model list.
        if not self._takes_effort(choice, await choice.catalog.get()):
            return SlashResult(text=f"{choice.model} does not take a reasoning effort.")
        entries = self._entries(choice)
        if not args.strip():
            current = effort_name(choice.current_effort())
            return SlashResult(text="\n".join([
                f"Reasoning effort: {current} ({choice.model})", "",
                *_rows(entries, current), "", "Switch with /effort <level>.",
            ]))
        if not choice.pick_effort(args):
            levels = ", ".join(level for level, _ in entries)
            return SlashResult(
                text=f"{choice.model} does not offer '{args.strip()}'. Choose one of: {levels}.",
                is_error=True,
            )
        level = effort_name(choice.current_effort())
        return SlashResult(text=f"✓ Reasoning effort set to {level} (takes effect on next turn).")


class ToolsCommand(SlashCommand):
    name = "tools"
    description = "List loaded tools"
    category = "Agent"

    async def execute(self, args: str, ctx: dict[str, Any]) -> SlashResult:
        agent = ctx.get("agent")
        if not agent:
            return SlashResult(text="Agent not available.", is_error=True)

        tools = getattr(agent, "tools", {})
        if not tools:
            return SlashResult(text="No tools loaded.")

        # Group by module
        groups: dict[str, list[str]] = {}
        for name, tool in tools.items():
            module = type(tool).__module__
            # Extract short group name
            if "browser" in module:
                grp = "Browser"
            elif "shell" in module:
                grp = "Shell"
            elif "file" in module:
                grp = "File"
            elif "search" in module:
                grp = "Search"
            elif "skill" in module:
                grp = "Skills"
            elif "mcp" in module or "proxy" in module:
                grp = "MCP"
            else:
                grp = "Other"
            groups.setdefault(grp, []).append(name)

        lines = [f"{len(tools)} tools loaded:"]
        for grp in sorted(groups):
            names = ", ".join(sorted(groups[grp]))
            lines.append(f"  {grp}: {names}")
        return SlashResult(text="\n".join(lines))


class SkillsCommand(SlashCommand):
    name = "skills"
    description = "List available skills"
    category = "Agent"

    async def execute(self, args: str, ctx: dict[str, Any]) -> SlashResult:
        skill_exec = ctx.get("skill_executor")
        if not skill_exec:
            return SlashResult(text="Skill system not available.")

        registry = getattr(skill_exec, "registry", None)
        if not registry:
            return SlashResult(text="No skill registry found.")

        skills = getattr(registry, "skills", {})
        if not skills:
            return SlashResult(text="No skills registered.")

        active = getattr(skill_exec, "active_skill_name", None)
        lines = ["Available skills:"]
        for name in sorted(skills):
            marker = " (active)" if name == active else ""
            lines.append(f"  • {name}{marker}")
        return SlashResult(text="\n".join(lines))


class MemoryCommand(SlashCommand):
    name = "memory"
    aliases = ["mem"]
    description = "Show memory status"
    usage = "/memory [on|off|show]"
    category = "Agent"

    async def execute(self, args: str, ctx: dict[str, Any]) -> SlashResult:
        mm = ctx.get("memory_manager")
        if not mm:
            return SlashResult(text="Memory system is disabled.")

        arg = args.strip().lower()
        if arg == "show":
            wm = getattr(mm, "_working_memory", [])
            summary = mm.get_working_memory_summary() if hasattr(mm, "get_working_memory_summary") else ""
            lines = [f"Working memory: {len(wm)} episodes"]
            if summary:
                lines.append(f"Summary: {summary[:300]}")
            return SlashResult(text="\n".join(lines))

        return SlashResult(text=f"Memory is enabled. Use /memory show for details.")


class McpCommand(SlashCommand):
    name = "mcp"
    description = "Show MCP server status"
    category = "Agent"

    async def execute(self, args: str, ctx: dict[str, Any]) -> SlashResult:
        mcp_mgr = ctx.get("mcp_manager")
        if not mcp_mgr:
            return SlashResult(text="MCP is not enabled.")

        servers = getattr(mcp_mgr, "_servers", {})
        if not servers:
            return SlashResult(text="No MCP servers configured.")

        lines = [f"{len(servers)} MCP server(s):"]
        for name, info in servers.items():
            status = "connected" if getattr(info, "connected", False) else "configured"
            lines.append(f"  • {name} ({status})")
        return SlashResult(text="\n".join(lines))
