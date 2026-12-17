import asyncio

import pytest

from copanion.core.agent import Agent
from copanion.core.completion.decision import CompletionDecision, CompletionStatus
from copanion.core.completion.adapter import CompletionReflectionAgent
from copanion.core.execution_context import ExecutionContext
from copanion.tools.base import BaseTool, create_json_schema, create_string_property
from copanion.tools.human_ai_coo.respond_to_human import RespondToHumanTool


class _SlowSteerAwareLLM:
    _INJECTED_MSG_PREFIXES = ("[[AGENT_HINT:",)

    def __init__(self) -> None:
        self.calls = 0
        self.first_call_started = asyncio.Event()
        self.release_first_call = asyncio.Event()
        self.messages_seen = []

    async def call(self, **kwargs):
        self.calls += 1
        self.messages_seen.append(kwargs.get("messages") or [])
        if self.calls == 1:
            self.first_call_started.set()
            await self.release_first_call.wait()
            return {"content": "stale response that should be discarded", "tool_calls": None}
        return {"content": "fresh response that follows the banana steering", "tool_calls": None}


class _RuntimeScheduleLLM:
    _INJECTED_MSG_PREFIXES = ("[[AGENT_HINT:",)

    def __init__(self) -> None:
        self.calls = 0
        self.first_call_started = asyncio.Event()
        self.release_first_call = asyncio.Event()
        self.messages_seen = []

    async def call(self, **kwargs):
        self.calls += 1
        self.messages_seen.append(kwargs.get("messages") or [])
        if self.calls == 1:
            self.first_call_started.set()
            await self.release_first_call.wait()
            return {
                "content": "stale answer that should not replace the active work",
                "tool_calls": None,
            }
        if self.calls == 2:
            return {
                "content": "I'll set up that side request and continue.",
                "tool_calls": [
                    {
                        "id": "schedule-1",
                        "name": "create_schedule",
                        "input": {
                            "title": "Tell a short joke",
                            "schedule": "in 2 minutes",
                            "task": "Tell the user a joke.",
                        },
                    }
                ],
            }
        if self.calls == 3:
            return {
                "content": "I'll briefly acknowledge the side request.",
                "tool_calls": [
                    {
                        "id": "respond-1",
                        "name": "response_to_human",
                        "input": {
                            "message": "I scheduled the joke and will keep working on Alan Turing.",
                        },
                    }
                ],
            }
        return {
            "content": (
                "Alan Turing was born in 1912 in London and died in 1954."
            ),
            "tool_calls": None,
        }


class _FakeCreateScheduleTool(BaseTool):
    @property
    def name(self) -> str:
        return "create_schedule"

    @property
    def description(self) -> str:
        return "Create a scheduled task."

    @property
    def input_schema(self):
        return create_json_schema(
            properties={
                "title": create_string_property(description="Schedule title"),
                "schedule": create_string_property(description="When to run"),
                "task": create_string_property(description="Task to execute"),
            },
            required=["title", "schedule", "task"],
        )

    async def execute(self, **kwargs):
        return "Schedule created successfully."


async def _noop_async(*args, **kwargs):
    return None


class _RecordingMemoryManager:
    def __init__(self):
        self.episodes = []

    async def store_episode(self, **kwargs):
        self.episodes.append(kwargs)


def _make_minimal_agent(llm) -> Agent:
    agent = Agent(llm_client=llm, tools=[], max_steps=4, memory_manager=None)
    agent._reset_browser_state = _noop_async
    agent._resolve_and_apply_workspace = _noop_async
    agent._maybe_plan_first = _noop_async
    agent._maybe_compact = _noop_async
    agent._build_system_prompt = lambda soul_context="", **kwargs: "system"
    agent._completion_contract_failure_reason = lambda task: None
    agent._flush_pending_usage_receipts = lambda: True

    async def _accept_completion(**kwargs):
        return CompletionDecision(status=CompletionStatus.PASS, source="test")

    agent._completion_controller.evaluate_completion = _accept_completion
    return agent


def _make_runtime_schedule_agent(llm) -> Agent:
    agent = Agent(
        llm_client=llm,
        tools=[_FakeCreateScheduleTool(), RespondToHumanTool()],
        max_steps=8,
        memory_manager=None,
    )
    agent._reset_browser_state = _noop_async
    agent._resolve_and_apply_workspace = _noop_async
    agent._maybe_plan_first = _noop_async
    agent._maybe_compact = _noop_async
    agent._build_system_prompt = lambda soul_context="", **kwargs: "system"
    agent._completion_contract_failure_reason = lambda task: None
    agent._flush_pending_usage_receipts = lambda: True

    async def _accept_completion(**kwargs):
        return CompletionDecision(status=CompletionStatus.PASS, source="test")

    agent._completion_controller.evaluate_completion = _accept_completion
    return agent


def test_steer_injects_real_user_instruction():
    agent = _make_minimal_agent(_SlowSteerAwareLLM())
    agent._exec_ctx.metadata["_planner_time_constraint_current_request"] = {
        "kind": "max_duration",
        "duration_seconds": 120,
    }

    accepted = agent.steer("Please add an ethics caveat.", source="test")
    event = agent._inject_live_steers(step=1)

    assert accepted["message"] == "Please add an ethics caveat."
    assert event["type"] == "steer_applied"
    assert event["count"] == 1
    latest = agent.context.conversation_history[-1]
    assert latest.role.value == "user"
    assert latest.metadata["source"] == "live_steer"
    assert latest.metadata["runtime_input_count"] == 1
    assert latest.content.startswith("Runtime human input during active task:")
    assert "Do not automatically replace or abandon" in latest.content
    assert "Please add an ethics caveat." in latest.content
    assert agent._has_runtime_human_input_this_run() is True
    assert agent._pending_steers == []
    assert "_planner_time_constraint_current_request" not in agent._exec_ctx.metadata


def test_effective_completion_task_includes_live_steering():
    agent = _make_minimal_agent(_SlowSteerAwareLLM())
    agent.steer("再增加一个城市： 杭州", source="test")
    agent._inject_live_steers(step=3)

    effective = agent._effective_task_for_completion(
        "check the weather of Beijing, Xiamen, Wuping, and Seattle."
    )

    assert "Beijing" in effective
    assert "Runtime human inputs" in effective
    assert "杭州" in effective


def test_effective_completion_task_includes_multiple_live_steers():
    agent = _make_minimal_agent(_SlowSteerAwareLLM())
    agent.steer("Add Hangzhou to the city list.", source="test")
    agent.steer("Also show temperatures in Celsius.", source="test")
    event = agent._inject_live_steers(step=4)

    effective = agent._effective_task_for_completion(
        "Create a weather table for Beijing and Seattle."
    )

    assert event["count"] == 2
    assert "Add Hangzhou" in effective
    assert "temperatures in Celsius" in effective


def test_completion_runtime_facts_use_effective_steered_task():
    agent = _make_minimal_agent(_SlowSteerAwareLLM())
    agent.steer(
        "Also save a markdown report and make it end with a checklist.",
        source="test",
    )
    agent._inject_live_steers(step=4)
    effective = agent._effective_task_for_completion("Summarize the result.")

    facts = agent._completion_runtime_facts(task=effective)

    assert facts["has_explicit_deliverable_request"] is True
    assert facts["has_explicit_output_constraints"] is True


def test_reflection_context_formats_multiple_live_steers():
    context = {
        "conversation_history": (
            {
                "role": "user",
                "content": (
                    "Live user steering update:\n"
                    "Steer 1 (webui, 2026-06-05T06:48:35):\n"
                    "Add Hangzhou.\n\n"
                    "Steer 2 (webui, 2026-06-05T06:49:02):\n"
                    "Also show Celsius."
                ),
            },
        )
    }

    from copanion.core.completion.decision import CompletionContext

    packet = CompletionReflectionAgent._format_live_steering_context(
        CompletionContext(
            task_prompt="weather task",
            final_response="response",
            conversation_history=context["conversation_history"],
        )
    )

    assert "Add Hangzhou" in packet
    assert "Also show Celsius" in packet
    assert "Runtime Human Inputs" in packet
    assert "task requirements only when they clearly modify" in packet


def test_response_to_human_tool_streams_user_visible_event():
    tool = RespondToHumanTool()

    events = list(
        tool.stream_events(
            {"message": "I scheduled the joke and will keep working."},
            "Message sent.",
        )
    )

    assert events == [
        {
            "type": "human_response",
            "content": "I scheduled the joke and will keep working.",
        }
    ]


@pytest.mark.asyncio
async def test_response_to_human_records_runtime_metadata(tmp_path):
    tool = RespondToHumanTool()
    ctx = ExecutionContext(session_id="s", cwd=str(tmp_path))

    result = await tool.execute_with_context(
        ctx,
        message="I scheduled the joke and will continue the current task.",
    )

    assert "Message sent" in result
    assert ctx.metadata["response_to_human_count"] == 1
    assert ctx.metadata["response_to_human_messages"][0]["message_preview"] == (
        "I scheduled the joke and will continue the current task."
    )
    assert "sent_at" in ctx.metadata["response_to_human_messages"][0]


@pytest.mark.asyncio
async def test_store_episode_credits_mid_task_interaction():
    memory = _RecordingMemoryManager()
    agent = _make_minimal_agent(_SlowSteerAwareLLM())
    agent.memory_manager = memory
    agent._exec_ctx.metadata["response_to_human_count"] = 2
    agent.context.state.metadata["runtime_human_inputs"] = [{"message": "also schedule a joke"}]

    await agent._store_episode(
        task="Long research task",
        outcome="Completed the research.",
        tool_call_count=3,
        duration_seconds=12.0,
        success=True,
    )

    stored = memory.episodes[0]
    assert "response_to_human" in stored["actions"]
    assert "Mid-task interaction" in stored["outcome"]
    assert "sent 2 non-final response_to_human update(s)" in stored["outcome"]
    assert "received 1 runtime human input(s)" in stored["outcome"]


@pytest.mark.asyncio
async def test_store_episode_tolerates_malformed_response_to_human_count():
    memory = _RecordingMemoryManager()
    agent = _make_minimal_agent(_SlowSteerAwareLLM())
    agent.memory_manager = memory
    agent._exec_ctx.metadata["response_to_human_count"] = "not-a-number"

    await agent._store_episode(
        task="Long research task",
        outcome="Completed the research.",
        tool_call_count=3,
        duration_seconds=12.0,
        success=True,
    )

    assert len(memory.episodes) == 1
    assert memory.episodes[0]["outcome"] == "Completed the research."


def test_effective_completion_task_ignores_prior_task_steering():
    agent = _make_minimal_agent(_SlowSteerAwareLLM())
    agent.steer("Prior task steering that should not leak.", source="test")
    agent._inject_live_steers(step=1)
    agent.context.mark_task_start()

    effective = agent._effective_task_for_completion("New independent task.")

    assert effective == "New independent task."


@pytest.mark.asyncio
async def test_steer_during_llm_call_discards_stale_response():
    llm = _SlowSteerAwareLLM()
    agent = _make_minimal_agent(llm)
    events = []

    async def _collect():
        async for event in agent.run_stream("Start with a short answer."):
            events.append(event)

    task = asyncio.create_task(_collect())
    await asyncio.wait_for(llm.first_call_started.wait(), timeout=2)

    agent.steer("Actually, make the answer about bananas.", source="test")
    llm.release_first_call.set()
    await asyncio.wait_for(task, timeout=5)

    assert [event["type"] for event in events].count("steer_applied") == 1
    assert events[-1]["type"] == "final_result"
    assert "fresh response" in events[-1]["content"]
    assert "stale response" not in events[-1]["content"]

    second_call_messages = llm.messages_seen[1]
    rendered_second_call = "\n".join(str(m.get("content", "")) for m in second_call_messages)
    assert "make the answer about bananas" in rendered_second_call


@pytest.mark.asyncio
async def test_runtime_schedule_request_does_not_replace_active_task():
    llm = _RuntimeScheduleLLM()
    agent = _make_runtime_schedule_agent(llm)
    events = []

    async def _collect():
        async for event in agent.run_stream(
            '[web task] Find Alan Turing on Wikipedia and report birth and death facts.'
        ):
            events.append(event)

    task = asyncio.create_task(_collect())
    await asyncio.wait_for(llm.first_call_started.wait(), timeout=2)

    agent.steer("tell me a joke in 2 minute", source="test")
    llm.release_first_call.set()
    await asyncio.wait_for(task, timeout=5)

    event_types = [event["type"] for event in events]
    assert event_types.count("steer_applied") == 1
    assert any(
        event.get("type") == "tool_result"
        and event.get("tool_name") == "create_schedule"
        for event in events
    )
    assert any(
        event == {
            "type": "human_response",
            "content": "I scheduled the joke and will keep working on Alan Turing.",
        }
        for event in events
    )
    assert events[-1]["type"] == "final_result"
    assert "Alan Turing" in events[-1]["content"]
    assert "1912" in events[-1]["content"]
    assert agent._schedule_created_this_run is False

    conversation_text = "\n".join(
        str(msg.content) for msg in agent.context.conversation_history
    )
    assert "Schedule created successfully from runtime human input" in conversation_text
    assert "Your task is now DONE" not in conversation_text


@pytest.mark.asyncio
async def test_cli_guidance_reaches_next_llm_request():
    from unittest.mock import Mock
    from copanion.cli.chat import ChatREPL, _parse_chat_args

    llm = _SlowSteerAwareLLM()
    agent = _make_minimal_agent(llm)
    repl = ChatREPL(_parse_chat_args([]))
    repl.agent = agent
    repl.renderer = Mock()
    repl._supports_live_steer_prompt = lambda: True
    reads = 0

    async def read(prompt):
        nonlocal reads
        reads += 1
        if reads == 1:
            await llm.first_call_started.wait()
            return "Please mention bananas."
        # The CLI has queued the first input before opening the next prompt.
        llm.release_first_call.set()
        await asyncio.Future()

    repl._read_prompt_input = read
    try:
        await asyncio.wait_for(repl._run_turn("Write a short response."), timeout=10)
        assert llm.calls >= 2
        assert any(
            m.get("role") == "user" and "Please mention bananas." in str(m.get("content"))
            for m in llm.messages_seen[1]
        )
        assert not agent._pending_steers
    finally:
        await repl._shutdown()
