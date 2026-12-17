import re
from unittest.mock import AsyncMock
from types import SimpleNamespace

import pytest

from copanion.tools.file.tools import ReadFileTool
from copanion.core.context import Context, Message, MessageRole
from copanion.core.execution_context import ExecutionContext
from copanion.core.tool_runner import ToolRunner
from copanion.tools.result_store import ToolResultStore
from copanion.core.compaction.microcompact import apply_microcompact
from copanion.core.compaction.autocompact import apply_autocompact


@pytest.mark.asyncio
async def test_pages_survive_runner_without_recursive_pointers(tmp_path):
    text = "中文abcdef\n" * 4100
    source = tmp_path / "tool_results" / "original.txt"
    source.parent.mkdir()
    source.write_text(text)
    tool = ReadFileTool(base_path=str(tmp_path))
    ctx = ExecutionContext(session_id="pages", cwd=str(tmp_path))
    ctx.result_store = ToolResultStore(tmp_path, "pages")
    runner = ToolRunner(
        tools={"read_file": tool}, context=Context(), exec_ctx=ctx,
        execute_tool=lambda *_: None, record_failure=lambda *_: "",
        max_tool_concurrency=1, disable_parallel_tools=False,
        tool_result_preview_chars=500, tool_result_budget_bytes=100000,
        tool_result_conversation_max_chars=1000,
        tool_result_conversation_preview_chars=500,
    )
    chunks = []
    offset = 0
    while offset < len(text):
        output = await tool.execute(path=str(source), offset=offset, limit=999999)
        delivered, pointer = runner._maybe_persist_large_output(
            tool_call_id=str(offset), tool_name="read_file", output=output)
        assert pointer is None and delivered == output
        body, footer = output.rsplit("\n\n[read_file slice:", 1)
        assert len(body) <= tool.page_content_chars
        chunks.append(body)
        match = re.search(r"chars (\d+)-(\d+) of", footer)
        assert int(match[1]) == offset
        offset = int(match[2])
    assert "".join(chunks) == text


@pytest.mark.asyncio
async def test_lines_and_long_line_continuation(tmp_path):
    path = tmp_path / "main.tex"
    text = "first\n" + "界" * 15000 + "\nlast\n"
    path.write_text(text)
    tool = ReadFileTool(base_path=str(tmp_path))
    assert await tool.execute(path=str(path), start_line=3, end_line=3) == (
        "last\n\n\n[read_file slice: chars 15007-15012 of 15012.]")
    first = await tool.execute(path=str(path), start_line=2, end_line=2)
    assert first.startswith("界" * 10000)
    assert "offset=10006" in first
    rest = await tool.execute(path=str(path), offset=10006)
    assert rest.startswith("界" * 5000 + "\nlast\n")
    small = tmp_path / "small.txt"
    small.write_text("unchanged")
    assert await tool.execute(path=str(small)) == "unchanged"


def history():
    result = []
    for n in range(6):
        result.extend([
            Message(role=MessageRole.ASSISTANT, content="", metadata={
                "tool_calls": [{"id": str(n), "type": "function",
                                "function": {"name": "read_file", "arguments": "{}"}}]}),
            Message(role=MessageRole.TOOL, content=str(n) * 3000,
                    metadata={"tool_call_id": str(n), "tool_name": "read_file"}),
        ])
    return result


@pytest.mark.asyncio
async def test_recent_tool_pairs_survive_both_compactors():
    ctx = Context()
    ctx.conversation_history = history()
    tail = [(m.role, m.content, dict(m.metadata)) for m in ctx.conversation_history[-6:]]
    llm = SimpleNamespace(call=AsyncMock(return_value={"content": "Summary of old interactions only."}))
    result = await apply_microcompact(ctx, llm_client=llm, keep_tail_turns=3)
    assert result.compressed_count == 3
    assert [(m.role, m.content, m.metadata) for m in ctx.conversation_history[-6:]] == tail
    result = await apply_autocompact(
        ctx, llm_client=llm, compress_fraction=.99, min_keep_tail_turns=3)
    assert result.applied
    assert [(m.role, m.content, m.metadata) for m in ctx.conversation_history[-6:]] == tail


@pytest.mark.asyncio
async def test_nullable_pagination_modes(tmp_path):
    import jsonschema

    tool = ReadFileTool(base_path=str(tmp_path))
    path = tmp_path / "source.txt"
    path.write_text("first\nsecond\n")
    args = dict(path=str(path), offset=0, limit=10000,
                start_line=None, end_line=None, start_page=None, end_page=None)
    jsonschema.validate(args, tool.input_schema)
    assert await tool.execute(**args) == path.read_text()
    args.update(offset=None, limit=None, start_line=2, end_line=2)
    jsonschema.validate(args, tool.input_schema)
    assert (await tool.execute(**args)).startswith("second\n")
