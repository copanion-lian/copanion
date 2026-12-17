# MCP (Model Context Protocol) Support — Design Specification

## 1. Overview

This document specifies how the Copanion will integrate MCP (Model Context Protocol) support, allowing connection to external MCP tool servers, auto-discovery of their tools, and registration alongside built-in tools.

MCP is an open protocol (created by Anthropic) that standardizes how AI applications connect to external tools and data sources. It uses a client-server architecture where our agent acts as an **MCP client** that connects to one or more **MCP servers**.

### Goals

1. Support both **stdio** and **SSE (Server-Sent Events / Streamable HTTP)** MCP transports.
2. Auto-discover tools from MCP servers and register them as first-class tools in the agent.
3. Use a configuration format compatible with **Claude Desktop / Cursor** (`mcp_servers` JSON).
4. Require minimal code changes to existing modules — MCP tools should appear as regular `BaseTool` instances.
5. Support connecting to multiple MCP servers simultaneously.

## 2. Architecture

```
┌─────────────────────────────────────────────────────────────────┐
│                         Agent                                   │
│                                                                 │
│  ┌──────────────┐  ┌──────────────┐  ┌───────────────────────┐  │
│  │ Built-in     │  │ Skill        │  │ MCP Proxy Tools       │  │
│  │ Tools        │  │ Tools        │  │ (auto-discovered)     │  │
│  │ (navigate,   │  │ (activate_,  │  │                       │  │
│  │  search...)  │  │  list_...)   │  │ ┌───────┐ ┌────────┐  │  │
│  └──────────────┘  └──────────────┘  │ │Tool A │ │Tool B  │  │  │
│                                      │ └───┬───┘ └───┬────┘  │  │
│                                      └─────┼─────────┼───────┘  │
│                                            │         │          │
└────────────────────────────────────────────┼─────────┼──────────┘
                                             │         │
                                    ┌────────▼─────────▼────────┐
                                    │      MCPManager           │
                                    │  (lifecycle, multiplexing)│
                                    └────────┬─────────┬────────┘
                                             │         │
                              ┌──────────────▼──┐  ┌───▼──────────────┐
                              │ StdioTransport  │  │ SSETransport     │
                              │ (subprocess)    │  │ (HTTP+SSE)       │
                              └────────┬────────┘  └────────┬─────────┘
                                       │                    │
                              ┌────────▼────────┐  ┌────────▼─────────┐
                              │ MCP Server      │  │ MCP Server       │
                              │ (local process) │  │ (remote HTTP)    │
                              └─────────────────┘  └──────────────────┘
```

## 3. Configuration Format

Compatible with Claude Desktop / Cursor format. Stored in `mcp_config.json` at the project root (or pointed to by `MCP_CONFIG_PATH` env var):

```json
{
  "mcpServers": {
    "filesystem": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"],
      "env": {
        "NODE_ENV": "production"
      }
    },
    "github": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-github"],
      "env": {
        "GITHUB_PERSONAL_ACCESS_TOKEN": "ghp_..."
      }
    },
    "remote-server": {
      "url": "http://localhost:3001/mcp",
      "headers": {
        "Authorization": "Bearer token123"
      }
    }
  }
}
```

### Server Entry Fields

- **Stdio servers** (local subprocess):
  - `command` (required): Executable to run
  - `args` (optional): Command line arguments
  - `env` (optional): Additional environment variables
  - `cwd` (optional): Working directory

- **SSE/HTTP servers** (remote):
  - `url` (required): Server URL endpoint
  - `headers` (optional): HTTP headers (e.g., auth tokens)

The presence of `command` vs `url` determines transport type.

## 4. Module Structure

```
src/copanion/mcp/
├── __init__.py          # Public exports
├── config.py            # Config loading and validation
├── manager.py           # MCPManager: lifecycle, transport, tool discovery
└── proxy_tool.py        # MCPProxyTool: BaseTool wrapper for MCP tools
```

## 5. Key Components

### 5.1 MCPManager (`manager.py`)

The central orchestrator for MCP connections.

```python
class MCPManager:
    """Manages connections to multiple MCP servers."""
    
    async def initialize(self, config: MCPConfig) -> None:
        """Connect to all configured MCP servers and discover tools."""
    
    async def shutdown(self) -> None:
        """Disconnect from all MCP servers and clean up."""
    
    def get_tools(self) -> List[BaseTool]:
        """Return all discovered MCP tools as BaseTool proxy instances."""
    
    async def call_tool(self, server_name: str, tool_name: str, arguments: dict) -> str:
        """Call a tool on a specific MCP server."""
```

### 5.2 MCPProxyTool (`proxy_tool.py`)

A `BaseTool` subclass that proxies tool calls to an MCP server. Each MCP tool discovered from a server becomes an `MCPProxyTool` instance that the agent treats identically to built-in tools.

```python
class MCPProxyTool(BaseTool):
    """Proxy tool that forwards calls to an MCP server."""
    
    def __init__(self, server_name: str, tool_info: dict, manager: MCPManager):
        self._name = tool_info["name"]
        self._description = tool_info["description"]
        self._input_schema = tool_info["inputSchema"]
        self._server_name = server_name
        self._manager = manager
    
    @property
    def name(self) -> str:
        return self._name
    
    @property
    def description(self) -> str:
        return self._description
    
    @property
    def input_schema(self) -> dict:
        return self._input_schema
    
    async def execute(self, **kwargs) -> str:
        return await self._manager.call_tool(
            self._server_name, self._name, kwargs
        )
```

### 5.3 Transport Layer (inside `manager.py`)

Transport logic lives directly in `MCPManager` using the official `mcp` Python SDK:

- **Stdio**: `_connect_stdio()` — launches a subprocess via `stdio_client(StdioServerParameters(...))`
- **SSE / Streamable HTTP**: `_connect_sse()` — tries `streamablehttp_client` first, falls back to `sse_client`

All transport contexts are managed via an `AsyncExitStack` for clean lifecycle handling.

### 5.4 Config Loading (`config.py`)

```python
@dataclass
class MCPServerConfig:
    name: str
    command: Optional[str] = None   # stdio
    args: List[str] = field(default_factory=list)
    env: Dict[str, str] = field(default_factory=dict)
    cwd: Optional[str] = None
    url: Optional[str] = None       # SSE/HTTP
    headers: Dict[str, str] = field(default_factory=dict)
    
    @property
    def transport_type(self) -> str:
        return "sse" if self.url else "stdio"

@dataclass
class MCPConfig:
    servers: Dict[str, MCPServerConfig]
    
    @classmethod
    def from_file(cls, path: str) -> "MCPConfig": ...
    
    @classmethod
    def from_dict(cls, data: dict) -> "MCPConfig": ...
```

## 6. Integration Points

### 6.1 Bootstrap (`core/bootstrap.py`)

Add a new step between tool initialization and agent initialization:

```python
# In bootstrap_agent():
# ... existing steps ...
# 3.5 Initialize MCP tools
mcp_manager = await initialize_mcp(settings)
if mcp_manager:
    mcp_tools = mcp_manager.get_tools()
    tools.extend(mcp_tools)
    components.mcp_manager = mcp_manager
# ...
```

### 6.2 Settings (`utils/config.py`)

Add:
```python
# MCP Configuration
mcp_config_path: Optional[str] = None  # Path to mcp_config.json
mcp_enabled: bool = True
```

### 6.3 Cleanup

MCP servers (especially stdio subprocesses) must be shut down gracefully. Add `mcp_manager.shutdown()` to cleanup logic.

## 7. Dependencies

Add to `requirements.txt`:
```
mcp>=1.0.0
```

The `mcp` package is Anthropic's official Python SDK for MCP. It provides:
- `ClientSession` for protocol communication
- `StdioServerParameters` and `stdio_client` for subprocess transport
- `sse_client` for SSE transport
- JSON-RPC message types

## 8. Tool Naming

To avoid name conflicts between MCP tools and built-in tools, MCP tools are registered with their original name. If a conflict exists, the tool name is prefixed with the server name: `{server_name}__{tool_name}`. A warning is logged in this case.

## 9. Error Handling

- If an MCP server fails to connect, log a warning and continue (don't block the agent).
- If an MCP tool call fails, return the error message as the tool output (same as built-in tools).
- If an MCP server disconnects mid-session, mark its tools as unavailable.

## 10. Examples to Add

1. `examples/mcp_filesystem.py` — Using the official MCP filesystem server
2. `examples/mcp_custom_server.py` — Creating and connecting to a custom MCP server  
3. `examples/mcp_multiple_servers.py` — Connecting to multiple MCP servers simultaneously
