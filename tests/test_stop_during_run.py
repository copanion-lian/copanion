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
    # It may have said that it waits, and nothing else.
    assert _types(queued_events) in ([], ["status"])
    queued_events.clear()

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


# ---------------------------------------------------------------------------
# Waiting for the run lock, and giving the wait up
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# A run without a Stop
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# Usage accounting of a call that was given up
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# run_unless_aborted
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# Several conversations on one agent
# ---------------------------------------------------------------------------
