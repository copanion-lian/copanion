"""
Example: Testing MCP with the official Memory MCP Server (no API key required).

This example connects to the @modelcontextprotocol/server-memory package,
which provides a knowledge-graph-based memory store. It's ideal for
verifying MCP support end-to-end because:
  - Zero configuration (no API keys, no file paths)
  - Exercises multiple tool calls (create_entities, create_relations, search, etc.)
  - Tests stdio transport with an npx-based server

Prerequisites:
    pip install mcp>=1.0.0
    Node.js installed (npx available)
    Set OPENAI_API_KEY in your environment or .env file

Usage:
    python examples/mcp_memory.py
"""

import asyncio
import json
import os
import sys

# Add project root to path
PROJECT_ROOT = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, os.path.join(PROJECT_ROOT, "src"))

# Load .env so ${FILE_BASE_PATH} etc. are available for MCP config expansion
from dotenv import load_dotenv
load_dotenv(os.path.join(PROJECT_ROOT, ".env"))


async def main():
    """Run the agent with the official Memory MCP server."""
    from copanion.mcp import MCPConfig, MCPManager

    # ------------------------------------------------------------------
    # Step 1: Connect to the Memory MCP server via stdio
    # ------------------------------------------------------------------
    # Loads from mcp_config.json in the project root.
    # The config supports ${ENV_VAR} expansion, so MEMORY_FILE_PATH can
    # reference ${FILE_BASE_PATH} from .env — no hardcoded paths needed.
    # ------------------------------------------------------------------

    config_path = os.path.join(PROJECT_ROOT, "mcp_config.json")
    config = MCPConfig.from_file(config_path)

    # Ensure the memory directory exists
    for srv in config.servers.values():
        mem_path = srv.env.get("MEMORY_FILE_PATH")
        if mem_path:
            os.makedirs(os.path.dirname(mem_path), exist_ok=True)
            print(f"Memory will be persisted to: {mem_path}")

    mcp_manager = MCPManager()
    print("Connecting to Memory MCP server (this may take a moment on first run)...")
    await mcp_manager.initialize(config)

    # ------------------------------------------------------------------
    # Step 2: Inspect discovered tools
    # ------------------------------------------------------------------
    tools = mcp_manager.get_tools()
    print(f"\n{'=' * 60}")
    print(f"Discovered {len(tools)} tools from Memory MCP server:")
    print(f"{'=' * 60}")
    for tool in tools:
        first_line = (tool.description or "").split("\n")[0]
        print(f"  - {tool.name}: {first_line}")
    print()

    # Print full server info
    print("Server Info:")
    print(json.dumps(mcp_manager.get_server_info(), indent=2))
    print()

    # ------------------------------------------------------------------
    # Step 3: Direct tool calls (without agent) to verify basic MCP I/O
    # ------------------------------------------------------------------
    print(f"{'=' * 60}")
    print("Direct Tool Calls (no agent):")
    print(f"{'=' * 60}")

    # Create some entities
    result = await mcp_manager.call_tool("memory", "create_entities", {
        "entities": [
            {"name": "Alisa", "entityType": "person",
             "observations": ["The name I gave for my personal assistant", "She is my personal assistant AI", "Lives in Seattle"]},
            {"name": "Bob", "entityType": "person",
             "observations": ["Data scientist", "Likes R and SQL", "Lives in Boston"]},
            {"name": "Acme Corp", "entityType": "organization",
             "observations": ["Tech company", "Founded in 2020", "Headquartered in SF"]},
        ]
    })
    print(f"\n  create_entities: {result}")

    # Create relations between entities
    result = await mcp_manager.call_tool("memory", "create_relations", {
        "relations": [
            {"from": "Alisa", "to": "Acme Corp", "relationType": "works_at"},
            {"from": "Bob", "to": "Acme Corp", "relationType": "works_at"},
            {"from": "Alisa", "to": "Bob", "relationType": "colleagues_with"},
        ]
    })
    print(f"  create_relations: {result}")

    # Search for entities
    result = await mcp_manager.call_tool("memory", "search_nodes", {
        "query": "AI Assistant"
    })
    print(f"  search_nodes('AI Assistant'): {result}")

    # Read full graph
    result = await mcp_manager.call_tool("memory", "read_graph", {})
    print(f"  read_graph: {result[:200]}..." if len(str(result)) > 200 else f"  read_graph: {result}")
    print()

    # Shut down this manager before using with the agent
    await mcp_manager.shutdown()

    # ------------------------------------------------------------------
    # Step 4: Full agent integration test
    # ------------------------------------------------------------------
    print(f"{'=' * 60}")
    print("Full Agent Integration Test:")
    print(f"{'=' * 60}")

    # Create a fresh MCP manager for the agent
    mcp_manager2 = MCPManager()
    config2 = MCPConfig.from_file(config_path)
    await mcp_manager2.initialize(config2)

    from copanion.core.bootstrap import bootstrap_agent

    # Disable auto MCP discovery so we control which servers are used
    os.environ["MCP_ENABLED"] = "false"
    components = await bootstrap_agent()
    os.environ.pop("MCP_ENABLED", None)

    if components.agent:
        # Register MCP tools with the agent
        for tool in mcp_manager2.get_tools():
            components.agent.register_tool(tool)

        print(f"\nAgent has {len(components.agent.tools)} tools total")

        task = (
            "Using the memory tools, do the following:\n"
            "1. Store that my name is Charlie, I'm a researcher who studies AI safety, "
            "and I live in London.\n"
            "2. Store that my colleague Dana is a policy analyst at the AI Institute.\n"
            "3. Create a relation that Charlie and Dana collaborate together.\n"
            "4. Search the memory for 'AI' and tell me what you find.\n"
            "5. Read the full graph and summarize all stored knowledge."
        )
        print(f"\nTask: {task}")
        print("-" * 60)

        result = await components.agent.run(task)
        print(f"\nResult:\n{result}")

    # Cleanup
    await mcp_manager2.shutdown()
    print("\nDone! Memory server shut down.")


if __name__ == "__main__":
    asyncio.run(main())
