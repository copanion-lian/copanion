"""Agent inspection commands: /model, /tools, /skills, /memory, /mcp."""

from __future__ import annotations

from typing import Any

from copanion.cli.commands.base import SlashCommand, SlashResult


class ModelCommand(SlashCommand):
    name = "model"
    aliases = ["m"]
    description = "Show or switch LLM model"
    usage = "/model [name]"
    category = "Agent"

    async def execute(self, args: str, ctx: dict[str, Any]) -> SlashResult:
        from copanion.utils.config import get_settings

        # The live client is the source of truth: settings only seed it at
        # startup, so changing OPENAI_MODEL alone does not switch anything.
        llm_client = getattr(ctx.get("agent"), "llm_client", None)

        if not args.strip():
            current = getattr(llm_client, "model", None)
            if not isinstance(current, str) or not current:
                current = get_settings().openai_model
            return SlashResult(text=f"Current model: {current}")

        # Switch model at runtime
        import os
        new_model = args.strip()
        use_model = getattr(llm_client, "use_model", None)
        if not callable(use_model) or not use_model(new_model):
            return SlashResult(
                text="Cannot switch model: the active LLM client does not support it.",
                is_error=True,
            )
        # Keep settings-derived readers (and clients built later) in step.
        os.environ["OPENAI_MODEL"] = new_model
        return SlashResult(text=f"✓ Model switched to {new_model} (takes effect on next turn).")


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
