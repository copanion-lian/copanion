"""
Example: Using a Python-based MCP filesystem server with the Copanion.

This example shows how to:
1. Create a simple filesystem MCP server using FastMCP (pure Python)
2. Connect the agent to it via stdio transport
3. Use the filesystem tools through the agent

Prerequisites:
    pip install mcp>=1.0.0
    Set OPENAI_API_KEY in your environment or .env file

Usage:
    python examples/mcp_filesystem.py
"""

import asyncio
import json
import os
import sys
import tempfile

# Add project root to path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))


def create_filesystem_mcp_server() -> str:
    """Create a temporary Python MCP server that provides filesystem tools.

    The server provides: read_file, write_file, list_directory, create_directory,
    delete_file, and file_exists tools — all scoped to an allowed base directory.

    Returns:
        Path to the created server script.
    """
    server_code = '''
"""A simple filesystem MCP server built with FastMCP."""

import os
from mcp.server.fastmcp import FastMCP

# Create server
server = FastMCP("filesystem")

# Base directory the server is allowed to access (passed as env var)
BASE_DIR = os.environ.get("FS_BASE_DIR", "/tmp/mcp-demo")
os.makedirs(BASE_DIR, exist_ok=True)


def _safe_path(path: str) -> str:
    """Resolve path and ensure it stays within BASE_DIR."""
    resolved = os.path.normpath(os.path.join(BASE_DIR, path))
    if not resolved.startswith(os.path.normpath(BASE_DIR)):
        raise ValueError(f"Access denied: path is outside allowed directory")
    return resolved


@server.tool()
def read_file(path: str) -> str:
    """Read the contents of a file.

    Args:
        path: File path relative to the allowed directory.

    Returns:
        The file contents as a string.
    """
    full_path = _safe_path(path)
    if not os.path.isfile(full_path):
        return f"Error: File not found: {path}"
    with open(full_path, "r") as f:
        return f.read()


@server.tool()
def write_file(path: str, content: str) -> str:
    """Write content to a file (creates or overwrites).

    Args:
        path: File path relative to the allowed directory.
        content: Content to write to the file.

    Returns:
        Confirmation message.
    """
    full_path = _safe_path(path)
    os.makedirs(os.path.dirname(full_path), exist_ok=True)
    with open(full_path, "w") as f:
        f.write(content)
    return f"Successfully wrote {len(content)} characters to {path}"


@server.tool()
def list_directory(path: str = ".") -> str:
    """List files and directories.

    Args:
        path: Directory path relative to the allowed directory.

    Returns:
        A listing of directory contents.
    """
    full_path = _safe_path(path)
    if not os.path.isdir(full_path):
        return f"Error: Directory not found: {path}"
    entries = []
    for entry in sorted(os.listdir(full_path)):
        entry_path = os.path.join(full_path, entry)
        kind = "dir" if os.path.isdir(entry_path) else "file"
        size = os.path.getsize(entry_path) if os.path.isfile(entry_path) else 0
        entries.append(f"  [{kind}] {entry}" + (f" ({size} bytes)" if kind == "file" else ""))
    if not entries:
        return f"Directory '{path}' is empty"
    return f"Contents of '{path}':\\n" + "\\n".join(entries)


@server.tool()
def create_directory(path: str) -> str:
    """Create a directory (and parent directories if needed).

    Args:
        path: Directory path relative to the allowed directory.

    Returns:
        Confirmation message.
    """
    full_path = _safe_path(path)
    os.makedirs(full_path, exist_ok=True)
    return f"Directory created: {path}"


@server.tool()
def delete_file(path: str) -> str:
    """Delete a file.

    Args:
        path: File path relative to the allowed directory.

    Returns:
        Confirmation message.
    """
    full_path = _safe_path(path)
    if not os.path.isfile(full_path):
        return f"Error: File not found: {path}"
    os.remove(full_path)
    return f"Deleted: {path}"


@server.tool()
def file_exists(path: str) -> str:
    """Check if a file or directory exists.

    Args:
        path: Path relative to the allowed directory.

    Returns:
        Whether the path exists and its type.
    """
    full_path = _safe_path(path)
    if os.path.isfile(full_path):
        return f"'{path}' exists (file, {os.path.getsize(full_path)} bytes)"
    elif os.path.isdir(full_path):
        return f"'{path}' exists (directory)"
    else:
        return f"'{path}' does not exist"


if __name__ == "__main__":
    server.run(transport="stdio")
'''

    fd, path = tempfile.mkstemp(suffix=".py", prefix="mcp_fs_server_")
    with os.fdopen(fd, "w") as f:
        f.write(server_code)
    return path


async def main():
    """Run the agent with a Python-based MCP filesystem server."""
    from copanion.mcp import MCPConfig, MCPManager

    # Create the filesystem MCP server script
    server_path = create_filesystem_mcp_server()

    # Working directory for the filesystem server
    work_dir = os.path.join(os.path.dirname(__file__), "..", "tmp", "mcp-filesystem")
    work_dir = os.path.abspath(work_dir)
    os.makedirs(work_dir, exist_ok=True)

    print(f"Filesystem MCP server script: {server_path}")
    print(f"Working directory: {work_dir}")
    print()

    # -----------------------------------------------------------------
    # Option 1: Use mcp_config.json (recommended for production)
    # -----------------------------------------------------------------
    # You can also use a Node.js-based MCP filesystem server if Node.js
    # is installed. Create a mcp_config.json in your project root:
    # {
    #     "mcpServers": {
    #         "filesystem": {
    #             "command": "npx",
    #             "args": ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"]
    #         }
    #     }
    # }
    # Then just call bootstrap_agent() — it auto-discovers mcp_config.json.

    # -----------------------------------------------------------------
    # Option 2: Programmatic MCP setup with Python server (shown below)
    # -----------------------------------------------------------------

    config = MCPConfig.from_dict({
        "mcpServers": {
            "filesystem": {
                "command": sys.executable,
                "args": [server_path],
                "env": {"FS_BASE_DIR": work_dir},
            }
        }
    })

    # Initialize MCP manager and discover tools
    mcp_manager = MCPManager()
    await mcp_manager.initialize(config)

    # Print discovered tools
    print("=" * 60)
    print("Discovered MCP Tools:")
    print("=" * 60)
    for tool in mcp_manager.get_tools():
        desc = tool.description.split("\n")[0]  # First line only
        print(f"  - {tool.name}: {desc}")
    print()

    # Print server info
    print("Server Info:")
    print(json.dumps(mcp_manager.get_server_info(), indent=2))
    print()

    # Direct tool calls (without the agent)
    print("=" * 60)
    print("Direct Tool Calls:")
    print("=" * 60)

    result = await mcp_manager.call_tool(
        "filesystem", "write_file",
        {"path": "hello.txt", "content": "Hello from MCP!"}
    )
    print(f"\n  write_file: {result}")

    result = await mcp_manager.call_tool(
        "filesystem", "read_file", {"path": "hello.txt"}
    )
    print(f"  read_file: {result}")

    result = await mcp_manager.call_tool(
        "filesystem", "list_directory", {"path": "."}
    )
    print(f"  list_directory:\n    {result}")

    result = await mcp_manager.call_tool(
        "filesystem", "file_exists", {"path": "hello.txt"}
    )
    print(f"  file_exists: {result}")
    print()

    # Use with the full agent
    print("=" * 60)
    print("Using with Copanion:")
    print("=" * 60)

    # Shut down current manager and create a fresh one for the agent
    await mcp_manager.shutdown()

    mcp_manager2 = MCPManager()
    config2 = MCPConfig.from_dict({
        "mcpServers": {
            "filesystem": {
                "command": sys.executable,
                "args": [server_path],
                "env": {"FS_BASE_DIR": work_dir},
            }
        }
    })
    await mcp_manager2.initialize(config2)

    from copanion.core.bootstrap import bootstrap_agent

    os.environ["MCP_ENABLED"] = "false"
    components = await bootstrap_agent()
    os.environ.pop("MCP_ENABLED", None)

    if components.agent:
        for tool in mcp_manager2.get_tools():
            components.agent.register_tool(tool)

        print(f"\nAgent has {len(components.agent.tools)} tools total")

        task = (
            f"Using the filesystem tools, create a subdirectory called 'notes' "
            f"then create a file 'notes/todo.txt' with a short to-do list, "
            f"and finally list all files to confirm."
        )
        print(f"\nTask: {task}")
        print("-" * 60)

        result = await components.agent.run(task)
        print(f"\nResult:\n{result}")

    # Cleanup
    await mcp_manager2.shutdown()
    os.unlink(server_path)
    print("\nDone! Filesystem server shut down and cleaned up.")


if __name__ == "__main__":
    asyncio.run(main())
