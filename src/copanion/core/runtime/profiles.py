"""Declarative agent profiles and tool-pack selection."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Optional


@dataclass(frozen=True)
class ToolPack:
    """Named tool-pack policy.

    ``allowed_names=None`` means the pack is compatibility-preserving and does
    not filter the current Agent tool registry.
    """

    name: str
    allowed_names: Optional[frozenset[str]] = None
    denied_names: frozenset[str] = frozenset()

    def allows(self, tool_name: str) -> bool:
        if tool_name in self.denied_names:
            return False
        if self.allowed_names is None:
            return True
        return tool_name in self.allowed_names


@dataclass(frozen=True)
class AgentProfile:
    """Named runtime personality/policy bundle.

    Profiles are the public knob users and surfaces should select. A profile
    chooses the loop strategy plus prompt, tool, memory, guard, and completion
    policies. This keeps user-facing role switches above lower-level strategy
    names such as ``react`` or ``bounded_conversation``.
    """

    name: str
    loop_name: str = "react"
    prompt_policy: str = "research_copilot"
    tool_packs: tuple[str, ...] = ("legacy_default",)
    memory_policy: str = "enabled"
    guard_policy: str = "default"
    completion_policy: str = "default"
    max_steps: Optional[int] = None
    metadata: Mapping[str, Any] = field(default_factory=dict)

    @property
    def uses_legacy_tool_pack(self) -> bool:
        return "legacy_default" in self.tool_packs


TOOL_PACKS: Mapping[str, ToolPack] = {
    "legacy_default": ToolPack(name="legacy_default"),
    "companion_safe": ToolPack(
        name="companion_safe",
        allowed_names=frozenset(
            {
                "ask_human",
                "respond_to_human",
                "web_search",
                "get_text",
                "get_page_markdown",
                "navigate",
                "screenshot",
                "create_schedule",
                "list_schedules",
                "read_preferences",
                "write_preference",
                "set_cost_budget",
                "set_time_budget",
            }
        ),
        denied_names=frozenset(
            {
                "execute_command",
                "write_file",
                "delete_file",
                "grant_write_access",
                "spawn_subagent",
            }
        ),
    ),
    "interviewer": ToolPack(
        name="interviewer",
        allowed_names=frozenset(
            {
                "ask_human",
                "respond_to_human",
                "read_preferences",
                "write_preference",
                "set_cost_budget",
                "set_time_budget",
            }
        ),
    ),
}


PROFILES: Mapping[str, AgentProfile] = {
    "super_assistant": AgentProfile(
        name="super_assistant",
        loop_name="react",
        prompt_policy="research_copilot",
        tool_packs=("legacy_default",),
        memory_policy="enabled",
        guard_policy="default",
        completion_policy="default",
    ),
    "social_companion": AgentProfile(
        name="social_companion",
        loop_name="bounded_conversation",
        prompt_policy="companion",
        tool_packs=("companion_safe",),
        memory_policy="enabled",
        guard_policy="bounded",
        completion_policy="bounded",
        max_steps=4,
    ),
    "realtime_interviewer": AgentProfile(
        name="realtime_interviewer",
        loop_name="fixed_workflow",
        prompt_policy="interviewer",
        tool_packs=("interviewer",),
        memory_policy="session",
        guard_policy="workflow",
        completion_policy="workflow",
        max_steps=12,
        metadata={"workflow": "realtime_interviewer"},
    ),
}

REMOVED_PROFILE_ALIASES: Mapping[str, str] = {
    # Keep a short compatibility bridge for old configs/prompts while removing
    # ``research_copilot`` as a public profile name. The prompt policy can keep
    # that internal name until a separate prompt-policy rename is intentional.
    "research_copilot": "super_assistant",
}


_SWITCH_RE = re.compile(
    r"^\s*/(?:switch_role|switch_profile|profile)\s+([A-Za-z][\w-]*)\s*(.*)$",
    re.IGNORECASE | re.DOTALL,
)


def normalize_profile_name(name: Optional[str]) -> str:
    """Normalize user/config profile names to registry keys.

    Empty values fall back to ``super_assistant`` and hyphens become
    underscores so CLI-friendly names resolve to the same profile ids.
    """

    raw = (name or "super_assistant").strip().lower()
    raw = raw.replace("-", "_")
    return raw or "super_assistant"


def get_profile(name: Optional[str]) -> AgentProfile:
    """Resolve a profile name, including removed aliases, to a profile object.

    Unknown names intentionally fall back to ``super_assistant`` so a typo or
    stale config cannot prevent the agent from running. Removed public aliases
    may warn and map to their replacement during migration windows.
    """

    normalized = normalize_profile_name(name)
    replacement = REMOVED_PROFILE_ALIASES.get(normalized)
    if replacement is not None:
        try:
            from loguru import logger

            logger.warning(
                "Agent profile 'research_copilot' was removed; "
                "using 'super_assistant'."
            )
        except Exception:
            pass
        normalized = replacement
    return PROFILES.get(normalized, PROFILES["super_assistant"])


def parse_profile_switch(task: str) -> tuple[Optional[str], str]:
    """Parse `/switch_role <profile> [task]` style commands.

    The parser only recognizes an explicit command at the start of the task. It
    returns the normalized requested profile plus the remaining task text so
    ``AgentLoop`` can switch profiles without leaking command text into the
    model prompt.
    """

    match = _SWITCH_RE.match(task or "")
    if not match:
        return None, task
    profile_name = normalize_profile_name(match.group(1))
    remainder = (match.group(2) or "").strip()
    return profile_name, remainder


def select_profile(
    *,
    task: str,
    settings: Any = None,
    current_profile: Optional[str] = None,
) -> tuple[AgentProfile, str, bool]:
    """Resolve the active profile and return ``(profile, task, switched)``.

    Precedence is explicit command, current live profile, configured default,
    then ``super_assistant`` fallback. The returned task text has any switch
    command removed.
    """

    requested, stripped_task = parse_profile_switch(task)
    if requested:
        return get_profile(requested), stripped_task, True
    configured = getattr(settings, "agent_profile", None) if settings is not None else None
    return get_profile(current_profile or configured), task, False


def allowed_tool_names_for_profile(
    profile: AgentProfile,
    available_names: Iterable[str],
) -> Optional[set[str]]:
    """Return allowed tool names, or ``None`` when no filtering is needed.

    ``None`` means compatibility mode: the profile intentionally leaves the
    current Agent tool registry untouched. A concrete set means the tool runtime
    should block everything else before execution.
    """

    if profile.uses_legacy_tool_pack:
        return None
    available = set(available_names)
    allowed: set[str] = set()
    denied: set[str] = set()
    for pack_name in profile.tool_packs:
        pack = TOOL_PACKS.get(pack_name)
        if pack is None:
            continue
        denied.update(pack.denied_names)
        if pack.allowed_names is None:
            allowed.update(available)
        else:
            allowed.update(pack.allowed_names & available)
    return allowed - denied
