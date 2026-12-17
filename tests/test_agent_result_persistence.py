"""Integration test for tool-result disk persistence."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any, Dict, List

import pytest

from copanion.core.agent import Agent
from copanion.tools.base import BaseTool


pytestmark = pytest.mark.asyncio


class _StubLLM:
    async def call(self, **_: Any) -> Dict[str, Any]: # pragma: no cover
        return {"content": "", "tool_calls": None}

    async def call_with_vision(self, **_: Any) -> Dict[str, Any]: # pragma: no cover
        return {"content": "", "tool_calls": None}

    def validate_config(self) -> bool:
        return True


class _BigOutputTool(BaseTool):
    """Returns a string of length ``size`` so we can trip ``max_result_chars``."""

    is_read_only = True
    # Force the 30k default by not overriding max_result_chars.

    def __init__(self, size: int):
        self._size = size

    @property
    def name(self) -> str:
        return "big"

    @property
    def description(self) -> str:
        return "returns a very big string"

    @property
    def input_schema(self) -> Dict[str, Any]:
        return {"type": "object", "properties": {}}

    async def execute(self, **kwargs: Any) -> str:
        return "X" * self._size


async def test_large_output_persisted_to_disk(tmp_path: Path) -> None:
    os.environ["FILE_BASE_PATH"] = str(tmp_path)
    # Also poke the cached settings so get_settings() reflects the new base.
    from copanion.utils.config import get_settings
    get_settings().file_base_path = str(tmp_path)
    get_settings().resolve_paths()

    tool = _BigOutputTool(size=100_000) # well over 30k default
    agent = Agent(_StubLLM(), tools=[tool], debug=False)
    agent._session_id = "test-session"
    agent._exec_ctx.session_id = "test-session"
    # Rebuild the result store so it points at tmp_path.
    from copanion.tools.result_store import ToolResultStore
    agent._exec_ctx.result_store = ToolResultStore(tmp_path, "test-session")

    events: List[Dict[str, Any]] = []
    async for ev in agent._process_tool_calls([{"id": "c1", "name": "big", "input": {}}]):
        events.append(ev)

    # Find the tool_result event.
    result_events = [e for e in events if e.get("type") == "tool_result"]
    assert len(result_events) == 1
    assert result_events[0]["success"] is True
    assert "output_path" in result_events[0]

    # Conversation message is the short preview + path, not the full output.
    tool_msgs = [m for m in agent.context.conversation_history if m.role.value == "tool"]
    assert len(tool_msgs) == 1
    content = tool_msgs[0].content
    assert "[Tool output saved to:" in content
    assert "100000 chars" in content
    assert "=== Head/tail projection" in content
    assert "offset=0" in content
    # Critical: the message must NOT carry the full 100k body. The
    # current preview length is in the low-thousands range, so any
    # size much smaller than the raw output proves we're not
    # round-tripping the full body through the conversation.
    assert len(content) < len("X" * 100_000) // 10

    # And the full content IS recoverable via the result store.
    stored_path = Path(result_events[0]["output_path"])
    assert stored_path.exists()
    assert stored_path.read_text() == "X" * 100_000


async def test_small_output_stays_inline(tmp_path: Path) -> None:
    tool = _BigOutputTool(size=200)
    agent = Agent(_StubLLM(), tools=[tool], debug=False)
    from copanion.tools.result_store import ToolResultStore
    agent._exec_ctx.result_store = ToolResultStore(tmp_path, "s2")

    events = []
    async for ev in agent._process_tool_calls([{"id": "c1", "name": "big", "input": {}}]):
        events.append(ev)

    result_events = [e for e in events if e.get("type") == "tool_result"]
    assert len(result_events) == 1
    assert result_events[0].get("output_path") is None
    tool_msgs = [m for m in agent.context.conversation_history if m.role.value == "tool"]
    assert tool_msgs[0].content == "X" * 200
