"""Subagent type definitions.

The main agent can spawn a scoped subagent via ``spawn_subagent`` (see
``copanion.tools.subagent``). Each subagent is parameterised by a
``SubagentConfig`` built at spawn time from the LLM's tool-call
arguments:

- ``read_only`` — restricts the tool set to read-only tools.
- ``system_prompt`` — custom addendum appended to the base system prompt.
- ``prompt`` — self-contained task instructions.

There is no fixed registry of agent types. The LLM decides what the
subagent should do and how it should behave.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Optional, Set


@dataclass(frozen=True)
class SubagentConfig:
    """Runtime configuration for a spawned subagent.

    Built from the LLM's ``spawn_subagent`` tool-call arguments.
    Not a registry entry — each spawn creates a fresh config.

    Attributes:
        read_only: If True, the subagent only gets read-only tools.
            If False, it inherits the parent's full tool set.
        inherit_skills: If True, the subagent inherits the parent's
            skill registry and can activate/deactivate skills.
            Each subagent gets its own SkillExecutor instance
            (independent activation state).
        system_prompt: Custom system-prompt addendum describing the
            subagent's role / constraints. Appended to the base
            system prompt.
        description: Short label for logging.
        max_steps: Agentic-loop step cap.
        max_concurrency: Per-level tool-concurrency cap.
        max_cost_fraction: Optional fraction of the parent's remaining task
            budget available to this subagent. Spend still accrues to the shared
            parent meter.
        workspace_root: Optional existing isolated workspace below the parent's
            ``subagents/`` directory. The child runtime binds to it before its
            first model turn instead of allocating another workspace.
        inherit_memory: Whether the subagent sees the parent's
            memory store. Always False for now (isolation).
    """

    read_only: bool = False
    inherit_skills: bool = False
    system_prompt: str = ""
    description: str = ""
    max_steps: int = 80
    max_concurrency: int = 10
    max_cost_fraction: Optional[float] = None
    workspace_root: Optional[str] = None
    inherit_memory: bool = False


# ── Read-only tool set ─────────────────────────────────────────────────
# Used when ``read_only=True``. Only tools that don't mutate state.

READ_ONLY_TOOLS: Set[str] = {
    "read_file",
    "list_directory",
    "find_file",
    "web_search",
    "academic_search",
    "get_text",
    "get_page_markdown",
    "navigate",
    "screenshot",
    "fetch_pdf",
}

# Default system-prompt addendum when the LLM doesn't supply one.
_DEFAULT_SYSTEM_PROMPT = (
    "\n\nYou are a *subagent* spawned by the main agent to handle a "
    "scoped task. Focus tightly on the instructions you were given, "
    "don't expand scope, and return a single concise summary when done."
)


def build_subagent_config(
    *,
    read_only: bool = False,
    inherit_skills: bool = False,
    system_prompt: str = "",
    description: str = "",
    max_cost_fraction: Optional[float] = None,
    workspace_root: Optional[str] = None,
) -> SubagentConfig:
    """Build a ``SubagentConfig`` from LLM tool-call arguments.

    Applies defaults and sanitisation.
    """
    effective_prompt = system_prompt.strip() if system_prompt else ""
    if not effective_prompt:
        if read_only:
            effective_prompt = (
                "\n\nYou are a *read-only subagent*. You have read-only tools. "
                "Your job is to gather information and return a well-structured "
                "summary — do not attempt to write files or run mutating commands."
            )
        else:
            effective_prompt = _DEFAULT_SYSTEM_PROMPT

    return SubagentConfig(
        read_only=read_only,
        inherit_skills=inherit_skills,
        system_prompt=effective_prompt,
        description=description,
        max_cost_fraction=(
            max(0.0, min(float(max_cost_fraction), 1.0))
            if max_cost_fraction is not None
            else None
        ),
        workspace_root=(str(workspace_root).strip() if workspace_root else None),
    )
