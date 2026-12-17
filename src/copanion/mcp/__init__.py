"""
MCP (Model Context Protocol) support for Copanion.

This module provides MCP client functionality, allowing the agent to connect
to external MCP tool servers, auto-discover their tools, and use them alongside
built-in tools.

Supports both stdio (local subprocess) and SSE/HTTP (remote) transports.
Configuration format is compatible with Claude Desktop / Cursor.
"""

from copanion.mcp.config import MCPConfig, MCPServerConfig
from copanion.mcp.manager import MCPManager
from copanion.mcp.proxy_tool import MCPProxyTool

__all__ = [
    "MCPConfig",
    "MCPServerConfig",
    "MCPManager",
    "MCPProxyTool",
]
