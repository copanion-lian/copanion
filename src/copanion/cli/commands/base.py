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

    @abstractmethod
    async def execute(self, args: str, context: dict[str, Any]) -> SlashResult:
        """Execute the command. *context* provides access to the REPL state."""
        ...
