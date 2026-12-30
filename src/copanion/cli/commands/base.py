"""Slash command base class and registry."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass
class SlashResult:
    """Result returned by a slash command."""
    text: str = ""
    is_error: bool = False
    should_exit: bool = False


class SlashCommand(ABC):
    """Base class for all slash commands."""
    name: str
    aliases: list[str] = []
    description: str = ""
    usage: Optional[str] = None
    category: str = "General"
    # True when ``argument_choices`` has something to offer after the name.
    completes_argument: bool = False
    # True when the command can also be used during a turn.
    while_running: bool = False

    async def argument_choices(self, context: dict[str, Any]) -> list[tuple[str, str]]:
        """Values the argument can take, each with a short note, for completion."""
        return []

    @abstractmethod
    async def execute(self, args: str, context: dict[str, Any]) -> SlashResult:
        """Execute the command. *context* provides access to the REPL state."""
        ...
