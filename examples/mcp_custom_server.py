"""
Example: Creating and connecting to a custom MCP server.

This example shows how to:
1. Create a simple MCP server with custom tools
2. Connect the Copanion to it via stdio transport
3. Use the custom tools through the agent

Prerequisites:
    pip install mcp>=1.0.0
    Set OPENAI_API_KEY in your environment or .env file

Usage:
    python examples/mcp_custom_server.py
"""

import asyncio
import json
import os
import sys
import tempfile
from datetime import datetime

# Add project root to path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))


def create_custom_mcp_server() -> str:
    """Create a temporary Python MCP server script.
    
    This server provides two custom tools:
    - get_current_time: Returns the current date and time
    - calculate: Evaluates a simple math expression
    
    Returns:
        Path to the created server script.
    """
    server_code = '''
"""A simple custom MCP server with two tools."""

import math
from datetime import datetime
from mcp.server.fastmcp import FastMCP

# Create server
server = FastMCP("custom-tools")


@server.tool()
def get_current_time(timezone: str = "UTC") -> str:
    """Get the current date and time.
    
    Args:
        timezone: Timezone name (currently only UTC is supported).
    
    Returns:
        Current date and time as a formatted string.
    """
    now = datetime.utcnow()
    return f"Current time (UTC): {now.strftime('%Y-%m-%d %H:%M:%S')}"


@server.tool()
def calculate(expression: str) -> str:
    """Evaluate a mathematical expression.
    
    Supports basic arithmetic (+, -, *, /, **), math functions
    (sqrt, sin, cos, log, etc.), and constants (pi, e).
    
    Args:
        expression: Mathematical expression to evaluate (e.g., "2 + 3 * 4").
    
    Returns:
        The result of the evaluation.
    """
    # Safe evaluation with math functions
    allowed_names = {
        k: v for k, v in math.__dict__.items() 
        if not k.startswith("__")
    }
    allowed_names["abs"] = abs
    allowed_names["round"] = round
    
    try:
        result = eval(expression, {"__builtins__": {}}, allowed_names)
        return f"{expression} = {result}"
    except Exception as e:
        return f"Error evaluating '{expression}': {e}"


if __name__ == "__main__":
    server.run(transport="stdio")
'''
    
    # Write to a temporary file
    fd, path = tempfile.mkstemp(suffix=".py", prefix="mcp_server_")
    with os.fdopen(fd, "w") as f:
        f.write(server_code)
    
    return path


async def main():
    """Run the agent with a custom MCP server."""
    from copanion.mcp import MCPConfig, MCPManager

    # Step 1: Create the custom MCP server script
    server_path = create_custom_mcp_server()
    print(f"Created custom MCP server at: {server_path}")
    print()

    # Step 2: Configure the MCP connection
    config = MCPConfig.from_dict({
        "mcpServers": {
            "custom-tools": {
                "command": sys.executable,  # Use current Python interpreter
                "args": [server_path],
            }
        }
    })

    # Step 3: Connect and discover tools
    manager = MCPManager()
    await manager.initialize(config)

    print("=" * 60)
    print("Discovered Tools from Custom Server:")
    print("=" * 60)
    for tool in manager.get_tools():
        print(f"\n  Tool: {tool.name}")
        print(f"  Description: {tool.description}")
        print(f"  Schema: {json.dumps(tool.input_schema, indent=4)}")
    print()

    # Step 4: Call tools directly (without the full agent)
    print("=" * 60)
    print("Direct Tool Calls:")
    print("=" * 60)
    
    # Call get_current_time
    result = await manager.call_tool(
        "custom-tools", "get_current_time", {"timezone": "UTC"}
    )
    print(f"\n  get_current_time: {result}")

    # Call calculate
    result = await manager.call_tool(
        "custom-tools", "calculate", {"expression": "sqrt(144) + pi"}
    )
    print(f"  calculate('sqrt(144) + pi'): {result}")

    result = await manager.call_tool(
        "custom-tools", "calculate", {"expression": "2 ** 10"}
    )
    print(f"  calculate('2 ** 10'): {result}")
    print()

    # Step 5: Use with the full agent
    print("=" * 60)
    print("Using with Copanion:")
    print("=" * 60)

    from copanion.core.bootstrap import bootstrap_agent

    # Shut down the manually-created MCP manager first,
    # then let bootstrap_agent create its own MCP connections if needed.
    await manager.shutdown()

    # Re-create a fresh MCP manager for the agent
    manager2 = MCPManager()
    config2 = MCPConfig.from_dict({
        "mcpServers": {
            "custom-tools": {
                "command": sys.executable,
                "args": [server_path],
            }
        }
    })
    await manager2.initialize(config2)

    os.environ["MCP_ENABLED"] = "false"
    components = await bootstrap_agent()
    os.environ.pop("MCP_ENABLED", None)

    if components.agent:
        # Add MCP tools to agent via register_tool()
        mcp_tools = manager2.get_tools()
        for tool in mcp_tools:
            components.agent.register_tool(tool)

        task = (
            "Use the calculate tool to compute the square root of 256 "
            "and then get the current time."
        )
        print(f"\n  Task: {task}")
        print("  " + "-" * 56)

        result = await components.agent.run(task)
        print(f"\n  Result:\n  {result}")

    # Cleanup
    await manager2.shutdown()
    os.unlink(server_path)
    print("\nDone! Custom server shut down and cleaned up.")


if __name__ == "__main__":
    asyncio.run(main())
