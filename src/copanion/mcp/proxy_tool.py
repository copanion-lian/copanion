"""
MCP proxy tool that wraps an MCP server tool as a BaseTool.

Each tool discovered from an MCP server becomes an MCPProxyTool instance,
which the agent treats identically to built-in tools. Tool calls are
forwarded to the MCP server via the MCPManager.
"""

from typing import Any, Dict, TYPE_CHECKING

from loguru import logger

from copanion.tools.base import BaseTool

if TYPE_CHECKING:
    from copanion.mcp.manager import MCPManager


class MCPProxyTool(BaseTool):
    """Proxy tool that forwards execution to an MCP server.
    
    This allows MCP server tools to be used seamlessly alongside
    built-in tools in the agent's tool registry.
    
    Attributes:
        server_name: Name of the MCP server providing this tool.
        mcp_manager: Reference to the MCPManager for call forwarding.
    """

    def __init__(
        self,
        server_name: str,
        tool_name: str,
        tool_description: str,
        tool_input_schema: Dict[str, Any],
        manager: "MCPManager",
    ):
        """Initialize MCP proxy tool.
        
        Args:
            server_name: Name of the MCP server.
            tool_name: Tool name as reported by the MCP server.
            tool_description: Tool description from the MCP server.
            tool_input_schema: JSON schema for tool input parameters.
            manager: MCPManager instance for forwarding calls.
        """
        self._name = tool_name
        self._description = tool_description
        self._input_schema = tool_input_schema
        self._server_name = server_name
        self._manager = manager

    @property
    def name(self) -> str:
        """Tool name."""
        return self._name

    @property
    def description(self) -> str:
        """Tool description."""
        return self._description

    @property
    def input_schema(self) -> Dict[str, Any]:
        """Tool input schema (JSON schema format)."""
        return self._input_schema

    @property
    def server_name(self) -> str:
        """Name of the MCP server providing this tool."""
        return self._server_name

    async def execute(self, **kwargs) -> str:
        """Execute the tool by forwarding the call to the MCP server.
        
        Args:
            **kwargs: Tool input parameters.
            
        Returns:
            Tool output as string.
        """
        logger.debug(
            f"MCP tool '{self._name}' (server: {self._server_name}) "
            f"called with args: {list(kwargs.keys())}"
        )
        return await self._manager.call_tool(
            self._server_name, self._name, kwargs
        )

    def to_dict(self) -> Dict[str, Any]:
        """Convert tool to dictionary for LLM.
        
        Returns:
            Dictionary representation including MCP server info.
        """
        base = super().to_dict()
        # Add MCP metadata (not sent to LLM, but useful for debugging)
        base["_mcp_server"] = self._server_name
        return base

    def __repr__(self) -> str:
        return (
            f"MCPProxyTool(name={self._name!r}, "
            f"server={self._server_name!r})"
        )
