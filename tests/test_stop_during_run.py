"""Stop must be honoured wherever it lands in a run, and only in that run.

Regression tests for a web-UI bug: the user pressed Stop, the server answered
"Abort signal sent, stopping at next checkpoint...", and the run carried on and
delivered a final answer anyway. Three windows let that happen:

* run setup (workspace resolution, first-step planner) cleared the abort flag
  when it finished, so a Stop pressed during setup was silently dropped;
* the main loop only looked at the flag at the top of a step, so a Stop pressed
  while the model was generating was not noticed before that reply's answer
  (or its tool calls) had already been used;
* a Stop sent right behind the message is handled before the run has begun,
  and clearing stale Stops at run start must not clear that one.

One agent serves every conversation, and their runs take turns. A Stop pressed
in a conversation whose run is still queued must end that run, at once, and
must not reach the run in progress, which belongs to another conversation.

Most tests drive ``Agent.run_stream`` with a scripted model client and press
Stop the way the server does, with ``agent.abort()``. The last three sections
send ``{"type": "abort"}`` through the real ``/ws`` handler instead.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, Deque, Dict, List, Tuple

import pytest
from fastapi.testclient import TestClient
from starlette.datastructures import URL
from starlette.websockets import WebSocketDisconnect

from copanion.core.agent import Agent
from copanion.core.agent_types import build_subagent_config
from copanion.core.completion.decision import CompletionDecision, CompletionStatus
from copanion.core.context import MessageRole
from copanion.core.execution_checkpoint import save_execution_checkpoint
from copanion.core.execution_context import AbortRequested, run_unless_aborted
from copanion.tools.base import BaseTool, create_json_schema, create_string_property

# Upper bound for "ends promptly". The code under test needs milliseconds; the
# bound only has to be far below what a real model call takes.
_PROMPTLY = 5.0

_ABORT_HINT = (
    "[[AGENT_HINT: Abort]] Stop executing, I don't want the results now "
    "and will assign a new task."
)
_ABORT_ACK = "Understood! Task aborted. I'm ready for your next task."

# Script entry: the model call stays in flight until released or cancelled.
_HANG = object()
_LATE_REPLY = "late reply that must never be used"
# Script entry: in flight until released, then an ordinary final answer.
_SLOW = object()
_SLOW_ANSWER = "answer of the slow call"


class _ScriptedLLM:
    """Model client stub.

    First-step planner calls (recognised by their system prompt) get
    ``planner``; every other call takes the next ``script`` entry. An entry is
    a reply dict, a plain string (a final answer), ``_HANG``, ``_SLOW``, or a
    callable that is invoked at the moment the reply is produced.
    """

    _INJECTED_MSG_PREFIXES = ("[[AGENT_HINT:",)

    def __init__(self, script: Any = (), *, planner: Any = "DIRECT") -> None:
        self.script: List[Any] = list(script)
        self.planner = planner
        self.calls: List[str] = []  # "planner" / "main", in call order
        self.cancelled: List[str] = []  # calls cancelled while in flight
        self.messages_seen: List[List[Dict[str, Any]]] = []  # main calls only
        self.in_flight = asyncio.Event()
        self.release = asyncio.Event()

    async def call(self, **kwargs: Any) -> Dict[str, Any]:
        system_prompt = str(kwargs.get("system_prompt") or "")
        kind = "planner" if "You are a task planner" in system_prompt else "main"
        self.calls.append(kind)
        if kind == "planner":
            entry = self.planner
        else:
            self.messages_seen.append(list(kwargs.get("messages") or []))
            entry = self.script.pop(0) if self.script else "out of script"
        if entry is _HANG or entry is _SLOW:
            self.in_flight.set()
            try:
                await self.release.wait()
            except asyncio.CancelledError:
                self.cancelled.append(kind)
                raise
            entry = _LATE_REPLY if entry is _HANG else _SLOW_ANSWER
        if callable(entry):
            entry = entry()
        if isinstance(entry, str):
            return {"content": entry, "tool_calls": None}
        return entry


class _Tool(BaseTool):
    """A tool that records its calls and can be made to block."""

    def __init__(self, name: str, *, blocking: bool = False) -> None:
        self._name = name
        self._blocking = blocking
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.inputs: List[Dict[str, Any]] = []
        self.finished = 0

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return "Test tool."

    @property
    def input_schema(self) -> Dict[str, Any]:
        return create_json_schema(
            properties={"note": create_string_property(description="Any text")},
            required=[],
        )

    async def execute(self, **kwargs: Any) -> str:
        self.inputs.append(kwargs)
        self.started.set()
        if self._blocking:
            await self.release.wait()
        self.finished += 1
        return "tool finished"


def _tool_call(name: str, text: str = "calling a tool") -> Dict[str, Any]:
    return {
        "content": text,
        "tool_calls": [{"id": "call-1", "name": name, "input": {"note": "x"}}],
    }


async def _noop_async(*args: Any, **kwargs: Any) -> None:
    return None


def _stub_run_plumbing(agent: Agent, *, real_planner: bool = False) -> Agent:
    """Replace the parts of a run that need a browser, a workspace or a judge."""
    agent._reset_browser_state = _noop_async
    agent._resolve_and_apply_workspace = _noop_async
    if not real_planner:
        agent._maybe_plan_first = _noop_async
    agent._maybe_compact = _noop_async
    agent._build_system_prompt = lambda soul_context="", **kwargs: "system"
    agent._completion_contract_failure_reason = lambda task: None
    agent._flush_pending_usage_receipts = lambda: True

    async def _accept_completion(**kwargs: Any) -> CompletionDecision:
        return CompletionDecision(status=CompletionStatus.PASS, source="test")

    agent._completion_controller.evaluate_completion = _accept_completion
    return agent


def _make_agent(
    llm: _ScriptedLLM,
    tmp_path: Any,
    *,
    tools: Any = (),
    max_steps: int = 4,
    real_planner: bool = False,
) -> Agent:
    agent = Agent(
        llm_client=llm,
        tools=list(tools),
        max_steps=max_steps,
        memory_manager=None,
        log_dir=str(tmp_path / "logs"),
    )
    return _stub_run_plumbing(agent, real_planner=real_planner)


async def _drain(agent: Agent, task: str, events: List[Dict[str, Any]]) -> None:
    async for event in agent.run_stream(task):
        events.append(event)


def _start(agent: Agent, task: str) -> Tuple["asyncio.Task[None]", List[Dict[str, Any]]]:
    events: List[Dict[str, Any]] = []
    return asyncio.create_task(_drain(agent, task, events)), events


async def _run(agent: Agent, task: str) -> List[Dict[str, Any]]:
    run_task, events = _start(agent, task)
    await _within(run_task, "the run to end")
    return events


async def _within(awaitable: Any, what: str) -> Any:
    try:
        return await asyncio.wait_for(awaitable, _PROMPTLY)
    except asyncio.TimeoutError:
        pytest.fail(f"timed out waiting for {what}")


def _types(events: List[Dict[str, Any]]) -> List[str]:
    return [str(event.get("type")) for event in events]


def _history(agent: Agent) -> List[Tuple[str, Any]]:
    return [(m.role.value, m.content) for m in agent.context.conversation_history]


def _prompt_text(messages: List[Dict[str, Any]]) -> str:
    return "\n".join(str(message.get("content")) for message in messages)


def _assert_aborted(
    events: List[Dict[str, Any]], *, step: int, tool_calls: int = 0
) -> None:
    """The run ended with today's ``aborted`` event and gave no answer."""
    types = _types(events)
    assert types[0] == "start", types
    assert types[-1] == "aborted", types
    assert types.count("aborted") == 1, types
    assert "final_result" not in types, types
    assert "error" not in types, types
    last = events[-1]
    assert last["message"] == _ABORT_ACK
    assert last["step"] == step
    assert last["tool_calls"] == tool_calls
    assert last["success"] is False
    assert last["reason"] == "aborted"


def _assert_stopped_while_queued(events: List[Dict[str, Any]]) -> None:
    """The run never started: the ``aborted`` event is all it emitted."""
    assert events == [
        {
            "type": "aborted",
            "message": _ABORT_ACK,
            "step": 0,
            "tool_calls": 0,
            "success": False,
            "reason": "aborted",
        }
    ], events


def _assert_no_stop_reached_the_run_in_progress(agent: Agent, llm: Any) -> None:
    assert agent.is_aborted() is False
    assert not agent._exec_ctx.abort_event.is_set()
    assert llm.cancelled == []


def _assert_run_lock_is_free(agent: Agent) -> None:
    assert not agent._run_lock.locked()
    assert agent._run_lock_owner is None
    assert agent._run_lock_waiters == {}
    assert agent._stopped_before_start == set()


async def _eventually(condition: Any, what: str) -> None:
    async def poll() -> None:
        while not condition():
            await asyncio.sleep(0.005)

    await _within(poll(), what)


@pytest.fixture(autouse=True)
def _isolated_runtime(tmp_path, monkeypatch):
    # Everything the agent writes (context snapshots, task logs) stays in the
    # test's own temp dir; timed progress reports are opted into per test.
    monkeypatch.setenv("FILE_BASE_PATH", str(tmp_path))
    monkeypatch.setenv("PROGRESS_REPORTS_ENABLED", "false")


def _enable_timed_progress(monkeypatch) -> None:
    # With timed progress reports the loop pulls every strategy event from a
    # task of its own; Stop has to work on that path as well.
    monkeypatch.setenv("PROGRESS_REPORTS_ENABLED", "true")
    monkeypatch.setenv("PROGRESS_REPORT_AUTO_ENABLED", "true")
    monkeypatch.setenv("PROGRESS_REPORT_HEARTBEAT_SECONDS", "0.05")


def _timed_progress_is_on(agent: Agent) -> bool:
    return bool(agent._agent_loop._progress_reporter().auto_enabled())


# ---------------------------------------------------------------------------
# Stop during run setup
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("phase", ["browser_reset", "workspace_resolution"])
async def test_stop_during_setup_ends_run_as_aborted(tmp_path, phase):
    """The reported bug: Stop was acknowledged, then wiped at the end of setup."""
    llm = _ScriptedLLM(["answer that must not be produced"])
    agent = _make_agent(llm, tmp_path, real_planner=True)
    entered = asyncio.Event()
    release = asyncio.Event()
    phases_run: List[str] = []

    async def slow_phase(*args: Any, **kwargs: Any) -> None:
        entered.set()
        await release.wait()

    async def browser_reset() -> None:
        phases_run.append("browser_reset")
        if phase == "browser_reset":
            await slow_phase()

    async def resolve_workspace(task: str) -> None:
        phases_run.append("workspace_resolution")
        if phase == "workspace_resolution":
            await slow_phase()

    agent._reset_browser_state = browser_reset
    agent._resolve_and_apply_workspace = resolve_workspace

    run_task, events = _start(agent, "write a report")
    await _within(entered.wait(), f"setup to reach {phase}")
    assert agent.context.state.is_running is (phase == "workspace_resolution")
    agent.abort()
    release.set()  # the phase that was running completes after the Stop
    await _within(run_task, "the run to end after Stop")

    _assert_aborted(events, step=0)
    assert "step_start" not in _types(events)
    # No later setup phase was started, and no model call at all: neither the
    # first-step planner nor the main loop.
    assert phases_run == (
        ["browser_reset"]
        if phase == "browser_reset"
        else ["browser_reset", "workspace_resolution"]
    )
    assert llm.calls == []
    assert _history(agent) == [
        ("user", "write a report"),
        ("user", _ABORT_HINT),
        ("assistant", _ABORT_ACK),
    ]
    assert agent.context.state.is_running is False


async def test_stop_during_memory_retrieval_skips_the_planner(tmp_path):
    class _SlowMemory:
        def __init__(self) -> None:
            self.entered = asyncio.Event()
            self.release = asyncio.Event()
            self.episodes: List[Dict[str, Any]] = []

        async def retrieve_for_context(self, task: str, **kwargs: Any) -> str:
            self.entered.set()
            await self.release.wait()
            return "remembered context"

        async def store_episode(self, **kwargs: Any) -> None:
            self.episodes.append(kwargs)

    llm = _ScriptedLLM(["answer that must not be produced"])
    agent = _make_agent(llm, tmp_path, real_planner=True)
    memory = _SlowMemory()
    agent.memory_manager = memory

    run_task, events = _start(agent, "write a report")
    await _within(memory.entered.wait(), "setup to reach memory retrieval")
    agent.abort()
    memory.release.set()
    await _within(run_task, "the run to end after Stop")

    _assert_aborted(events, step=0)
    assert llm.calls == []


@pytest.mark.parametrize("reply_arrives", [False, True])
async def test_stop_during_first_step_planner_ends_run(tmp_path, reply_arrives):
    llm = _ScriptedLLM(["answer that must not be produced"], planner=_HANG)
    agent = _make_agent(llm, tmp_path, real_planner=True)

    run_task, events = _start(agent, "write a report")
    await _within(llm.in_flight.wait(), "the planner call to start")
    agent.abort()
    if reply_arrives:
        llm.release.set()  # the planner answers right after the Stop
    await _within(run_task, "the run to end after Stop")

    _assert_aborted(events, step=0)
    assert "step_start" not in _types(events)
    assert llm.calls == ["planner"]  # the main model was never called
    if not reply_arrives:
        # The wait was given up and the pending call cancelled, not left running.
        assert llm.cancelled == ["planner"]
    assert agent._current_plan is None
    assert _history(agent) == [
        ("user", "write a report"),
        ("user", _ABORT_HINT),
        ("assistant", _ABORT_ACK),
    ]


async def test_stop_during_checkpoint_resume_setup_ends_run_as_aborted(tmp_path):
    """Resuming from an execution checkpoint has its own setup path."""
    original = Agent(
        llm_client=_ScriptedLLM(),
        tools=[],
        session_id="original",
        max_steps=100,
        log_dir=str(tmp_path / "logs"),
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    original.context.update_state(current_task="Complete the original task", current_step=7)
    original.context.add_message(MessageRole.USER, "Complete the original task")
    original._exec_ctx.workspace_root = str(workspace)
    original._exec_ctx.cwd = str(workspace)
    original._exec_ctx.task_id = "T001"
    save_execution_checkpoint(
        original,
        system_prompt="original system instructions",
        step=7,
        tool_calls=6,
        reflections=1,
    )

    llm = _ScriptedLLM(["answer that must not be produced"])
    resumed = Agent(
        llm_client=llm,
        tools=[],
        session_id="retry",
        max_steps=100,
        log_dir=str(tmp_path / "logs"),
    )
    resumed.prepare_execution_resume("original")
    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow_browser_reset() -> None:
        entered.set()
        await release.wait()

    resumed._reset_browser_state = slow_browser_reset

    run_task, events = _start(resumed, resumed.context.state.current_task)
    await _within(entered.wait(), "the resume setup to start")
    resumed.abort()
    release.set()
    await _within(run_task, "the run to end after Stop")

    # The interrupted step (7) is the one that would have been retried.
    _assert_aborted(events, step=6, tool_calls=6)
    assert "step_start" not in _types(events)
    assert llm.calls == []
    assert _history(resumed)[-2:] == [("user", _ABORT_HINT), ("assistant", _ABORT_ACK)]


# ---------------------------------------------------------------------------
# Stop during the main loop
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("timed_progress", [False, True])
@pytest.mark.parametrize("reply_arrives", [False, True])
async def test_stop_during_model_call_ends_run_without_answer(
    tmp_path, monkeypatch, timed_progress, reply_arrives
):
    if timed_progress:
        _enable_timed_progress(monkeypatch)
    llm = _ScriptedLLM([_HANG])
    agent = _make_agent(llm, tmp_path)
    assert _timed_progress_is_on(agent) is timed_progress

    run_task, events = _start(agent, "summarise the paper")
    await _within(llm.in_flight.wait(), "the model call to start")
    agent.abort()
    if reply_arrives:
        llm.release.set()  # the model answers right after the Stop
    await _within(run_task, "the run to end after Stop")

    _assert_aborted(events, step=1)
    # Nothing of the reply is shown: no thinking text, no answer.
    assert "thinking" not in _types(events)
    assert _LATE_REPLY not in str(events)
    assert llm.calls == ["main"]
    if not reply_arrives:
        assert llm.cancelled == ["main"]
    # Same history as an abort at a step boundary: no half-written turn.
    assert _history(agent) == [
        ("user", "summarise the paper"),
        ("user", _ABORT_HINT),
        ("assistant", _ABORT_ACK),
    ]
    assert agent.context.state.is_running is False


@pytest.mark.parametrize("signal", ["abort", "flag_only"])
@pytest.mark.parametrize("reply", ["tool_call", "final_answer"])
async def test_reply_arriving_together_with_stop_is_discarded(tmp_path, signal, reply):
    tool = _Tool("note_tool")
    agent_ref: List[Agent] = []

    def reply_as_stop_lands() -> Any:
        agent = agent_ref[0]
        if signal == "abort":
            agent.abort()
        else:
            # Only the flag: the shared abort event can be cleared again by a
            # subagent run that starts in the same moment.
            agent._abort_flag = True
        if reply == "tool_call":
            return _tool_call("note_tool", "reply that must be dropped")
        return "reply that must be dropped"

    llm = _ScriptedLLM([reply_as_stop_lands, "follow-up that must not be requested"])
    agent = _make_agent(llm, tmp_path, tools=[tool])
    agent_ref.append(agent)

    events = await _run(agent, "summarise the paper")

    _assert_aborted(events, step=1)
    types = _types(events)
    assert "thinking" not in types
    assert "tool_start" not in types
    assert tool.inputs == []  # the tool call in the reply was not executed
    assert llm.calls == ["main"]
    assert "reply that must be dropped" not in str(events)
    assert _history(agent) == [
        ("user", "summarise the paper"),
        ("user", _ABORT_HINT),
        ("assistant", _ABORT_ACK),
    ]


@pytest.mark.parametrize("reply_arrives", [False, True])
async def test_stop_during_completion_check_gives_no_answer(tmp_path, reply_arrives):
    llm = _ScriptedLLM(["candidate answer"])
    agent = _make_agent(llm, tmp_path)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow_completion(**kwargs: Any) -> CompletionDecision:
        entered.set()
        await release.wait()
        return CompletionDecision(status=CompletionStatus.PASS, source="test")

    agent._completion_controller.evaluate_completion = slow_completion

    run_task, events = _start(agent, "summarise the paper")
    await _within(entered.wait(), "the completion check to start")
    agent.abort()
    if reply_arrives:
        release.set()  # the check passes right after the Stop
    await _within(run_task, "the run to end after Stop")

    _assert_aborted(events, step=1)
    assert _history(agent) == [
        ("user", "summarise the paper"),
        ("user", _ABORT_HINT),
        ("assistant", _ABORT_ACK),
    ]


async def test_stop_during_answer_comparison_gives_no_answer(tmp_path):
    """The judge that compares drafts is the last model wait before an answer."""
    llm = _ScriptedLLM(["first draft", "second draft"])
    # Enough step budget for the rejected first draft to get a second attempt.
    agent = _make_agent(llm, tmp_path, max_steps=12)
    decisions = [
        CompletionDecision(
            status=CompletionStatus.CONTINUE_WITH_FEEDBACK,
            feedback="add the missing section",
            source="test",
        ),
        CompletionDecision(status=CompletionStatus.PASS, source="test"),
    ]
    entered = asyncio.Event()
    release = asyncio.Event()

    async def scripted_completion(**kwargs: Any) -> CompletionDecision:
        return decisions.pop(0)

    async def slow_judge(task: str, response_a: str, response_b: str) -> str:
        entered.set()
        await release.wait()
        return "B"

    agent._completion_controller.evaluate_completion = scripted_completion
    agent._completion_runtime.judge_better_response = slow_judge

    run_task, events = _start(agent, "write the report")
    await _within(entered.wait(), "the answer comparison to start")
    agent.abort()
    release.set()  # this judge is not interrupted; its verdict arrives after the Stop
    await _within(run_task, "the run to end after Stop")

    _assert_aborted(events, step=2)
    assert llm.calls == ["main", "main"]


async def test_stop_pending_before_the_model_call_skips_the_call(tmp_path):
    """Context compaction is not interrupted, but nothing is started after it."""
    llm = _ScriptedLLM(["answer that must not be produced"])
    agent = _make_agent(llm, tmp_path)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow_compaction(*args: Any, **kwargs: Any) -> None:
        entered.set()
        await release.wait()

    agent._maybe_compact = slow_compaction

    run_task, events = _start(agent, "summarise the paper")
    await _within(entered.wait(), "compaction to start")
    agent.abort()
    # Only the flag is left, as when a subagent run that starts in the same
    # moment has cleared the shared abort event again.
    agent._exec_ctx.abort_event.clear()
    release.set()
    await _within(run_task, "the run to end after Stop")

    _assert_aborted(events, step=1)
    assert llm.calls == []


async def test_stop_during_tool_still_cancels_the_tool(tmp_path):
    """Unchanged behaviour: a running tool is cancelled, the run is aborted."""
    tool = _Tool("slow_tool", blocking=True)
    llm = _ScriptedLLM([_tool_call("slow_tool"), "answer that must not be produced"])
    agent = _make_agent(llm, tmp_path, tools=[tool])

    run_task, events = _start(agent, "run the slow tool")
    await _within(tool.started.wait(), "the tool to start")
    agent.abort()
    await _within(run_task, "the run to end after Stop")

    _assert_aborted(events, step=1, tool_calls=1)
    assert tool.finished == 0
    assert llm.calls == ["main"]
    assert _history(agent)[-2:] == [("user", _ABORT_HINT), ("assistant", _ABORT_ACK)]


async def test_stop_during_tool_at_step_limit_is_not_followed_by_a_summary(tmp_path):
    """The step guard reports the step limit before it looks at the Stop."""
    tool = _Tool("slow_tool", blocking=True)
    llm = _ScriptedLLM([_tool_call("slow_tool"), "summary that must not be produced"])
    agent = _make_agent(llm, tmp_path, tools=[tool], max_steps=1)

    run_task, events = _start(agent, "run the slow tool")
    await _within(tool.started.wait(), "the tool to start")
    agent.abort()
    await _within(run_task, "the run to end after Stop")

    _assert_aborted(events, step=1, tool_calls=1)
    assert "stopping" not in _types(events)
    assert llm.calls == ["main"]  # no limit summary was requested


@pytest.mark.parametrize("reply_arrives", [False, True])
async def test_stop_during_limit_summary_call_gives_no_answer(tmp_path, reply_arrives):
    tool = _Tool("quick_tool")
    llm = _ScriptedLLM([_tool_call("quick_tool"), _HANG])
    agent = _make_agent(llm, tmp_path, tools=[tool], max_steps=1)

    run_task, events = _start(agent, "run the quick tool")
    await _within(llm.in_flight.wait(), "the summary call to start")
    assert "stopping" in _types(events)  # the step limit was reached first
    agent.abort()
    if reply_arrives:
        llm.release.set()
    await _within(run_task, "the run to end after Stop")

    _assert_aborted(events, step=1, tool_calls=1)
    assert _LATE_REPLY not in str(events)
    assert llm.calls == ["main", "main"]
    if not reply_arrives:
        assert llm.cancelled == ["main"]


# ---------------------------------------------------------------------------
# A Stop belongs to the run it was pressed for
# ---------------------------------------------------------------------------


async def test_stale_stop_is_cleared_when_a_run_starts(tmp_path):
    llm = _ScriptedLLM(["fresh answer"])
    agent = _make_agent(llm, tmp_path)
    seen_at_first_setup_phase: List[Tuple[bool, bool]] = []

    async def first_setup_phase() -> None:
        seen_at_first_setup_phase.append(
            (agent.is_aborted(), agent._exec_ctx.abort_event.is_set())
        )

    agent._reset_browser_state = first_setup_phase
    agent.abort()  # left over: pressed when no run was active

    events = await _run(agent, "a new task")

    # Cleared before the new run awaited anything, not at the end of its setup.
    assert seen_at_first_setup_phase == [(False, False)]
    assert _types(events)[-1] == "final_result"
    assert events[-1]["content"] == "fresh answer"
    assert agent.is_aborted() is False


async def test_new_message_preempts_a_run_and_then_runs_clean(tmp_path):
    """The server's sequence: abort the active run, wait for it, start the next."""
    llm = _ScriptedLLM([_HANG, "answer to the second message"])
    agent = _make_agent(llm, tmp_path)

    first_task, first_events = _start(agent, "first message")
    await _within(llm.in_flight.wait(), "the first run's model call")
    agent.abort()
    await _within(first_task, "the pre-empted run to end")
    _assert_aborted(first_events, step=1)

    # The session can take the next message right away.
    second_events = await _run(agent, "second message")

    assert _types(second_events)[-1] == "final_result"
    assert second_events[-1]["content"] == "answer to the second message"
    assert "aborted" not in _types(second_events)
    assert agent.is_aborted() is False
    assert _history(agent) == [
        ("user", "first message"),
        ("user", _ABORT_HINT),
        ("assistant", _ABORT_ACK),
        ("user", "second message"),
        ("assistant", "answer to the second message"),
    ]
    # The model sees the aborted exchange, and nothing of the dropped reply.
    second_prompt = _prompt_text(llm.messages_seen[-1])
    assert "first message" in second_prompt
    assert _ABORT_ACK in second_prompt
    assert "second message" in second_prompt
    assert _LATE_REPLY not in second_prompt


async def test_queued_run_is_not_hit_by_the_stop_for_the_running_one(tmp_path):
    llm = _ScriptedLLM([_HANG, "answer of the queued run"])
    agent = _make_agent(llm, tmp_path)

    first_task, first_events = _start(agent, "running task")
    await _within(llm.in_flight.wait(), "the first run's model call")
    queued_task, queued_events = _start(agent, "queued task")
    await asyncio.sleep(0)  # the queued run now waits for the run lock
    assert queued_events == []

    agent.abort()
    await _within(first_task, "the running task to end")
    await _within(queued_task, "the queued task to end")

    _assert_aborted(first_events, step=1)
    assert _types(queued_events)[-1] == "final_result"
    assert queued_events[-1]["content"] == "answer of the queued run"
    assert "aborted" not in _types(queued_events)


@pytest.mark.parametrize("timed_progress", [False, True])
async def test_stop_handled_before_the_run_had_its_first_slice_is_kept(
    tmp_path, monkeypatch, timed_progress
):
    """Stop sent right behind the message.

    The server handles such a Stop before the task it created for the message
    has run at all. It names that task, so the reset at run start keeps it.
    """
    if timed_progress:
        _enable_timed_progress(monkeypatch)
    llm = _ScriptedLLM(["answer to the next message"])
    agent = _make_agent(llm, tmp_path, real_planner=True)
    assert _timed_progress_is_on(agent) is timed_progress

    run_task, events = _start(agent, "a task")  # created, has not run yet
    agent.abort(run_task=run_task)
    await _within(run_task, "the stopped run to end")

    _assert_aborted(events, step=0)
    assert llm.calls == []  # not even the first-step planner was asked
    assert _history(agent) == [
        ("user", "a task"),
        ("user", _ABORT_HINT),
        ("assistant", _ABORT_ACK),
    ]

    # The Stop was for that run only.
    next_events = await _run(agent, "next message")
    assert _types(next_events)[-1] == "final_result"
    assert next_events[-1]["content"] == "answer to the next message"
    assert agent.is_aborted() is False


async def test_stop_aimed_at_another_task_does_not_reach_this_run(tmp_path):
    llm = _ScriptedLLM(["fresh answer"])
    agent = _make_agent(llm, tmp_path)
    other_task = asyncio.create_task(asyncio.Event().wait())  # never runs the agent

    try:
        agent.abort(run_task=other_task)
        events = await _run(agent, "a new task")
    finally:
        other_task.cancel()
        await asyncio.gather(other_task, return_exceptions=True)

    assert _types(events)[-1] == "final_result"
    assert events[-1]["content"] == "fresh answer"
    assert agent.is_aborted() is False


async def test_stop_for_a_run_in_progress_is_not_kept_for_the_tasks_next_run(tmp_path):
    llm = _ScriptedLLM([_HANG, "answer of the second run"])
    agent = _make_agent(llm, tmp_path)
    first_events: List[Dict[str, Any]] = []
    second_events: List[Dict[str, Any]] = []

    async def two_runs() -> None:
        await _drain(agent, "first task", first_events)
        await _drain(agent, "second task", second_events)

    both = asyncio.create_task(two_runs())
    await _within(llm.in_flight.wait(), "the first run's model call")
    agent.abort(run_task=both)  # the named task is already inside its run
    await _within(both, "both runs to end")

    _assert_aborted(first_events, step=1)
    assert _types(second_events)[-1] == "final_result"
    assert second_events[-1]["content"] == "answer of the second run"


@pytest.mark.parametrize("entry_point", ["run_stream", "run_events"])
async def test_stop_for_a_queued_run_ends_it_at_once_and_spares_the_running_one(
    tmp_path, entry_point
):
    """One agent serves every conversation, and their runs queue for the run lock.

    A Stop pressed in a conversation whose run was still queued used to stop
    the run in progress, which belongs to another conversation.
    """
    llm = _ScriptedLLM([_SLOW, "answer of the next run"])
    agent = _make_agent(llm, tmp_path)
    observed: List[Dict[str, Any]] = []
    agent.register_event_observer(observed.append)
    queued_events: List[Dict[str, Any]] = []

    async def queued_run() -> None:
        async for event in getattr(agent, entry_point)("queued task"):
            queued_events.append(event)

    running_task, running_events = _start(agent, "running task")
    await _within(llm.in_flight.wait(), "the running task's model call")
    queued_task = asyncio.create_task(queued_run())
    await asyncio.sleep(0)  # the queued run now waits for the run lock
    assert queued_events == []

    agent.abort(run_task=queued_task)
    # It ends while the other run's model call is still in flight.
    await _within(queued_task, "the queued run to end")

    _assert_stopped_while_queued(queued_events)
    assert not running_task.done()
    _assert_no_stop_reached_the_run_in_progress(agent, llm)

    llm.release.set()
    await _within(running_task, "the running task to end")
    assert _types(running_events)[-1] == "final_result"
    assert running_events[-1]["content"] == _SLOW_ANSWER
    assert "aborted" not in _types(running_events)
    assert llm.calls == ["main"]  # the stopped run asked the model nothing
    # ... and wrote nothing into the conversation the agent was busy with,
    # nor into the event stream its observers follow.
    assert _history(agent) == [("user", "running task"), ("assistant", _SLOW_ANSWER)]
    assert _types(observed) == _types(running_events)
    _assert_run_lock_is_free(agent)

    # The Stop was for the queued run only.
    next_events = await _run(agent, "next task")
    assert _types(next_events)[-1] == "final_result"
    assert next_events[-1]["content"] == "answer of the next run"


@pytest.mark.parametrize("waiting_for_the_lock", [True, False])
async def test_each_queued_run_gets_only_its_own_stop(tmp_path, waiting_for_the_lock):
    """Stops for several queued runs are kept side by side, one per run."""
    llm = _ScriptedLLM([_SLOW, "answer of the run that was not stopped"])
    agent = _make_agent(llm, tmp_path)

    running_task, running_events = _start(agent, "running task")
    await _within(llm.in_flight.wait(), "the running task's model call")
    first_task, first_events = _start(agent, "first queued task")
    second_task, second_events = _start(agent, "second queued task")
    third_task, third_events = _start(agent, "third queued task")
    if waiting_for_the_lock:
        await asyncio.sleep(0)
    # Otherwise the Stops are handled before these tasks had their first slice.

    agent.abort(run_task=third_task)
    agent.abort(run_task=first_task)
    await _within(first_task, "the first queued run to end")
    await _within(third_task, "the third queued run to end")

    _assert_stopped_while_queued(first_events)
    _assert_stopped_while_queued(third_events)
    assert second_events == [] and not second_task.done()
    assert not running_task.done()
    _assert_no_stop_reached_the_run_in_progress(agent, llm)

    llm.release.set()
    await _within(running_task, "the running task to end")
    await _within(second_task, "the queued run that was not stopped")
    assert _types(running_events)[-1] == "final_result"
    assert running_events[-1]["content"] == _SLOW_ANSWER
    assert _types(second_events)[-1] == "final_result"
    assert second_events[-1]["content"] == "answer of the run that was not stopped"
    assert "aborted" not in _types(second_events)
    assert llm.calls == ["main", "main"]
    _assert_run_lock_is_free(agent)


async def test_stops_kept_for_two_runs_that_have_not_started_reach_both(tmp_path):
    """Idle agent; two messages, each followed at once by its own Stop."""
    llm = _ScriptedLLM(["answer to the next message"])
    agent = _make_agent(llm, tmp_path, real_planner=True)

    first_task, first_events = _start(agent, "first task")  # created, not run yet
    second_task, second_events = _start(agent, "second task")
    agent.abort(run_task=second_task)
    agent.abort(run_task=first_task)
    await _within(first_task, "the first stopped run to end")
    await _within(second_task, "the second stopped run to end")

    # Whichever starts first: neither Stop replaces or clears the other.
    _assert_aborted(first_events, step=0)
    assert _types(second_events)[-1] == "aborted", _types(second_events)
    assert "final_result" not in _types(second_events)
    assert llm.calls == []
    _assert_run_lock_is_free(agent)

    next_events = await _run(agent, "next message")
    assert _types(next_events)[-1] == "final_result"
    assert next_events[-1]["content"] == "answer to the next message"
    assert agent.is_aborted() is False


# ---------------------------------------------------------------------------
# Waiting for the run lock, and giving the wait up
# ---------------------------------------------------------------------------


async def test_queued_runs_still_start_in_the_order_they_arrived(tmp_path):
    # Each run takes the next scripted answer, so the answers tell the order.
    llm = _ScriptedLLM([_SLOW, "second", "third", "fourth"])
    agent = _make_agent(llm, tmp_path)

    running_task, running_events = _start(agent, "first task")
    await _within(llm.in_flight.wait(), "the running task's model call")
    queued = [_start(agent, f"{name} task") for name in ("second", "third", "fourth")]
    await asyncio.sleep(0)
    llm.release.set()
    await _within(
        asyncio.gather(running_task, *(task for task, _ in queued)), "all runs to end"
    )

    assert running_events[-1]["content"] == _SLOW_ANSWER
    assert [events[-1]["content"] for _, events in queued] == ["second", "third", "fourth"]
    _assert_run_lock_is_free(agent)


async def test_cancelled_queued_run_leaves_the_run_lock_consistent(tmp_path):
    """The server's watchdog cancels a session task, which may still be queued."""
    llm = _ScriptedLLM([_SLOW, "answer of the next run"])
    agent = _make_agent(llm, tmp_path)

    running_task, running_events = _start(agent, "running task")
    await _within(llm.in_flight.wait(), "the running task's model call")
    queued_task, queued_events = _start(agent, "queued task")
    await asyncio.sleep(0)  # the queued run now waits for the run lock

    queued_task.cancel()
    await asyncio.gather(queued_task, return_exceptions=True)
    assert queued_task.cancelled()
    assert queued_events == []
    assert not running_task.done()
    _assert_no_stop_reached_the_run_in_progress(agent, llm)

    llm.release.set()
    await _within(running_task, "the running task to end")
    assert _types(running_events)[-1] == "final_result"
    _assert_run_lock_is_free(agent)

    next_events = await _run(agent, "next task")
    assert _types(next_events)[-1] == "final_result"
    assert next_events[-1]["content"] == "answer of the next run"


async def _enter_run_scope(agent: Agent, seen: List[Tuple[Any, bool]]) -> None:
    async with agent._run_scope() as started:
        seen.append((started, agent.is_aborted()))


async def _queue_behind_a_held_run_lock(
    agent: Agent, seen: List[Tuple[Any, bool]]
) -> "asyncio.Task[None]":
    """Hold the run lock (as another conversation's run would) and queue behind it."""
    await agent._run_lock.acquire()
    waiting = asyncio.create_task(_enter_run_scope(agent, seen))
    await _eventually(lambda: waiting in agent._run_lock_waiters, "the run to queue")
    await asyncio.sleep(0)  # its request for the lock is queued as well
    return waiting


@pytest.mark.parametrize("stop_first", [True, False])
async def test_run_lock_handed_over_together_with_the_stop_starts_the_run_stopped(
    tmp_path, stop_first
):
    agent = _make_agent(_ScriptedLLM(["answer of the next run"]), tmp_path)
    seen: List[Tuple[Any, bool]] = []
    waiting = await _queue_behind_a_held_run_lock(agent, seen)

    if stop_first:
        agent.abort(run_task=waiting)
        agent._run_lock.release()  # the other run ends in the same moment
    else:
        agent._run_lock.release()
        agent.abort(run_task=waiting)
    await _within(waiting, "the queued run to resume")

    # The lock is this run's by then, so it starts, with its Stop pending for
    # run setup to find (which ends the run as aborted).
    assert seen == [(True, True)]
    _assert_run_lock_is_free(agent)
    next_events = await _run(agent, "next task")
    assert _types(next_events)[-1] == "final_result"
    assert agent.is_aborted() is False


async def test_run_lock_released_while_a_stopped_run_gives_up_its_wait_is_passed_on(
    tmp_path,
):
    agent = _make_agent(_ScriptedLLM(["answer of the run behind it"]), tmp_path)
    seen: List[Tuple[Any, bool]] = []
    stopped = await _queue_behind_a_held_run_lock(agent, seen)
    behind_task, behind_events = _start(agent, "task queued behind it")
    await _eventually(lambda: behind_task in agent._run_lock_waiters, "the run behind it")
    await asyncio.sleep(0)
    give_up = agent._give_up_run_lock

    def give_up_while_the_other_run_ends(acquiring: Any) -> None:
        agent._give_up_run_lock = give_up
        give_up(acquiring)
        agent._run_lock.release()  # before the abandoned request is withdrawn

    agent._give_up_run_lock = give_up_while_the_other_run_ends
    agent.abort(run_task=stopped)
    await _within(stopped, "the stopped run to end")
    await _within(behind_task, "the run queued behind it")

    assert seen == [(False, False)]  # never started, and no Stop left behind
    assert _types(behind_events)[-1] == "final_result"
    assert behind_events[-1]["content"] == "answer of the run behind it"
    _assert_run_lock_is_free(agent)


async def test_run_lock_handed_to_a_run_that_is_cancelled_is_given_back(tmp_path):
    agent = _make_agent(_ScriptedLLM(["answer of the next run"]), tmp_path)
    seen: List[Tuple[Any, bool]] = []
    waiting = await _queue_behind_a_held_run_lock(agent, seen)

    agent._run_lock.release()  # handed to the waiting run ...
    waiting.cancel()  # ... which is cancelled before it resumed
    await asyncio.gather(waiting, return_exceptions=True)

    assert waiting.cancelled()
    assert seen == []
    await _eventually(lambda: not agent._run_lock.locked(), "the lock to be given back")
    _assert_run_lock_is_free(agent)
    next_events = await _run(agent, "next task")
    assert _types(next_events)[-1] == "final_result"


# ---------------------------------------------------------------------------
# A run without a Stop
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("timed_progress", [False, True])
async def test_run_without_stop_is_unaffected(tmp_path, monkeypatch, timed_progress):
    if timed_progress:
        _enable_timed_progress(monkeypatch)
    tool = _Tool("note_tool")
    llm = _ScriptedLLM([_tool_call("note_tool", "let me take a note"), "the final answer"])
    agent = _make_agent(llm, tmp_path, tools=[tool], real_planner=True)
    assert _timed_progress_is_on(agent) is timed_progress

    events = await _run(agent, "take a note and answer")

    types = _types(events)
    assert types[0] == "start"
    assert types[-1] == "final_result"
    assert "aborted" not in types and "error" not in types
    assert types.count("step_start") == 2
    assert [e["content"] for e in events if e["type"] == "thinking"] == [
        "let me take a note",
        "the final answer",
    ]
    assert "tool_start" in types and "tool_result" in types
    assert tool.inputs == [{"note": "x"}]
    assert tool.finished == 1
    final = events[-1]
    assert final["content"] == "the final answer"
    assert final["steps"] == 2
    assert final["tool_calls"] == 1
    assert final["success"] is True
    assert llm.calls == ["planner", "main", "main"]
    assert llm.cancelled == []
    assert agent.is_aborted() is False
    history = _history(agent)
    assert history[0] == ("user", "take a note and answer")
    assert history[-1] == ("assistant", "the final answer")
    assert _ABORT_ACK not in str(history)


# ---------------------------------------------------------------------------
# Subagents share the parent's abort event
# ---------------------------------------------------------------------------


async def test_parent_stop_reaches_a_subagent_waiting_on_its_model(tmp_path):
    llm = _ScriptedLLM([_HANG])
    parent = _make_agent(llm, tmp_path)
    child = _stub_run_plumbing(
        parent.clone_for_subagent(build_subagent_config(), parent._exec_ctx)
    )

    run_task, events = _start(child, "sub task")
    await _within(llm.in_flight.wait(), "the subagent's model call")
    parent.abort()
    await _within(run_task, "the subagent run to end after the parent's Stop")

    assert _types(events)[-1] == "aborted"
    assert "final_result" not in _types(events)
    assert llm.cancelled == ["main"]


async def test_subagent_run_does_not_clear_the_parents_stop(tmp_path):
    """A child's run start resets the child, never the parent's own flag."""
    llm = _ScriptedLLM(["child answer"])
    parent = _make_agent(llm, tmp_path)
    child = _stub_run_plumbing(
        parent.clone_for_subagent(build_subagent_config(), parent._exec_ctx)
    )
    parent.abort()

    events = await _run(child, "sub task")

    assert _types(events)[-1] == "final_result"
    assert parent.is_aborted() is True


# ---------------------------------------------------------------------------
# Usage accounting of a call that was given up
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("reply_arrives", [False, True])
async def test_abandoned_model_call_does_not_break_usage_accounting(
    tmp_path, reply_arrives
):
    usage = {"input_tokens": 10, "output_tokens": 5}
    llm = _ScriptedLLM(
        [_HANG, {"content": "second answer", "tool_calls": None, "usage": usage}]
    )
    agent = _make_agent(llm, tmp_path)
    charged: List[Any] = []
    account = agent._account_llm_cost

    def recording_account(response: Any) -> None:
        # The accountant is offered a reply more than once; it charges it once.
        if response and not response.get("_usage_accounted"):
            charged.append(response.get("content"))
        account(response)

    agent._account_llm_cost = recording_account

    run_task, events = _start(agent, "first message")
    await _within(llm.in_flight.wait(), "the model call to start")
    agent.abort()
    if reply_arrives:
        llm.release.set()
    await _within(run_task, "the run to end after Stop")
    _assert_aborted(events, step=1)

    # A call that was cancelled returned nothing, so nothing is charged for it.
    # A reply that landed together with the Stop is charged (the provider did
    # the work) even though its content is dropped.
    assert charged == ([_LATE_REPLY] if reply_arrives else [])

    events = await _run(agent, "second message")
    assert events[-1]["type"] == "final_result"
    assert charged[-1] == "second answer"


# ---------------------------------------------------------------------------
# run_unless_aborted
# ---------------------------------------------------------------------------


async def test_run_unless_aborted_returns_the_result_when_not_stopped():
    async def operation() -> str:
        await asyncio.sleep(0)
        return "reply"

    assert await run_unless_aborted(asyncio.Event(), operation) == "reply"
    assert await run_unless_aborted(None, operation) == "reply"


async def test_run_unless_aborted_cancels_the_operation_when_stop_fires():
    stop = asyncio.Event()
    started = asyncio.Event()
    cancelled: List[bool] = []

    async def operation() -> str:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
        return "reply"

    waiter = asyncio.create_task(run_unless_aborted(stop, operation))
    await _within(started.wait(), "the operation to start")
    stop.set()
    with pytest.raises(AbortRequested):
        await _within(waiter, "the wait to be given up")
    # The operation was cancelled and awaited before the helper returned.
    assert cancelled == [True]


async def test_run_unless_aborted_does_not_start_once_stop_is_set():
    stop = asyncio.Event()
    stop.set()
    started: List[bool] = []

    async def operation() -> str:
        started.append(True)
        return "reply"

    with pytest.raises(AbortRequested):
        await run_unless_aborted(stop, operation)
    assert started == []


async def test_run_unless_aborted_does_not_start_when_stop_lands_before_its_first_slice():
    stop = asyncio.Event()
    started: List[bool] = []

    async def operation() -> str:
        started.append(True)
        return "reply"

    waiter = asyncio.create_task(run_unless_aborted(stop, operation))
    # Runs after the helper has scheduled the operation, and before the
    # operation gets its first slice.
    asyncio.get_running_loop().call_soon(stop.set)
    with pytest.raises(AbortRequested):
        await _within(waiter, "the wait to be given up")
    assert started == []


async def test_run_unless_aborted_passes_caller_cancellation_through():
    started = asyncio.Event()
    cancelled: List[bool] = []

    async def operation() -> str:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
        return "reply"

    waiter = asyncio.create_task(run_unless_aborted(asyncio.Event(), operation))
    await _within(started.wait(), "the operation to start")
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert cancelled == [True]


async def test_run_unless_aborted_passes_operation_errors_through():
    async def operation() -> str:
        raise ValueError("provider failed")

    with pytest.raises(ValueError, match="provider failed"):
        await run_unless_aborted(asyncio.Event(), operation)


# ---------------------------------------------------------------------------
# Through the real WebSocket handler
# ---------------------------------------------------------------------------


class _ThreadSafeLLM:
    """Scripted model for the WebSocket tests, where the app runs in its own thread.

    The first call of kind ``hang_on`` stays in flight until ``release`` is
    set. The wait is bounded on purpose: if a Stop were not honoured, the run
    would go on to a final answer and fail an assertion instead of blocking
    the test forever.
    """

    _INJECTED_MSG_PREFIXES = ("[[AGENT_HINT:",)

    def __init__(self, hang_on: str) -> None:
        self.hang_on = hang_on  # "planner", "main" or "other"
        self.calls: List[str] = []
        self.cancelled: List[str] = []  # calls cancelled while in flight
        self.in_flight = threading.Event()
        self.release = threading.Event()

    async def call(self, **kwargs: Any) -> Dict[str, Any]:
        system_prompt = str(kwargs.get("system_prompt") or "")
        if "You are a task planner" in system_prompt:
            kind = "planner"
        elif kwargs.get("tools"):
            kind = "main"
        else:
            kind = "other"  # e.g. the workspace-routing judge
        self.calls.append(kind)
        if kind == self.hang_on and not self.in_flight.is_set():
            self.in_flight.set()
            deadline = time.monotonic() + 20.0
            try:
                while not self.release.is_set() and time.monotonic() < deadline:
                    await asyncio.sleep(0.01)
            except asyncio.CancelledError:
                self.cancelled.append(kind)
                raise
        if kind == "planner":
            return {"content": "DIRECT", "tool_calls": None}
        return {"content": f"answer from the {kind} call", "tool_calls": None}


def _websocket_app(monkeypatch, tmp_path, llm: _ThreadSafeLLM) -> Tuple[Any, Agent]:
    """The real app and ``/ws`` handler around a real Agent with real run setup."""
    from copanion.api import server

    settings = server.get_settings().model_copy(
        update={"file_base_path": str(tmp_path), "agent_no_progress_timeout": 0}
    )
    monkeypatch.setattr(server, "get_settings", lambda: settings)
    app = server.create_app()
    agent = Agent(
        llm_client=llm,
        tools=[],
        max_steps=4,
        memory_manager=None,
        log_dir=str(tmp_path / "logs"),
    )
    app.state.shared["components"] = SimpleNamespace(agent=agent, scheduler=None)

    @asynccontextmanager
    async def lifespan(app: Any):  # no browser, bootstrap or channels
        yield

    app.router.lifespan_context = lifespan
    return app, agent


def _events_until_terminal(websocket: Any, on_event: Any = None) -> List[Dict[str, Any]]:
    events: List[Dict[str, Any]] = []
    for _ in range(200):
        event = websocket.receive_json()
        events.append(event)
        if on_event is not None:
            on_event(event)
        if event.get("type") in ("aborted", "final_result", "error"):
            return events
    pytest.fail(f"no terminal event among {_types(events)}")


@pytest.mark.parametrize("stop_during", ["planner", "main"])
def test_stop_over_websocket_ends_the_run_as_aborted(monkeypatch, tmp_path, stop_during):
    llm = _ThreadSafeLLM(hang_on=stop_during)
    app, agent = _websocket_app(monkeypatch, tmp_path, llm)

    def model_replies_once_stop_is_acknowledged(event: Dict[str, Any]) -> None:
        if event.get("type") == "abort_received":
            llm.release.set()

    with TestClient(app) as client:
        with client.websocket_connect("/ws") as websocket:
            websocket.send_json({"task": "write a short report", "session_id": "stop-test"})
            assert llm.in_flight.wait(_PROMPTLY), f"no {stop_during} call was made"
            websocket.send_json({"type": "abort"})
            first = _events_until_terminal(
                websocket, model_replies_once_stop_is_acknowledged
            )

            # The same session takes the next message straight away.
            websocket.send_json({"task": "second message", "session_id": "stop-test"})
            second = _events_until_terminal(websocket)

    types = _types(first)
    assert "abort_received" in types
    acknowledged = first[types.index("abort_received")]
    assert acknowledged["message"] == "Abort signal sent, stopping at next checkpoint..."
    # Acknowledged, and then really stopped: no thinking text, no final answer.
    assert types[-1] == "aborted", types
    assert "final_result" not in types and "thinking" not in types, types
    assert first[-1]["message"] == _ABORT_ACK
    assert first[-1]["step"] == (0 if stop_during == "planner" else 1)
    assert first[-1]["tool_calls"] == 0

    assert _types(second)[-1] == "final_result", _types(second)
    assert second[-1]["content"] == "answer from the main call"
    assert _history(agent) == [
        ("user", "write a short report"),
        ("user", _ABORT_HINT),
        ("assistant", _ABORT_ACK),
        ("user", "second message"),
        ("assistant", "answer from the main call"),
    ]


def test_new_websocket_message_takes_over_from_a_run_stuck_in_a_model_call(
    monkeypatch, tmp_path
):
    llm = _ThreadSafeLLM(hang_on="main")
    app, agent = _websocket_app(monkeypatch, tmp_path, llm)

    with TestClient(app) as client:
        with client.websocket_connect("/ws") as websocket:
            websocket.send_json({"task": "first message", "session_id": "stop-test"})
            assert llm.in_flight.wait(_PROMPTLY), "no model call was made"
            started = time.monotonic()
            # The server aborts the active run of the session and waits for it
            # before it starts the new one. The model call is never released.
            websocket.send_json({"task": "second message", "session_id": "stop-test"})
            first = _events_until_terminal(websocket)
            second = _events_until_terminal(websocket)
            elapsed = time.monotonic() - started

    assert _types(first)[-1] == "aborted", _types(first)
    assert "thinking" not in _types(first)
    assert _types(second)[-1] == "final_result", _types(second)
    assert second[-1]["content"] == "answer from the main call"
    assert elapsed < _PROMPTLY  # did not wait for the stuck model call
    assert not llm.release.is_set()


def test_stop_during_the_workspace_judge_of_a_follow_up_message(monkeypatch, tmp_path):
    """Setup of a follow-up message asks a model which workspace it continues.

    That call was not raced against Stop, so the run only ended once the judge
    had answered (and a workspace had been reserved for the stopped message).
    """
    from copanion.core.session_runtime import list_recent_task_workspaces

    def workspaces() -> List[str]:
        found = list_recent_task_workspaces(str(tmp_path), "stop-test", limit=10)
        return sorted(workspace.workspace_root for workspace in found)

    llm = _ThreadSafeLLM(hang_on="other")
    app, agent = _websocket_app(monkeypatch, tmp_path, llm)

    with TestClient(app) as client:
        with client.websocket_connect("/ws") as websocket:
            websocket.send_json({"task": "first message", "session_id": "stop-test"})
            first = _events_until_terminal(websocket)
            workspaces_before = workspaces()
            calls_before = len(llm.calls)

            websocket.send_json({"task": "follow-up message", "session_id": "stop-test"})
            assert llm.in_flight.wait(_PROMPTLY), "the workspace judge was not asked"
            started = time.monotonic()
            websocket.send_json({"type": "abort"})
            stopped = _events_until_terminal(websocket)  # the judge never answers
            elapsed = time.monotonic() - started
            calls_of_the_stopped_run = llm.calls[calls_before:]
            workspaces_after = workspaces()
            workspace_source = agent._exec_ctx.metadata.get("workspace_source")

            websocket.send_json({"task": "third message", "session_id": "stop-test"})
            third = _events_until_terminal(websocket)

    assert _types(first)[-1] == "final_result", _types(first)
    assert len(workspaces_before) == 1
    types = _types(stopped)
    assert "abort_received" in types, types
    assert types[-1] == "aborted", types
    assert stopped[-1]["message"] == _ABORT_ACK
    assert stopped[-1]["step"] == 0
    assert elapsed < _PROMPTLY  # did not wait for the judge
    assert not llm.release.is_set()
    assert calls_of_the_stopped_run == ["other"]
    assert llm.cancelled == ["other"]
    # No verdict, so no workspace was reserved for the stopped message, and
    # the fallback resolver did not bind one on a guess either.
    assert workspaces_after == workspaces_before
    assert workspace_source == "session_task_workspace"  # as the first message left it

    assert _types(third)[-1] == "final_result", _types(third)
    assert third[-1]["content"] == "answer from the main call"
    assert _history(agent) == [
        ("user", "first message"),
        ("assistant", "answer from the main call"),
        ("user", "follow-up message"),
        ("user", _ABORT_HINT),
        ("assistant", _ABORT_ACK),
        ("user", "third message"),
        ("assistant", "answer from the main call"),
    ]


# ---------------------------------------------------------------------------
# Frames that arrive back to back
# ---------------------------------------------------------------------------


class _QueuedFramesSocket:
    """Stand-in for the WebSocket of one ``/ws`` connection.

    ``receive_json`` hands over a frame that is already queued without yielding
    to the event loop, which is what the receive queue of uvicorn's WebSocket
    implementation does. Two frames sent back to back are therefore handled one
    right after the other: the handler reads the second before the task it
    created for the first has had its first slice. Starlette's TestClient
    yields between frames, so it cannot produce that order.
    """

    def __init__(self) -> None:
        self._frames: Deque[Any] = deque()
        self._arrived = asyncio.Event()
        self.events: List[Dict[str, Any]] = []
        self.query_params: Dict[str, str] = {}
        self.url = URL("ws://testserver/ws")
        self.base_url = URL("http://testserver/")

    def feed(self, *frames: Any) -> None:
        self._frames.extend(frames)
        self._arrived.set()

    async def accept(self) -> None:
        return None

    async def receive_json(self) -> Dict[str, Any]:
        while not self._frames:
            self._arrived.clear()
            await self._arrived.wait()
        frame = self._frames.popleft()
        if frame is None:  # the client went away
            raise WebSocketDisconnect(code=1000)
        return frame

    async def send_json(self, event: Dict[str, Any]) -> None:
        self.events.append(event)

    async def close(self, code: int = 1000) -> None:
        return None

    def terminal_events(self) -> List[Dict[str, Any]]:
        return [e for e in self.events if e.get("type") in ("aborted", "final_result", "error")]

    async def wait_for_terminal_events(self, count: int) -> None:
        async def enough() -> None:
            while len(self.terminal_events()) < count:
                await asyncio.sleep(0.005)

        await _within(enough(), f"terminal event number {count}, got {_types(self.events)}")


def _websocket_handler(app: Any) -> Any:
    return next(r.endpoint for r in app.routes if getattr(r, "path", None) == "/ws")


def _record_stops(agent: Agent) -> List[bool]:
    """For every Stop the server sends: had the run already begun?"""
    run_had_begun: List[bool] = []
    real_abort = agent.abort

    def abort(*args: Any, **kwargs: Any) -> None:
        run_had_begun.append(agent._run_lock_owner is not None)
        real_abort(*args, **kwargs)

    agent.abort = abort
    return run_had_begun


@pytest.mark.parametrize("message", ["first", "follow_up"])
async def test_stop_sent_right_behind_the_message_ends_the_run(
    monkeypatch, tmp_path, message
):
    """Task frame and ``{"type": "abort"}`` back to back on one socket.

    The Stop is acknowledged before the run has begun. It used to be cleared
    when the run started, so the run carried on to a final answer.
    """
    llm = _ThreadSafeLLM(hang_on="nothing")
    app, agent = _websocket_app(monkeypatch, tmp_path, llm)
    run_had_begun = _record_stops(agent)
    socket = _QueuedFramesSocket()
    handler = asyncio.create_task(_websocket_handler(app)(socket))
    earlier = 0
    try:
        if message == "follow_up":
            socket.feed({"task": "earlier message", "session_id": "stop-test"})
            await socket.wait_for_terminal_events(1)
            assert socket.terminal_events()[0]["type"] == "final_result"
            earlier_task = app.state.shared["task_sessions"]["stop-test"].task
            await _within(asyncio.shield(earlier_task), "the earlier task to finish")
            earlier = 1
        seen = len(socket.events)
        calls_before = list(llm.calls)

        socket.feed(
            {"task": "write a short report", "session_id": "stop-test"},
            {"type": "abort"},
        )
        await socket.wait_for_terminal_events(earlier + 1)
        stopped = socket.events[seen:]
        calls_of_the_stopped_run = llm.calls[len(calls_before):]
        # The terminal event is out before the session task has finished; a
        # message sent in between would replace that task (one more abort()).
        stopped_task = app.state.shared["task_sessions"]["stop-test"].task
        await _within(asyncio.shield(stopped_task), "the stopped task to finish")

        # The session takes the next message, and that one runs in full.
        socket.feed({"task": "next message", "session_id": "stop-test"})
        await socket.wait_for_terminal_events(earlier + 2)
    finally:
        socket.feed(None)
        await _within(handler, "the handler to exit")

    assert run_had_begun == [False]  # the order this test is about
    types = _types(stopped)
    assert "abort_received" in types, types
    assert types[-1] == "aborted", types
    assert "final_result" not in types and "thinking" not in types, types
    assert stopped[-1]["message"] == _ABORT_ACK
    assert stopped[-1]["step"] == 0
    assert stopped[-1]["tool_calls"] == 0
    assert calls_of_the_stopped_run == []  # no model call started after Stop

    last = socket.terminal_events()[-1]
    assert last["type"] == "final_result"
    assert last["content"] == "answer from the main call"
    assert _history(agent)[-5:] == [
        ("user", "write a short report"),
        ("user", _ABORT_HINT),
        ("assistant", _ABORT_ACK),
        ("user", "next message"),
        ("assistant", "answer from the main call"),
    ]


async def test_second_message_right_behind_the_first_replaces_it(monkeypatch, tmp_path):
    """Two task frames back to back: the first run is replaced before it began."""
    llm = _ThreadSafeLLM(hang_on="nothing")
    app, agent = _websocket_app(monkeypatch, tmp_path, llm)
    run_had_begun = _record_stops(agent)
    socket = _QueuedFramesSocket()
    handler = asyncio.create_task(_websocket_handler(app)(socket))
    try:
        socket.feed(
            {"task": "first message", "session_id": "stop-test"},
            {"task": "second message", "session_id": "stop-test"},
        )
        await socket.wait_for_terminal_events(2)
    finally:
        socket.feed(None)
        await _within(handler, "the handler to exit")

    assert run_had_begun == [False]
    first, second = socket.terminal_events()
    assert first["type"] == "aborted" and first["step"] == 0
    assert second["type"] == "final_result"
    assert second["content"] == "answer from the main call"
    assert llm.calls == ["planner", "main"]  # the replaced run asked the model nothing
    assert _history(agent) == [
        ("user", "first message"),
        ("user", _ABORT_HINT),
        ("assistant", _ABORT_ACK),
        ("user", "second message"),
        ("assistant", "answer from the main call"),
    ]


# ---------------------------------------------------------------------------
# Several conversations on one agent
# ---------------------------------------------------------------------------


@asynccontextmanager
async def _conversations(app: Any, llm: _ThreadSafeLLM, count: int):
    """``count`` WebSocket connections to one app, each with its own handler."""
    sockets = [_QueuedFramesSocket() for _ in range(count)]
    handlers = [asyncio.create_task(_websocket_handler(app)(s)) for s in sockets]
    try:
        yield sockets
    finally:
        llm.release.set()  # no model call may stay in flight after the test
        for socket in sockets:
            socket.feed(None)
        for handler in handlers:
            await _within(handler, "the handler to exit")
        # A terminal event reaches the client before its run has left the
        # agent, so let the session tasks finish as well.
        for session in list(app.state.shared["task_sessions"].values()):
            if session.task is not None:
                await _within(
                    asyncio.gather(session.task, return_exceptions=True),
                    "the session task to end",
                )


async def _queued(app: Any, agent: Agent, session_id: str) -> None:
    """Wait until the session's current run waits for the agent's run lock."""
    sessions = app.state.shared["task_sessions"]

    def waiting() -> bool:
        session = sessions.get(session_id)
        return session is not None and session.task in agent._run_lock_waiters

    await _eventually(waiting, f"the run of {session_id} to queue")


async def _settled(conversation: _QueuedFramesSocket, last: str) -> int:
    """How many events the conversation has had, once ``last`` is among them.

    The server queues what it sends and a model call starts in a worker
    thread, so the last event a run sends before it blocks can still be on its
    way when the run is seen to block. Counted then, that event would look
    like one that arrived afterwards.
    """
    await _eventually(lambda: last in _types(conversation.events), f"the {last} event")
    return len(conversation.events)


def _assert_ran_to_its_answer(conversation: _QueuedFramesSocket) -> None:
    """The conversation saw its own run and nothing of anybody's Stop."""
    types = _types(conversation.events)
    assert types[-1] == "final_result", types
    assert conversation.events[-1]["content"] == "answer from the main call"
    assert not {"abort_received", "aborted", "error", "info"} & set(types), types


async def test_stop_in_a_queued_conversation_ends_only_its_own_run(monkeypatch, tmp_path):
    """Conversation A's run is in progress, B's is queued behind it; Stop in B.

    That Stop used to end A's run, and B's own run then started regardless.
    """
    llm = _ThreadSafeLLM(hang_on="main")
    app, agent = _websocket_app(monkeypatch, tmp_path, llm)
    sessions = app.state.shared["task_sessions"]
    async with _conversations(app, llm, 2) as (conv_a, conv_b):
        conv_a.feed({"task": "long task", "session_id": "conv-a"})
        await _eventually(llm.in_flight.is_set, "conversation A's model call")
        conv_b.feed({"task": "task that gets stopped", "session_id": "conv-b"})
        await _queued(app, agent, "conv-b")
        seen_by_a = await _settled(conv_a, "step_start")
        seen_by_b = await _settled(conv_b, "status")

        conv_b.feed({"type": "abort"})
        await conv_b.wait_for_terminal_events(1)  # A's model call is still in flight

        assert _types(conv_b.events[seen_by_b:]) == ["abort_received", "aborted"]
        stopped = conv_b.events[-1]
        assert stopped["message"] == _ABORT_ACK
        assert stopped["step"] == 0 and stopped["tool_calls"] == 0
        # Nothing reached conversation A.
        assert conv_a.events[seen_by_a:] == []
        _assert_no_stop_reached_the_run_in_progress(agent, llm)
        # B's run never held the agent, so it was not given A's workspace.
        assert sessions["conv-a"].workspace_path is not None
        assert sessions["conv-b"].workspace_path is None

        llm.release.set()
        await conv_a.wait_for_terminal_events(1)
        _assert_ran_to_its_answer(conv_a)

        # Both conversations take their next message.
        conv_b.feed({"task": "next in b", "session_id": "conv-b"})
        await conv_b.wait_for_terminal_events(2)
        assert conv_b.terminal_events()[-1]["type"] == "final_result"
        # The stopped message left no turn in B's history: the agent was busy
        # with A, so that run never started.
        assert _history(agent) == [
            ("user", "next in b"),
            ("assistant", "answer from the main call"),
        ]
        conv_a.feed({"task": "next in a", "session_id": "conv-a"})
        await conv_a.wait_for_terminal_events(2)
        _assert_ran_to_its_answer(conv_a)
        assert _history(agent) == [
            ("user", "long task"),
            ("assistant", "answer from the main call"),
            ("user", "next in a"),
            ("assistant", "answer from the main call"),
        ]
    _assert_run_lock_is_free(agent)


async def test_stop_in_the_running_conversation_leaves_the_queued_one_alone(
    monkeypatch, tmp_path
):
    """Conversation A's run is in progress, B's is queued behind it; Stop in A."""
    llm = _ThreadSafeLLM(hang_on="main")
    app, agent = _websocket_app(monkeypatch, tmp_path, llm)
    async with _conversations(app, llm, 2) as (conv_a, conv_b):
        conv_a.feed({"task": "task that gets stopped", "session_id": "conv-a"})
        await _eventually(llm.in_flight.is_set, "conversation A's model call")
        conv_b.feed({"task": "queued task", "session_id": "conv-b"})
        await _queued(app, agent, "conv-b")

        conv_a.feed({"type": "abort"})
        await conv_a.wait_for_terminal_events(1)
        assert llm.cancelled == ["main"]  # stopped, not released
        # B's run starts once A's has ended, with nothing left to stop it.
        await conv_b.wait_for_terminal_events(1)

    types = _types(conv_a.events)
    assert "abort_received" in types and types[-1] == "aborted", types
    _assert_ran_to_its_answer(conv_b)
    assert llm.calls == ["planner", "main"] * 2
    assert agent.is_aborted() is False
    _assert_run_lock_is_free(agent)


async def test_stops_in_queued_conversations_each_end_their_own_run(monkeypatch, tmp_path):
    """A's run is in progress; B, C and D are queued; Stop in D, then in B."""
    llm = _ThreadSafeLLM(hang_on="main")
    app, agent = _websocket_app(monkeypatch, tmp_path, llm)
    async with _conversations(app, llm, 4) as (conv_a, conv_b, conv_c, conv_d):
        conv_a.feed({"task": "long task", "session_id": "conv-a"})
        await _eventually(llm.in_flight.is_set, "conversation A's model call")
        for conversation, name in ((conv_b, "conv-b"), (conv_c, "conv-c"), (conv_d, "conv-d")):
            conversation.feed({"task": f"task of {name}", "session_id": name})
            await _queued(app, agent, name)

        conv_d.feed({"type": "abort"})
        conv_b.feed({"type": "abort"})
        await conv_d.wait_for_terminal_events(1)
        await conv_b.wait_for_terminal_events(1)

        for stopped in (conv_b, conv_d):
            assert _types(stopped.events)[-2:] == ["abort_received", "aborted"]
        # A still runs and C still waits for its turn.
        assert conv_a.terminal_events() == [] and conv_c.terminal_events() == []
        _assert_no_stop_reached_the_run_in_progress(agent, llm)

        llm.release.set()
        await conv_a.wait_for_terminal_events(1)
        await conv_c.wait_for_terminal_events(1)

    _assert_ran_to_its_answer(conv_a)
    _assert_ran_to_its_answer(conv_c)
    assert llm.calls == ["planner", "main"] * 2  # B and D asked the model nothing
    _assert_run_lock_is_free(agent)


@pytest.mark.parametrize("back_to_back", [False, True])
async def test_new_message_replaces_a_queued_run_of_its_own_conversation(
    monkeypatch, tmp_path, back_to_back
):
    """A's run is in progress; B sends a message, and then another one."""
    llm = _ThreadSafeLLM(hang_on="main")
    app, agent = _websocket_app(monkeypatch, tmp_path, llm)
    first = {"task": "first message of b", "session_id": "conv-b"}
    second = {"task": "second message of b", "session_id": "conv-b"}
    async with _conversations(app, llm, 2) as (conv_a, conv_b):
        conv_a.feed({"task": "long task", "session_id": "conv-a"})
        await _eventually(llm.in_flight.is_set, "conversation A's model call")
        seen_by_a = await _settled(conv_a, "step_start")

        if back_to_back:
            conv_b.feed(first, second)  # replaced before its task had its first slice
        else:
            conv_b.feed(first)
            await _queued(app, agent, "conv-b")
            conv_b.feed(second)
        # The replaced run ends while A's model call is still in flight ...
        await conv_b.wait_for_terminal_events(1)
        replaced = conv_b.terminal_events()[0]
        assert replaced["type"] == "aborted" and replaced["step"] == 0
        # ... and its successor queues behind A in turn.
        await _queued(app, agent, "conv-b")
        assert conv_a.events[seen_by_a:] == []
        _assert_no_stop_reached_the_run_in_progress(agent, llm)

        llm.release.set()
        await conv_a.wait_for_terminal_events(1)
        await conv_b.wait_for_terminal_events(2)

    _assert_ran_to_its_answer(conv_a)
    answered = conv_b.terminal_events()[-1]
    assert answered["type"] == "final_result"
    assert answered["content"] == "answer from the main call"
    assert llm.calls == ["planner", "main"] * 2  # the replaced run asked nothing
    assert _history(agent) == [
        ("user", "second message of b"),
        ("assistant", "answer from the main call"),
    ]
    _assert_run_lock_is_free(agent)
