"""
Test: MCP (Model Context Protocol) — End-to-End Tests

Tests the MCP subsystem: configuration parsing, server lifecycle,
tool discovery, direct tool execution, agent integration, and
multi-server setups.

Uses temporary in-process Python MCP servers via stdio transport so
no external Node.js packages are required.

Scenarios covered:
    1. Config — from_dict, env-var expansion, validation errors
    2. Server lifecycle — connect, discover tools, shutdown
    3. Direct tool calls — call_tool on a connected server
    4. Agent integration — agent uses MCP tools to complete tasks
    5. Multiple servers — two servers, cross-server tool calls
    6. Error handling — disconnected server, unknown tool

Prerequisites:
    pip install mcp>=1.0.0
    Set OPENAI_API_KEY (or configure Azure) in your .env file.

Usage:
    pytest tests/test_mcp.py -v                  # via pytest
    pytest tests/test_mcp.py -v -k config        # single section
    python tests/test_mcp.py                     # standalone
"""

import json
import os
import shutil
import sys
import tempfile

import pytest
import pytest_asyncio

# All async tests and fixtures in this module share one event loop
pytestmark = pytest.mark.asyncio(loop_scope="module")

# Ensure project root is importable when run standalone
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))


# ─── MCP Server Script Helpers ──────────────────────────────────────────

CALCULATOR_SERVER_CODE = '''
"""Minimal MCP calculator server for testing."""
import math
from mcp.server.fastmcp import FastMCP

server = FastMCP("calculator")

@server.tool()
def add(a: float, b: float) -> str:
    """Add two numbers.

    Args:
        a: First number.
        b: Second number.

    Returns:
        The sum as a string.
    """
    return str(a + b)

@server.tool()
def multiply(a: float, b: float) -> str:
    """Multiply two numbers.

    Args:
        a: First number.
        b: Second number.

    Returns:
        The product as a string.
    """
    return str(a * b)

@server.tool()
def sqrt(value: float) -> str:
    """Compute the square root.

    Args:
        value: Non-negative number.

    Returns:
        The square root as a string.
    """
    return str(math.sqrt(value))

if __name__ == "__main__":
    server.run(transport="stdio")
'''

NOTES_SERVER_CODE = '''
"""Minimal MCP notes server for testing."""
from mcp.server.fastmcp import FastMCP

server = FastMCP("notes")
notes = {}

@server.tool()
def save_note(title: str, content: str) -> str:
    """Save a note.

    Args:
        title: Note title.
        content: Note body.

    Returns:
        Confirmation message.
    """
    notes[title] = content
    return f"Saved note '{title}'"

@server.tool()
def get_note(title: str) -> str:
    """Get a note by title.

    Args:
        title: Note title.

    Returns:
        Note content or error.
    """
    if title in notes:
        return notes[title]
    return f"Note '{title}' not found"

@server.tool()
def list_notes() -> str:
    """List all note titles.

    Returns:
        Comma-separated titles.
    """
    if not notes:
        return "(no notes)"
    return ", ".join(sorted(notes.keys()))

if __name__ == "__main__":
    server.run(transport="stdio")
'''


def _write_server_script(code: str, prefix: str = "mcp_test_") -> str:
    """Write MCP server code to a temp file and return its path."""
    fd, path = tempfile.mkstemp(suffix=".py", prefix=prefix)
    with os.fdopen(fd, "w") as f:
        f.write(code)
    return path


# ─── LLM Judge Helper ──────────────────────────────────────────────────

async def llm_judge(llm_client, task_description: str, result: str, criteria: str) -> bool:
    """Use LLM-as-judge to verify whether an agent result meets criteria.

    Retries up to 3 times on FAIL or empty/error verdict and anchors on
    the first token (rather than substring-matching ``"PASS" in verdict``)
    so that a verdict like ``FAIL — passed criterion 2 only`` is not
    silently accepted. The judge is queried at temperature=0 for
    determinism, but real LLM endpoints occasionally produce transient
    errors at scale — three attempts let those self-clear without
    masking deterministic regressions (which fail all three).
    """
    system_prompt = (
        "You are a strict QA judge evaluating whether an AI agent's output "
        "meets the specified acceptance criteria.\n\n"
        "Reply with ONLY one word: PASS or FAIL.\n"
        "Do not add any explanation."
    )
    user_msg = (
        f"## Task\n{task_description}\n\n"
        f"## Agent Output\n{result[:3000]}\n\n"
        f"## Acceptance Criteria\n{criteria}"
    )

    async def _ask_once() -> str:
        try:
            resp = await llm_client.call(
                system_prompt=system_prompt,
                messages=[{"role": "user", "content": user_msg}],
                tools=None,
                temperature=0.0,
            )
            return (resp.get("content") or "").strip().upper()
        except Exception:
            return ""

    for _ in range(3):
        verdict = await _ask_once()
        first = verdict.split()[0] if verdict else ""
        if first.startswith("PASS"):
            return True
        # Empty / unrecognised / FAIL → retry.
    return False


# ─── Fixtures ───────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def tmp_base_dir():
    tmpdir = tempfile.mkdtemp(prefix="copanion_mcp_test_")
    yield tmpdir
    shutil.rmtree(tmpdir, ignore_errors=True)
    if "FILE_BASE_PATH" in os.environ:
        del os.environ["FILE_BASE_PATH"]


@pytest.fixture(scope="module")
def calc_server_path():
    path = _write_server_script(CALCULATOR_SERVER_CODE, "mcp_calc_")
    yield path
    os.unlink(path)


@pytest.fixture(scope="module")
def notes_server_path():
    path = _write_server_script(NOTES_SERVER_CODE, "mcp_notes_")
    yield path
    os.unlink(path)


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def components(tmp_base_dir):
    """Bootstrap agent (no MCP yet — tests attach MCP managers themselves)."""
    os.environ["FILE_BASE_PATH"] = tmp_base_dir
    os.environ["MCP_ENABLED"] = "false"

    from copanion.utils.config import get_settings
    settings = get_settings()
    settings.file_base_path = tmp_base_dir
    settings.resolve_paths()
    settings.memory_enabled = False
    settings.scheduler_enabled = False
    settings.mcp_enabled = False

    from copanion.core.bootstrap import bootstrap_agent
    comps = await bootstrap_agent(
        settings=settings,
        debug=False,
        include_search_tools=False,
        validate_llm=False,
    )
    os.environ.pop("MCP_ENABLED", None)

    assert comps.agent is not None, "Agent failed to bootstrap."
    return comps


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def agent(components):
    return components.agent


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def llm_client(components):
    return components.llm_client


# ─── 1. MCPConfig Parsing (sync — no event loop needed) ────────────────

@pytest.mark.filterwarnings("ignore::pytest.PytestWarning")
class TestMCPConfig:
    """Sync config tests grouped to avoid asyncio marker warnings."""

    def test_config_from_dict_basic(self):
        """MCPConfig.from_dict handles a simple stdio server."""
        from copanion.mcp.config import MCPConfig

        cfg = MCPConfig.from_dict({
            "mcpServers": {
                "my-server": {
                    "command": "python",
                    "args": ["server.py"],
                }
            }
        })
        assert "my-server" in cfg.servers
        srv = cfg.servers["my-server"]
        assert srv.command == "python"
        assert srv.args == ["server.py"]
        assert srv.transport_type == "stdio"

    def test_config_from_dict_sse(self):
        """MCPConfig.from_dict recognises SSE (url-based) servers."""
        from copanion.mcp.config import MCPConfig

        cfg = MCPConfig.from_dict({
            "mcpServers": {
                "remote": {
                    "url": "http://localhost:8080/mcp",
                    "headers": {"Authorization": "Bearer tok"},
                }
            }
        })
        srv = cfg.servers["remote"]
        assert srv.transport_type == "sse"
        assert srv.url == "http://localhost:8080/mcp"
        assert srv.headers["Authorization"] == "Bearer tok"

    def test_config_env_var_expansion(self):
        """${VAR} references in config values are expanded from os.environ."""
        from copanion.mcp.config import MCPConfig

        os.environ["_TEST_MCP_DIR"] = "/test/path"
        try:
            cfg = MCPConfig.from_dict({
                "mcpServers": {
                    "fs": {
                        "command": "python",
                        "args": ["server.py"],
                        "env": {"BASE_DIR": "${_TEST_MCP_DIR}/data"},
                    }
                }
            })
            assert cfg.servers["fs"].env["BASE_DIR"] == "/test/path/data"
        finally:
            del os.environ["_TEST_MCP_DIR"]

    def test_config_validation_error(self):
        """MCPServerConfig rejects configs with neither command nor url."""
        from copanion.mcp.config import MCPConfig

        with pytest.raises(ValueError, match="must specify either"):
            MCPConfig.from_dict({
                "mcpServers": {
                    "bad": {}
                }
            })

    def test_config_validation_both_command_and_url(self):
        """MCPServerConfig rejects configs with both command and url."""
        from copanion.mcp.config import MCPConfig

        with pytest.raises(ValueError, match="cannot specify both"):
            MCPConfig.from_dict({
                "mcpServers": {
                    "bad": {
                        "command": "python",
                        "url": "http://localhost:8080/mcp",
                    }
                }
            })

    def test_config_empty(self):
        """MCPConfig.from_dict with no servers is empty."""
        from copanion.mcp.config import MCPConfig

        cfg = MCPConfig.from_dict({"mcpServers": {}})
        assert cfg.is_empty()

    def test_config_alternative_key(self):
        """MCPConfig.from_dict also accepts 'mcp_servers' key."""
        from copanion.mcp.config import MCPConfig

        cfg = MCPConfig.from_dict({
            "mcp_servers": {
                "srv": {"command": "node", "args": ["index.js"]}
            }
        })
        assert "srv" in cfg.servers


# ─── 2. Single-Server Lifecycle ────────────────────────────────────────

async def test_connect_and_discover_tools(calc_server_path):
    """MCPManager connects to a stdio server and discovers tools."""
    from copanion.mcp import MCPConfig, MCPManager

    config = MCPConfig.from_dict({
        "mcpServers": {
            "calculator": {
                "command": sys.executable,
                "args": [calc_server_path],
            }
        }
    })
    manager = MCPManager()
    await manager.initialize(config)

    try:
        tools = manager.get_tools()
        tool_names = {t.name for t in tools}
        assert "add" in tool_names
        assert "multiply" in tool_names
        assert "sqrt" in tool_names
        assert manager.connected_server_count == 1
    finally:
        await manager.shutdown()


async def test_direct_tool_call(calc_server_path):
    """MCPManager.call_tool returns correct results."""
    from copanion.mcp import MCPConfig, MCPManager

    config = MCPConfig.from_dict({
        "mcpServers": {
            "calculator": {
                "command": sys.executable,
                "args": [calc_server_path],
            }
        }
    })
    manager = MCPManager()
    await manager.initialize(config)

    try:
        result = await manager.call_tool("calculator", "add", {"a": 3, "b": 7})
        assert "10" in result

        result = await manager.call_tool("calculator", "multiply", {"a": 6, "b": 9})
        assert "54" in result

        result = await manager.call_tool("calculator", "sqrt", {"value": 144})
        assert "12" in result
    finally:
        await manager.shutdown()


async def test_server_info(calc_server_path):
    """get_server_info reflects the connected server."""
    from copanion.mcp import MCPConfig, MCPManager

    config = MCPConfig.from_dict({
        "mcpServers": {
            "calculator": {
                "command": sys.executable,
                "args": [calc_server_path],
            }
        }
    })
    manager = MCPManager()
    await manager.initialize(config)

    try:
        info = manager.get_server_info()
        assert "calculator" in info
        assert info["calculator"]["connected"] is True
        assert info["calculator"]["tool_count"] == 3
    finally:
        await manager.shutdown()


async def test_call_disconnected_server():
    """call_tool on a non-existent server returns an error string."""
    from copanion.mcp import MCPManager

    manager = MCPManager()
    result = await manager.call_tool("nonexistent", "some_tool", {})
    assert "error" in result.lower() or "not connected" in result.lower()


# ─── 3. Agent Integration with MCP ─────────────────────────────────────

async def test_agent_uses_mcp_calculator(agent, llm_client, calc_server_path):
    """Agent uses MCP calculator tools to solve a math problem."""
    from copanion.mcp import MCPConfig, MCPManager

    config = MCPConfig.from_dict({
        "mcpServers": {
            "calculator": {
                "command": sys.executable,
                "args": [calc_server_path],
            }
        }
    })
    manager = MCPManager()
    await manager.initialize(config)

    mcp_tools = manager.get_tools()
    for tool in mcp_tools:
        agent.register_tool(tool)

    try:
        task = (
            "Use the calculator tools to compute the following: "
            "add 15 and 27, then multiply the result by 2. "
            "Report the final answer."
        )
        result = await agent.run(task)

        passed = await llm_judge(
            llm_client,
            task_description=task,
            result=result,
            criteria=(
                "The correct computation is (15+27)*2 = 84. "
                "The answer must contain 84."
            ),
        )
        assert passed, f"LLM judge FAILED calculator:\n{result[:500]}"
    finally:
        for tool in mcp_tools:
            agent.unregister_tool(tool.name)
        await manager.shutdown()


async def test_agent_uses_mcp_sqrt(agent, llm_client, calc_server_path):
    """Agent calls the sqrt MCP tool."""
    from copanion.mcp import MCPConfig, MCPManager

    config = MCPConfig.from_dict({
        "mcpServers": {
            "calculator": {
                "command": sys.executable,
                "args": [calc_server_path],
            }
        }
    })
    manager = MCPManager()
    await manager.initialize(config)

    mcp_tools = manager.get_tools()
    for tool in mcp_tools:
        agent.register_tool(tool)

    try:
        task = "Use the sqrt tool to compute the square root of 256."
        result = await agent.run(task)
        assert "16" in result, f"Expected 16 in result: {result[:300]}"
    finally:
        for tool in mcp_tools:
            agent.unregister_tool(tool.name)
        await manager.shutdown()


# ─── 4. Multiple MCP Servers ───────────────────────────────────────────

async def test_multi_server_connect(calc_server_path, notes_server_path):
    """MCPManager connects to two servers simultaneously."""
    from copanion.mcp import MCPConfig, MCPManager

    config = MCPConfig.from_dict({
        "mcpServers": {
            "calculator": {
                "command": sys.executable,
                "args": [calc_server_path],
            },
            "notes": {
                "command": sys.executable,
                "args": [notes_server_path],
            },
        }
    })
    manager = MCPManager()
    await manager.initialize(config)

    try:
        assert manager.connected_server_count == 2
        tools = manager.get_tools()
        tool_names = {t.name for t in tools}
        assert "add" in tool_names
        assert "save_note" in tool_names
        assert "list_notes" in tool_names
    finally:
        await manager.shutdown()


async def test_cross_server_direct_calls(calc_server_path, notes_server_path):
    """Direct tool calls work across different servers."""
    from copanion.mcp import MCPConfig, MCPManager

    config = MCPConfig.from_dict({
        "mcpServers": {
            "calculator": {
                "command": sys.executable,
                "args": [calc_server_path],
            },
            "notes": {
                "command": sys.executable,
                "args": [notes_server_path],
            },
        }
    })
    manager = MCPManager()
    await manager.initialize(config)

    try:
        # Calculator call
        result = await manager.call_tool("calculator", "add", {"a": 10, "b": 5})
        assert "15" in result

        # Notes calls
        await manager.call_tool("notes", "save_note", {
            "title": "Result",
            "content": "The sum is 15",
        })
        note = await manager.call_tool("notes", "get_note", {"title": "Result"})
        assert "15" in note

        listing = await manager.call_tool("notes", "list_notes", {})
        assert "Result" in listing
    finally:
        await manager.shutdown()


async def test_agent_multi_server_integration(
    agent, llm_client, calc_server_path, notes_server_path
):
    """Agent uses tools from two MCP servers in a single task."""
    from copanion.mcp import MCPConfig, MCPManager

    config = MCPConfig.from_dict({
        "mcpServers": {
            "calculator": {
                "command": sys.executable,
                "args": [calc_server_path],
            },
            "notes": {
                "command": sys.executable,
                "args": [notes_server_path],
            },
        }
    })
    manager = MCPManager()
    await manager.initialize(config)

    mcp_tools = manager.get_tools()
    for tool in mcp_tools:
        agent.register_tool(tool)

    try:
        task = (
            "Use the add tool to compute 100 + 200, "
            "then save the result as a note titled 'Sum'. "
            "Finally, list all notes and report what you saved."
        )
        result = await agent.run(task)

        saved = await manager.call_tool("notes", "get_note", {"title": "Sum"})
        listing = await manager.call_tool("notes", "list_notes", {})

        assert "300" in result, result[:500]
        assert "sum" in result.casefold(), result[:500]
        assert "300" in saved
        assert "Sum" in listing
    finally:
        for tool in mcp_tools:
            agent.unregister_tool(tool.name)
        await manager.shutdown()


# ─── 5. MCPProxyTool Properties ────────────────────────────────────────

async def test_proxy_tool_metadata(calc_server_path):
    """MCPProxyTool exposes correct name, description, schema, server_name."""
    from copanion.mcp import MCPConfig, MCPManager

    config = MCPConfig.from_dict({
        "mcpServers": {
            "calculator": {
                "command": sys.executable,
                "args": [calc_server_path],
            }
        }
    })
    manager = MCPManager()
    await manager.initialize(config)

    try:
        tools = manager.get_tools()
        add_tool = next(t for t in tools if t.name == "add")

        assert add_tool.server_name == "calculator"
        assert "add" in add_tool.description.lower() or "sum" in add_tool.description.lower()
        assert "properties" in add_tool.input_schema
        assert "a" in add_tool.input_schema["properties"]
        assert "b" in add_tool.input_schema["properties"]

        d = add_tool.to_dict()
        assert d["_mcp_server"] == "calculator"
    finally:
        await manager.shutdown()


async def test_proxy_tool_repr(calc_server_path):
    """MCPProxyTool has a readable repr."""
    from copanion.mcp import MCPConfig, MCPManager

    config = MCPConfig.from_dict({
        "mcpServers": {
            "calculator": {
                "command": sys.executable,
                "args": [calc_server_path],
            }
        }
    })
    manager = MCPManager()
    await manager.initialize(config)

    try:
        tools = manager.get_tools()
        add_tool = next(t for t in tools if t.name == "add")
        r = repr(add_tool)
        assert "add" in r
        assert "calculator" in r
    finally:
        await manager.shutdown()


# ─── 8. Cross-task cancel-scope teardown tolerance ─────────────────────
# Regression: anyio's stdio_client opens a cancel scope on the calling
# task. If shutdown runs from a different task (e.g. signal handler or
# different event-loop turn), __aexit__ raises a RuntimeError wrapped in
# a BaseExceptionGroup. _TolerantTransportContext must absorb that
# specific failure mode without masking real errors.


class TestCrossTaskTeardownTolerance:
    """Unit tests for the tolerant transport wrapper."""

    async def test_filter_all_cross_task_returns_none(self):
        from copanion.mcp.manager import (
            _BaseExceptionGroup,
            _filter_cross_task_errors,
        )

        assert _BaseExceptionGroup is not None
        eg = _BaseExceptionGroup(
            "g",
            [
                RuntimeError("Attempted to exit cancel scope in a different task A"),
                RuntimeError("Attempted to exit cancel scope in a different task B"),
            ],
        )
        assert _filter_cross_task_errors(eg) is None

    async def test_filter_mixed_returns_genuine(self):
        from copanion.mcp.manager import (
            _BaseExceptionGroup,
            _filter_cross_task_errors,
        )

        eg = _BaseExceptionGroup(
            "g",
            [
                RuntimeError("Attempted to exit cancel scope in a different task"),
                ValueError("real failure"),
            ],
        )
        remaining = _filter_cross_task_errors(eg)
        assert isinstance(remaining, ValueError)
        assert "real failure" in str(remaining)

    async def test_filter_preserves_unrelated_group(self):
        from copanion.mcp.manager import (
            _BaseExceptionGroup,
            _filter_cross_task_errors,
        )

        eg = _BaseExceptionGroup("g", [ValueError("a"), KeyError("b")])
        remaining = _filter_cross_task_errors(eg)
        assert isinstance(remaining, _BaseExceptionGroup)
        assert len(remaining.exceptions) == 2

    async def test_filter_handles_nested_groups(self):
        from copanion.mcp.manager import (
            _BaseExceptionGroup,
            _filter_cross_task_errors,
        )

        inner = _BaseExceptionGroup(
            "inner",
            [RuntimeError("Attempted to exit cancel scope in a different task")],
        )
        outer = _BaseExceptionGroup("outer", [inner, ValueError("real")])
        remaining = _filter_cross_task_errors(outer)
        assert isinstance(remaining, ValueError)


class _FakeInnerCM:
    """Minimal async-context-manager whose __aexit__ raises a configured error."""

    def __init__(self, raise_on_exit=None):
        self._raise = raise_on_exit

    async def __aenter__(self):
        return "entered"

    async def __aexit__(self, exc_type, exc, tb):
        if self._raise is not None:
            raise self._raise
        return False


async def test_tolerant_wrapper_suppresses_single_cross_task_error():
    from copanion.mcp.manager import _TolerantTransportContext

    err = RuntimeError("Attempted to exit cancel scope in a different task")
    async with _TolerantTransportContext(_FakeInnerCM(err)) as v:
        assert v == "entered"
    # Reaching here means the error was suppressed.


async def test_tolerant_wrapper_propagates_real_runtime_error():
    from copanion.mcp.manager import _TolerantTransportContext

    err = RuntimeError("genuine subsystem failure")
    with pytest.raises(RuntimeError, match="genuine subsystem failure"):
        async with _TolerantTransportContext(_FakeInnerCM(err)):
            pass


async def test_tolerant_wrapper_suppresses_all_cross_task_group():
    from copanion.mcp.manager import _BaseExceptionGroup, _TolerantTransportContext

    if _BaseExceptionGroup is None:
        pytest.skip("BaseExceptionGroup unavailable")

    eg = _BaseExceptionGroup(
        "unhandled errors in a TaskGroup (2 sub-exceptions)",
        [
            RuntimeError("Attempted to exit cancel scope in a different task A"),
            RuntimeError("Attempted to exit cancel scope in a different task B"),
        ],
    )
    async with _TolerantTransportContext(_FakeInnerCM(eg)):
        pass


async def test_tolerant_wrapper_re_raises_mixed_group_genuine_error():
    from copanion.mcp.manager import _BaseExceptionGroup, _TolerantTransportContext

    if _BaseExceptionGroup is None:
        pytest.skip("BaseExceptionGroup unavailable")

    eg = _BaseExceptionGroup(
        "unhandled errors in a TaskGroup (2 sub-exceptions)",
        [
            RuntimeError("Attempted to exit cancel scope in a different task"),
            ValueError("real failure during teardown"),
        ],
    )
    with pytest.raises(ValueError, match="real failure during teardown"):
        async with _TolerantTransportContext(_FakeInnerCM(eg)):
            pass


# ─── Standalone runner ─────────────────────────────────────────────────

if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
