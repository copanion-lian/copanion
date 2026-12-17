"""
MCP Manager: lifecycle management and tool discovery for MCP servers.

Manages connections to multiple MCP servers, discovers their tools,
and provides a unified interface for tool execution. Each server
connection maintains its own transport and client session.
"""

import asyncio
import json
import os
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from loguru import logger

from copanion.mcp.config import MCPConfig, MCPServerConfig
from copanion.mcp.proxy_tool import MCPProxyTool

# ``BaseExceptionGroup`` is built-in on Python 3.11+ and provided by the
# ``exceptiongroup`` backport on 3.10. It inherits from BaseException, NOT
# Exception, so it must be referenced explicitly when we want to catch it.
try:  # pragma: no cover - simple import-time fallback
    _BaseExceptionGroup = BaseExceptionGroup  # type: ignore[name-defined]
except NameError:  # Python < 3.11
    try:
        from exceptiongroup import BaseExceptionGroup as _BaseExceptionGroup  # type: ignore[no-redef]
    except ImportError:  # pragma: no cover
        _BaseExceptionGroup = None  # type: ignore[assignment]


# Marker substring of the anyio error raised when an async context manager
# is closed from a different asyncio task than the one that opened it.
# This happens during signal-driven shutdown because the cleanup callback
# (or asyncgen garbage collection) runs on a different task than the agent
# task that originally entered the MCP transport context. The error is
# benign for our purposes: the child stdio process has already been reaped
# by the cleanup handler, and we are about to exit anyway.
_CROSS_TASK_CANCEL_MARKER = "cancel scope in a different task"


def _is_cross_task_cancel_error(exc: BaseException) -> bool:
    """Return True if ``exc`` is the cross-task cancel-scope teardown noise."""
    return isinstance(exc, RuntimeError) and _CROSS_TASK_CANCEL_MARKER in str(exc)


def _filter_cross_task_errors(group: "_BaseExceptionGroup") -> Optional[BaseException]:
    """Strip cross-task cancel-scope errors from a BaseExceptionGroup.

    Returns ``None`` if every leaf is a cross-task cancel-scope error
    (caller should treat as fully suppressed), or a new exception group
    containing the remaining genuine errors.
    """
    leaves: List[BaseException] = []

    def _walk(exc: BaseException) -> None:
        if _BaseExceptionGroup is not None and isinstance(exc, _BaseExceptionGroup):
            for sub in exc.exceptions:
                _walk(sub)
        else:
            leaves.append(exc)

    _walk(group)
    remaining = [e for e in leaves if not _is_cross_task_cancel_error(e)]
    if not remaining:
        return None
    if len(remaining) == 1:
        return remaining[0]
    return _BaseExceptionGroup(group.message, remaining)


class _TolerantTransportContext:
    """Wraps an async context manager from the MCP transport layer so that
    teardown errors caused by cross-task cancel-scope mismatch are
    swallowed instead of propagating out of the holding ``AsyncExitStack``.

    All other exceptions — including real protocol errors, timeouts, and
    cancellations that happen on the originating task — pass through
    unchanged.
    """

    def __init__(self, inner):
        self._inner = inner

    async def __aenter__(self):
        return await self._inner.__aenter__()

    async def __aexit__(self, exc_type, exc, tb):
        try:
            return await self._inner.__aexit__(exc_type, exc, tb)
        except RuntimeError as e:
            if _is_cross_task_cancel_error(e):
                logger.debug(
                    f"Suppressed cross-task cancel-scope error during MCP "
                    f"transport teardown: {e}"
                )
                return False
            raise
        except BaseException as e:  # noqa: BLE001 — must catch BaseExceptionGroup
            if _BaseExceptionGroup is not None and isinstance(e, _BaseExceptionGroup):
                remaining = _filter_cross_task_errors(e)
                if remaining is None:
                    logger.debug(
                        "Suppressed cross-task cancel-scope error(s) "
                        "during MCP transport teardown"
                    )
                    return False
                raise remaining from None
            raise


@dataclass
class MCPServerConnection:
    """Tracks an active connection to an MCP server.
    
    Attributes:
        config: Server configuration.
        session: Active MCP ClientSession.
        tools: List of tools discovered from this server.
        connected: Whether the connection is active.
    """
    config: MCPServerConfig
    session: Any = None  # mcp.ClientSession
    tools: List[MCPProxyTool] = field(default_factory=list)
    connected: bool = False


class MCPManager:
    """Manages connections to multiple MCP servers.
    
    This is the central orchestrator for MCP support. It:
    1. Connects to configured MCP servers (stdio or SSE transport)
    2. Discovers available tools from each server
    3. Creates MCPProxyTool instances for each discovered tool
    4. Forwards tool calls to the appropriate server
    5. Handles cleanup on shutdown
    
    Usage:
        config = MCPConfig.from_file("mcp_config.json")
        manager = MCPManager()
        await manager.initialize(config)
        tools = manager.get_tools()  # List[BaseTool]
        # ... use tools with agent ...
        await manager.shutdown()
    """

    def __init__(self):
        """Initialize MCPManager."""
        self._connections: Dict[str, MCPServerConnection] = {}
        self._exit_stack = AsyncExitStack()
        self._initialized = False

    async def initialize(self, config: MCPConfig) -> None:
        """Connect to all configured MCP servers and discover tools.
        
        Servers that fail to connect will be skipped with a warning.
        
        Args:
            config: MCP configuration with server definitions.
        """
        if config.is_empty():
            logger.info("No MCP servers configured")
            return

        await self._exit_stack.__aenter__()

        logger.info(f"Initializing MCP connections to {len(config.servers)} server(s)")
        
        for name, server_config in config.servers.items():
            try:
                await self._connect_server(name, server_config)
            except ImportError as e:
                logger.warning(
                    f"Failed to connect to MCP server '{name}': {e}. "
                    f"Make sure the 'mcp' package is installed: pip install 'mcp>=1.0.0'. "
                    f"Skipping this server."
                )
            except Exception as e:
                logger.warning(
                    f"Failed to connect to MCP server '{name}': {e}. "
                    f"Skipping this server."
                )

        connected_count = sum(1 for c in self._connections.values() if c.connected)
        total_tools = sum(len(c.tools) for c in self._connections.values())
        logger.info(
            f"MCP initialization complete: {connected_count}/{len(config.servers)} "
            f"servers connected, {total_tools} tools discovered"
        )
        self._initialized = True

    async def _connect_server(
        self, name: str, config: MCPServerConfig
    ) -> None:
        """Connect to a single MCP server and discover its tools.
        
        Args:
            name: Server name.
            config: Server configuration.
        """
        from mcp import ClientSession

        connection = MCPServerConnection(config=config)
        
        if config.transport_type == "stdio":
            await self._connect_stdio(name, config, connection)
        else:
            await self._connect_sse(name, config, connection)

        self._connections[name] = connection

    async def _connect_stdio(
        self,
        name: str,
        config: MCPServerConfig,
        connection: MCPServerConnection,
    ) -> None:
        """Connect to an MCP server via stdio transport.
        
        Launches the server as a subprocess and communicates via stdin/stdout.
        
        Args:
            name: Server name.
            config: Server configuration.
            connection: Connection object to populate.
        """
        from mcp import ClientSession
        from mcp.client.stdio import stdio_client, StdioServerParameters

        # Merge process env with configured env
        server_env = os.environ.copy()
        server_env.update(config.env)

        # Auto-create parent directories for file-path env values so that
        # MCP servers (e.g. memory server) don't fail on first run.
        for env_val in config.env.values():
            if isinstance(env_val, str) and ("/" in env_val or os.sep in env_val):
                parent = os.path.dirname(env_val)
                if parent and not os.path.exists(parent):
                    os.makedirs(parent, exist_ok=True)
                    logger.info(f"Auto-created directory for MCP server '{name}': {parent}")

        server_params = StdioServerParameters(
            command=config.command,
            args=config.args,
            env=server_env,
            cwd=config.cwd,
        )

        logger.info(
            f"Connecting to MCP server '{name}' via stdio: "
            f"{config.command} {' '.join(config.args)}"
        )

        # Use exit stack to manage transport lifecycle. The stdio_client
        # opens an anyio cancel scope on the calling task; we wrap it so
        # that if the AsyncExitStack ends up being closed from a different
        # task (signal-driven shutdown, asyncgen GC), the cross-task
        # cancel-scope error does not propagate out as a fatal traceback.
        transport = await self._exit_stack.enter_async_context(
            _TolerantTransportContext(stdio_client(server_params))
        )
        read_stream, write_stream = transport
        
        session = await self._exit_stack.enter_async_context(
            ClientSession(read_stream, write_stream)
        )

        # Initialize the MCP session
        await session.initialize()
        
        connection.session = session
        connection.connected = True
        
        logger.info(f"MCP server '{name}' connected via stdio")
        
        # Discover tools
        await self._discover_tools(name, connection)

    async def _connect_sse(
        self,
        name: str,
        config: MCPServerConfig,
        connection: MCPServerConnection,
    ) -> None:
        """Connect to an MCP server via SSE/HTTP transport.
        
        Connects to a remote MCP server using Server-Sent Events.
        Falls back to streamable HTTP if SSE fails.
        
        Args:
            name: Server name.
            config: Server configuration.
            connection: Connection object to populate.
        """
        from mcp import ClientSession

        logger.info(
            f"Connecting to MCP server '{name}' via SSE: {config.url}"
        )

        # Try streamable HTTP first (newer protocol), fall back to SSE
        connected = False
        
        try:
            from mcp.client.streamable_http import streamablehttp_client
            
            transport = await self._exit_stack.enter_async_context(
                _TolerantTransportContext(streamablehttp_client(
                    url=config.url,
                    headers=config.headers if config.headers else None,
                ))
            )
            read_stream, write_stream, _ = transport
            
            session = await self._exit_stack.enter_async_context(
                ClientSession(read_stream, write_stream)
            )
            await session.initialize()
            
            connection.session = session
            connection.connected = True
            connected = True
            
            logger.info(f"MCP server '{name}' connected via streamable HTTP")
        except Exception as e:
            logger.debug(
                f"Streamable HTTP failed for '{name}': {e}. "
                f"Trying SSE transport..."
            )

        if not connected:
            from mcp.client.sse import sse_client
            
            transport = await self._exit_stack.enter_async_context(
                _TolerantTransportContext(sse_client(
                    url=config.url,
                    headers=config.headers if config.headers else None,
                ))
            )
            read_stream, write_stream = transport
            
            session = await self._exit_stack.enter_async_context(
                ClientSession(read_stream, write_stream)
            )
            await session.initialize()
            
            connection.session = session
            connection.connected = True
            
            logger.info(f"MCP server '{name}' connected via SSE")

        # Discover tools
        await self._discover_tools(name, connection)

    async def _discover_tools(
        self, name: str, connection: MCPServerConnection
    ) -> None:
        """Discover tools from a connected MCP server.
        
        Creates MCPProxyTool instances for each tool reported by the server.
        Handles pagination if the server returns tools in pages.
        
        Args:
            name: Server name.
            connection: Active connection with session.
        """
        all_tools = []
        cursor = None
        
        while True:
            result = await connection.session.list_tools(cursor=cursor)
            
            for tool in result.tools:
                # Extract input schema, ensuring it's a proper JSON schema dict
                input_schema = {}
                if tool.inputSchema:
                    if isinstance(tool.inputSchema, dict):
                        input_schema = tool.inputSchema
                    else:
                        # Pydantic model — convert to dict
                        input_schema = tool.inputSchema.model_dump(
                            exclude_none=True
                        )
                
                proxy = MCPProxyTool(
                    server_name=name,
                    tool_name=tool.name,
                    tool_description=tool.description or f"MCP tool '{tool.name}' from server '{name}'",
                    tool_input_schema=input_schema,
                    manager=self,
                )
                all_tools.append(proxy)
            
            # Check for pagination
            if result.nextCursor:
                cursor = result.nextCursor
            else:
                break

        connection.tools = all_tools
        
        tool_names = [t.name for t in all_tools]
        logger.info(
            f"Discovered {len(all_tools)} tools from MCP server '{name}': "
            f"{tool_names}"
        )

    def get_tools(self, deduplicate: bool = True) -> List[MCPProxyTool]:
        """Get all discovered MCP tools as BaseTool instances.
        
        Args:
            deduplicate: If True, handle name conflicts by prefixing
                        duplicate tool names with the server name.
        
        Returns:
            List of MCPProxyTool instances ready for agent registration.
        """
        all_tools: List[MCPProxyTool] = []
        seen_names: Dict[str, str] = {}  # tool_name -> server_name
        
        for name, connection in self._connections.items():
            if not connection.connected:
                continue
            
            for tool in connection.tools:
                if deduplicate and tool.name in seen_names:
                    # Name conflict — prefix with server name
                    original_server = seen_names[tool.name]
                    prefixed_name = f"{name}__{tool.name}"
                    
                    logger.warning(
                        f"MCP tool name conflict: '{tool.name}' exists in both "
                        f"'{original_server}' and '{name}'. "
                        f"Renaming to '{prefixed_name}'"
                    )
                    
                    # Create a new proxy with prefixed name
                    prefixed_tool = MCPProxyTool(
                        server_name=name,
                        tool_name=prefixed_name,
                        tool_description=tool.description,
                        tool_input_schema=tool.input_schema,
                        manager=self,
                    )
                    all_tools.append(prefixed_tool)
                else:
                    seen_names[tool.name] = name
                    all_tools.append(tool)
        
        return all_tools

    async def call_tool(
        self,
        server_name: str,
        tool_name: str,
        arguments: Dict[str, Any],
    ) -> str:
        """Call a tool on a specific MCP server.
        
        Args:
            server_name: Name of the MCP server.
            tool_name: Name of the tool to call.
            arguments: Tool input arguments.
            
        Returns:
            Tool output as a string.
            
        Raises:
            RuntimeError: If server is not connected.
        """
        # Handle prefixed tool names (from deduplication)
        actual_tool_name = tool_name
        if "__" in tool_name:
            parts = tool_name.split("__", 1)
            if parts[0] == server_name:
                actual_tool_name = parts[1]

        connection = self._connections.get(server_name)
        if not connection or not connection.connected:
            return f"Error: MCP server '{server_name}' is not connected"

        try:
            result = await connection.session.call_tool(
                name=actual_tool_name,
                arguments=arguments,
            )
            
            # Convert CallToolResult to string
            return self._format_result(result)
            
        except Exception as e:
            error_msg = f"MCP tool error ({server_name}/{actual_tool_name}): {e}"
            logger.error(error_msg)
            return error_msg

    def _format_result(self, result: Any) -> str:
        """Format an MCP CallToolResult into a string.
        
        Handles TextContent, ImageContent, and other content types.
        
        Args:
            result: MCP CallToolResult object.
            
        Returns:
            Formatted string output.
        """
        from mcp.types import TextContent, ImageContent
        
        if result.isError:
            # Collect error text
            parts = []
            for content in result.content:
                if isinstance(content, TextContent):
                    parts.append(content.text)
                else:
                    parts.append(str(content))
            return f"Error: {' '.join(parts)}"

        parts = []
        for content in result.content:
            if isinstance(content, TextContent):
                parts.append(content.text)
            elif isinstance(content, ImageContent):
                parts.append(
                    f"[Image: {content.mimeType}, "
                    f"{len(content.data)} bytes base64]"
                )
            else:
                # EmbeddedResource or unknown type
                parts.append(str(content))

        return "\n".join(parts) if parts else "(empty result)"

    def get_server_info(self) -> Dict[str, Any]:
        """Get information about all MCP server connections.
        
        Returns:
            Dictionary with server connection status and tool counts.
        """
        info = {}
        for name, connection in self._connections.items():
            info[name] = {
                "transport": connection.config.transport_type,
                "connected": connection.connected,
                "tools": [t.name for t in connection.tools],
                "tool_count": len(connection.tools),
            }
        return info

    async def shutdown(self) -> None:
        """Disconnect from all MCP servers and clean up resources.
        
        This closes all transport connections and terminates stdio subprocesses.
        """
        if not self._initialized:
            return

        logger.info("Shutting down MCP connections...")
        
        try:
            await self._exit_stack.aclose()
        except RuntimeError as e:
            if _is_cross_task_cancel_error(e):
                logger.debug(f"MCP shutdown cleanup (cross-task): {e}")
            else:
                logger.debug(f"MCP shutdown cleanup: {e}")
        except BaseException as e:  # noqa: BLE001 — BaseExceptionGroup is BaseException
            # Strip cross-task cancel-scope errors out of any exception
            # group raised during teardown; re-raise the remainder.
            if _BaseExceptionGroup is not None and isinstance(e, _BaseExceptionGroup):
                remaining = _filter_cross_task_errors(e)
                if remaining is None:
                    logger.debug(
                        "MCP shutdown cleanup: suppressed cross-task "
                        "cancel-scope error group"
                    )
                else:
                    logger.debug(f"MCP shutdown cleanup (partial): {remaining}")
            elif isinstance(e, Exception):
                logger.debug(f"MCP shutdown cleanup: {e}")
            else:
                # KeyboardInterrupt / SystemExit / other true BaseException —
                # re-raise so the caller still observes the interruption.
                raise
        
        for connection in self._connections.values():
            connection.connected = False
            connection.session = None

        self._connections.clear()
        self._initialized = False
        
        logger.info("MCP connections shut down")

    @property
    def is_initialized(self) -> bool:
        """Whether the manager has been initialized."""
        return self._initialized

    @property
    def connected_server_count(self) -> int:
        """Number of currently connected servers."""
        return sum(1 for c in self._connections.values() if c.connected)

    @property
    def total_tool_count(self) -> int:
        """Total number of discovered tools across all servers."""
        return sum(len(c.tools) for c in self._connections.values())
