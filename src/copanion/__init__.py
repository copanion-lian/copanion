"""Copanion - A generalist AI agent with LLM-driven agentic loop."""

__version__ = "0.1.0"
__author__ = "Copanion Team"

from copanion.core import (
    Agent,
    Tool,
    Context,
    Message,
    MessageRole,
    ToolCall,
    AgentState,
)
from copanion.llm import LLMClient, OpenAIClient
from copanion.tools import (
    BaseTool,
    ToolRegistry,
    get_registry,
    register_tool,
    unregister_tool,
    get_tool,
    get_all_tools,
)
from copanion.skills import (
    Skill,
    SkillLoader,
    SkillRegistry,
    SkillExecutor,
    get_skill_registry,
)
from copanion.utils import Settings, get_settings, setup_logging

__all__ = [
    # Core
    "Agent",
    "Tool",
    "Context",
    "Message",
    "MessageRole",
    "ToolCall",
    "AgentState",
    # LLM
    "LLMClient",
    "OpenAIClient",
    # Tools
    "BaseTool",
    "ToolRegistry",
    "get_registry",
    "register_tool",
    "unregister_tool",
    "get_tool",
    "get_all_tools",
    # Skills (file-based, Anthropic-style)
    "Skill",
    "SkillLoader",
    "SkillRegistry",
    "SkillExecutor",
    "get_skill_registry",
    # Utils
    "Settings",
    "get_settings",
    "setup_logging",
]
