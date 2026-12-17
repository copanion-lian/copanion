"""Tool registry system."""

from typing import Any, Dict, List, Optional

from loguru import logger

from copanion.tools.base import BaseTool as Tool
from copanion.core.exceptions import ToolNotFoundError, ToolRegistrationError


class ToolRegistry:
    """Registry for managing tools."""

    def __init__(self):
        """Initialize tool registry."""
        self.tools: Dict[str, Tool] = {}
        self.categories: Dict[str, List[str]] = {}

    def register(
        self,
        tool: Tool,
        category: str = "general",
    ) -> None:
        """Register a tool.

        Args:
            tool: Tool to register
            category: Tool category

        Raises:
            ToolRegistrationError: If tool already registered
        """
        if tool.name in self.tools:
            raise ToolRegistrationError(f"Tool already registered: {tool.name}")

        self.tools[tool.name] = tool

        if category not in self.categories:
            self.categories[category] = []
        self.categories[category].append(tool.name)

        logger.debug(f"Tool registered: {tool.name} (category: {category})")

    def unregister(self, tool_name: str) -> None:
        """Unregister a tool.

        Args:
            tool_name: Name of tool to unregister

        Raises:
            ToolNotFoundError: If tool not found
        """
        if tool_name not in self.tools:
            raise ToolNotFoundError(f"Tool not found: {tool_name}")

        del self.tools[tool_name]

        # Remove from categories
        for category_tools in self.categories.values():
            if tool_name in category_tools:
                category_tools.remove(tool_name)

        logger.debug(f"Tool unregistered: {tool_name}")

    def get(self, tool_name: str) -> Optional[Tool]:
        """Get a tool by name.

        Args:
            tool_name: Name of tool

        Returns:
            Tool or None if not found
        """
        return self.tools.get(tool_name)

    def get_all(self) -> Dict[str, Tool]:
        """Get all tools.

        Returns:
            Dictionary of all tools
        """
        return self.tools.copy()

    def get_by_category(self, category: str) -> Dict[str, Tool]:
        """Get tools by category.

        Args:
            category: Category name

        Returns:
            Dictionary of tools in category
        """
        tool_names = self.categories.get(category, [])
        return {name: self.tools[name] for name in tool_names if name in self.tools}

    def list_categories(self) -> List[str]:
        """List all categories.

        Returns:
            List of category names
        """
        return list(self.categories.keys())

    def list_tools(self, category: Optional[str] = None) -> List[str]:
        """List tool names.

        Args:
            category: Optional category to filter by

        Returns:
            List of tool names
        """
        if category:
            return self.categories.get(category, [])
        return list(self.tools.keys())

    def to_dict(self) -> Dict[str, Any]:
        """Convert registry to dictionary.

        Returns:
            Dictionary representation of registry
        """
        return {
            "tools": {
                name: tool.to_dict()
                for name, tool in self.tools.items()
            },
            "categories": self.categories,
            "total_tools": len(self.tools),
            "total_categories": len(self.categories),
        }


# Global registry instance
_global_registry: Optional[ToolRegistry] = None


def get_registry() -> ToolRegistry:
    """Get global tool registry.

    Returns:
        Global tool registry
    """
    global _global_registry
    if _global_registry is None:
        _global_registry = ToolRegistry()
    return _global_registry


def register_tool(tool: Tool, category: str = "general") -> None:
    """Register a tool in global registry.

    Args:
        tool: Tool to register
        category: Tool category
    """
    get_registry().register(tool, category)


def unregister_tool(tool_name: str) -> None:
    """Unregister a tool from global registry.

    Args:
        tool_name: Name of tool to unregister
    """
    get_registry().unregister(tool_name)


def get_tool(tool_name: str) -> Optional[Tool]:
    """Get a tool from global registry.

    Args:
        tool_name: Name of tool

    Returns:
        Tool or None if not found
    """
    return get_registry().get(tool_name)


def get_all_tools() -> Dict[str, Tool]:
    """Get all tools from global registry.

    Returns:
        Dictionary of all tools
    """
    return get_registry().get_all()
