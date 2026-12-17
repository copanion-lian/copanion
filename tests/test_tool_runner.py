import asyncio
from pathlib import Path

import pytest

from copanion.core.agent import Agent
from copanion.core.context import Context
from copanion.core.deadline import ExecutionDeadline
from copanion.core.exceptions import ToolExecutionError
from copanion.core.execution_context import ExecutionContext
from copanion.core.tool_runner import ToolCallParser, ToolRunner
from copanion.tools.base import BaseTool
from copanion.tools.result_store import ToolResultStore


class _EchoTool(BaseTool):
    @property
    def name(self):
        return "echo"

    @property
    def description(self):
        return "Echo input"

    @property
    def input_schema(self):
        return {"type": "object", "properties": {"text": {"type": "string"}}}

    @property
    def is_concurrency_safe(self):
        return True

    async def execute(self, text: str = ""):
        return f"echo:{text}"


class _ValidatedTool(_EchoTool):
    @property
    def name(self):
        return "validated"

    def validate_input(self, tool_input):
        if not tool_input.get("text"):
            return "text is required"
        return None


class _PermissionedTool(_EchoTool):
    @property
    def name(self):
        return "permissioned"

    async def check_permissions(self, tool_input, exec_ctx=None):
        if tool_input.get("text") == "blocked":
            return "blocked by test policy"
        return None


class _EventTool(_EchoTool):
    @property
    def name(self):
        return "event_tool"

    def stream_events(self, tool_input, output):
        yield {"type": "custom_event", "content": tool_input.get("text", "")}


class _LongTool(_EchoTool):
    @property
    def name(self):
        return "long"

    async def execute(self, text: str = ""):
        return text


class _FailingStore:
    def store(self, *args, **kwargs):
        raise OSError("disk unavailable")

    def enforce_budget(self, max_bytes):
        return 0


def test_tool_call_parser_normalizes_provider_shapes():
    parser = ToolCallParser()

    parsed = parser.parse_many([
        {"id": "a", "name": "echo", "input": {"text": "one"}},
        {"id": "b", "function": {"name": "echo", "arguments": '{"text": "two"}'}},
        {"id": "c", "function": {"name": "echo", "arguments": "not-json"}},
    ])

    assert [call.name for call in parsed] == ["echo", "echo", "echo"]
    assert [call.input for call in parsed] == [
        {"text": "one"},
        {"text": "two"},
        {},
    ]


def test_tool_runner_executes_and_appends_tool_message(tmp_path):
    context = Context()
    exec_ctx = ExecutionContext(session_id="test", cwd=str(tmp_path))
    tool = _EchoTool()
    calls = [{"id": "call-1", "name": "echo", "input": {"text": "hello"}}]

    async def execute_tool(name, tool_input):
        return await tool.execute(**tool_input)

    runner = ToolRunner(
        tools={"echo": tool},
        context=context,
        exec_ctx=exec_ctx,
        execute_tool=execute_tool,
        record_failure=lambda *_: "",
        max_tool_concurrency=4,
        disable_parallel_tools=False,
        tool_result_preview_chars=500,
        tool_result_budget_bytes=10_000,
    )

    events = asyncio.run(_collect(runner.process(calls)))

    assert [event["type"] for event in events] == ["tool_start", "tool_result"]
    assert [event["tool_call_id"] for event in events] == ["call-1", "call-1"]
    assert events[1]["output"] == "echo:hello"
    assert context.conversation_history[-1].content == "echo:hello"
    assert context.conversation_history[-1].metadata["tool_call_id"] == "call-1"


@pytest.mark.asyncio
async def test_tool_runner_cancels_batch_at_deadline_phase_boundary(tmp_path):
    context = Context()
    exec_ctx = ExecutionContext(
        session_id="test",
        cwd=str(tmp_path),
        deadline=ExecutionDeadline(
            total_seconds=0.1,
            closure_reserve_seconds=0.1,
        ),
    )
    tool = _EchoTool()
    cancelled = asyncio.Event()

    async def execute_tool(name, tool_input):
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return "too late"

    runner = ToolRunner(
        tools={"echo": tool},
        context=context,
        exec_ctx=exec_ctx,
        execute_tool=execute_tool,
        record_failure=lambda *_: "",
        max_tool_concurrency=1,
        disable_parallel_tools=False,
        tool_result_preview_chars=500,
        tool_result_budget_bytes=10_000,
    )

    events = [
        event
        async for event in runner.process(
            [{"id": "call-1", "name": "echo", "input": {"text": "slow"}}]
        )
    ]

    assert [event["type"] for event in events] == ["tool_start", "tool_error"]
    assert "current phase ended" in events[1]["output"]
    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_typed_time_does_not_cancel_inflight_tool(tmp_path):
    context = Context()
    exec_ctx = ExecutionContext(
        session_id="test",
        cwd=str(tmp_path),
        deadline=ExecutionDeadline(
            total_seconds=0.01,
            closure_reserve_seconds=0.01,
            initial_elapsed_seconds=0.01,
        ),
    )
    exec_ctx.metadata["_execution_deadline_source"] = "typed_time"
    tool = _EchoTool()

    async def execute_tool(name, tool_input):
        await asyncio.sleep(0.02)
        return "completed safely"

    runner = ToolRunner(
        tools={"echo": tool},
        context=context,
        exec_ctx=exec_ctx,
        execute_tool=execute_tool,
        record_failure=lambda *_: "",
        max_tool_concurrency=1,
        disable_parallel_tools=False,
        tool_result_preview_chars=500,
        tool_result_budget_bytes=10_000,
    )

    events = [
        event
        async for event in runner.process(
            [{"id": "call-1", "name": "echo", "input": {"text": "slow"}}]
        )
    ]

    assert [event["type"] for event in events] == ["tool_start", "tool_result"]
    assert events[-1]["output"] == "completed safely"


@pytest.mark.asyncio
async def test_deadline_preserves_completed_parallel_tool_results(tmp_path):
    context = Context()
    exec_ctx = ExecutionContext(
        session_id="test",
        cwd=str(tmp_path),
        deadline=ExecutionDeadline(
            total_seconds=1.0,
            closure_reserve_seconds=1.0,
        ),
    )
    tool = _EchoTool()

    async def execute_tool(name, tool_input):
        if tool_input["text"] == "slow":
            await asyncio.sleep(10)
        else:
            await asyncio.sleep(0.01)
        return f"echo:{tool_input['text']}"

    runner = ToolRunner(
        tools={"echo": tool},
        context=context,
        exec_ctx=exec_ctx,
        execute_tool=execute_tool,
        record_failure=lambda *_: "",
        max_tool_concurrency=2,
        disable_parallel_tools=False,
        tool_result_preview_chars=500,
        tool_result_budget_bytes=10_000,
    )

    events = [
        event
        async for event in runner.process(
            [
                {"id": "fast", "name": "echo", "input": {"text": "fast"}},
                {"id": "slow", "name": "echo", "input": {"text": "slow"}},
            ]
        )
    ]

    results = events[2:]
    assert results[0]["type"] == "tool_result"
    assert results[0]["output"] == "echo:fast"
    assert results[1]["type"] == "tool_error"
    assert "current phase ended" in results[1]["output"]


def test_tool_runner_yields_tool_stream_events(tmp_path):
    context = Context()
    exec_ctx = ExecutionContext(session_id="test", cwd=str(tmp_path))
    tool = _EventTool()
    calls = [{"id": "call-1", "name": "event_tool", "input": {"text": "visible"}}]

    async def execute_tool(name, tool_input):
        return await tool.execute(**tool_input)

    runner = ToolRunner(
        tools={"event_tool": tool},
        context=context,
        exec_ctx=exec_ctx,
        execute_tool=execute_tool,
        record_failure=lambda *_: "",
        max_tool_concurrency=4,
        disable_parallel_tools=False,
        tool_result_preview_chars=500,
        tool_result_budget_bytes=10_000,
    )

    events = asyncio.run(_collect(runner.process(calls)))

    assert [event["type"] for event in events] == [
        "tool_start",
        "tool_result",
        "custom_event",
    ]
    assert events[2]["content"] == "visible"


def test_tool_runner_persists_conversation_large_output_before_hard_cap(tmp_path):
    context = Context()
    exec_ctx = ExecutionContext(session_id="test", cwd=str(tmp_path))
    exec_ctx.result_store = ToolResultStore(tmp_path, "test")
    tool = _LongTool()
    body = "HEAD-EVIDENCE\n" + ("A" * 15_970) + "\nTAIL-RESULT"
    calls = [{"id": "call-1", "name": "long", "input": {"text": body}}]

    async def execute_tool(name, tool_input):
        return await tool.execute(**tool_input)

    runner = ToolRunner(
        tools={"long": tool},
        context=context,
        exec_ctx=exec_ctx,
        execute_tool=execute_tool,
        record_failure=lambda *_: "",
        max_tool_concurrency=4,
        disable_parallel_tools=False,
        tool_result_preview_chars=4000,
        tool_result_budget_bytes=100_000,
        tool_result_conversation_max_chars=5000,
        tool_result_conversation_preview_chars=600,
    )

    events = asyncio.run(_collect(runner.process(calls)))

    assert events[1]["type"] == "tool_result"
    assert events[1]["success"] is True
    assert "output_path" in events[1]

    stored_path = Path(events[1]["output_path"])
    assert stored_path.read_text(encoding="utf-8") == body

    tool_message = context.conversation_history[-1]
    assert tool_message.content.startswith("[Tool output saved to:")
    assert f"{len(body)} chars" in tool_message.content
    assert "sha256:" in tool_message.content
    assert "read_file(path=" in tool_message.content
    assert "HEAD-EVIDENCE" in tool_message.content
    assert "TAIL-RESULT" in tool_message.content
    assert "Head/tail projection" in tool_message.content
    assert "offset=0" in tool_message.content
    assert len(tool_message.content) < 1200
    assert body not in tool_message.content


def test_persistence_failure_uses_bounded_head_tail(tmp_path):
    context = Context()
    exec_ctx = ExecutionContext(session_id="test", cwd=str(tmp_path))
    exec_ctx.result_store = _FailingStore()
    tool = _LongTool()
    body = "HEAD\n" + ("x" * 39_990) + "\nTAIL"
    calls = [{"id": "call-1", "name": "long", "input": {"text": body}}]

    async def execute_tool(name, tool_input):
        return body

    runner = ToolRunner(
        tools={"long": tool},
        context=context,
        exec_ctx=exec_ctx,
        execute_tool=execute_tool,
        record_failure=lambda *_: "",
        max_tool_concurrency=1,
        disable_parallel_tools=False,
        tool_result_preview_chars=1000,
        tool_result_budget_bytes=100_000,
        tool_result_conversation_max_chars=5000,
        tool_result_conversation_preview_chars=600,
    )

    events = asyncio.run(_collect(runner.process(calls)))

    assert events[1].get("output_path") is None
    message = context.conversation_history[-1].content
    assert "HEAD" in message
    assert "TAIL" in message


def test_current_result_eviction_does_not_advertise_dead_path(tmp_path):
    context = Context()
    exec_ctx = ExecutionContext(session_id="test", cwd=str(tmp_path))
    exec_ctx.result_store = ToolResultStore(tmp_path, "test")
    tool = _LongTool()
    body = "HEAD\n" + ("x" * 15_990) + "\nTAIL"
    calls = [{"id": "call-1", "name": "long", "input": {"text": body}}]

    async def execute_tool(name, tool_input):
        return body

    runner = ToolRunner(
        tools={"long": tool},
        context=context,
        exec_ctx=exec_ctx,
        execute_tool=execute_tool,
        record_failure=lambda *_: "",
        max_tool_concurrency=1,
        disable_parallel_tools=False,
        tool_result_preview_chars=1000,
        tool_result_budget_bytes=100,
        tool_result_conversation_max_chars=5000,
        tool_result_conversation_preview_chars=600,
    )

    events = asyncio.run(_collect(runner.process(calls)))

    assert events[1].get("output_path") is None
    message = context.conversation_history[-1].content
    assert "HEAD" in message and "TAIL" in message
    assert body not in message
    assert len(message) < 5_200
    assert "Tool output saved to:" not in message
    assert "exceeded the session storage budget" in message


def test_scoped_inline_override_preserves_complete_template(tmp_path):
    import json
    import subprocess
    import sys
    from types import SimpleNamespace
    from copanion.tools.progress.sidecar import ProgressSidecarService
    from copanion.tools.skill_tools import RunSkillScriptTool

    parent_tool = RunSkillScriptTool(None)
    child = SimpleNamespace(tools={"run_skill_script": parent_tool})
    ProgressSidecarService._restrict_to_progress_tools(child)
    assert child.tools['run_skill_script'] is not parent_tool
    assert not hasattr(parent_tool, 'conversation_inline_chars')
    template = subprocess.check_output([
        sys.executable, str(Path(__file__).resolve().parents[1] /
        'skills/iai-l4-research-progress-renderer/scripts/load_report_shell.py'),
    ], text=True)
    assert 12000 < len(template) < 40000
    context = Context()
    exec_ctx = ExecutionContext(session_id='template', cwd=str(tmp_path))
    exec_ctx.result_store = ToolResultStore(tmp_path, 'template')
    runner = ToolRunner(
        tools=child.tools, context=context, exec_ctx=exec_ctx,
        execute_tool=lambda *_: None, record_failure=lambda *_: '',
        max_tool_concurrency=1, disable_parallel_tools=False,
        tool_result_preview_chars=500, tool_result_budget_bytes=100000,
        tool_result_conversation_max_chars=12000,
        tool_result_conversation_preview_chars=2500,
    )
    result, path = runner._maybe_persist_large_output(
        tool_call_id='shell', tool_name='run_skill_script', output=template)
    assert result == template and path is None
    assert set(json.loads(result)) == {'html', 'css', 'js', 'content_block_example'}
    runner.tools = {'run_skill_script': parent_tool}
    _, path = runner._maybe_persist_large_output(
        tool_call_id='normal', tool_name='run_skill_script', output=template)
    assert path is not None
    runner.tools = child.tools
    _, path = runner._maybe_persist_large_output(
        tool_call_id='oversized', tool_name='run_skill_script', output='x' * 41000)
    assert path is not None  # Scoped override never removes the tool's hard cap.


def test_projection_retrieval_limit_fits_conversation_cap(tmp_path):
    context = Context()
    exec_ctx = ExecutionContext(session_id="test", cwd=str(tmp_path))
    exec_ctx.result_store = ToolResultStore(tmp_path, "test")
    tool = _LongTool()
    body = "x" * 16_000
    calls = [{"id": "call-1", "name": "long", "input": {"text": body}}]

    async def execute_tool(name, tool_input):
        return body

    runner = ToolRunner(
        tools={"long": tool},
        context=context,
        exec_ctx=exec_ctx,
        execute_tool=execute_tool,
        record_failure=lambda *_: "",
        max_tool_concurrency=1,
        disable_parallel_tools=False,
        tool_result_preview_chars=1000,
        tool_result_budget_bytes=100_000,
        tool_result_conversation_max_chars=5000,
        tool_result_conversation_preview_chars=600,
    )

    asyncio.run(_collect(runner.process(calls)))

    assert "offset=0, limit=4000" in context.conversation_history[-1].content


def test_projection_never_exceeds_conversation_cap(tmp_path):
    context = Context()
    exec_ctx = ExecutionContext(session_id="test", cwd=str(tmp_path))
    exec_ctx.result_store = ToolResultStore(tmp_path, "test")
    body = "HEAD\n" + ("x" * 15_990) + "\nTAIL"

    async def execute_tool(name, tool_input):
        return body

    runner = ToolRunner(
        tools={"long": _LongTool()},
        context=context,
        exec_ctx=exec_ctx,
        execute_tool=execute_tool,
        record_failure=lambda *_: "",
        max_tool_concurrency=1,
        disable_parallel_tools=False,
        tool_result_preview_chars=1000,
        tool_result_budget_bytes=100_000,
        tool_result_conversation_max_chars=500,
        tool_result_conversation_preview_chars=2000,
    )

    asyncio.run(
        _collect(
            runner.process(
                [{"id": "call-1", "name": "long", "input": {"text": body}}]
            )
        )
    )

    message = context.conversation_history[-1].content
    assert "HEAD" in message and "TAIL" in message
    assert len(message) < 1_100


def test_tool_runner_keeps_medium_output_inline_without_result_store(tmp_path):
    context = Context()
    exec_ctx = ExecutionContext(session_id="test", cwd=str(tmp_path))
    tool = _LongTool()
    body = "B" * 16_000
    calls = [{"id": "call-1", "name": "long", "input": {"text": body}}]

    async def execute_tool(name, tool_input):
        return await tool.execute(**tool_input)

    runner = ToolRunner(
        tools={"long": tool},
        context=context,
        exec_ctx=exec_ctx,
        execute_tool=execute_tool,
        record_failure=lambda *_: "",
        max_tool_concurrency=4,
        disable_parallel_tools=False,
        tool_result_preview_chars=4000,
        tool_result_budget_bytes=100_000,
        tool_result_conversation_max_chars=5000,
        tool_result_conversation_preview_chars=600,
    )

    events = asyncio.run(_collect(runner.process(calls)))

    assert events[1]["type"] == "tool_result"
    assert events[1].get("output_path") is None
    assert context.conversation_history[-1].content == body


def test_agent_execute_tool_uses_validation_hook():
    agent = Agent(llm_client=object(), tools=[_ValidatedTool()])

    with pytest.raises(ToolExecutionError) as exc_info:
        asyncio.run(agent._execute_tool("validated", {}))

    assert "text is required" in str(exc_info.value)


def test_agent_execute_tool_uses_permission_hook():
    agent = Agent(llm_client=object(), tools=[_PermissionedTool()])

    with pytest.raises(ToolExecutionError) as exc_info:
        asyncio.run(agent._execute_tool("permissioned", {"text": "blocked"}))

    assert "blocked by test policy" in str(exc_info.value)


def test_tool_runner_uses_validation_hook(tmp_path):
    context = Context()
    exec_ctx = ExecutionContext(session_id="test", cwd=str(tmp_path))
    tool = _ValidatedTool()
    calls = [{"id": "call-1", "name": "validated", "input": {}}]

    async def execute_tool(name, tool_input):
        return await tool.execute(**tool_input)

    runner = ToolRunner(
        tools={"validated": tool},
        context=context,
        exec_ctx=exec_ctx,
        execute_tool=execute_tool,
        record_failure=lambda *_: "",
        max_tool_concurrency=4,
        disable_parallel_tools=False,
        tool_result_preview_chars=500,
        tool_result_budget_bytes=10_000,
    )

    events = asyncio.run(_collect(runner.process(calls)))

    assert events[1]["type"] == "tool_error"
    assert events[0]["tool_call_id"] == events[1]["tool_call_id"] == "call-1"
    assert "text is required" in events[1]["output"]


def test_tool_runner_converts_semantic_access_block_to_error(tmp_path):
    context = Context()
    exec_ctx = ExecutionContext(session_id="test", cwd=str(tmp_path))
    tool = _EchoTool()
    calls = [{"id": "call-1", "name": "echo", "input": {"text": "blocked"}}]

    async def execute_tool(name, tool_input):
        return "403 - Forbidden"

    def classify_semantic(tool_name, output, tool_input):
        if "403 - forbidden" in output.lower():
            return True, "permission_denied"
        return False, None

    runner = ToolRunner(
        tools={"echo": tool},
        context=context,
        exec_ctx=exec_ctx,
        execute_tool=execute_tool,
        record_failure=lambda *_: "",
        max_tool_concurrency=4,
        disable_parallel_tools=False,
        tool_result_preview_chars=500,
        tool_result_budget_bytes=10_000,
        semantic_failure_classifier=classify_semantic,
    )

    events = asyncio.run(_collect(runner.process(calls)))

    assert events[1]["type"] == "tool_error"
    assert events[1]["success"] is False
    assert events[1]["failure_class"] == "permission_denied"
    assert context.conversation_history[-1].metadata["error"] is True
    assert "403 - Forbidden" in context.conversation_history[-1].content


def test_tool_runner_classifies_execution_exception(tmp_path):
    context = Context()
    exec_ctx = ExecutionContext(session_id="test", cwd=str(tmp_path))
    tool = _EchoTool()
    calls = [{"id": "call-1", "name": "echo", "input": {"text": "fail"}}]

    async def execute_tool(name, tool_input):
        raise ToolExecutionError("Command failed with code 1")

    def classify_semantic(tool_name, output, tool_input):
        if "command failed with code" in output.lower():
            return True, "execution_failed"
        return False, None

    runner = ToolRunner(
        tools={"echo": tool},
        context=context,
        exec_ctx=exec_ctx,
        execute_tool=execute_tool,
        record_failure=lambda *_: "",
        max_tool_concurrency=1,
        disable_parallel_tools=False,
        tool_result_preview_chars=500,
        tool_result_budget_bytes=10_000,
        semantic_failure_classifier=classify_semantic,
    )

    events = asyncio.run(_collect(runner.process(calls)))

    assert events[1]["type"] == "tool_error"
    assert events[1]["failure_class"] == "execution_failed"


def test_parallel_failures_emit_identical_guidance_once(tmp_path):
    context = Context()
    exec_ctx = ExecutionContext(session_id="test", cwd=str(tmp_path))
    tool = _EchoTool()

    async def execute_tool(name, tool_input):
        raise ToolExecutionError("same validation gate")

    recorded = []
    runner = ToolRunner(
        tools={"echo": tool},
        context=context,
        exec_ctx=exec_ctx,
        execute_tool=execute_tool,
        record_failure=lambda *args: (
            recorded.append(args)
            or "[[AGENT_HINT: ADAPTIVE REPLAN CHECKPOINT]] revise"
        ),
        max_tool_concurrency=4,
        disable_parallel_tools=False,
        tool_result_preview_chars=500,
        tool_result_budget_bytes=10_000,
    )

    events = asyncio.run(_collect(runner.process([
        {"id": "call-1", "name": "echo", "input": {"text": "one"}},
        {"id": "call-2", "name": "echo", "input": {"text": "two"}},
    ])))

    errors = [event for event in events if event["type"] == "tool_error"]
    assert len(recorded) == 1
    assert sum(bool(event.get("guidance")) for event in errors) == 1
    tool_messages = context.conversation_history[-2:]
    assert sum("ADAPTIVE REPLAN CHECKPOINT" in msg.content for msg in tool_messages) == 1


async def _collect(agen):
    return [event async for event in agen]


@pytest.mark.parametrize("tool_name", ["activate_skill", "deactivate_skill"])
def test_skill_instruction_results_survive_all_output_caps(tmp_path, tool_name):
    from copanion.tools.skill_tools import ActivateSkillTool, DeactivateSkillTool
    from copanion.skills.instructions import instruction_block
    cls = ActivateSkillTool if tool_name == "activate_skill" else DeactivateSkillTool
    context = Context()
    exec_ctx = ExecutionContext(session_id="instructions", cwd=str(tmp_path))
    exec_ctx.result_store = ToolResultStore(tmp_path, "instructions")
    runner = ToolRunner(
        tools={tool_name: cls(None)}, context=context, exec_ctx=exec_ctx,
        execute_tool=lambda *_: None, record_failure=lambda *_: "",
        max_tool_concurrency=1, disable_parallel_tools=False,
        tool_result_preview_chars=500, tool_result_budget_bytes=100000,
        tool_result_conversation_max_chars=1000,
        tool_result_conversation_preview_chars=500,
    )
    body = instruction_block("FULL INSTRUCTIONS " * 5000)
    output, path = runner._maybe_persist_large_output(
        tool_call_id="skill", tool_name=tool_name, output=body)
    assert output == body
    assert path is None


@pytest.mark.parametrize("tool_name", ["activate_skill", "deactivate_skill"])
def test_legacy_runner_also_preserves_full_skill_results(tool_name):
    from types import SimpleNamespace
    from copanion.tools.skill_tools import ActivateSkillTool, DeactivateSkillTool
    from copanion.skills.instructions import instruction_block
    cls = ActivateSkillTool if tool_name == "activate_skill" else DeactivateSkillTool
    body = instruction_block("FULL RULE " * 5000)

    async def execute(name, tool_input):
        return body

    agent = SimpleNamespace(tools={tool_name: cls(None)},
                            _execute_tool=execute,
                            _resolve_max_result_chars=lambda name: 1000,
                            _exec_ctx=None)
    event = asyncio.run(Agent._run_one_tool(agent, {
        "id": "skill", "name": tool_name, "input": {}}))
    assert event.success
    assert event.output == body
    assert event.output_path is None
