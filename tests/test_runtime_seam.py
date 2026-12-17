"""Tests for the additive loop-runtime seam."""

import asyncio
import threading
import time

import pytest

from copanion.core.agent_loop import AgentLoop, LoopStrategy
from copanion.core.completion.decision import CompletionDecision, CompletionStatus
from copanion.core.context import Context, MessageRole
from copanion.core.execution_context import ExecutionContext
from copanion.core.plan import PlanEvidence, PlanStep, TaskPlan
from copanion.core.prompt_composer import PromptComposer
from copanion.core.runtime import (
    AgentCompletionService,
    AgentLoopControlService,
    AgentModelService,
    AgentOutputService,
    AgentRunLifecycle,
    AgentRuntimeGuards,
    AgentRunFactory,
    AgentToolRuntime,
    DefaultConversationService,
    DefaultRunLifecycle,
    DefaultRuntimeGuards,
    FinalOutcome,
    GuardDecision,
    LoopServices,
    PromptFrame,
    RunRequest,
    RunRuntime,
    RunState,
    SetupResult,
    UsageSnapshot,
    get_profile,
    parse_profile_switch,
    provider_cache_frame,
)
from copanion.core.runtime.profiles import allowed_tool_names_for_profile
from copanion.core.runtime.profiles import PROFILES


def _run(coro):
    return asyncio.run(coro)


def test_run_request_defaults_are_stable():
    request = RunRequest(task="ship it")

    assert request.task == "ship it"
    assert request.profile_name == "super_assistant"
    assert request.loop_name == "react"
    assert request.run_id
    assert request.metadata == {}


def test_run_state_wraps_canonical_contexts():
    request = RunRequest(task="t")
    context = Context()
    execution = ExecutionContext(session_id="s1", cwd="/tmp")
    state = RunState(request=request, context=context, execution=execution)

    assert state.context is context
    assert state.execution is execution
    assert state.current_step == 0
    assert state.elapsed_seconds >= 0


def test_default_services_are_noop_compatibility_adapters():
    request = RunRequest(task="t")
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )

    conversation = DefaultConversationService()
    conversation.mark_task_start(state)
    conversation.add_user_turn(state, "hello")
    conversation.add_assistant_turn(state, "hi")

    assert [m.role for m in state.context.conversation_history] == [
        MessageRole.USER,
        MessageRole.ASSISTANT,
    ]
    assert conversation.llm_messages(state)[0] == {"role": "user", "content": "hello"}

    guards = DefaultRuntimeGuards()
    decision = _run(guards.after_model_call(request, state, UsageSnapshot()))
    assert decision.action == "continue"
    assert not decision.should_stop

    lifecycle = DefaultRunLifecycle()
    setup = _run(lifecycle.setup(request, state))
    assert setup.metadata == {}


class _CountingLifecycle:
    def __init__(self):
        self.setup_calls = 0
        self.finalize_calls = 0
        self.cleanup_calls = 0

    async def setup(self, request, state):
        self.setup_calls += 1
        return SetupResult(metadata={"system_prompt": "system"})

    async def finalize(self, request, state, outcome):
        self.finalize_calls += 1

    async def cleanup(self, request, state, setup=None):
        self.cleanup_calls += 1


def test_run_runtime_makes_lifecycle_idempotent():
    request = RunRequest(task="t")
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )
    lifecycle = _CountingLifecycle()
    services = LoopServices(lifecycle=lifecycle)
    runtime = RunRuntime(request=request, state=state, services=services)

    first = _run(runtime.setup())
    second = _run(runtime.setup())
    _run(runtime.finalize(FinalOutcome(success=True, content="done")))
    _run(runtime.finalize(FinalOutcome(success=False, content="ignored")))
    _run(runtime.cleanup())
    _run(runtime.cleanup())

    assert first is second
    assert lifecycle.setup_calls == 1
    assert lifecycle.finalize_calls == 1
    assert lifecycle.cleanup_calls == 1


def test_loop_services_for_agent_wires_phase2_service_adapters():
    class _Agent:
        def __init__(self):
            self._prompt_composer = object()
            self.tools = {}
            self._exec_ctx = ExecutionContext(session_id="s1", cwd="/tmp")

    services = LoopServices.for_agent(_Agent())

    assert isinstance(services.model_runtime, AgentModelService)
    assert isinstance(services.output, AgentOutputService)
    assert isinstance(services.control, AgentLoopControlService)


def test_agent_model_service_delegates_tool_model_call():
    class _Agent:
        async def _call_llm(self, system_prompt, messages):
            self.system_prompt = system_prompt
            self.messages = messages
            return "thinking", [{"id": "1", "name": "read_file", "input": {}}]

    request = RunRequest(task="t")
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )
    agent = _Agent()
    text, tool_calls = _run(
        AgentModelService(agent).call_with_tools(
            request,
            state,
            system_prompt="system",
            messages=[{"role": "user", "content": "hi"}],
        )
    )

    assert text == "thinking"
    assert tool_calls[0]["name"] == "read_file"
    assert agent.system_prompt == "system"


def test_agent_model_service_preserves_tool_batch_metadata():
    from copanion.core.runtime.model import ToolCallBatch

    details = [{"type": "reasoning.encrypted", "data": "signed-payload"}]

    class _Agent:
        async def _call_llm(self, system_prompt, messages):
            return "thinking", ToolCallBatch(
                [{"id": "1", "name": "read_file", "input": {}}],
                reasoning_details=details,
            )

    request = RunRequest(task="t")
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )

    _text, tool_calls = _run(
        AgentModelService(_Agent()).call_with_tools(
            request,
            state,
            system_prompt="system",
            messages=[{"role": "user", "content": "hi"}],
        )
    )

    assert getattr(tool_calls, "reasoning_details") == details


def test_reasoning_details_survive_assistant_tool_turn_serialization():
    from types import SimpleNamespace

    from copanion.core.agent import Agent
    from copanion.core.agent_loop import ReActLoop
    from copanion.core.runtime.model import ToolCallBatch

    request = RunRequest(task="t")
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )
    loop = ReActLoop(object())
    loop.bind_runtime(request, state, LoopServices())
    details = [{"type": "reasoning.encrypted", "data": "signed-payload"}]
    calls = ToolCallBatch(
        [{"id": "1", "name": "read_file", "input": {}}],
        reasoning_details=details,
        reasoning_content="visible raw reasoning",
    )

    loop._add_assistant_tool_turn(state, "thinking", calls)
    serialized = Agent._prepare_llm_messages(SimpleNamespace(context=state.context))

    assert serialized[-1]["reasoning_details"] == details
    assert serialized[-1]["reasoning"] == "visible raw reasoning"
    assert serialized[-1]["tool_calls"][0]["function"]["name"] == "read_file"


def test_agent_model_service_respects_call_llm_override_before_runtime():
    class _Runtime:
        async def call_with_tools(self, system_prompt, messages):
            return "runtime", [{"id": "runtime", "name": "runtime_tool"}]

    class _Agent:
        def __init__(self):
            self._model_runtime = _Runtime()

        async def _call_llm(self, system_prompt, messages):
            self.system_prompt = system_prompt
            return "override", [{"id": "override", "name": "override_tool"}]

    request = RunRequest(task="t")
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )
    agent = _Agent()
    text, tool_calls = _run(
        AgentModelService(agent).call_with_tools(
            request,
            state,
            system_prompt="system",
            messages=[{"role": "user", "content": "hi"}],
        )
    )

    assert text == "override"
    assert tool_calls[0]["name"] == "override_tool"
    assert agent.system_prompt == "system"


def test_agent_model_service_requires_central_tool_call_adapter():
    class _Client:
        async def call(self, **kwargs):
            return {"content": "would bypass _call_llm", "tool_calls": []}

    class _Agent:
        llm_client = _Client()

    request = RunRequest(task="t")
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )

    async def _call():
        await AgentModelService(_Agent()).call_with_tools(
            request,
            state,
            system_prompt="system",
            messages=[{"role": "user", "content": "hi"}],
        )

    try:
        _run(_call())
    except RuntimeError as exc:
        assert "_call_llm" in str(exc)
    else:
        raise AssertionError("expected AgentModelService to require _call_llm")


def test_agent_model_service_text_call_accounts_cost():
    class _Client:
        async def call(self, **kwargs):
            self.kwargs = kwargs
            return {"content": "summary", "usage": {"input_tokens": 3}}

    class _Agent:
        temperature = 0.25

        def __init__(self):
            self.llm_client = _Client()
            self.accounted = None

        def _account_llm_cost(self, response):
            self.accounted = response

    request = RunRequest(task="t")
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )
    agent = _Agent()
    text = _run(
        AgentModelService(agent).call_text(
            request,
            state,
            system_prompt="system",
            messages=[{"role": "user", "content": "hi"}],
        )
    )

    assert text == "summary"
    assert agent.accounted["usage"]["input_tokens"] == 3
    assert agent.llm_client.kwargs["tools"] is None


def test_agent_model_service_text_call_fails_fast_without_client():
    class _Agent:
        llm_client = None

    request = RunRequest(task="t")
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )

    async def _call():
        await AgentModelService(_Agent()).call_text(
            request,
            state,
            system_prompt="system",
            messages=[{"role": "user", "content": "hi"}],
        )

    try:
        _run(_call())
    except RuntimeError as exc:
        assert "llm_client.call" in str(exc)
    else:
        raise AssertionError("expected AgentModelService to require llm_client.call")


def test_agent_output_service_prepares_and_adds_final_response():
    class _Agent:
        def __init__(self):
            self.context = Context()

    request = RunRequest(task="t")
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )
    output = AgentOutputService(_Agent())
    final = output.prepare_final_response(
        "THINK: present answer to user\nfinal answer",
        state=state,
    )
    output.add_assistant_message(state, final)

    assert final == "final answer"
    assert state.context.conversation_history[-1].role == MessageRole.ASSISTANT
    assert state.context.conversation_history[-1].content == final


def test_agent_output_service_attests_current_advertised_artifact(tmp_path):
    class _Agent:
        def __init__(self):
            self.context = Context()

    workspace = tmp_path / "workspace"
    artifact = workspace / "deliverables" / "report.md"
    artifact.parent.mkdir(parents=True)
    artifact.write_text("current bytes", encoding="utf-8")
    context = Context()
    context.set_environment_state("active_workspace", str(workspace))
    request = RunRequest(task="t")
    state = RunState(
        request=request,
        context=context,
        execution=ExecutionContext(session_id="s1", cwd=str(tmp_path)),
    )

    final = AgentOutputService(_Agent()).prepare_final_response(
        "Created `deliverables/report.md`; earlier measurement said 1 byte.",
        state=state,
    )

    manifest = state.metadata["final_artifact_manifest"]
    # The manifest is the audit record; the facts are not restated to the user.
    assert "Current artifact facts" not in final
    assert "COPANION_ARTIFACT_ATTESTATION" not in final
    assert manifest["artifacts"][0]["size_bytes"] == len("current bytes")
    assert manifest["artifacts"][0]["status"] == "current"
    assert (workspace / ".copanion" / "final-artifacts.json").is_file()

    legacy = (
        "Created `deliverables/report.md`.\n\n"
        "<!-- COPANION_ARTIFACT_ATTESTATION_BEGIN -->\n"
        "stale facts from an older build\n"
        "<!-- COPANION_ARTIFACT_ATTESTATION_END -->"
    )
    cleaned = AgentOutputService(_Agent()).prepare_final_response(legacy, state=state)
    assert "COPANION_ARTIFACT_ATTESTATION" not in cleaned
    assert "stale facts" not in cleaned


def test_agent_output_service_async_path_attests_artifact(tmp_path):
    class _Agent:
        def __init__(self):
            self.context = Context()

    workspace = tmp_path / "workspace"
    artifact = workspace / "deliverables" / "report.md"
    artifact.parent.mkdir(parents=True)
    artifact.write_text("current bytes", encoding="utf-8")
    context = Context()
    context.set_environment_state("active_workspace", str(workspace))
    request = RunRequest(task="t")
    state = RunState(
        request=request,
        context=context,
        execution=ExecutionContext(session_id="s1", cwd=str(tmp_path)),
    )

    final = _run(AgentOutputService(_Agent()).prepare_final_response_async(
        "Created `deliverables/report.md`.",
        state=state,
    ))

    assert "Current artifact facts" not in final
    assert state.metadata["final_artifact_manifest"]["artifacts"][0][
        "status"
    ] == "current"


def test_artifact_attestation_is_best_effort_and_clears_stale_manifest(
    tmp_path,
    monkeypatch,
):
    import copanion.core.runtime.output as output_module

    class _Agent:
        def __init__(self):
            self.context = Context()

    workspace = tmp_path / "workspace"
    artifact = workspace / "deliverables" / "report.md"
    artifact.parent.mkdir(parents=True)
    artifact.write_text("current bytes", encoding="utf-8")
    context = Context()
    context.set_environment_state("active_workspace", str(workspace))
    request = RunRequest(task="t")
    state = RunState(
        request=request,
        context=context,
        execution=ExecutionContext(session_id="s1", cwd=str(tmp_path)),
    )
    output = AgentOutputService(_Agent())

    def fail_hash(path):
        raise OSError("file vanished")

    monkeypatch.setattr(output_module, "_hash_file", fail_hash)
    final = output.prepare_final_response(
        "Created `deliverables/report.md`.",
        state=state,
    )

    assert "status `unreadable`" not in final
    assert state.metadata["final_artifact_manifest"]["artifacts"][0][
        "status"
    ] == "unreadable"

    plain = output.prepare_final_response("No files in this answer.", state=state)
    assert plain == "No files in this answer."
    assert "final_artifact_manifest" not in state.metadata
    assert not (workspace / ".copanion" / "final-artifacts.json").exists()


def test_artifact_attestation_skips_untrusted_absolute_paths(tmp_path):
    class _Agent:
        def __init__(self):
            self.context = Context()

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("not a task artifact", encoding="utf-8")
    context = Context()
    context.set_environment_state("active_workspace", str(workspace))
    request = RunRequest(task="t")
    state = RunState(
        request=request,
        context=context,
        execution=ExecutionContext(session_id="s1", cwd=str(tmp_path)),
    )

    final = AgentOutputService(_Agent()).prepare_final_response(
        f"Host file `{outside}`.",
        state=state,
    )

    assert "Current artifact facts" not in final
    assert "final_artifact_manifest" not in state.metadata


def test_agent_loop_control_service_handles_schedule_hint_and_limits():
    class _Agent:
        max_steps = 10
        timeout = 4

        def __init__(self):
            self.context = Context()

        def _has_runtime_human_input_this_run(self):
            return False

    request = RunRequest(
        task="schedule",
        metadata={"profile": get_profile("social_companion")},
    )
    context = Context()
    state = RunState(
        request=request,
        context=context,
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )
    control = AgentLoopControlService(_Agent())

    control.update_step(state, 2)
    control.after_tool_calls(
        request,
        state,
        [{"id": "call-1", "name": "create_schedule", "input": {}}],
    )

    assert state.current_step == 2
    assert context.state.current_step == 2
    assert control.max_steps(request, state) == 4
    assert control.timeout_seconds(request, state) == 4
    assert "Schedule created successfully" in context.conversation_history[-1].content


def test_agent_loop_control_service_suppresses_redundant_plan_updates():
    class _Agent:
        max_steps = 10
        timeout = 0

        def __init__(self):
            self.context = Context()
            self._current_plan = TaskPlan(
                goal="adaptive work",
                steps=[PlanStep(id=1, description="inspect", status="doing")],
            )

    agent = _Agent()
    request = RunRequest(task="work")
    state = RunState(
        request=request,
        context=agent.context,
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )
    control = AgentLoopControlService(agent)

    assert control.plan_update_event(request, state) is not None
    assert control.plan_update_event(request, state) is None
    agent._current_plan.steps[0].status = "done"
    assert control.plan_update_event(request, state) is not None


def test_plan_events_ignore_private_evidence_churn():
    class _Agent:
        max_steps = 10
        timeout = 0

        def __init__(self):
            self.context = Context()
            self._current_plan = TaskPlan(
                goal="adaptive work",
                steps=[PlanStep(id=1, description="inspect", status="doing")],
            )

    agent = _Agent()
    request = RunRequest(task="work")
    state = RunState(
        request=request,
        context=agent.context,
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )
    control = AgentLoopControlService(agent)

    assert control.plan_update_event(request, state) is not None
    agent._current_plan.steps[0].evidence.append(
        PlanEvidence(type="tool_success", ref="call-1", timestamp=1.0)
    )
    assert control.plan_update_event(request, state) is None


class _FakeBudgetMeter:
    enabled = True

    def __init__(self, *, hard=False):
        self.hard = hard

    def would_exceed(self):
        return True

    def is_hard_exceeded(self):
        return self.hard

    def snapshot(self):
        return {"spent": 2.0, "ceiling": 1.0, "remaining": 0.0}


class _BudgetController:
    breach_behavior = "soft"


def test_agent_runtime_guards_report_abort_budget_timeout_and_max_steps():
    class _Agent:
        def __init__(self):
            self.max_steps = 3
            self.timeout = 0
            self._abort_flag = False
            self._budget_breach_announced = False
            self._budget_controller = _BudgetController()
            self._exec_ctx = ExecutionContext(session_id="s1", cwd="/tmp")

    agent = _Agent()
    request = RunRequest(task="t")
    state = RunState(request=request, context=Context(), execution=agent._exec_ctx)
    guards = AgentRuntimeGuards(agent)

    decision = _run(guards.before_step(request, state))
    assert decision.action == "continue"

    state.current_step = 3
    decision = _run(guards.before_step(request, state))
    assert decision.should_stop
    assert decision.reason == "max_steps"

    state.current_step = 2
    profile_guards = AgentRuntimeGuards(agent, profile=get_profile("social_companion"))
    decision = _run(profile_guards.before_step(request, state))
    assert decision.action == "continue"

    state.current_step = 4
    decision = _run(profile_guards.before_step(request, state))
    assert decision.should_stop
    assert decision.reason == "max_steps"
    assert decision.metadata["max_steps"] == 3

    agent.max_steps = 10
    decision = _run(profile_guards.before_step(request, state))
    assert decision.should_stop
    assert decision.metadata["max_steps"] == 4
    agent.max_steps = 3

    state.current_step = 0
    agent._abort_flag = True
    decision = _run(guards.before_step(request, state))
    assert decision.should_stop
    assert decision.reason == "aborted"
    assert "Abort" in decision.metadata["user_message"]

    agent._abort_flag = False
    agent._exec_ctx.budget = _FakeBudgetMeter(hard=False)
    decision = _run(guards.before_step(request, state))
    assert decision.should_stop
    assert decision.reason == "budget"
    assert decision.metadata["event"]["action"] == "summarize"

    agent._exec_ctx.budget = None
    agent.timeout = 0.001
    state.metadata["start_time"] = 0.0
    decision = _run(guards.after_tool_batch(request, state))
    assert decision.should_stop
    assert decision.reason == "timeout"


def test_agent_runtime_guards_enter_soft_closure_after_typed_time_expires():
    class _TimeAwareness:
        @staticmethod
        def snapshot():
            return type(
                "Snapshot",
                (),
                {
                    "total_seconds": 60.0,
                    "elapsed_seconds": 61.0,
                    "remaining_seconds": 0.0,
                },
            )()

    agent = type(
        "Agent",
        (),
        {
            "timeout": 0,
            "max_steps": 100,
            "_abort_flag": False,
            "_exec_ctx": ExecutionContext(
                session_id="s1",
                cwd="/tmp",
                time_awareness=_TimeAwareness(),
            ),
        },
    )()
    request = RunRequest(task="typed time")
    state = RunState(request=request, context=Context(), execution=agent._exec_ctx)
    guards = AgentRuntimeGuards(agent)

    first = _run(guards.before_step(request, state))
    after_model = _run(
        guards.after_model_call(request, state, UsageSnapshot())
    )
    after_tools = _run(guards.after_tool_batch(request, state))

    assert not first.should_stop
    assert first.reason == "soft_time_closure"
    assert "Do not stop with unfinished required steps" in first.message
    assert state.execution.metadata["_soft_time_closure"] is True
    assert after_model.message == ""
    assert after_tools.message == ""


def test_after_model_guard_enforces_abort_and_cost_before_response_use():
    from copanion.core.budget import BudgetMeter

    execution = ExecutionContext(
        session_id="s1",
        cwd="/tmp",
        budget=BudgetMeter(ceiling_usd=10.0, spent_usd=10.0),
    )
    agent = type(
        "Agent",
        (),
        {
            "timeout": 0,
            "max_steps": 100,
            "_abort_flag": False,
            "_budget_breach_announced": False,
            "_budget_controller": type(
                "BudgetController", (), {"breach_behavior": "hard"}
            )(),
            "_exec_ctx": execution,
        },
    )()
    request = RunRequest(task="finish")
    state = RunState(request=request, context=Context(), execution=execution)
    guards = AgentRuntimeGuards(agent)

    cost = _run(guards.after_model_call(request, state, UsageSnapshot()))
    agent._abort_flag = True
    abort = _run(guards.after_model_call(request, state, UsageSnapshot()))

    assert cost.should_stop
    assert cost.reason == "budget_hard_stop"
    assert abort.should_stop
    assert abort.reason == "aborted"


def test_operational_deadline_remains_hard_after_soft_time_closure():
    from copanion.core.deadline import ExecutionDeadline

    execution = ExecutionContext(
        session_id="s1",
        cwd="/tmp",
        deadline=ExecutionDeadline(
            total_seconds=10,
            closure_reserve_seconds=2,
            initial_elapsed_seconds=10,
        ),
    )
    execution.metadata.update({
        "_execution_deadline_source": "operational_timeout",
        "_soft_time_closure": True,
    })
    agent = type(
        "Agent",
        (),
        {
            "timeout": 10,
            "max_steps": 100,
            "_abort_flag": False,
            "_exec_ctx": execution,
        },
    )()
    request = RunRequest(task="finish existing work")
    state = RunState(request=request, context=Context(), execution=execution)

    decision = _run(AgentRuntimeGuards(agent).before_step(request, state))

    assert decision.should_stop
    assert decision.reason == "timeout"


def test_typed_deadline_does_not_enter_hard_final_response_floor():
    from copanion.core.deadline import ExecutionDeadline
    from copanion.core.agent_loop import ReActLoop

    execution = ExecutionContext(
        session_id="s1",
        cwd="/tmp",
        deadline=ExecutionDeadline(
            total_seconds=100,
            closure_reserve_seconds=20,
            initial_elapsed_seconds=95,
        ),
    )
    execution.metadata["_execution_deadline_source"] = "typed_time"
    agent = type("Agent", (), {"_exec_ctx": execution})()
    loop = ReActLoop(agent)

    assert not loop._inside_timeout_finalization_floor(
        start_time=time.time() - 95,
        timeout_seconds=100,
        deadline=execution.deadline,
    )
    execution.metadata["_execution_deadline_source"] = "operational_timeout"
    assert loop._inside_timeout_finalization_floor(
        start_time=time.time() - 95,
        timeout_seconds=100,
        deadline=execution.deadline,
    )


def test_typed_deadline_model_call_can_use_old_final_response_floor():
    from copanion.core.deadline import ExecutionDeadline
    from copanion.core.agent_loop import ReActLoop

    class _Model:
        async def call_with_tools(self, request, state, **kwargs):
            return "bounded closure work", []

    request = RunRequest(task="finish required work")
    execution = ExecutionContext(
        session_id="s1",
        cwd="/tmp",
        deadline=ExecutionDeadline(
            total_seconds=100,
            closure_reserve_seconds=20,
            initial_elapsed_seconds=95,
        ),
    )
    execution.metadata["_execution_deadline_source"] = "typed_time"
    state = RunState(request=request, context=Context(), execution=execution)
    loop = ReActLoop(object())
    loop._model_service = lambda: _Model()

    result = _run(loop._call_model_with_tools(
        request=request,
        state=state,
        system_prompt="system",
        messages=[],
    ))
    assert result == ("bounded closure work", [])

    execution.metadata["_execution_deadline_source"] = "operational_timeout"
    with pytest.raises(asyncio.TimeoutError):
        _run(loop._call_model_with_tools(
            request=request,
            state=state,
            system_prompt="system",
            messages=[],
        ))


def test_agent_runtime_guards_emit_one_finishing_hint_before_exhaustion():
    class _TimeAwareness:
        @staticmethod
        def snapshot():
            return None

        @staticmethod
        def in_finalization_window():
            return True

    execution = ExecutionContext(
        session_id="s1",
        cwd="/tmp",
        time_awareness=_TimeAwareness(),
    )
    agent = type(
        "Agent",
        (),
        {
            "timeout": 0,
            "max_steps": 100,
            "_abort_flag": False,
            "_exec_ctx": execution,
        },
    )()
    request = RunRequest(task="finish existing work")
    state = RunState(request=request, context=Context(), execution=execution)
    guards = AgentRuntimeGuards(agent)

    first = _run(guards.before_step(request, state))
    second = _run(guards.before_step(request, state))

    assert not first.should_stop
    assert first.reason == "deadline_finalization"
    assert "writing, revision, review, and final delivery" in first.message
    assert "Do not invent missing evidence" in first.message
    assert second.message == ""


def test_operational_deadline_emits_finishing_hint_in_closure_reserve():
    from copanion.core.deadline import ExecutionDeadline

    execution = ExecutionContext(
        session_id="s1",
        cwd="/tmp",
        deadline=ExecutionDeadline(
            total_seconds=100,
            closure_reserve_seconds=20,
            initial_elapsed_seconds=85,
        ),
    )
    execution.metadata["_execution_deadline_source"] = "operational_timeout"
    agent = type(
        "Agent",
        (),
        {
            "timeout": 100,
            "max_steps": 100,
            "_abort_flag": False,
            "_exec_ctx": execution,
        },
    )()
    request = RunRequest(task="finish existing work")
    state = RunState(request=request, context=Context(), execution=execution)

    decision = _run(AgentRuntimeGuards(agent).before_step(request, state))

    assert not decision.should_stop
    assert decision.reason == "deadline_finalization"
    assert decision.metadata["deadline_source"] == "operational_timeout"
    assert 14 < decision.metadata["remaining_seconds"] <= 15


def test_effective_operational_deadline_ignores_typed_window_until_reserve():
    from copanion.core.deadline import ExecutionDeadline

    class _TimeAwareness:
        @staticmethod
        def snapshot():
            return None

        @staticmethod
        def in_finalization_window():
            return True

    execution = ExecutionContext(
        session_id="s1",
        cwd="/tmp",
        deadline=ExecutionDeadline(
            total_seconds=100,
            closure_reserve_seconds=20,
            initial_elapsed_seconds=50,
        ),
        time_awareness=_TimeAwareness(),
    )
    execution.metadata["_execution_deadline_source"] = "operational_timeout"
    agent = type(
        "Agent",
        (),
        {
            "timeout": 100,
            "max_steps": 100,
            "_abort_flag": False,
            "_exec_ctx": execution,
        },
    )()
    request = RunRequest(task="continue bounded work")
    state = RunState(request=request, context=Context(), execution=execution)

    decision = _run(AgentRuntimeGuards(agent).before_step(request, state))

    assert decision.message == ""
    assert "_deadline_finalization_hint_sent" not in execution.metadata


def test_finishing_hint_marker_resets_only_after_leaving_window():
    class _TimeAwareness:
        in_window = True

        @staticmethod
        def snapshot():
            return None

        def in_finalization_window(self):
            return self.in_window

    service = _TimeAwareness()
    execution = ExecutionContext(
        session_id="s1",
        cwd="/tmp",
        time_awareness=service,
    )
    agent = type(
        "Agent",
        (),
        {
            "timeout": 0,
            "max_steps": 100,
            "_abort_flag": False,
            "_exec_ctx": execution,
        },
    )()
    request = RunRequest(task="finish existing work")
    state = RunState(request=request, context=Context(), execution=execution)
    guards = AgentRuntimeGuards(agent)

    first = _run(guards.before_step(request, state))
    repeated = _run(guards.before_step(request, state))
    service.in_window = False
    outside = _run(guards.before_step(request, state))
    service.in_window = True
    reentered = _run(guards.before_step(request, state))

    assert first.message
    assert repeated.message == ""
    assert outside.message == ""
    assert reentered.message


def test_subagent_does_not_consume_root_deadline_finishing_hint():
    class _TimeAwareness:
        @staticmethod
        def snapshot():
            return None

        @staticmethod
        def in_finalization_window():
            return True

    execution = ExecutionContext(
        session_id="child",
        cwd="/tmp",
        subagent_depth=1,
        time_awareness=_TimeAwareness(),
    )
    agent = type(
        "Agent",
        (),
        {
            "timeout": 0,
            "max_steps": 100,
            "_abort_flag": False,
            "_exec_ctx": execution,
        },
    )()
    request = RunRequest(task="child work")
    state = RunState(request=request, context=Context(), execution=execution)

    decision = _run(AgentRuntimeGuards(agent).before_step(request, state))

    assert decision.message == ""
    assert "_deadline_finalization_hint_sent" not in execution.metadata


def test_react_loop_injects_non_stopping_guard_guidance():
    from copanion.core.agent_loop import ReActLoop

    class _OutputService:
        def __init__(self):
            self.user_messages = []

        def add_user_message(self, state, content):
            self.user_messages.append(content)

    request = RunRequest(task="finish")
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )
    output = _OutputService()
    loop = ReActLoop(object())
    loop.bind_runtime(
        request,
        state,
        LoopServices(output=output),
    )

    loop._apply_guard_guidance(
        state,
        GuardDecision(
            reason="deadline_finalization",
            message="[[AGENT_HINT: Deadline Finalization]] Finish now.",
        ),
    )

    assert output.user_messages == [
        "[[AGENT_HINT: Deadline Finalization]] Finish now."
    ]


def test_agent_runtime_guards_rate_limit_workflow_heartbeat():
    class _Executor:
        def __init__(self):
            self.calls = 0

        def run_workflow_heartbeat_hook(self, *, workspace=None):
            self.calls += 1

    executor = _Executor()
    execution = ExecutionContext(
        session_id="s1",
        cwd="/tmp",
        workspace_root="/tmp/workspace",
    )
    agent = type(
        "Agent",
        (),
        {
            "timeout": 0,
            "skill_executor": executor,
            "_exec_ctx": execution,
        },
    )()
    request = RunRequest(task="heartbeat")
    state = RunState(request=request, context=Context(), execution=execution)
    guards = AgentRuntimeGuards(agent)

    _run(guards.after_tool_batch(request, state))
    _run(guards.after_tool_batch(request, state))

    assert executor.calls == 1


def test_agent_runtime_guards_retry_failed_workflow_heartbeat():
    class _Executor:
        def __init__(self):
            self.calls = 0

        def run_workflow_heartbeat_hook(self, *, workspace=None):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("transient heartbeat failure")

    executor = _Executor()
    execution = ExecutionContext(
        session_id="s1",
        cwd="/tmp",
        workspace_root="/tmp/workspace",
    )
    agent = type(
        "Agent",
        (),
        {
            "timeout": 0,
            "skill_executor": executor,
            "_exec_ctx": execution,
        },
    )()
    request = RunRequest(task="heartbeat")
    state = RunState(request=request, context=Context(), execution=execution)
    guards = AgentRuntimeGuards(agent)

    _run(guards.after_tool_batch(request, state))
    _run(guards.after_tool_batch(request, state))

    assert executor.calls == 1
    execution.metadata["_workflow_heartbeat_failed_at"] = 0.0
    _run(guards.after_tool_batch(request, state))

    assert executor.calls == 2
    assert execution.metadata.get("_workflow_heartbeat_at", 0) > 0
    assert "_workflow_heartbeat_failed_at" not in execution.metadata


def test_prompt_frame_supports_cache_aware_three_tier_metadata():
    cached = provider_cache_frame(
        name="dynamic_context:skill",
        content="active skill",
        placement="cached_dynamic",
        refresh_key="abc",
        provider_cache_control={"type": "ephemeral"},
    )
    trailing = PromptFrame(
        name="dynamic_context:active_hint",
        content="volatile state",
        placement="trailing_hint",
    )

    assert cached.cache_scope == "provider_cache"
    assert cached.provider_cache_control == {"type": "ephemeral"}
    assert trailing.cache_scope == "none"


class _PromptAgent:
    def __init__(self):
        self.context = Context()

    def _build_system_prompt(self, *, soul_context="", **kwargs):
        return "system" + soul_context

    def _build_dynamic_context_hint(self):
        return {"role": "user", "content": "[[AGENT_HINT: Active Context]]\nnow"}

    def _prepare_llm_messages(self):
        return [{"role": "user", "content": "task"}]


def test_prompt_composer_describes_cached_frames_without_appending():
    agent = _PromptAgent()
    agent.context.add_message(
        MessageRole.USER,
        "[[AGENT_HINT: Cached Context Frame: Active Skill]]\nbody",
        metadata={
            "source": "dynamic_context_frame",
            "dynamic_context_frame_key": "skill",
            "dynamic_context_frame_hash": "hash1",
            "dynamic_context_frame_label": "Cached Context Frame: Active Skill",
            "dynamic_context_frame_step": 3,
        },
    )
    before = len(agent.context.conversation_history)

    frames = PromptComposer(agent).build_prompt_frames()

    assert len(agent.context.conversation_history) == before
    assert [frame.placement for frame in frames] == ["cached_dynamic", "trailing_hint"]
    assert frames[0].metadata["frame_key"] == "skill"
    assert frames[1].cache_scope == "none"


def test_react_prompt_message_builder_uses_prompt_service_frames():
    from copanion.core.agent_loop import ReActLoop

    class _PromptService:
        def __init__(self):
            self.refreshed_steps = []

        def refresh_context_frames(self, *, step=None):
            self.refreshed_steps.append(step)

        def build_messages(self, request, state, policy=None):
            return [{"role": "user", "content": request.task}]

        def build_prompt_frames(self, request, state, policy=None):
            return [
                PromptFrame(
                    name="dynamic_context:skill",
                    content="cached skill",
                    placement="cached_dynamic",
                    cache_scope="provider_cache",
                ),
                PromptFrame(
                    name="dynamic_context:active_hint",
                    content="volatile",
                    placement="trailing_hint",
                    metadata={"role": "user"},
                ),
            ]

    class _Agent:
        def _prepare_llm_messages(self):
            return [{"role": "user", "content": "fallback"}]

    request = RunRequest(task="task")
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )
    prompt_service = _PromptService()
    loop = ReActLoop(_Agent())
    loop.bind_runtime(request, state, LoopServices(prompts=prompt_service))

    messages, frames = loop._build_prompt_messages(
        request=request,
        state=state,
        step=7,
        include_trailing_hints=True,
    )

    assert prompt_service.refreshed_steps == [7]
    assert messages == [
        {"role": "user", "content": "task"},
        {"role": "user", "content": "volatile"},
    ]
    assert state.metadata["last_prompt_frames"] == frames
    assert [frame.placement for frame in frames] == ["cached_dynamic", "trailing_hint"]


def test_react_loop_treats_finalized_runtime_as_stale():
    from copanion.core.agent_loop import ReActLoop

    class _Agent:
        pass

    request = RunRequest(task="old")
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )
    loop = ReActLoop(_Agent())
    loop.bind_runtime(request, state, LoopServices())

    assert not loop._runtime_is_stale_for(loop.runtime, "old")

    _run(loop.runtime.finalize(FinalOutcome(success=True, content="done")))

    assert loop._runtime_is_stale_for(loop.runtime, "old")
    assert loop._runtime_is_stale_for(loop.runtime, "new")


def test_react_loop_blocked_completion_is_terminal_without_continuation():
    from copanion.core.agent_loop import ReActLoop

    class _Lifecycle:
        def __init__(self):
            self.outcome = None
            self.cleanup_calls = 0

        async def setup(self, request, state):
            return SetupResult(metadata={"system_prompt": "system"})

        async def finalize(self, request, state, outcome):
            self.outcome = outcome

        async def cleanup(self, request, state, setup=None):
            self.cleanup_calls += 1

    class _PromptService:
        def refresh_context_frames(self, *, step=None):
            return None

        def build_messages(self, request, state):
            return [{"role": "user", "content": request.task}]

        def build_prompt_frames(self, request, state):
            return []

    class _ModelService:
        def __init__(self):
            self.calls = 0

        async def call_with_tools(self, request, state, **kwargs):
            self.calls += 1
            return "best available draft", []

        async def call_text(self, request, state, **kwargs):
            raise AssertionError("BLOCKED completion must not request another model call")

    class _CompletionService:
        def __init__(self):
            self.calls = 0

        def effective_task(self, request, state):
            return request.task

        async def evaluate_completion(self, request, state, **kwargs):
            self.calls += 1
            return CompletionDecision(
                status=CompletionStatus.BLOCKED,
                feedback="required artifact is still missing",
                source="reflection_limit",
            )

    class _OutputService:
        def __init__(self):
            self.assistant_messages = []

        def prepare_final_response(self, text, *, state=None):
            return text

        def add_assistant_message(self, state, content):
            self.assistant_messages.append(content)

    class _ControlService:
        async def maybe_compact(self, request, state):
            return None

        def inject_live_steers(self, request, state, *, step):
            return None

        def update_step(self, state, step):
            state.current_step = step

        def max_steps(self, request, state):
            return 10

        def timeout_seconds(self, request, state):
            return 0

    class _Agent:
        pass

    request = RunRequest(task="finish the artifact")
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )
    lifecycle = _Lifecycle()
    model = _ModelService()
    completion = _CompletionService()
    output = _OutputService()
    services = LoopServices(
        prompts=_PromptService(),
        lifecycle=lifecycle,
        model_runtime=model,
        completion=completion,
        output=output,
        control=_ControlService(),
    )
    loop = ReActLoop(_Agent())
    loop.bind_runtime(request, state, services)

    async def _collect():
        out = []
        async for event in loop.run_events(request.task):
            out.append(event)
        return out

    events = _run(_collect())

    assert [event["type"] for event in events].count("final_result") == 1
    assert not any(event["type"] == "forcing_continuation" for event in events)
    assert model.calls == 1
    assert completion.calls == 1
    assert lifecycle.outcome.success is False
    assert lifecycle.outcome.reason == "reflection_limit_blocked"
    assert lifecycle.cleanup_calls == 1
    assert "required artifact is still missing" in events[-1]["content"]


def test_react_loop_breaker_accepts_after_terminal_resolution():
    from copanion.core.agent_loop import ReActLoop

    class _Lifecycle:
        def __init__(self):
            self.outcome = None

        async def setup(self, request, state):
            return SetupResult(metadata={"system_prompt": "system"})

        async def finalize(self, request, state, outcome):
            self.outcome = outcome

        async def cleanup(self, request, state, setup=None):
            return None

    class _PromptService:
        def refresh_context_frames(self, *, step=None):
            return None

        def build_messages(self, request, state):
            return [{"role": "user", "content": request.task}]

        def build_prompt_frames(self, request, state):
            return []

    class _ModelService:
        def __init__(self):
            self.calls = 0

        async def call_with_tools(self, request, state, **kwargs):
            self.calls += 1
            return "verified final answer", []

    class _CompletionService:
        def __init__(self):
            self.resolutions = 0
            self.ready = False

        def effective_task(self, request, state):
            return request.task

        async def evaluate_completion(self, request, state, **kwargs):
            return CompletionDecision(
                status=CompletionStatus.CONTINUE_WITH_FEEDBACK,
                feedback="[PLAN] terminal state is not ready",
            )

        def can_continue_after_reflection(self, request, state, *, step):
            return True

        def is_plan_rejection(self, feedback):
            return True

        def should_count_reflection(self, feedback):
            return False

        def record_rejection(self, request, state, **kwargs):
            return "repeated completion rejection"

        async def resolve_terminal_contract(self, request, state):
            self.resolutions += 1
            self.ready = True
            return None

        def contract_failure_reason(self, request, state):
            return None if self.ready else "terminal state is not ready"

    class _OutputService:
        def prepare_final_response(self, text, *, state=None):
            return text

        def add_assistant_message(self, state, content):
            return None

    class _ControlService:
        async def maybe_compact(self, request, state):
            return None

        def inject_live_steers(self, request, state, *, step):
            return None

        def update_step(self, state, step):
            state.current_step = step

        def max_steps(self, request, state):
            return 5

        def timeout_seconds(self, request, state):
            return 0

    request = RunRequest(task="finish workflow")
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )
    lifecycle = _Lifecycle()
    model = _ModelService()
    completion = _CompletionService()
    loop = ReActLoop(object())
    loop.bind_runtime(
        request,
        state,
        LoopServices(
            prompts=_PromptService(),
            lifecycle=lifecycle,
            model_runtime=model,
            completion=completion,
            output=_OutputService(),
            control=_ControlService(),
        ),
    )

    async def _collect():
        return [event async for event in loop.run_events(request.task)]

    events = _run(_collect())

    assert model.calls == 1
    assert completion.resolutions == 1
    assert lifecycle.outcome.success is True
    assert lifecycle.outcome.reason == "completion_loop_breaker_cleared"
    assert events[-1]["content"] == "verified final answer"


def test_react_loop_terminal_disagreement_stops_unconditionally():
    from copanion.core.agent_loop import ReActLoop

    class _Lifecycle:
        def __init__(self):
            self.outcome = None

        async def setup(self, request, state):
            return SetupResult(metadata={"system_prompt": "system"})

        async def finalize(self, request, state, outcome):
            self.outcome = outcome

        async def cleanup(self, request, state, setup=None):
            return None

    class _CompletionService:
        def effective_task(self, request, state):
            return request.task

        async def evaluate_completion(self, request, state, **kwargs):
            return CompletionDecision(status=CompletionStatus.PASS)

        def can_continue_after_reflection(self, request, state, *, step):
            return True

        async def resolve_terminal_contract(self, request, state):
            return "terminal validation failed"

        def contract_failure_reason(self, request, state):
            return None

        def record_rejection(self, request, state, **kwargs):
            return None

        def should_stop_after_contract_failure(self, *args, **kwargs):
            return False

        def build_contract_repair_guidance(self, *args, **kwargs):
            raise AssertionError("terminal disagreement must not continue")

    class _ModelService:
        calls = 0

        async def call_with_tools(self, request, state, **kwargs):
            self.calls += 1
            return "claimed complete", []

    class _PromptService:
        def refresh_context_frames(self, *, step=None):
            return None

        def build_messages(self, request, state):
            return [{"role": "user", "content": request.task}]

        def build_prompt_frames(self, request, state):
            return []

    class _OutputService:
        def prepare_final_response(self, text, *, state=None):
            return text

        def add_assistant_message(self, state, content):
            return None

    class _ControlService:
        async def maybe_compact(self, request, state):
            return None

        def inject_live_steers(self, request, state, *, step):
            return None

        def update_step(self, state, step):
            state.current_step = step

        def max_steps(self, request, state):
            return 5

        def timeout_seconds(self, request, state):
            return 0

    request = RunRequest(task="finish workflow")
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )
    lifecycle = _Lifecycle()
    model = _ModelService()
    loop = ReActLoop(object())
    loop.bind_runtime(
        request,
        state,
        LoopServices(
            prompts=_PromptService(),
            lifecycle=lifecycle,
            model_runtime=model,
            completion=_CompletionService(),
            output=_OutputService(),
            control=_ControlService(),
        ),
    )

    async def _collect():
        return [event async for event in loop.run_events(request.task)]

    events = _run(_collect())

    assert model.calls == 1
    assert lifecycle.outcome.success is False
    assert lifecycle.outcome.reason == "completion_contract_failed"
    assert "terminal validation failed" in events[-1]["content"]


def test_react_loop_incomplete_decision_fails_when_continuation_budget_is_exhausted():
    from copanion.core.agent_loop import ReActLoop

    class _Lifecycle:
        def __init__(self):
            self.outcome = None

        async def setup(self, request, state):
            return SetupResult(metadata={"system_prompt": "system"})

        async def finalize(self, request, state, outcome):
            self.outcome = outcome

        async def cleanup(self, request, state, setup=None):
            return None

    class _PromptService:
        def refresh_context_frames(self, *, step=None):
            return None

        def build_messages(self, request, state):
            return [{"role": "user", "content": request.task}]

        def build_prompt_frames(self, request, state):
            return []

    class _ModelService:
        async def call_with_tools(self, request, state, **kwargs):
            return "best available draft", []

    class _CompletionService:
        def effective_task(self, request, state):
            return request.task

        async def evaluate_completion(self, request, state, **kwargs):
            return CompletionDecision(
                status=CompletionStatus.CONTINUE_WITH_FEEDBACK,
                feedback="[PLAN] required artifact is still missing",
                source="reflection_limit",
            )

        def can_continue_after_reflection(self, request, state, *, step):
            return False

    class _OutputService:
        def prepare_final_response(self, text, *, state=None):
            return text

        def add_assistant_message(self, state, content):
            return None

    class _ControlService:
        async def maybe_compact(self, request, state):
            return None

        def inject_live_steers(self, request, state, *, step):
            return None

        def update_step(self, state, step):
            state.current_step = step

        def max_steps(self, request, state):
            return 1

        def timeout_seconds(self, request, state):
            return 0

    request = RunRequest(task="finish the artifact")
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )
    lifecycle = _Lifecycle()
    loop = ReActLoop(object())
    loop.bind_runtime(
        request,
        state,
        LoopServices(
            prompts=_PromptService(),
            lifecycle=lifecycle,
            model_runtime=_ModelService(),
            completion=_CompletionService(),
            output=_OutputService(),
            control=_ControlService(),
        ),
    )

    async def _collect():
        return [event async for event in loop.run_events(request.task)]

    events = _run(_collect())

    assert events[-1]["type"] == "final_result"
    assert lifecycle.outcome.success is False
    assert lifecycle.outcome.reason == "completion_continuation_budget_exhausted"
    assert "required artifact is still missing" in events[-1]["content"]


def test_react_loop_soft_time_closure_finishes_without_reflection():
    from copanion.core.agent_loop import ReActLoop

    class _Lifecycle:
        def __init__(self):
            self.outcome = None

        async def setup(self, request, state):
            return SetupResult(metadata={"system_prompt": "system"})

        async def finalize(self, request, state, outcome):
            self.outcome = outcome

        async def cleanup(self, request, state, setup=None):
            return None

    class _PromptService:
        def refresh_context_frames(self, *, step=None):
            return None

        def build_messages(self, request, state):
            return [{"role": "user", "content": request.task}]

        def build_prompt_frames(self, request, state):
            return []

    class _ModelService:
        def __init__(self):
            self.responses = iter((
                "first closure checkpoint",
                "second closure checkpoint",
                "complete verified result",
            ))

        async def call_with_tools(self, request, state, **kwargs):
            return next(self.responses), []

    class _TimeAwareness:
        def __init__(self):
            self.remaining_seconds = 1.0

        def snapshot(self):
            remaining_seconds = self.remaining_seconds

            class _Snapshot:
                pass

            snapshot = _Snapshot()
            snapshot.remaining_seconds = remaining_seconds
            return snapshot

    class _CompletionService:
        def __init__(self, time_awareness):
            self.evaluations = 0
            self.time_awareness = time_awareness
            self.rejections = 0

        def effective_task(self, request, state):
            return request.task

        def contract_failure_reason(self, request, state):
            if self.evaluations < 3:
                return "research-latex-export remains unfinished"
            return None

        async def evaluate_completion(self, request, state, **kwargs):
            self.evaluations += 1
            if self.evaluations >= 3:
                return CompletionDecision(
                    status=CompletionStatus.PASS,
                    reason="soft_time_closure_contract_ready",
                    source="soft_time_closure",
                )
            return CompletionDecision(
                status=CompletionStatus.CONTINUE_WITH_FEEDBACK,
                feedback=(
                    "[PLAN] SOFT TIME CLOSURE: finish the remaining export"
                ),
                reason="soft_time_closure_incomplete",
                source="soft_time_closure",
            )

        def can_continue_after_reflection(self, request, state, *, step):
            return True

        def should_count_reflection(self, next_action):
            return False

        def is_plan_rejection(self, next_action):
            return True

        def record_rejection(self, request, state, **kwargs):
            self.rejections += 1
            return None

        async def judge_better_response(
            self,
            request,
            state,
            *,
            task,
            response_a,
            response_b,
        ):
            raise AssertionError("soft closure must not run anti-regression judging")

        async def build_continuation_guidance(self, request, state, **kwargs):
            return "continue with bounded repair"

    class _OutputService:
        def prepare_final_response(self, text, *, state=None):
            return text

        def add_assistant_message(self, state, content):
            return None

        def add_user_message(self, state, content):
            return None

    class _ControlService:
        async def maybe_compact(self, request, state):
            return None

        def inject_live_steers(self, request, state, *, step):
            return None

        def update_step(self, state, step):
            state.current_step = step

        def max_steps(self, request, state):
            return 10

        def timeout_seconds(self, request, state):
            return 0

    class _Guards:
        async def before_step(self, request, state):
            return GuardDecision()

        async def after_model_call(self, request, state, usage):
            if not state.execution.metadata.get("_soft_time_closure"):
                state.execution.metadata["_soft_time_closure"] = True
                return GuardDecision(
                    reason="soft_time_closure",
                    message="finish deterministic closure",
                )
            return GuardDecision()

        async def after_tool_batch(self, request, state):
            return GuardDecision()

    request = RunRequest(task="finish the complete pipeline")
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )
    time_awareness = _TimeAwareness()
    state.execution.time_awareness = time_awareness
    lifecycle = _Lifecycle()
    completion = _CompletionService(time_awareness)
    loop = ReActLoop(object())
    loop.bind_runtime(
        request,
        state,
        LoopServices(
            prompts=_PromptService(),
            lifecycle=lifecycle,
            model_runtime=_ModelService(),
            completion=completion,
            output=_OutputService(),
            control=_ControlService(),
            guards=_Guards(),
        ),
    )

    async def _collect():
        return [event async for event in loop.run_events(request.task)]

    events = _run(_collect())

    assert events[-1]["type"] == "final_result"
    assert events[-1]["content"] == "complete verified result"
    assert completion.evaluations == 3
    assert completion.rejections == 2
    assert lifecycle.outcome.success is True
    assert lifecycle.outcome.reason == "completed"


def test_react_loop_accepts_candidate_inside_timeout_finalization_reserve():
    from copanion.core.agent_loop import ReActLoop

    class _Lifecycle:
        def __init__(self):
            self.outcome = None

        async def setup(self, request, state):
            return SetupResult(
                metadata={"system_prompt": "system", "start_time": time.time() - 900}
            )

        async def finalize(self, request, state, outcome):
            self.outcome = outcome

        async def cleanup(self, request, state, setup=None):
            return None

    class _PromptService:
        def refresh_context_frames(self, *, step=None):
            return None

        def build_messages(self, request, state):
            return [{"role": "user", "content": request.task}]

        def build_prompt_frames(self, request, state):
            return []

    class _ModelService:
        async def call_with_tools(self, request, state, **kwargs):
            return "concise candidate", []

    class _CompletionService:
        def effective_task(self, request, state):
            return request.task

        def contract_failure_reason(self, request, state):
            return None

        async def evaluate_completion(self, request, state, **kwargs):
            raise AssertionError("late candidate must bypass completion reflection")

    class _OutputService:
        def prepare_final_response(self, text, *, state=None):
            return text

        def add_assistant_message(self, state, content):
            return None

    class _ControlService:
        async def maybe_compact(self, request, state):
            return None

        def inject_live_steers(self, request, state, *, step):
            return None

        def update_step(self, state, step):
            state.current_step = step

        def max_steps(self, request, state):
            return 200

        def timeout_seconds(self, request, state):
            return 1000

    request = RunRequest(task="answer concisely")
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )
    lifecycle = _Lifecycle()
    loop = ReActLoop(object())
    loop.bind_runtime(
        request,
        state,
        LoopServices(
            prompts=_PromptService(),
            lifecycle=lifecycle,
            model_runtime=_ModelService(),
            completion=_CompletionService(),
            output=_OutputService(),
            control=_ControlService(),
        ),
    )

    async def _collect():
        return [event async for event in loop.run_events(request.task)]

    events = _run(_collect())

    assert events[-1]["type"] == "final_result"
    assert events[-1]["content"] == "concise candidate"
    assert lifecycle.outcome.reason == "timeout_finalization_reserve"


def test_final_summary_model_call_preserves_deadline_cleanup_time():
    from copanion.core.agent_loop import ReActLoop
    from copanion.core.deadline import ExecutionDeadline

    class _ModelService:
        async def call_text(self, request, state, **kwargs):
            await asyncio.sleep(10)
            return "too late"

    request = RunRequest(task="finish before the deadline")
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(
            session_id="s1",
            cwd="/tmp",
            deadline=ExecutionDeadline(
                total_seconds=0.1,
                closure_reserve_seconds=0.1,
            ),
        ),
    )
    loop = ReActLoop(object())
    loop.bind_runtime(
        request,
        state,
        LoopServices(model_runtime=_ModelService()),
    )

    async def _call():
        with pytest.raises(asyncio.TimeoutError):
            await loop._call_final_summary_model(
                request=request,
                state=state,
                system_prompt="system",
                messages=[],
            )

    started = time.monotonic()
    _run(_call())
    assert time.monotonic() - started < 0.5


def test_final_summary_preserves_provider_timeout_identity():
    from copanion.core.agent_loop import (
        ReActLoop,
        _FinalSummaryDeadlineExpired,
    )
    from copanion.core.deadline import ExecutionDeadline

    class _ModelService:
        async def call_text(self, request, state, **kwargs):
            raise asyncio.TimeoutError("provider timeout")

    request = RunRequest(task="test provider timeout")
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(
            session_id="s1",
            cwd="/tmp",
            deadline=ExecutionDeadline(
                total_seconds=60,
                closure_reserve_seconds=10,
            ),
        ),
    )
    loop = ReActLoop(object())
    loop.bind_runtime(
        request,
        state,
        LoopServices(model_runtime=_ModelService()),
    )

    async def _call():
        with pytest.raises(asyncio.TimeoutError, match="provider timeout") as exc:
            await loop._call_final_summary_model(
                request=request,
                state=state,
                system_prompt="system",
                messages=[],
            )
        assert not isinstance(exc.value, _FinalSummaryDeadlineExpired)

    _run(_call())


def test_normal_model_turn_cannot_consume_final_response_floor():
    from copanion.core.agent_loop import ReActLoop, _ModelPhaseDeadlineExpired
    from copanion.core.deadline import ExecutionDeadline

    class _ModelService:
        async def call_with_tools(self, request, state, **kwargs):
            await asyncio.sleep(10)
            return "too late", []

    request = RunRequest(task="preserve final response time")
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(
            session_id="s1",
            cwd="/tmp",
            deadline=ExecutionDeadline(
                total_seconds=0.1,
                closure_reserve_seconds=0.1,
            ),
        ),
    )
    loop = ReActLoop(object())
    loop.bind_runtime(
        request,
        state,
        LoopServices(model_runtime=_ModelService()),
    )

    async def _call():
        with pytest.raises(_ModelPhaseDeadlineExpired):
            await loop._call_model_with_tools(
                request=request,
                state=state,
                system_prompt="system",
                messages=[],
            )

    _run(_call())


def test_timeout_finalization_reserve_never_bypasses_contract_failure():
    from copanion.core.agent_loop import ReActLoop

    class _CompletionService:
        def contract_failure_reason(self, request, state):
            return "required artifact is missing"

    loop = ReActLoop(object())
    request = RunRequest(task="finish the artifact")
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )

    assert not loop._can_use_timeout_reserve_candidate(
        _CompletionService(),
        request,
        state,
    )


def test_timeout_finalization_reserve_never_bypasses_open_plan():
    from copanion.core.agent_loop import ReActLoop

    class _Plan:
        def has_incomplete_steps(self):
            return True

    class _Agent:
        skill_executor = None
        _current_plan = _Plan()

    class _CompletionService:
        def contract_failure_reason(self, request, state):
            return None

    loop = ReActLoop(_Agent())
    request = RunRequest(task="finish the plan")
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )

    assert not loop._can_use_timeout_reserve_candidate(
        _CompletionService(),
        request,
        state,
    )


def test_react_loop_finalization_floor_returns_best_candidate_without_summary_call():
    from copanion.core.agent_loop import ReActLoop
    from copanion.core.runtime.guards import GuardDecision

    class _Lifecycle:
        def __init__(self):
            self.outcome = None

        async def setup(self, request, state):
            return SetupResult(metadata={"system_prompt": "system"})

        async def finalize(self, request, state, outcome):
            self.outcome = outcome

        async def cleanup(self, request, state, setup=None):
            return None

    class _PromptService:
        def refresh_context_frames(self, *, step=None):
            return None

        def build_messages(self, request, state):
            return [{"role": "user", "content": request.task}]

        def build_prompt_frames(self, request, state):
            return []

    class _ModelService:
        def __init__(self):
            self.calls = 0

        async def call_with_tools(self, request, state, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return "best candidate", []
            return "continuing research", [
                {"id": "call-1", "name": "web_search", "input": {"query": "x"}}
            ]

        async def call_text(self, request, state, **kwargs):
            raise AssertionError("timeout with a candidate must not call the model again")

    class _CompletionService:
        def effective_task(self, request, state):
            return request.task

        async def evaluate_completion(self, request, state, **kwargs):
            return CompletionDecision(
                status=CompletionStatus.CONTINUE_WITH_FEEDBACK,
                feedback="verify one more source",
                source="reflection_subagent",
            )

        def can_continue_after_reflection(self, request, state, *, step):
            return True

        def is_plan_rejection(self, feedback):
            return False

        def should_count_reflection(self, feedback):
            return True

        def record_rejection(self, request, state, **kwargs):
            return None

        async def build_continuation_guidance(self, request, state, **kwargs):
            return "continue briefly"

    class _OutputService:
        def prepare_final_response(self, text, *, state=None):
            return text

        def add_assistant_message(self, state, content):
            return None

        def add_user_message(self, state, content):
            return None

        def stop_summary_instruction(self, *, reason, timeout=0):
            return "finalize"

    class _ControlService:
        async def maybe_compact(self, request, state):
            return None

        def inject_live_steers(self, request, state, *, step):
            return None

        def update_step(self, state, step):
            state.current_step = step

        def max_steps(self, request, state):
            return 50

        def timeout_seconds(self, request, state):
            return 1000

        def after_tool_calls(self, request, state, tool_calls):
            return None

        def repetitive_action_hint(self, request, state, tool_calls):
            return None

        def plan_update_event(self, request, state):
            return None

    class _ToolRuntime:
        async def process_tool_calls(self, request, state, tool_calls):
            raise AssertionError("final-response floor must stop tool execution")
            yield  # pragma: no cover

    class _Guards:
        async def before_step(self, request, state):
            return GuardDecision()

        async def after_tool_batch(self, request, state):
            raise AssertionError("final-response floor must stop before post-tool guards")

    request = RunRequest(task="answer concisely")
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )
    lifecycle = _Lifecycle()
    model = _ModelService()
    loop = ReActLoop(object())
    floor_states = iter([False, False, False, True])
    loop._inside_timeout_finalization_floor = lambda **kwargs: next(floor_states)
    loop.bind_runtime(
        request,
        state,
        LoopServices(
            prompts=_PromptService(),
            lifecycle=lifecycle,
            model_runtime=model,
            completion=_CompletionService(),
            output=_OutputService(),
            control=_ControlService(),
            tool_runtime=_ToolRuntime(),
            guards=_Guards(),
        ),
    )

    async def _collect():
        return [event async for event in loop.run_events(request.task)]

    events = _run(_collect())

    assert events[-1]["type"] == "final_result"
    assert events[-1]["content"] == "best candidate"
    assert model.calls == 2
    assert lifecycle.outcome.reason == "timeout"


def test_react_loop_does_not_finalize_when_final_stage_reconciliation_fails():
    from copanion.core.agent_loop import ReActLoop

    class _Executor:
        def reconcile_successful_final_stage(self):
            return False

    class _Agent:
        skill_executor = _Executor()

    class _Lifecycle:
        def __init__(self):
            self.outcome = None

        async def setup(self, request, state):
            return SetupResult(metadata={"system_prompt": "system"})

        async def finalize(self, request, state, outcome):
            self.outcome = outcome

        async def cleanup(self, request, state, setup=None):
            return None

    class _PromptService:
        def refresh_context_frames(self, *, step=None):
            return None

        def build_messages(self, request, state):
            return [{"role": "user", "content": request.task}]

        def build_prompt_frames(self, request, state):
            return []

    class _ModelService:
        async def call_with_tools(self, request, state, **kwargs):
            return "claimed complete", []

    class _CompletionService:
        def effective_task(self, request, state):
            return request.task

        async def evaluate_completion(self, request, state, **kwargs):
            return CompletionDecision(
                status=CompletionStatus.PASS,
                source="reflection_subagent",
            )

        def can_continue_after_reflection(self, request, state, *, step):
            return False

    class _OutputService:
        def prepare_final_response(self, text, *, state=None):
            return text

        def add_assistant_message(self, state, content):
            return None

    class _ControlService:
        async def maybe_compact(self, request, state):
            return None

        def inject_live_steers(self, request, state, *, step):
            return None

        def update_step(self, state, step):
            state.current_step = step

        def max_steps(self, request, state):
            return 1

        def timeout_seconds(self, request, state):
            return 0

    request = RunRequest(task="finish workflow")
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )
    lifecycle = _Lifecycle()
    loop = ReActLoop(_Agent())
    loop.bind_runtime(
        request,
        state,
        LoopServices(
            prompts=_PromptService(),
            lifecycle=lifecycle,
            model_runtime=_ModelService(),
            completion=_CompletionService(),
            output=_OutputService(),
            control=_ControlService(),
        ),
    )

    async def _collect():
        return [event async for event in loop.run_events(request.task)]

    events = _run(_collect())

    assert lifecycle.outcome.success is False
    assert lifecycle.outcome.reason == "completion_continuation_budget_exhausted"
    assert "whole-workflow validator is still unresolved" in events[-1]["content"]


def test_loop_strategies_require_bound_runtime_before_dispatch():
    from copanion.core.agent_loop import (
        BoundedConversationLoop,
        FixedWorkflowLoop,
        ReActLoop,
    )

    class _Agent:
        pass

    async def _collect(loop):
        out = []
        async for event in loop.run_events("task"):
            out.append(event)
        return out

    for loop in [
        ReActLoop(_Agent()),
        BoundedConversationLoop(_Agent()),
        FixedWorkflowLoop(_Agent()),
    ]:
        try:
            _run(_collect(loop))
        except RuntimeError as exc:
            assert "bind_runtime" in str(exc)
        else:
            raise AssertionError(f"{loop.name} should require bind_runtime()")


def test_bounded_conversation_loop_uses_runtime_services_only():
    from copanion.core.agent_loop import BoundedConversationLoop

    class _ModelService:
        async def call_with_tools(self, request, state, *, system_prompt, messages):
            self.kwargs = {
                "system_prompt": system_prompt,
                "messages": messages,
                "tools": "runtime-managed",
            }
            return "bounded reply", []

        async def call_text(self, request, state, *, system_prompt, messages):
            self.kwargs = {
                "system_prompt": system_prompt,
                "messages": messages,
                "tools": None,
            }
            return "bounded reply"

    class _PromptService:
        def build_system_prompt(self, request=None, state=None, policy=None):
            return "bounded system"

        def build_messages(self, request=None, state=None, policy=None):
            return [{"role": "user", "content": request.task}]

        def build_prompt_frames(self, request=None, state=None, policy=None):
            return [PromptFrame(
                name="time_awareness",
                content="active time hint",
                placement="trailing_hint",
                cache_scope="none",
                metadata={"role": "user"},
            )]

    class _Agent:
        temperature = 0.0

        def _account_llm_cost(self, response):
            self.accounted = response

    request = RunRequest(
        task="hello",
        profile_name="social_companion",
        loop_name="bounded_conversation",
    )
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )
    model = _ModelService()
    agent = _Agent()
    loop = BoundedConversationLoop(agent)
    loop.bind_runtime(
        request,
        state,
        LoopServices(prompts=_PromptService(), model_runtime=model),
    )

    async def _collect():
        out = []
        async for event in loop.run_events("ignored"):
            out.append(event)
        return out

    events = _run(_collect())

    assert events[-1]["content"] == "bounded reply"
    assert model.kwargs["tools"] == "runtime-managed"
    assert [message["content"] for message in model.kwargs["messages"]].count(
        "active time hint"
    ) == 1
    assert state.stop_reason == "completed"


def test_bounded_conversation_loop_can_use_tool_runtime():
    from copanion.core.agent_loop import BoundedConversationLoop

    class _PromptService:
        def build_system_prompt(self, request=None, state=None, policy=None):
            return "bounded system"

        def build_messages(self, request=None, state=None, policy=None):
            return [{"role": "user", "content": request.task}]

    class _ToolRuntime:
        async def process_tool_calls(self, request, state, tool_calls):
            for call in tool_calls:
                state.context.add_message(
                    MessageRole.TOOL,
                    "tool says done",
                    metadata={
                        "tool_name": call["name"],
                        "tool_call_id": call["id"],
                    },
                )
                yield {
                    "type": "tool_result",
                    "tool_name": call["name"],
                    "success": True,
                }

    class _ModelService:
        def __init__(self):
            self.calls = 0

        async def call_with_tools(self, request, state, *, system_prompt, messages):
            self.calls += 1
            if self.calls == 1:
                return "checking", [
                    {"id": "call-1", "name": "web_search", "input": {"query": "x"}}
                ]
            return "bounded final", []

        async def call_text(self, request, state, *, system_prompt, messages):
            self.calls += 1
            return "bounded final"

    class _Agent:
        temperature = 0.0

    request = RunRequest(
        task="look this up",
        profile_name="social_companion",
        loop_name="bounded_conversation",
        metadata={"profile": get_profile("social_companion")},
    )
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )
    agent = _Agent()
    model = _ModelService()
    loop = BoundedConversationLoop(agent)
    loop.bind_runtime(
        request,
        state,
        LoopServices(
            prompts=_PromptService(),
            tool_runtime=_ToolRuntime(),
            model_runtime=model,
        ),
    )

    async def _collect():
        out = []
        async for event in loop.run_events("ignored"):
            out.append(event)
        return out

    events = _run(_collect())

    assert [e["type"] for e in events].count("tool_result") == 1
    assert events[-1]["content"] == "bounded final"
    assert events[-1]["tool_calls"] == 1
    assert model.calls == 2


def test_fixed_workflow_loop_validates_runtime_and_runs_steps():
    from copanion.core.agent_loop import FixedWorkflowLoop

    class _Workflow:
        def validate_requirements(self, request, state, services):
            return []

        def get_steps(self, request, state):
            return [{"id": "ask"}, {"id": "score"}]

        async def run_step(self, request, state, step, services):
            return f"ran:{step['id']}"

        async def finalize(self, request, state, outputs, services):
            return "|".join(outputs)

    class _Agent:
        pass

    request = RunRequest(
        task="interview",
        profile_name="realtime_interviewer",
        loop_name="fixed_workflow",
    )
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )
    loop = FixedWorkflowLoop(_Agent())
    loop.bind_runtime(
        request,
        state,
        LoopServices(workflow_runtime=_Workflow()),
    )

    async def _collect():
        out = []
        async for event in loop.run_events("ignored"):
            out.append(event)
        return out

    events = _run(_collect())

    workflow_events = [e for e in events if e["type"] == "workflow_status"]
    assert workflow_events[0]["workflow"]["loop"] == "fixed_workflow"
    assert workflow_events[0]["progress"]["label"] == "0/2 workflow steps"
    assert workflow_events[1]["steps"][0]["status"] == "doing"
    assert workflow_events[-1]["progress"]["label"] == "2/2 workflow steps"
    assert [e.get("workflow_step") for e in events if e["type"] == "step_start"] == [
        "ask",
        "score",
    ]
    assert events[-1]["content"] == "ran:ask|ran:score"
    assert state.stop_reason == "completed"


def test_fixed_workflow_loop_final_status_does_not_mark_next_step_active_after_stop():
    from copanion.core.agent_loop import FixedWorkflowLoop

    class _Workflow:
        def validate_requirements(self, request, state, services):
            return []

        def get_steps(self, request, state):
            return [{"id": "ask"}, {"id": "score"}, {"id": "summarize"}]

        async def run_step(self, request, state, step, services):
            return f"ran:{step['id']}"

        def should_stop(self, request, state, step, result):
            return step["id"] == "ask"

        async def finalize(self, request, state, outputs, services):
            return "|".join(outputs)

    class _Agent:
        pass

    request = RunRequest(
        task="interview",
        profile_name="realtime_interviewer",
        loop_name="fixed_workflow",
    )
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )
    loop = FixedWorkflowLoop(_Agent())
    loop.bind_runtime(
        request,
        state,
        LoopServices(workflow_runtime=_Workflow()),
    )

    async def _collect():
        out = []
        async for event in loop.run_events("ignored"):
            out.append(event)
        return out

    events = _run(_collect())

    final_status = [e for e in events if e["type"] == "workflow_status"][-1]
    assert final_status["progress"]["label"] == "1/3 workflow steps"
    assert [step["status"] for step in final_status["steps"]] == [
        "done",
        "todo",
        "todo",
    ]
    assert final_status["current_step"] is None
    assert events[-1]["content"] == "ran:ask"
    assert state.stop_reason == "workflow_stopped"


def test_fixed_workflow_loop_fails_fast_without_runtime():
    from copanion.core.agent_loop import FixedWorkflowLoop

    class _Agent:
        pass

    request = RunRequest(task="interview", loop_name="fixed_workflow")
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )
    loop = FixedWorkflowLoop(_Agent())
    loop.bind_runtime(request, state, LoopServices())

    async def _collect():
        out = []
        async for event in loop.run_events("ignored"):
            out.append(event)
        return out

    events = _run(_collect())

    assert events[-1]["type"] == "error"
    assert state.stop_reason == "missing_workflow_runtime"


def test_prompt_composer_tolerates_nonstandard_trailing_hint_shape():
    class _Agent:
        def __init__(self):
            self.context = Context()

        def _build_dynamic_context_hint(self):
            return {"content": "hint without role"}

    frames = PromptComposer(_Agent()).build_prompt_frames()

    assert frames[-1].placement == "trailing_hint"
    assert frames[-1].content == "hint without role"
    assert frames[-1].metadata["role"] == "user"


class _ServiceAgent:
    def __init__(self):
        self.context = Context()
        self._exec_ctx = ExecutionContext(session_id="s1", cwd="/tmp")
        self._session_id = "s1"
        self._prompt_composer = object()
        self.llm_client = object()
        self.tools = {"x": object()}
        self._completion_controller = object()
        self.memory_manager = object()
        self.workspace_resolver = object()
        self.skill_executor = object()

    async def _call_llm(self, system_prompt, messages):
        call = getattr(self.llm_client, "call", None)
        if not callable(call):
            return "", []
        response = await call(system_prompt=system_prompt, messages=messages)
        return response.get("content") or "", list(response.get("tool_calls") or [])

    async def _finalize_task(
        self,
        task,
        outcome,
        step,
        tool_call_count,
        start_time,
        success=True,
    ):
        self.context.update_state(
            is_completed=bool(success),
            is_running=False,
            error=None if success else outcome,
        )


def test_loop_services_for_agent_wires_current_compatibility_fields():
    agent = _ServiceAgent()

    services = LoopServices.for_agent(agent)

    assert services.model is agent.llm_client
    assert services.tools is agent.tools
    assert isinstance(services.completion, AgentCompletionService)
    assert services.completion.controller is agent._completion_controller
    assert services.memory is agent.memory_manager
    assert services.workspace is agent.workspace_resolver
    assert services.skill_runtime is agent.skill_executor
    assert isinstance(services.lifecycle, AgentRunLifecycle)
    assert isinstance(services.tool_runtime, AgentToolRuntime)
    assert isinstance(services.run_factory, AgentRunFactory)
    assert services.metadata["agent"] is agent
    assert services.metadata["prompt_composer"] is agent._prompt_composer


def test_loop_services_for_agent_records_profile_policy_metadata():
    agent = _ServiceAgent()
    profile = get_profile("social_companion")

    services = LoopServices.for_agent(agent, profile=profile)

    assert services.metadata["profile"] == "social_companion"
    assert services.metadata["loop"] == "bounded_conversation"
    assert services.metadata["prompt_policy"] == "companion"
    assert services.metadata["tool_packs"] == ("companion_safe",)
    assert services.metadata["guard_policy"] == "bounded"
    assert services.metadata["completion_policy"] == "bounded"
    assert services.metadata["tool_filtering"] is True
    assert agent._active_profile_name == "social_companion"
    assert agent._active_profile_allowed_tools == set()


def test_profiles_parse_switch_command_and_filter_tool_pack():
    profile_name, task = parse_profile_switch("/switch_role social_companion hello")
    assert profile_name == "social_companion"
    assert task == "hello"

    profile = get_profile(profile_name)
    allowed = allowed_tool_names_for_profile(
        profile,
        ["web_search", "write_file", "respond_to_human"],
    )

    assert allowed == {"web_search", "respond_to_human"}
    assert allowed_tool_names_for_profile(
        get_profile("super_assistant"),
        ["write_file"],
    ) is None


def test_research_copilot_is_not_public_profile_alias():
    assert "research_copilot" not in PROFILES
    assert get_profile("research_copilot").name == "super_assistant"
    assert get_profile("research-copilot").name == "super_assistant"


class _FakeRunner:
    def __init__(self):
        self.calls = []

    async def process(self, tool_calls):
        self.calls.append(tool_calls)
        yield {"type": "tool_start", "tool_name": "x", "tool_input": {}}
        yield {"type": "tool_result", "tool_name": "x", "success": True}


def test_agent_tool_runtime_delegates_to_current_tool_runner():
    class _Agent:
        def __init__(self):
            self.runner = _FakeRunner()

        def _make_tool_runner(self):
            return self.runner

    agent = _Agent()
    request = RunRequest(task="t")
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )

    async def _collect():
        out = []
        async for event in AgentToolRuntime(agent).process_tool_calls(
            request,
            state,
            [{"id": "c1", "name": "x", "input": {}}],
        ):
            out.append(event)
        return out

    events = _run(_collect())

    assert [event["type"] for event in events] == ["tool_start", "tool_result"]
    assert agent.runner.calls == [[{"id": "c1", "name": "x", "input": {}}]]


def test_agent_tool_runtime_blocks_tools_outside_profile():
    class _Agent:
        def _make_tool_runner(self):
            raise AssertionError("blocked tool should not reach runner")

    request = RunRequest(task="t", profile_name="social_companion")
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )

    async def _collect():
        out = []
        async for event in AgentToolRuntime(
            _Agent(),
            allowed_tool_names={"web_search"},
        ).process_tool_calls(
            request,
            state,
            [{"id": "c1", "name": "write_file", "input": {}}],
        ):
            out.append(event)
        return out

    events = _run(_collect())

    assert events[0]["type"] == "tool_error"
    assert events[0]["profile_blocked"] is True
    assert state.context.conversation_history[-1].metadata["profile_blocked"] is True


def test_agent_tool_runtime_blocks_hidden_discovery_during_soft_closure():
    class _Agent:
        def _make_tool_runner(self):
            raise AssertionError("closure-blocked tool should not reach runner")

        @staticmethod
        def _soft_time_closure_tool_block(name, tool_input):
            return "discovery disabled" if name == "web_search" else None

    request = RunRequest(task="finish existing workflow")
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )
    state.execution.metadata["_soft_time_closure"] = True

    async def _collect():
        return [
            event
            async for event in AgentToolRuntime(_Agent()).process_tool_calls(
                request,
                state,
                [{"id": "c1", "name": "web_search", "input": {}}],
            )
        ]

    events = _run(_collect())

    assert events[0]["type"] == "tool_error"
    assert events[0]["closure_blocked"] is True
    assert state.context.conversation_history[-1].metadata["closure_blocked"] is True


def test_agent_tool_runtime_decodes_raw_json_input_during_soft_closure():
    class _Agent:
        def __init__(self):
            self.runner = _FakeRunner()
            self.checked_inputs = []

        def _make_tool_runner(self):
            return self.runner

        def _soft_time_closure_tool_block(self, name, tool_input):
            self.checked_inputs.append((name, tool_input))
            return None

    agent = _Agent()
    request = RunRequest(task="finish existing workflow")
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )
    state.execution.metadata["_soft_time_closure"] = True
    raw_input = '{"command":"pytest -q","closure_purpose":"validate_required"}'

    async def _collect():
        return [
            event
            async for event in AgentToolRuntime(agent).process_tool_calls(
                request,
                state,
                [{"id": "c1", "name": "execute_command", "input": raw_input}],
            )
        ]

    events = _run(_collect())

    assert [event["type"] for event in events] == ["tool_start", "tool_result"]
    assert agent.checked_inputs == [
        (
            "execute_command",
            {"command": "pytest -q", "closure_purpose": "validate_required"},
        )
    ]
    assert agent.runner.calls == [
        [{"id": "c1", "name": "execute_command", "input": raw_input}]
    ]


class _CompletionDecision:
    is_complete = False
    feedback = "do more"
    source = "reflection"


class _CompletionController:
    async def evaluate_completion(self, **kwargs):
        self.kwargs = kwargs
        return _CompletionDecision()


def test_agent_completion_service_delegates_current_completion_decisions():
    class _BudgetPolicy:
        def can_continue_after_reflection(self, *, step):
            self.step = step
            return True

    class _Agent:
        def __init__(self):
            self._completion_controller = _CompletionController()
            self._budget_policy = _BudgetPolicy()
            self.max_steps = 10
            self.rejections = []

        def _effective_task_for_completion(self, task):
            return f"effective:{task}"

        def _completion_runtime_facts(self, task=None):
            return {"facts": task}

        def _build_completion_context(self, *, task, response):
            return {"task": task, "response": response}

        def _record_completion_rejection(self, *, response, next_action):
            self.rejections.append((response, next_action))
            return None

        def _completion_contract_failure_reason(self, task):
            return "missing artifact" if task == "bad" else None

        async def _judge_better_response(self, task, response_a, response_b):
            return "B"

        async def _retrieve_memory_for_continuation(
            self,
            *,
            next_action,
            task,
            agent_response,
        ):
            return f"hint:{task}:{next_action}:{agent_response}"

    agent = _Agent()
    service = AgentCompletionService(agent)
    request = RunRequest(task="t")
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )

    decision = _run(
        service.evaluate_completion(
            request,
            state,
            response="answer",
            step=2,
            reflection_count=1,
            tool_call_count=3,
        )
    )

    assert decision is not None
    assert agent._completion_controller.kwargs["task"] == "effective:t"
    assert agent._completion_controller.kwargs["reflection_context"] == {
        "task": "effective:t",
        "response": "answer",
    }
    assert service.can_continue_after_reflection(request, state, step=4)
    assert agent._budget_policy.step == 4
    assert service.is_plan_rejection("[PLAN] fix")
    assert service.record_rejection(
        request,
        state,
        response="bad",
        next_action="retry",
    ) is None
    assert agent.rejections == [("bad", "retry")]
    assert service.contract_failure_reason(request, state, task="bad") == "missing artifact"
    assert service.should_stop_after_contract_failure(
        request,
        state,
        step=6,
        blocked_message=None,
    )
    assert not service.should_stop_after_contract_failure(
        request,
        state,
        step=4,
        blocked_message=None,
    )
    assert service.should_stop_after_contract_failure(
        request,
        state,
        step=1,
        blocked_message="blocked",
    )
    assert _run(
        service.judge_better_response(
            request,
            state,
            task="t",
            response_a="a",
            response_b="b",
        )
    ) == "B"
    assert _run(
        service.retrieve_memory_for_continuation(
            request,
            state,
            next_action="retry",
            response="bad",
        )
    ) == "hint:t:retry:bad"


def test_completion_guidance_requires_shortest_path_after_time_exhaustion():
    class _Snapshot:
        remaining_seconds = 0

    class _TimeAwareness:
        def snapshot(self):
            return _Snapshot()

    class _Agent:
        async def _retrieve_memory_for_continuation(self, **kwargs):
            raise AssertionError("soft closure should not retrieve reflection memory")

    request = RunRequest(task="t")
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(
            session_id="s1",
            cwd="/tmp",
            time_awareness=_TimeAwareness(),
        ),
    )
    service = AgentCompletionService(_Agent())

    reflection = _run(service.build_continuation_guidance(
        request,
        state,
        next_action="repair artifact",
        response="draft",
    ))
    contract = service.build_contract_repair_guidance(
        request,
        state,
        contract_failure="missing references",
    )

    assert "Stop broad exploration or expansion of experiments" in reflection
    assert "shortest necessary" in reflection
    assert "repair artifact" in reflection
    assert "Do not compromise writing quality due to time pressure" in reflection
    assert "shortest necessary repair" in contract
    assert "missing references" in contract


def test_completion_service_soft_closure_uses_only_deterministic_contract():
    class _Controller:
        async def evaluate_completion(self, **kwargs):
            raise AssertionError("soft closure must not call semantic reflection")

    class _Agent:
        def __init__(self):
            self._completion_controller = _Controller()
            self.blocker = "presentation review remains unfinished"

        def _effective_task_for_completion(self, task):
            return task

        def _completion_contract_failure_reason(self, task):
            return self.blocker

    agent = _Agent()
    service = AgentCompletionService(agent)
    request = RunRequest(task="finish workflow")
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )
    state.execution.metadata["_soft_time_closure"] = True

    empty = _run(service.evaluate_completion(
        request,
        state,
        response="   ",
        step=0,
        reflection_count=0,
        tool_call_count=0,
    ))
    incomplete = _run(service.evaluate_completion(
        request,
        state,
        response="partial",
        step=1,
        reflection_count=0,
        tool_call_count=0,
    ))
    agent.blocker = None
    complete = _run(service.evaluate_completion(
        request,
        state,
        response="done",
        step=2,
        reflection_count=0,
        tool_call_count=1,
    ))

    assert empty.status == CompletionStatus.CONTINUE_WITH_FEEDBACK
    assert empty.reason == "soft_time_closure_empty_response"
    assert incomplete.status == CompletionStatus.CONTINUE_WITH_FEEDBACK
    assert incomplete.source == "soft_time_closure"
    assert incomplete.feedback.startswith("[PLAN]")
    assert complete.status == CompletionStatus.PASS
    assert complete.source == "soft_time_closure"


def test_soft_closure_contract_includes_generic_unfinished_plan():
    from copanion.core.runtime.completion_runtime import AgentCompletionRuntime

    plan = TaskPlan(goal="Finish generic workflow")
    plan.add_step("Validate the required artifact", status="doing")

    class _Controller:
        reflection_disabled = True

        def collect_policy_signals(self, **kwargs):
            return []

    class _Agent:
        _current_plan = plan
        _completion_controller = _Controller()
        _exec_ctx = ExecutionContext(session_id="s1", cwd="/tmp")

        @staticmethod
        def _is_scoped_followup_answer_task(task):
            return False

    _Agent._exec_ctx.metadata["_soft_time_closure"] = True

    issue = AgentCompletionRuntime(_Agent()).contract_failure_reason(
        "finish generic workflow"
    )

    assert issue is not None
    assert "Validate the required artifact" in issue


def test_soft_closure_terminal_hook_failure_is_exact_once():
    class _Executor:
        def __init__(self):
            self.hook_results = iter(("layout preflight failed", None))
            self.hook_calls = 0

        def reconcile_successful_final_stage(self):
            return True

        def has_terminal_hook(self):
            return True

        def run_terminal_hook(self):
            self.hook_calls += 1
            return next(self.hook_results)

    class _Agent:
        def __init__(self):
            self.skill_executor = _Executor()
            self._completion_controller = object()

        @staticmethod
        def _flush_pending_usage_receipts():
            return True

    agent = _Agent()
    service = AgentCompletionService(agent)
    request = RunRequest(task="finish workflow")
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )
    state.execution.metadata["_soft_time_closure"] = True

    first = _run(service.resolve_terminal_contract(request, state))
    second = _run(service.resolve_terminal_contract(request, state))

    assert first == "layout preflight failed"
    assert second == "layout preflight failed"
    assert agent.skill_executor.hook_calls == 1
    assert state.metadata["terminal_contract_attempt"]["issue"] == (
        "layout preflight failed"
    )


def test_soft_closure_uses_full_hard_step_allowance():
    class _Agent:
        max_steps = 10
        _budget_policy = type(
            "Policy",
            (),
            {"can_continue_after_reflection": lambda self, step: step < 5},
        )()
        _completion_controller = object()

    service = AgentCompletionService(_Agent())
    request = RunRequest(task="finish workflow")
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )
    state.execution.metadata["_soft_time_closure"] = True

    assert service.can_continue_after_reflection(request, state, step=9)
    assert not service.can_continue_after_reflection(request, state, step=10)

    _Agent.max_steps = 0
    state.execution.metadata["_soft_time_closure_started_step"] = 20
    assert service.can_continue_after_reflection(request, state, step=119)


def test_unlimited_soft_closure_guard_stops_tool_only_trajectory():
    execution = ExecutionContext(session_id="s1", cwd="/tmp")
    execution.metadata.update({
        "_soft_time_closure": True,
        "_soft_time_closure_started_step": 20,
    })
    agent = type(
        "Agent",
        (),
        {
            "timeout": 0,
            "max_steps": 0,
            "_abort_flag": False,
            "_exec_ctx": execution,
        },
    )()
    request = RunRequest(task="finish required work")
    state = RunState(request=request, context=Context(), execution=execution)
    guards = AgentRuntimeGuards(agent)

    state.current_step = 119
    assert not _run(guards.before_step(request, state)).should_stop
    state.current_step = 120
    decision = _run(guards.before_step(request, state))
    assert decision.should_stop
    assert decision.reason == "max_steps"
    assert decision.metadata["soft_time_closure_fallback"] is True


def test_soft_time_closure_hides_discovery_tools_but_keeps_repairs():
    from copanion.core.agent import Agent

    class _Tool:
        def __init__(self, name):
            self.name = name

        def to_dict(self):
            return {"name": self.name}

    agent = Agent(llm_client=object(), tools=[])
    agent.tools = {
        name: _Tool(name)
        for name in (
            "academic_search",
            "click",
            "deep_think",
            "experience_search",
            "fetch_pdf",
            "fill",
            "get_page_markdown",
            "get_text",
            "go_back",
            "go_forward",
            "hover",
            "list_interactive_elements",
            "list_workspaces",
            "lookup_workspaces",
            "manage_tabs",
            "navigate",
            "press_key",
            "scroll",
            "select_option",
            "set_checkbox",
            "start_background_command",
            "wait_for_element",
            "web_search",
            "execute_command",
            "image2text",
            "read_file",
            "spawn_subagent",
            "update_workflow_steps",
        )
    }
    agent._exec_ctx.metadata["_soft_time_closure"] = True

    names = {tool["name"] for tool in agent.get_tools()}

    assert not {
        "academic_search",
        "click",
        "deep_think",
        "experience_search",
        "fetch_pdf",
        "fill",
        "get_page_markdown",
        "get_text",
        "go_back",
        "go_forward",
        "hover",
        "list_interactive_elements",
        "list_workspaces",
        "lookup_workspaces",
        "manage_tabs",
        "navigate",
        "press_key",
        "scroll",
        "select_option",
        "set_checkbox",
        "start_background_command",
        "wait_for_element",
        "web_search",
    } & names
    assert {
        "execute_command",
        "image2text",
        "read_file",
        "spawn_subagent",
        "update_workflow_steps",
    } <= names


def test_soft_time_closure_requires_bounded_shell_purpose():
    from copanion.core.agent import Agent
    from copanion.tools.shell.tools import ExecuteCommandTool

    agent = Agent(llm_client=object(), tools=[], debug=False)
    agent.tools["execute_command"] = ExecuteCommandTool()

    assert "closure_purpose" in agent.tools["execute_command"].input_schema[
        "properties"
    ]
    assert agent._soft_time_closure_tool_block(
        "execute_command",
        {"command": "pytest -q"},
    ) is not None
    assert agent._soft_time_closure_tool_block(
        "execute_command",
        {
            "command": "pytest -q",
            "closure_purpose": "validate_required",
            "timeout": 300,
        },
    ) is None
    assert agent._soft_time_closure_tool_block(
        "execute_command",
        {
            "command": "pytest -q",
            "closure_purpose": "validate_required",
            "timeout": 301,
        },
    ) is not None
    for command in (
        "curl https://example.com/results.json",
        "wget https://example.com/model.bin",
        "pip install missing-package",
        "python -m pip install missing-package",
        "git fetch origin",
        "pytest -q &",
        "bash -c 'pip install missing-package'",
        "sh -c 'git fetch origin'",
        "command bash -c 'git fetch origin'",
        "exec sh -c 'pip install missing-package'",
        "time curl https://example.com",
        "echo $(curl https://example.com)",
        "echo `git fetch origin`",
        "python -c 'import urllib.request; urllib.request.urlopen(\"https://example.com\")'",
    ):
        assert agent._soft_time_closure_tool_block(
            "execute_command",
            {
                "command": command,
                "closure_purpose": "validate_required",
                "timeout": 60,
            },
        ) is not None
    assert agent._soft_time_closure_tool_block(
        "execute_command",
        {
            "command": "pytest -q tests/test_runtime_seam.py",
            "closure_purpose": "validate_required",
            "timeout": 60,
        },
    ) is None


def test_completion_guidance_stops_broad_repairs_in_finishing_window():
    class _Snapshot:
        remaining_seconds = 600

    class _TimeAwareness:
        def snapshot(self):
            return _Snapshot()

        def in_finalization_window(self):
            return True

    class _Agent:
        async def _retrieve_memory_for_continuation(self, **kwargs):
            raise AssertionError(
                "finishing guidance should not start another recovery path"
            )

    request = RunRequest(task="t")
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(
            session_id="s1",
            cwd="/tmp",
            time_awareness=_TimeAwareness(),
        ),
    )
    service = AgentCompletionService(_Agent())

    reflection = _run(service.build_continuation_guidance(
        request,
        state,
        next_action="repair 523 experiment receipt bindings",
        response="draft",
    ))
    contract = service.build_contract_repair_guidance(
        request,
        state,
        contract_failure="experiment receipt binding mismatch",
    )

    assert "protected finishing window" in reflection
    assert "protected finishing window" in contract
    assert "Re-read the user's request" in reflection
    assert "If the user requests a paper" in reflection
    assert "Do not enter another broad artifact-repair loop" in contract
    assert "canonical export paths" in contract
    assert "Use tool calls to repair" not in reflection + contract


def test_completion_guidance_tolerates_failing_time_phase_adapter():
    class _Snapshot:
        remaining_seconds = 600

    class _TimeAwareness:
        def snapshot(self):
            return _Snapshot()

        def in_finalization_window(self):
            raise RuntimeError("broken adapter")

    class _Agent:
        async def _retrieve_memory_for_continuation(self, **kwargs):
            return ""

    request = RunRequest(task="t")
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(
            session_id="s1",
            cwd="/tmp",
            time_awareness=_TimeAwareness(),
        ),
    )
    service = AgentCompletionService(_Agent())

    guidance = _run(service.build_continuation_guidance(
        request,
        state,
        next_action="small repair",
        response="draft",
    ))

    assert "Self-reflection found the task is not yet complete" in guidance


class _BindingStrategy(LoopStrategy):
    name = "binding"

    async def run_events(self, task, context=None, *, images=None):
        yield {
            "type": "step_start",
            "step": 2,
            "runtime_task": self.request.task,
            "runtime_session": self.request.session_id,
            "has_services": self.services is not None,
            "state_context_is_external": self.state.context is context,
            "state_images": self.state.request.images,
            "external_context": self.request.metadata["external_context"],
        }
        self.state.stop_reason = "guard_stop"
        yield {"type": "final_result", "content": "done"}


class _StartStrategy(LoopStrategy):
    name = "start"

    async def run_events(self, task, context=None, *, images=None):
        yield {"type": "start", "task": task}
        yield {"type": "final_result", "content": "done"}


def test_agent_loop_projects_typed_deadline_after_operational_baseline(tmp_path):
    from datetime import datetime, timedelta, timezone

    from copanion.core.agent import Agent
    from copanion.core.time_awareness import TimeAwarenessService

    class _ProjectionStrategy(LoopStrategy):
        name = "projection_order"

        async def run_events(self, task, context=None, *, images=None):
            assert self.agent._exec_ctx.deadline is not None
            service = TimeAwarenessService(tmp_path / "time.json")
            await service.activate(
                minutes=1,
                source="current_user_request",
                started_at_utc=(
                    datetime.now(timezone.utc) - timedelta(seconds=50)
                ),
            )
            self.agent._exec_ctx.time_awareness = service
            self.agent._sync_execution_deadline()
            snapshot = self.agent._exec_ctx.deadline.snapshot()
            yield {
                "type": "step_start",
                "step": 1,
                "deadline_source": self.agent._exec_ctx.metadata.get(
                    "_execution_deadline_source"
                ),
                "remaining_seconds": snapshot.remaining_seconds,
            }

    agent = Agent(llm_client=object(), tools=[])
    agent.timeout = 300
    stream = AgentLoop(
        agent,
        strategy=_ProjectionStrategy(agent),
    ).run_events("bounded task")

    async def _first_event():
        event = await anext(stream)
        await stream.aclose()
        return event

    event = _run(_first_event())

    assert event["deadline_source"] == "typed_time"
    assert 8 < event["remaining_seconds"] <= 10


def test_agent_loop_binds_runtime_objects_before_strategy_dispatch():
    agent = _ServiceAgent()
    context = Context()
    strategy = _BindingStrategy(agent)
    loop = AgentLoop(agent, strategy=strategy)

    async def _collect():
        out = []
        async for event in loop.run_events("task", context=context, images=["img"]):
            out.append(event)
        return out

    events = _run(_collect())

    assert events[0]["runtime_task"] == "task"
    assert events[0]["runtime_session"] == "s1"
    assert events[0]["has_services"] is True
    assert events[0]["state_context_is_external"] is True
    assert events[0]["state_images"] == ["img"]
    assert events[0]["external_context"] is True
    assert loop.current_state.current_step == 2
    assert loop.current_state.terminal_event == events[-1]
    assert loop.current_state.stop_reason == "guard_stop"
    assert loop.current_runtime is strategy.runtime


def test_agent_loop_usage_scope_is_suspended_between_events():
    from copanion.core.model_usage import dispatch_model_usage

    class _UsageStrategy(LoopStrategy):
        name = "usage"

        async def run_events(self, task, context=None, *, images=None):
            dispatch_model_usage({"usage": {"input_tokens": 1}})
            yield {"type": "start", "task": task}
            dispatch_model_usage({"usage": {"input_tokens": 2}})
            yield {"type": "final_result", "content": "done"}

    async def _exercise():
        accounted = []
        agent = _ServiceAgent()
        agent._account_llm_cost = accounted.append
        stream = AgentLoop(agent, strategy=_UsageStrategy(agent)).run_events("task")

        await anext(stream)
        assert [item["usage"]["input_tokens"] for item in accounted] == [1]

        dispatch_model_usage({"usage": {"input_tokens": 99}})
        assert [item["usage"]["input_tokens"] for item in accounted] == [1]

        await asyncio.create_task(stream.aclose())

    _run(_exercise())


class _TelemetryStrategy(LoopStrategy):
    name = "telemetry"

    async def run_events(self, task, context=None, *, images=None):
        yield {"type": "tool_start", "tool_name": "x", "tool_input": {}}
        yield {"type": "tool_result", "tool_name": "x", "success": True}
        yield {
            "type": "final_result",
            "content": "done",
            "steps": 1,
            "tool_calls": 1,
        }


def test_agent_loop_terminal_event_names_non_equivalent_tool_counters():
    agent = _ServiceAgent()
    loop = AgentLoop(agent, strategy=_TelemetryStrategy(agent))

    async def _collect():
        out = []
        async for event in loop.run_events("task"):
            out.append(event)
        return out

    events = _run(_collect())
    telemetry = events[-1]["telemetry"]

    assert telemetry == {
        "parent_model_requested_tool_calls": 1,
        "parent_recorded_tool_executions": 0,
        "emitted_tool_starts": 1,
        "emitted_tool_results": 1,
        "emitted_tool_errors": 0,
        "total_emitted_tool_events": 2,
        "profile_blocked_tool_calls": 0,
        "framework_forced_tool_starts": 0,
        "aborted_tool_calls": 0,
        "subagent_tool_calls": 0,
    }


class _FailedFinalStrategy(LoopStrategy):
    name = "failed_final"

    async def run_events(self, task, context=None, *, images=None):
        await self.runtime.finalize(
            FinalOutcome(
                success=False,
                reason="blocked",
                content="partial",
                metadata={"step": 1, "tool_call_count": 0},
            )
        )
        yield {
            "type": "final_result",
            "content": "partial",
            "steps": 1,
            "tool_calls": 0,
        }


class _TerminalHookFailedStrategy(LoopStrategy):
    name = "terminal_hook_failed"

    async def run_events(self, task, context=None, *, images=None):
        await self.runtime.finalize(
            FinalOutcome(
                success=True,
                reason="completed",
                content="claimed done",
                metadata={"step": 1, "tool_call_count": 0},
            )
        )
        yield {
            "type": "final_result",
            "content": "claimed done",
            "steps": 1,
            "tool_calls": 0,
        }


def test_terminal_hook_failure_downgrades_emitted_terminal_event():
    class _Executor:
        def reconcile_successful_final_stage(self):
            return True

        def run_terminal_hook(self):
            return "terminal validation failed"

    agent = _ServiceAgent()
    agent.skill_executor = _Executor()
    loop = AgentLoop(agent, strategy=_TerminalHookFailedStrategy(agent))

    async def _collect():
        return [event async for event in loop.run_events("task")]

    terminal = _run(_collect())[-1]

    assert terminal["success"] is False
    assert terminal["reason"] == "terminal_validation_failed"
    assert "claimed done" not in terminal["content"]
    assert "without passing deterministic terminal validation" in terminal["content"]
    assert agent.context.state.is_completed is False


def test_failed_terminal_outcome_suppresses_claims_when_terminal_hook_blocks():
    class _Executor:
        def run_terminal_hook(self):
            return "evidence eligibility is missing or stale"

    agent = _ServiceAgent()
    agent.skill_executor = _Executor()
    loop = AgentLoop(agent, strategy=_FailedFinalStrategy(agent))

    async def _collect():
        return [event async for event in loop.run_events("task")]

    terminal = _run(_collect())[-1]

    assert terminal["success"] is False
    assert terminal["reason"] == "blocked"
    assert terminal["content"] != "partial"
    assert "claims are unverified" in terminal["content"]


def test_failed_final_result_preserves_failure_and_interrupts_time_state():
    class _TimeAwareness:
        def __init__(self):
            self.finished = 0
            self.interrupted = 0

        async def finish(self):
            self.finished += 1
            return True

        async def interrupt(self):
            self.interrupted += 1
            return True

    agent = _ServiceAgent()
    time_awareness = _TimeAwareness()
    agent._exec_ctx.time_awareness = time_awareness
    agent.context.state.is_completed = True
    loop = AgentLoop(agent, strategy=_FailedFinalStrategy(agent))

    async def _collect():
        out = []
        async for event in loop.run_events("task"):
            out.append(event)
        return out

    events = _run(_collect())
    terminal = events[-1]

    assert terminal["type"] == "final_result"
    assert terminal["success"] is False
    assert terminal["reason"] == "blocked"
    assert loop.current_state.stop_reason == "blocked"
    assert agent.context.state.is_completed is False
    assert time_awareness.finished == 0
    assert time_awareness.interrupted == 1


def test_agent_loop_enriches_start_event_with_runtime_context():
    agent = _ServiceAgent()
    agent.tools = {"web_search": object(), "write_file": object()}
    loop = AgentLoop(agent, strategy=_StartStrategy(agent))

    async def _collect():
        out = []
        async for event in loop.run_events("/switch_role social_companion hello"):
            out.append(event)
        return out

    events = _run(_collect())
    start = events[0]

    assert start["type"] == "start"
    assert start["profile"] == "social_companion"
    assert start["loop"] == "start"
    assert start["prompt_policy"] == "companion"
    assert start["tool_packs"] == ["companion_safe"]
    assert start["guard_policy"] == "bounded"
    assert start["completion_policy"] == "bounded"
    assert start["runtime"]["profile_switched"] is True
    assert start["runtime"]["tool_filtering"] is True
    assert start["runtime"]["allowed_tool_count"] == 1
    assert start["runtime"]["services"]["tool_runtime"] is True


def test_agent_loop_switch_role_selects_profile_loop():
    class _PromptService:
        def build_system_prompt(self, request=None, state=None, policy=None):
            return "system"

        def build_messages(self, request=None, state=None, policy=None):
            return [{"role": "user", "content": request.task}]

    class _Model:
        async def call(self, **kwargs):
            return {"content": "hi"}

    agent = _ServiceAgent()
    agent._prompt_composer = _PromptService()
    agent.llm_client = _Model()
    loop = AgentLoop(agent)

    async def _collect():
        out = []
        async for event in loop.run_events("/switch_role social_companion hello"):
            out.append(event)
        return out

    events = _run(_collect())

    assert loop.strategy_name == "bounded_conversation"
    assert loop.current_request.profile_name == "social_companion"
    assert loop.current_request.task == "hello"
    assert events[-1]["content"] == "hi"


def test_agent_run_factory_routes_subagent_creation_to_clone():
    class _Agent:
        def __init__(self):
            self.calls = []
            self._exec_ctx = ExecutionContext(session_id="s1", cwd="/tmp")

        def clone_for_subagent(self, config, parent_exec_ctx):
            self.calls.append((config, parent_exec_ctx))
            return "child-agent"

    agent = _Agent()
    factory = AgentRunFactory(agent)
    config = object()
    child = _run(
        factory.create_child_runtime(
            kind="subagent",
            config=config,
            parent_exec_ctx=agent._exec_ctx,
        )
    )

    assert child == "child-agent"
    assert agent.calls == [(config, agent._exec_ctx)]


class _Resettable:
    def __init__(self):
        self.calls = 0

    def reset_task_state(self):
        self.calls += 1


class _FakeSoul:
    def exists(self):
        return True

    def is_companion_initialized(self):
        return True

    async def load_compact_summary(self):
        return "soul-summary"


class _LifecyclePromptService:
    def __init__(self, agent):
        self.agent = agent

    def build_system_prompt(
        self,
        request=None,
        state=None,
        policy=None,
        *,
        soul_context="",
        constitution_context="",
    ):
        self.agent.calls.append(("prompt_service_system", request.task, soul_context))
        return f"system:{soul_context}"


class _LifecycleAgent:
    def __init__(self):
        self.context = Context()
        self._session_id = "s1"
        self.max_steps = 10
        self.max_reflections = 3
        self.memory_manager = None
        self._soul_manager = _FakeSoul()
        self._completion_reflection_agent = _Resettable()
        self.calls = []
        self.finalized = None
        self._prompt_composer = _LifecyclePromptService(self)

    async def _reset_browser_state(self):
        self.calls.append("reset_browser")

    def _apply_gpu_policy_from_text(self, task, *, source):
        self.calls.append(("gpu_policy", task, source))

    def _clear_current_plan(self, *, delete_disk, clear_status=True):
        self.calls.append(("clear_plan", delete_disk, clear_status))

    async def _resolve_and_apply_workspace(self, task):
        self.calls.append(("workspace", task))

    def _load_current_plan_from_disk(self):
        self.calls.append("load_plan")

    def _build_system_prompt(self, *, soul_context="", **kwargs):
        self.calls.append(("system_prompt", soul_context))
        return f"system:{soul_context}"

    def _maybe_auto_activate_skill(self, task):
        self.calls.append(("activate", task))

    def _apply_skill_limits(self, task):
        self.calls.append(("skill_limits", task))
        self.max_steps = 20
        self.max_reflections = 5

    def _sync_budget_policy_limits(self):
        self.calls.append("sync_budget")

    async def _maybe_plan_first(self, task, system_prompt, *, images=None):
        self.calls.append(("plan_first", task, system_prompt, images))

    def reset_abort(self):
        self.calls.append("reset_abort")

    def _init_task_budget(self, task):
        self.calls.append(("budget", task))

    def _persist_task_cost_budget(self):
        self.calls.append("persist_budget")

    def _restore_task_cost_budget(self):
        self.calls.append("restore_budget")

    async def _restore_time_awareness(self):
        self.calls.append("restore_time")

    async def _apply_deferred_planner_controls(self):
        self.calls.append("apply_deferred_controls")

    def _completion_contract_failure_reason(self, task):
        return None

    async def _finalize_task(
        self,
        task,
        outcome,
        step,
        tool_call_count,
        start_time,
        success=True,
    ):
        self.finalized = (task, outcome, step, tool_call_count, start_time, success)


def test_agent_run_lifecycle_owns_setup_finalize_and_cleanup():
    agent = _LifecycleAgent()
    agent._recent_failures = [object()]
    agent._adaptive_replan_prompted_stages = {"research-experiment-run"}
    request = RunRequest(task="hello", context=agent.context, images=None)
    state = RunState(
        request=request,
        context=agent.context,
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )
    lifecycle = AgentRunLifecycle(agent)

    setup = _run(lifecycle.setup(request, state))

    assert setup.metadata["system_prompt"] == "system:soul-summary"
    assert agent._active_system_prompt == "system:soul-summary"
    assert setup.metadata["original_max_steps"] == 10
    assert setup.metadata["original_max_reflections"] == 3
    assert agent.max_steps == 20
    assert agent.max_reflections == 5
    assert agent.context.conversation_history[0].role == MessageRole.USER
    assert agent.context.conversation_history[0].content == "hello"
    assert ("prompt_service_system", "hello", "soul-summary") in agent.calls
    assert ("budget", "hello") in agent.calls
    assert agent.calls.index(("budget", "hello")) < agent.calls.index(("workspace", "hello"))
    assert "restore_budget" not in agent.calls
    assert agent.calls.index(("workspace", "hello")) < agent.calls.index("persist_budget")
    assert ("clear_plan", False, True) in agent.calls
    assert agent._recent_failures == []
    assert agent._adaptive_replan_prompted_stages == set()

    class _Executor:
        def __init__(self):
            self.reconciliations = 0
            self.terminal_hooks = 0

        def reconcile_successful_final_stage(self):
            self.reconciliations += 1
            return True

        def run_terminal_hook(self):
            self.terminal_hooks += 1
            return None

    agent.skill_executor = _Executor()

    _run(
        lifecycle.finalize(
            request,
            state,
            FinalOutcome(
                success=True,
                content="done",
                metadata={
                    "step": 4,
                    "tool_call_count": 2,
                    "start_time": 123.0,
                },
            ),
        )
    )
    assert agent.finalized == ("hello", "done", 4, 2, 123.0, True)
    assert agent.skill_executor.reconciliations == 1
    assert agent.skill_executor.terminal_hooks == 1

    _run(lifecycle.cleanup(request, state, setup))
    assert agent.max_steps == 10
    assert agent.max_reflections == 3


def test_subagent_setup_does_not_clear_root_plan_status():
    agent = _LifecycleAgent()
    request = RunRequest(task="child task", context=agent.context, images=None)
    state = RunState(
        request=request,
        context=agent.context,
        execution=ExecutionContext(
            session_id="child",
            cwd="/tmp",
            subagent_depth=1,
            parent_task_id="T001",
        ),
    )

    _run(AgentRunLifecycle(agent).setup(request, state))

    assert ("clear_plan", False, False) in agent.calls
    assert ("clear_plan", False, True) not in agent.calls


def test_reused_workspace_restores_cost_before_applying_current_controls():
    agent = _LifecycleAgent()
    request = RunRequest(task="resume with new controls", context=agent.context)
    state = RunState(
        request=request,
        context=agent.context,
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )
    state.execution.metadata["workspace_source"] = "active_task_reuse"
    state.execution.metadata["current_request_kind"] = "continuation"
    state.execution.metadata["workspace_continuation_scope"] = "pipeline_resume"

    _run(AgentRunLifecycle(agent).setup(request, state))

    planner_calls = [call for call in agent.calls if isinstance(call, tuple) and call[0] == "plan_first"]
    assert len(planner_calls) == 1
    assert planner_calls[0][2] == ""
    assert agent.calls.index("restore_time") < agent.calls.index(planner_calls[0])
    assert agent.calls.index("restore_budget") < agent.calls.index(planner_calls[0])
    assert agent.calls.index(planner_calls[0]) < agent.calls.index(
        "apply_deferred_controls"
    )
    assert agent.calls.index("apply_deferred_controls") < agent.calls.index(
        "persist_budget"
    )


def test_fixed_target_scope_is_classified_before_prior_budget_restore():
    class _Agent(_LifecycleAgent):
        async def _resolve_pending_workspace_scope(self, task):
            self.calls.append("classify_scope")
            self._exec_ctx.metadata.update({
                "current_request_kind": "continuation",
                "workspace_continuation_scope": "workspace_edit",
            })

    agent = _Agent()
    execution = ExecutionContext(session_id="s1", cwd="/tmp")
    execution.metadata.update({
        "workspace_source": "active_task_reuse",
        "_workspace_scope_pending": True,
    })
    agent._exec_ctx = execution
    request = RunRequest(task="edit selected workspace", context=agent.context)
    state = RunState(
        request=request,
        context=agent.context,
        execution=execution,
    )

    _run(AgentRunLifecycle(agent).setup(request, state))

    assert agent.calls.index("classify_scope") < agent.calls.index(
        "restore_budget"
    )


def test_reused_workspace_does_not_add_routing_spend_after_ledger_restore():
    from copanion.core.budget import BudgetMeter

    class _Agent(_LifecycleAgent):
        def _init_task_budget(self, task):
            super()._init_task_budget(task)
            self._exec_ctx.budget = BudgetMeter(
                ceiling_usd=100.0,
                spent_usd=2.0,
            )

        def _restore_task_cost_budget(self):
            super()._restore_task_cost_budget()
            self._exec_ctx.budget.spent_usd = 12.0

    agent = _Agent()
    execution = ExecutionContext(session_id="s1", cwd="/tmp")
    execution.metadata.update({
        "workspace_source": "active_task_reuse",
        "current_request_kind": "continuation",
        "workspace_continuation_scope": "pipeline_resume",
    })
    agent._exec_ctx = execution
    request = RunRequest(task="resume", context=agent.context)
    state = RunState(
        request=request,
        context=agent.context,
        execution=execution,
    )

    _run(AgentRunLifecycle(agent).setup(request, state))

    assert execution.budget.spent_usd == 12.0


def test_exhausted_reused_budget_blocks_planner_call():
    from copanion.core.budget import BudgetMeter

    class _Agent(_LifecycleAgent):
        def _restore_task_cost_budget(self):
            super()._restore_task_cost_budget()
            self._exec_ctx.budget = BudgetMeter(
                ceiling_usd=50.0,
                spent_usd=50.0,
            )

        async def _maybe_plan_first(self, task, system_prompt, *, images=None):
            raise AssertionError("planner must not run under exhausted old budget")

    agent = _Agent()
    execution = ExecutionContext(session_id="s1", cwd="/tmp")
    execution.metadata["workspace_source"] = "active_task_reuse"
    execution.metadata["current_request_kind"] = "continuation"
    execution.metadata["workspace_continuation_scope"] = "pipeline_resume"
    agent._exec_ctx = execution
    request = RunRequest(task="resume with new controls", context=agent.context)
    state = RunState(
        request=request,
        context=agent.context,
        execution=execution,
    )

    with pytest.raises(RuntimeError, match="hard cost budget is exhausted"):
        _run(AgentRunLifecycle(agent).setup(request, state))

    assert "restore_budget" in agent.calls
    assert not any(
        isinstance(call, tuple) and call[0] == "plan_first"
        for call in agent.calls
    )


def test_noncontinuation_does_not_inherit_exhausted_reused_budget():
    from copanion.core.budget import BudgetMeter

    class _Agent(_LifecycleAgent):
        def _init_task_budget(self, task):
            super()._init_task_budget(task)
            self._exec_ctx.budget = BudgetMeter(ceiling_usd=200.0)
            self._exec_ctx.metadata["cost_budget_activation"] = {
                "ceiling_usd": 200.0,
                "source": "resolved_default",
            }

        def _restore_task_cost_budget(self):
            super()._restore_task_cost_budget()
            self._exec_ctx.budget.update_ceiling(50.0)
            self._exec_ctx.budget.spent_usd = 50.0

        async def _resolve_pending_workspace_scope(self, task):
            self._exec_ctx.metadata.update({
                "current_request_kind": "standalone_social",
                "workspace_continuation_scope": "new_task",
            })

    agent = _Agent()
    execution = ExecutionContext(session_id="s1", cwd="/tmp")
    execution.metadata["workspace_source"] = "active_task_reuse"
    agent._exec_ctx = execution
    request = RunRequest(task="hello", context=agent.context)
    state = RunState(
        request=request,
        context=agent.context,
        execution=execution,
    )

    _run(AgentRunLifecycle(agent).setup(request, state))

    assert execution.budget.ceiling_usd == 200.0
    assert execution.budget.spent_usd == 0.0
    assert "restore_time" not in agent.calls
    assert "persist_budget" not in agent.calls
    assert any(
        isinstance(call, tuple) and call[0] == "plan_first"
        for call in agent.calls
    )


def test_agent_run_lifecycle_downgrades_failed_workflow_reconciliation():
    agent = _LifecycleAgent()

    class _Executor:
        def reconcile_successful_final_stage(self):
            return False

    agent.skill_executor = _Executor()
    request = RunRequest(task="hello", context=agent.context, images=None)
    state = RunState(
        request=request,
        context=agent.context,
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )
    lifecycle = AgentRunLifecycle(agent)

    _run(
        lifecycle.finalize(
            request,
            state,
            FinalOutcome(
                success=True,
                content="claimed done",
                metadata={"step": 1, "tool_call_count": 0, "start_time": 1.0},
            ),
        )
    )

    assert agent.finalized[-1] is False


def test_agent_run_lifecycle_downgrades_failed_terminal_hook():
    agent = _LifecycleAgent()

    class _Executor:
        def reconcile_successful_final_stage(self):
            return True

        def run_terminal_hook(self):
            return "terminal budget reconciliation failed"

    agent.skill_executor = _Executor()
    request = RunRequest(task="hello", context=agent.context, images=None)
    state = RunState(
        request=request,
        context=agent.context,
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )

    _run(
        AgentRunLifecycle(agent).finalize(
            request,
            state,
            FinalOutcome(
                success=True,
                content="claimed done",
                metadata={"step": 1, "tool_call_count": 0, "start_time": 1.0},
            ),
        )
    )

    assert agent.finalized[-1] is False


def test_terminal_contract_preparation_is_reused_by_finalization():
    agent = _LifecycleAgent()
    flushes = {"count": 0}

    def flush_usage():
        flushes["count"] += 1
        return True

    agent._flush_pending_usage_receipts = flush_usage

    class _Executor:
        def __init__(self):
            self.terminal_hooks = 0
            self.terminal_ready = False
            self.reconciled = False
            self.calls = []

        def reconcile_successful_final_stage(self):
            self.calls.append("reconcile")
            self.reconciled = True
            return True

        def run_terminal_hook(self):
            assert self.reconciled is True
            self.calls.append("terminal")
            self.terminal_hooks += 1
            self.terminal_ready = True
            return None

    executor = _Executor()
    agent.skill_executor = executor
    agent._completion_contract_failure_reason = lambda task: (
        None if executor.terminal_ready else "terminal state is not ready"
    )
    request = RunRequest(task="hello", context=agent.context, images=None)
    state = RunState(
        request=request,
        context=agent.context,
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )
    completion = AgentCompletionService(agent)

    issue = _run(completion.resolve_terminal_contract(request, state))

    assert issue is None
    assert executor.terminal_ready is True
    assert executor.terminal_hooks == 1
    assert executor.calls == ["reconcile", "terminal"]

    _run(
        AgentRunLifecycle(agent).finalize(
            request,
            state,
            FinalOutcome(
                success=True,
                content="done",
                metadata={"step": 1, "tool_call_count": 0, "start_time": 1.0},
            ),
        )
    )

    assert executor.terminal_hooks == 1
    assert executor.calls == ["reconcile", "terminal"]
    assert flushes["count"] == 1
    assert agent.finalized[-1] is True


def test_failed_terminal_contract_attempt_is_not_replayed_by_finalization():
    agent = _LifecycleAgent()

    class _Executor:
        def __init__(self):
            self.terminal_hooks = 0

        def reconcile_successful_final_stage(self):
            return True

        def run_terminal_hook(self):
            self.terminal_hooks += 1
            return "terminal budget reconciliation failed"

    executor = _Executor()
    agent.skill_executor = executor
    request = RunRequest(task="hello", context=agent.context, images=None)
    state = RunState(
        request=request,
        context=agent.context,
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )
    completion = AgentCompletionService(agent)

    issue = _run(completion.resolve_terminal_contract(request, state))

    assert issue == "terminal budget reconciliation failed"
    assert executor.terminal_hooks == 1

    _run(
        AgentRunLifecycle(agent).finalize(
            request,
            state,
            FinalOutcome(
                success=True,
                content="claimed done",
                metadata={"step": 1, "tool_call_count": 0, "start_time": 1.0},
            ),
        )
    )

    assert executor.terminal_hooks == 1
    assert agent.finalized[-1] is False


def test_terminal_contract_cancellation_waits_for_hook_completion():
    agent = _LifecycleAgent()
    started = threading.Event()
    release = threading.Event()

    class _Executor:
        terminal_hooks = 0

        def reconcile_successful_final_stage(self):
            return True

        def run_terminal_hook(self):
            self.terminal_hooks += 1
            started.set()
            release.wait(timeout=2)
            return None

    executor = _Executor()
    agent.skill_executor = executor
    request = RunRequest(task="hello", context=agent.context, images=None)
    state = RunState(
        request=request,
        context=agent.context,
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )
    completion = AgentCompletionService(agent)

    async def cancel_during_hook():
        task = asyncio.create_task(
            completion.resolve_terminal_contract(request, state)
        )
        await asyncio.to_thread(started.wait, 1)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    try:
        _run(cancel_during_hook())
    finally:
        release.set()

    assert executor.terminal_hooks == 1
    assert state.metadata["terminal_contract_attempt"]["issue"] == (
        "terminal contract preparation was interrupted"
    )


def test_terminal_contract_caches_hookless_deterministic_failure():
    agent = _LifecycleAgent()
    current_issue = {"value": "terminal state is not ready"}
    agent._completion_contract_failure_reason = lambda task: current_issue["value"]

    class _Executor:
        def reconcile_successful_final_stage(self):
            return True

        def has_terminal_hook(self):
            return False

        def run_terminal_hook(self):
            raise AssertionError("undeclared terminal hook must not run")

    agent.skill_executor = _Executor()
    request = RunRequest(task="hello", context=agent.context, images=None)
    state = RunState(
        request=request,
        context=agent.context,
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )
    completion = AgentCompletionService(agent)

    first = _run(completion.resolve_terminal_contract(request, state))
    current_issue["value"] = None
    second = _run(completion.resolve_terminal_contract(request, state))

    assert first == "terminal state is not ready"
    assert second == first
    assert state.metadata["terminal_contract_attempt"] == {"issue": first}


def test_agent_run_lifecycle_keeps_terminal_checks_after_undurable_usage():
    agent = _LifecycleAgent()

    class _Executor:
        terminal_hooks = 0

        def reconcile_successful_final_stage(self):
            return True

        def run_terminal_hook(self):
            self.terminal_hooks += 1
            return None

    executor = _Executor()
    agent.skill_executor = executor
    agent._flush_pending_usage_receipts = lambda: False
    request = RunRequest(task="hello", context=agent.context, images=None)
    state = RunState(
        request=request,
        context=agent.context,
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )

    _run(
        AgentRunLifecycle(agent).finalize(
            request,
            state,
            FinalOutcome(
                success=True,
                content="claimed done",
                metadata={"step": 1, "tool_call_count": 0, "start_time": 1.0},
            ),
        )
    )

    assert agent.finalized[-1] is True
    assert executor.terminal_hooks == 1


def test_agent_run_lifecycle_clears_stale_effective_reason():
    agent = _LifecycleAgent()
    agent.skill_executor = None
    request = RunRequest(task="hello", context=agent.context, images=None)
    state = RunState(
        request=request,
        context=agent.context,
        execution=ExecutionContext(session_id="s1", cwd="/tmp"),
    )
    state.execution.metadata["lifecycle_effective_reason"] = (
        "terminal_validation_failed"
    )

    _run(
        AgentRunLifecycle(agent).finalize(
            request,
            state,
            FinalOutcome(success=True, metadata={"start_time": 1.0}),
        )
    )

    assert "lifecycle_effective_reason" not in state.execution.metadata


@pytest.mark.parametrize("remaining", [600, 0, -60])
def test_required_workflow_guidance_survives_soft_budget(remaining):
    class _Snapshot:
        remaining_seconds = remaining

    class _TimeAwareness:
        def snapshot(self):
            return _Snapshot()

        def in_finalization_window(self):
            return True

    class _Agent:
        async def _retrieve_memory_for_continuation(self, **kwargs):
            raise AssertionError(
                "finishing guidance should not start another recovery path"
            )

    request = RunRequest(task="t")
    state = RunState(
        request=request,
        context=Context(),
        execution=ExecutionContext(
            session_id="s1",
            cwd="/tmp",
            time_awareness=_TimeAwareness(),
        ),
    )
    service = AgentCompletionService(_Agent())

    reflection = _run(service.build_continuation_guidance(
        request,
        state,
        next_action="[PLAN] Complete evaluation setup and paper stages",
        response="draft",
    ))
    assert "soft time budget is a planning target" in reflection
    assert "continue necessary experiments" in reflection
    assert "Do not continue the current research" not in reflection
