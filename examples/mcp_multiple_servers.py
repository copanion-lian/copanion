"""
Example: Connecting to multiple MCP servers simultaneously.

This example demonstrates how to:
1. Connect to multiple MCP servers at once
2. Handle tool name conflicts between servers
3. Use tools from different servers in a single agent session

Prerequisites:
    pip install mcp>=1.0.0
    Set OPENAI_API_KEY in your environment or .env file

Usage:
    python examples/mcp_multiple_servers.py
"""

import asyncio
import json
import os
import sys
import tempfile

# Add project root to path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))


def create_weather_server() -> str:
    """Create a mock weather MCP server."""
    code = '''
"""Mock weather MCP server."""
from mcp.server.fastmcp import FastMCP

server = FastMCP("weather")

MOCK_WEATHER = {
    "new york": {"temp": 72, "condition": "Partly Cloudy", "humidity": 55},
    "london": {"temp": 59, "condition": "Rainy", "humidity": 80},
    "tokyo": {"temp": 68, "condition": "Clear", "humidity": 45},
    "paris": {"temp": 64, "condition": "Overcast", "humidity": 70},
    "sydney": {"temp": 77, "condition": "Sunny", "humidity": 40},
}

@server.tool()
def get_weather(city: str) -> str:
    """Get the current weather for a city.
    
    Args:
        city: City name (e.g., 'New York', 'London', 'Tokyo').
    
    Returns:
        Weather information for the city.
    """
    data = MOCK_WEATHER.get(city.lower())
    if data:
        return (
            f"Weather in {city}:\\n"
            f"  Temperature: {data['temp']}°F\\n"
            f"  Condition: {data['condition']}\\n"
            f"  Humidity: {data['humidity']}%"
        )
    return f"Weather data not available for '{city}'. Available cities: {', '.join(MOCK_WEATHER.keys())}"

@server.tool()
def get_forecast(city: str, days: int = 3) -> str:
    """Get a weather forecast for a city.
    
    Args:
        city: City name.
        days: Number of days to forecast (1-7).
    
    Returns:
        Weather forecast.
    """
    return f"Forecast for {city} ({days} days): Expect similar conditions to today."

if __name__ == "__main__":
    server.run(transport="stdio")
'''
    fd, path = tempfile.mkstemp(suffix=".py", prefix="mcp_weather_")
    with os.fdopen(fd, "w") as f:
        f.write(code)
    return path


def create_notes_server() -> str:
    """Create a simple notes MCP server."""
    code = '''
"""Simple notes MCP server with in-memory storage."""
from mcp.server.fastmcp import FastMCP

server = FastMCP("notes")

# In-memory notes storage
notes = {}

@server.tool()
def add_note(title: str, content: str) -> str:
    """Add a new note.
    
    Args:
        title: Note title (used as identifier).
        content: Note content.
    
    Returns:
        Confirmation message.
    """
    notes[title] = content
    return f"Note '{title}' saved successfully."

@server.tool()
def get_note(title: str) -> str:
    """Retrieve a note by title.
    
    Args:
        title: Title of the note to retrieve.
    
    Returns:
        Note content or error message.
    """
    if title in notes:
        return f"Note '{title}':\\n{notes[title]}"
    return f"Note '{title}' not found. Available notes: {', '.join(notes.keys()) or '(none)'}"

@server.tool()
def list_notes() -> str:
    """List all saved notes.
    
    Returns:
        List of note titles.
    """
    if not notes:
        return "No notes saved yet."
    return "Saved notes:\\n" + "\\n".join(f"  - {title}" for title in notes)

@server.tool()
def delete_note(title: str) -> str:
    """Delete a note by title.
    
    Args:
        title: Title of the note to delete.
    
    Returns:
        Confirmation message.
    """
    if title in notes:
        del notes[title]
        return f"Note '{title}' deleted."
    return f"Note '{title}' not found."

if __name__ == "__main__":
    server.run(transport="stdio")
'''
    fd, path = tempfile.mkstemp(suffix=".py", prefix="mcp_notes_")
    with os.fdopen(fd, "w") as f:
        f.write(code)
    return path


async def main():
    """Run the agent with multiple MCP servers."""
    from copanion.mcp import MCPConfig, MCPManager

    # Step 1: Create the MCP server scripts
    weather_path = create_weather_server()
    notes_path = create_notes_server()
    print(f"Created weather server: {weather_path}")
    print(f"Created notes server: {notes_path}")
    print()

    # Step 2: Configure multiple servers
    config = MCPConfig.from_dict({
        "mcpServers": {
            "weather": {
                "command": sys.executable,
                "args": [weather_path],
            },
            "notes": {
                "command": sys.executable,
                "args": [notes_path],
            },
        }
    })

    # Step 3: Connect to all servers
    manager = MCPManager()
    await manager.initialize(config)

    # Step 4: Show all discovered tools
    print("=" * 60)
    print("All Discovered MCP Tools:")
    print("=" * 60)
    
    all_tools = manager.get_tools()
    for tool in all_tools:
        print(f"  [{tool.server_name}] {tool.name}: {tool.description[:60]}...")
    print(f"\nTotal: {len(all_tools)} tools from {manager.connected_server_count} servers")
    print()

    # Step 5: Show server info
    print("Server Info:")
    print(json.dumps(manager.get_server_info(), indent=2))
    print()

    # Step 6: Direct tool calls across servers
    print("=" * 60)
    print("Cross-Server Tool Calls:")
    print("=" * 60)
    
    # Call weather tool
    weather = await manager.call_tool("weather", "get_weather", {"city": "Tokyo"})
    print(f"\nWeather in Tokyo:\n{weather}")
    
    # Call notes tools
    await manager.call_tool("notes", "add_note", {
        "title": "Tokyo Trip",
        "content": "Remember to check weather before packing!"
    })
    note = await manager.call_tool("notes", "get_note", {"title": "Tokyo Trip"})
    print(f"\n{note}")
    
    notes_list = await manager.call_tool("notes", "list_notes", {})
    print(f"\n{notes_list}")
    print()

    # Step 7: Use with the agent
    print("=" * 60)
    print("Using with Copanion:")
    print("=" * 60)

    from copanion.core.bootstrap import bootstrap_agent

    os.environ["MCP_ENABLED"] = "false"
    components = await bootstrap_agent()
    os.environ.pop("MCP_ENABLED", None)

    if components.agent:
        # Add all MCP tools to agent via register_tool()
        for tool in all_tools:
            components.agent.register_tool(tool)
        
        print(f"\nAgent has {len(components.agent.tools)} tools total")
        print(f"  ({len(all_tools)} from MCP servers)")
        print()

        task = (
            "Check the weather in London and New York, then save a note "
            "titled 'Travel Weather' with a summary of both cities' weather."
        )
        print(f"Task: {task}")
        print("-" * 60)

        result = await components.agent.run(task)
        print(f"\nResult:\n{result}")

    # Cleanup
    await manager.shutdown()
    os.unlink(weather_path)
    os.unlink(notes_path)
    print("\nAll servers shut down and cleaned up.")


# Also show how to use mcp_config.json for multiple servers
CONFIG_EXAMPLE = """
# ===================================================================
# Example mcp_config.json for multiple servers:
# ===================================================================
# {
#     "mcpServers": {
#         "filesystem": {
#             "command": "npx",
#             "args": ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"]
#         },
#         "github": {
#             "command": "npx",
#             "args": ["-y", "@modelcontextprotocol/server-github"],
#             "env": {
#                 "GITHUB_PERSONAL_ACCESS_TOKEN": "ghp_..."
#             }
#         },
#         "database": {
#             "command": "npx",
#             "args": ["-y", "@modelcontextprotocol/server-sqlite",
#                      "path/to/database.db"]
#         },
#         "remote-api": {
#             "url": "http://my-mcp-server.example.com/mcp",
#             "headers": {
#                 "Authorization": "Bearer my-token"
#             }
#         }
#     }
# }
# ===================================================================
"""


if __name__ == "__main__":
    print(CONFIG_EXAMPLE)
    asyncio.run(main())
