"""Loop service protocols and compatibility adapters."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, AsyncGenerator, Dict, List, Mapping, Optional, Protocol

from copanion.core.completion.decision import CompletionDecision, CompletionStatus
from copanion.core.context import MessageRole
from copanion.core.runtime.guards import (
    AgentRuntimeGuards,
    DefaultRuntimeGuards,
    RuntimeGuards,
)
from copanion.core.runtime.lifecycle import (
    AgentRunLifecycle,
    DefaultRunLifecycle,
    RunLifecycle,
)
from copanion.core.runtime.output import (
    attach_renderable_artifacts_to_response,
    attest_final_response_artifacts,
    build_provider_failure_summary,
    sanitize_final_response,
)
from copanion.core.runtime.planning import public_plan
from copanion.core.runtime.profiles import (
    AgentProfile,
    allowed_tool_names_for_profile,
)
from copanion.utils.config import get_settings

logger = logging.getLogger(__name__)


class PromptService(Protocol):
    """Build the prompt material a loop strategy sends to the model.

    Strategies ask this service for the stable system prompt, provider-ready
    message list, and optional prompt frames used for cache/dynamic-context
    bookkeeping. Keeping this behind a protocol lets a future loop experiment
    with a different control flow without knowing how Copanion composes memory,
    skills, workspace hints, soul context, or cache frames.
    """

    def build_system_prompt(
        self,
        request: Any,
        state: Any,
        policy: Any = None,
        **kwargs: Any,
    ) -> str: ...

    def build_messages(self, request: Any, state: Any, policy: Any = None) -> List[Dict[str, Any]]: ...

    def build_prompt_frames(self, request: Any, state: Any, policy: Any = None) -> List[Any]: ...

    def refresh_context_frames(self, *, step: Optional[int] = None) -> None: ...


class ConversationService(Protocol):
    """Own conversation mutations on behalf of loop strategies.

    The loop should not know how ``Context`` stores messages or metadata. This
    service is the small boundary for adding user/assistant/tool turns and for
    deriving provider-ready conversation history when a non-Agent runtime wants
    to implement its own storage.
    """

    def add_user_turn(self, state: Any, content: Any, *, metadata: Optional[Dict[str, Any]] = None) -> None: ...

    def add_assistant_turn(
        self,
        state: Any,
        content: str,
        *,
        tool_calls: Optional[List[Any]] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None: ...

    def add_tool_result(self, state: Any, tool_event: Any) -> None: ...

    def llm_messages(self, state: Any) -> List[Dict[str, Any]]: ...

    def mark_task_start(self, state: Any) -> None: ...


@dataclass(frozen=True)
class SteeringInput:
    """Runtime user input delivered while an agent run is already active.

    Steering is intentionally typed separately from normal user turns. A loop
    can decide whether to inject it immediately, restart reasoning, or hold it
    until a safe checkpoint, while surfaces/channels keep a single envelope for
    live user messages, aborts, side requests, or schedule replies.
    """

    content: str
    source: str
    kind: str = "message"
    received_at: float = field(default_factory=time.time)
    priority: str = "normal"
    metadata: Mapping[str, Any] = field(default_factory=dict)


class SteeringService(Protocol):
    """Queue and render live steering updates for a loop strategy.

    Strategies call this at explicit checkpoints instead of directly peeking at
    ``Agent._pending_steers``. That keeps cancellation/live-input behavior
    reusable across CLI, WebSocket, channels, and future distributed runtimes.
    """

    def enqueue(self, item: SteeringInput) -> None: ...

    def drain(self, request: Any, state: Any, *, checkpoint: str) -> List[SteeringInput]: ...

    def should_restart_reasoning(self, items: List[SteeringInput], *, checkpoint: str) -> bool: ...

    def render_injection(self, items: List[SteeringInput], request: Any, state: Any) -> str: ...


class PlanningService(Protocol):
    """Expose plan state without coupling a loop to ``Agent`` internals.

    This service is intentionally small while planning is still Agent-backed.
    Future planners can make plan state observable to multiple strategies here.
    """

    def current_plan(self, request: Any, state: Any) -> Any: ...

    def render_prompt_fragment(self, request: Any, state: Any) -> Optional[str]: ...

    def classify_progress(self, request: Any, state: Any, update: Any) -> str: ...


class ToolPlanService(Protocol):
    """Optional planner for tool batches before they enter the tool runtime.

    The default implementation is a no-op. The seam exists so future strategies
    can inspect or reshape model-requested tool batches without owning tool
    execution itself.
    """

    def build_tool_plan(self, request: Any, state: Any, profile: Any = None) -> Any: ...


class ToolRuntime(Protocol):
    """Execute model-requested tool calls and yield canonical tool events.

    A loop strategy forwards tool calls here and re-yields whatever events the
    runtime produces. Tool availability, profile filtering, concurrency, result
    truncation, side-channel progress, and context mutation all belong below
    this boundary rather than in individual loop bodies.
    """

    def process_tool_calls(
        self,
        request: Any,
        state: Any,
        tool_calls: List[Dict[str, Any]],
    ) -> AsyncGenerator[Dict[str, Any], None]: ...


class ModelService(Protocol):
    """Model-call boundary used by loop strategies.

    ``call_with_tools`` is for normal reason/act steps. ``call_text`` is for
    final summaries or bounded loops that intentionally disallow tools. Provider
    retry policy, cache policy, thinking policy, multimodal degradation, and
    cost accounting should stay behind this service.
    """

    async def call_with_tools(
        self,
        request: Any,
        state: Any,
        *,
        system_prompt: str,
        messages: List[Dict[str, Any]],
    ) -> tuple[str, List[Dict[str, Any]]]: ...

    async def call_text(
        self,
        request: Any,
        state: Any,
        *,
        system_prompt: str,
        messages: List[Dict[str, Any]],
    ) -> str: ...


class OutputService(Protocol):
    """Prepare user-visible output and terminal summaries for a loop.

    Output policy is shared by all strategies so final answers, budget stops,
    provider failures, and artifact attachment stay consistent across surfaces.
    """

    def add_user_message(self, state: Any, content: Any) -> None: ...

    def add_assistant_message(self, state: Any, content: str) -> None: ...

    def prepare_final_response(self, text: str, *, state: Any = None) -> str: ...

    async def prepare_final_response_async(
        self,
        text: str,
        *,
        state: Any = None,
    ) -> str: ...

    def budget_hard_stop_response(
        self,
        *,
        best_response: Optional[str],
        budget_snapshot: Mapping[str, Any],
        state: Any = None,
    ) -> str: ...

    async def budget_hard_stop_response_async(
        self,
        *,
        best_response: Optional[str],
        budget_snapshot: Mapping[str, Any],
        state: Any = None,
    ) -> str: ...

    def provider_failure_summary(
        self,
        *,
        best_response: Optional[str],
        error_text: str,
        state: Any = None,
    ) -> str: ...

    def stop_summary_instruction(self, *, reason: str, timeout: float = 0.0) -> str: ...


class LoopControlService(Protocol):
    """Cross-cutting loop mechanics that are not model/tool behavior.

    Step counters, compaction, live steering injection, schedule-created hints,
    repetitive-action detection, and plan-update events are loop-control
    concerns. Keeping them here prevents new strategies from copying helper
    calls directly from ``Agent``.
    """

    def update_step(self, state: Any, step: int) -> None: ...

    def max_steps(self, request: Any, state: Any) -> int: ...

    def timeout_seconds(self, request: Any, state: Any) -> float: ...

    async def maybe_compact(self, request: Any, state: Any) -> None: ...

    def inject_live_steers(
        self, request: Any, state: Any, *, step: int
    ) -> Optional[Dict[str, Any]]: ...

    def after_tool_calls(
        self,
        request: Any,
        state: Any,
        tool_calls: List[Dict[str, Any]],
    ) -> None: ...

    def repetitive_action_hint(
        self,
        request: Any,
        state: Any,
        tool_calls: List[Dict[str, Any]],
    ) -> Optional[str]: ...

    def plan_update_event(self, request: Any, state: Any) -> Optional[Dict[str, Any]]: ...


class RunFactory(Protocol):
    """Create child runtimes such as subagents or scheduler agents.

    Loops and tools can ask for children through this seam without importing or
    constructing concrete ``Agent`` instances directly.
    """

    async def create_child_runtime(self, **kwargs: Any) -> Any: ...


class WorkflowRuntime(Protocol):
    """Workflow/state-machine implementation consumed by ``FixedWorkflowLoop``.

    The loop remains generic; workflow-specific validation, step definitions,
    stop logic, and final assembly live in this injected runtime.
    """

    def validate_requirements(self, request: Any, state: Any, services: Any) -> List[str]: ...

    def get_steps(self, request: Any, state: Any) -> List[Any]: ...

    async def run_step(self, request: Any, state: Any, step: Any, services: Any) -> Any: ...

    async def finalize(self, request: Any, state: Any, outputs: List[str], services: Any) -> str: ...


class CompletionService(Protocol):
    """Completion/reflection boundary used by ReAct-like loops.

    The loop only asks whether a candidate answer is acceptable, what guidance
    should be injected for continuation, and how to compare/recover drafts. The
    expensive reflection machinery, deterministic contract checks, skill
    validators, and memory retrieval stay behind this interface.
    """

    def effective_task(self, request: Any, state: Any) -> str: ...

    async def evaluate_completion(
        self,
        request: Any,
        state: Any,
        *,
        response: str,
        step: int,
        reflection_count: int,
        tool_call_count: int,
    ) -> Any: ...

    def can_continue_after_reflection(self, request: Any, state: Any, *, step: int) -> bool: ...

    def is_plan_rejection(self, feedback: Optional[str]) -> bool: ...

    def record_rejection(self, request: Any, state: Any, *, response: str, next_action: Optional[str]) -> Optional[str]: ...

    def contract_failure_reason(self, request: Any, state: Any, *, task: Optional[str] = None) -> Optional[str]: ...

    def should_stop_after_contract_failure(
        self,
        request: Any,
        state: Any,
        *,
        step: int,
        blocked_message: Optional[str],
    ) -> bool: ...

    async def judge_better_response(
        self,
        request: Any,
        state: Any,
        *,
        task: str,
        response_a: str,
        response_b: str,
    ) -> str: ...

    async def retrieve_memory_for_continuation(
        self,
        request: Any,
        state: Any,
        *,
        next_action: str,
        response: str,
    ) -> str: ...

    def clear_contract_block_if_reflection_accepted(self, request: Any, state: Any) -> None: ...

    def should_count_reflection(self, next_action: Optional[str]) -> bool: ...

    async def build_continuation_guidance(
        self,
        request: Any,
        state: Any,
        *,
        next_action: Optional[str],
        response: str,
    ) -> str: ...

    def build_contract_repair_guidance(
        self,
        request: Any,
        state: Any,
        *,
        contract_failure: str,
    ) -> str: ...


class DefaultConversationService:
    """Conversation adapter over the existing ``Context`` invariants.

    This is the default implementation for tests and Agent-compatible loops. It
    preserves the current message roles/metadata shape while letting strategies
    talk in terms of user/assistant/tool turns instead of direct ``Context``
    mutations.
    """

    def add_user_turn(
        self, state: Any, content: Any, *, metadata: Optional[Dict[str, Any]] = None
    ) -> None:
        state.context.add_message(MessageRole.USER, content, metadata=metadata or {})

    def add_assistant_turn(
        self,
        state: Any,
        content: str,
        *,
        tool_calls: Optional[List[Any]] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        meta = dict(metadata or {})
        if tool_calls is not None:
            meta["tool_calls"] = tool_calls
        state.context.add_message(MessageRole.ASSISTANT, content, metadata=meta)

    def add_tool_result(self, state: Any, tool_event: Any) -> None:
        content = getattr(tool_event, "content", None)
        if content is None and isinstance(tool_event, Mapping):
            content = tool_event.get("content") or tool_event.get("output") or ""
        state.context.add_message(MessageRole.TOOL, content or "", metadata={"tool_event": tool_event})

    def llm_messages(self, state: Any) -> List[Dict[str, Any]]:
        # The Agent compatibility path still owns provider serialization.
        composer = state.metadata.get("prompt_composer")
        prepare = getattr(composer, "prepare_llm_messages", None)
        if callable(prepare):
            return prepare()
        return [
            {"role": msg.role.value, "content": msg.content}
            for msg in state.context.conversation_history
        ]

    def mark_task_start(self, state: Any) -> None:
        state.context.mark_task_start()


class DefaultSteeringService:
    """Simple in-memory steering queue for tests and non-Agent runtimes.

    It gives strategy tests a real queue implementation without requiring the
    full ``Agent.steer`` machinery.
    """

    def __init__(self) -> None:
        self._queue: List[SteeringInput] = []

    def enqueue(self, item: SteeringInput) -> None:
        self._queue.append(item)

    def drain(self, request: Any, state: Any, *, checkpoint: str) -> List[SteeringInput]:
        items = list(self._queue)
        self._queue.clear()
        return items

    def should_restart_reasoning(self, items: List[SteeringInput], *, checkpoint: str) -> bool:
        return bool(items)

    def render_injection(self, items: List[SteeringInput], request: Any, state: Any) -> str:
        return "\n".join(item.content for item in items)


class AgentSteeringService(DefaultSteeringService):
    """Compatibility adapter over ``Agent.steer`` / ``_pending_steers``.

    The current Agent already owns live steering state. This adapter translates
    that state into ``SteeringInput`` objects so loop strategies can consume it
    through the same service shape future non-Agent runtimes will implement.
    """

    def __init__(self, agent: Any) -> None:
        super().__init__()
        self.agent = agent

    def enqueue(self, item: SteeringInput) -> None:
        steer = getattr(self.agent, "steer", None)
        if callable(steer):
            steer(item.content, source=item.source, metadata=dict(item.metadata))
        else:
            super().enqueue(item)

    def drain(self, request: Any, state: Any, *, checkpoint: str) -> List[SteeringInput]:
        pending = list(getattr(self.agent, "_pending_steers", []) or [])
        if not pending:
            return super().drain(request, state, checkpoint=checkpoint)
        setattr(self.agent, "_pending_steers", [])
        items: List[SteeringInput] = []
        for entry in pending:
            if isinstance(entry, SteeringInput):
                items.append(entry)
            elif isinstance(entry, Mapping):
                items.append(
                    SteeringInput(
                        content=str(entry.get("content") or entry.get("message") or ""),
                        source=str(entry.get("source") or "user"),
                        kind=str(entry.get("kind") or "message"),
                        metadata=dict(entry.get("metadata") or {}),
                    )
                )
            else:
                items.append(SteeringInput(content=str(entry), source="user"))
        return items


class DefaultPlanningService:
    """No-op planning service used when no durable/live plan is installed.

    It satisfies the service bundle for strategies that do not inspect plans.
    """

    def current_plan(self, request: Any, state: Any) -> Any:
        return getattr(getattr(state, "context", None), "current_plan", None)

    def render_prompt_fragment(self, request: Any, state: Any) -> Optional[str]:
        return None

    def classify_progress(self, request: Any, state: Any, update: Any) -> str:
        return "unknown"


class DefaultToolPlanService:
    """No-op tool-plan service; tool calls pass directly to ``ToolRuntime``.

    This keeps the service bundle complete while preserving existing behavior.
    """

    def build_tool_plan(self, request: Any, state: Any, profile: Any = None) -> Any:
        return None


class AgentToolRuntime:
    """Compatibility adapter over the current Agent-bound ``ToolRunner``.

    It applies profile tool filtering before delegating to ``Agent``'s
    production tool runner. That preserves the existing tool execution behavior
    while giving companion/workflow profiles a policy hook to narrow available
    tools without forking the loop or tool registry.
    """

    def __init__(
        self,
        agent: Any,
        *,
        allowed_tool_names: Optional[set[str]] = None,
    ) -> None:
        self.agent = agent
        self.allowed_tool_names = allowed_tool_names

    async def process_tool_calls(
        self,
        request: Any,
        state: Any,
        tool_calls: List[Dict[str, Any]],
    ) -> AsyncGenerator[Dict[str, Any], None]:
        if state.execution.metadata.get("_soft_time_closure"):
            allowed_in_closure: List[Dict[str, Any]] = []
            block_reason = getattr(
                self.agent,
                "_soft_time_closure_tool_block",
                None,
            )
            for call in tool_calls:
                name = str(call.get("name") or "")
                tool_input = call.get("input") or {}
                if isinstance(tool_input, str):
                    try:
                        tool_input = json.loads(tool_input)
                    except json.JSONDecodeError:
                        tool_input = {}
                if not isinstance(tool_input, Mapping):
                    tool_input = {}
                reason = (
                    block_reason(name, tool_input)
                    if callable(block_reason)
                    else None
                )
                if not reason:
                    allowed_in_closure.append(call)
                    continue
                message = (
                    f"Tool '{name}' is unavailable during soft time closure; "
                    "continue only required repair, validation, export, review, "
                    f"or workflow-state work ({reason})."
                )
                try:
                    state.context.add_message(
                        MessageRole.TOOL,
                        message,
                        metadata={
                            "tool_name": name,
                            "tool_call_id": call.get("id"),
                            "error": True,
                            "closure_blocked": True,
                        },
                    )
                except Exception:
                    pass
                yield {
                    "type": "tool_error",
                    "tool_name": name,
                    "output": message,
                    "success": False,
                    "closure_blocked": True,
                }
            tool_calls = allowed_in_closure
            if not tool_calls:
                return

        if self.allowed_tool_names is not None:
            allowed: List[Dict[str, Any]] = []
            for call in tool_calls:
                name = str(call.get("name") or "")
                if name in self.allowed_tool_names:
                    allowed.append(call)
                    continue
                message = (
                    f"Tool '{name}' is not available in profile "
                    f"'{getattr(request, 'profile_name', '')}'."
                )
                try:
                    state.context.add_message(
                        MessageRole.TOOL,
                        message,
                        metadata={
                            "tool_name": name,
                            "tool_call_id": call.get("id"),
                            "error": True,
                            "profile_blocked": True,
                        },
                    )
                except Exception:
                    pass
                yield {
                    "type": "tool_error",
                    "tool_name": name,
                    "output": message,
                    "success": False,
                    "profile_blocked": True,
                }
            tool_calls = allowed
            if not tool_calls:
                return

        make_runner = getattr(self.agent, "_make_tool_runner", None)
        if callable(make_runner):
            runner = make_runner()
            async for event in runner.process(tool_calls):
                yield event
            return

        raise RuntimeError("No tool runtime is available for this agent")


class AgentModelService:
    """Model adapter that centralizes how loops invoke the backbone.

    Tool-capable calls must route through ``Agent._call_llm`` or the extracted
    ``AgentBackboneModelRuntime`` so provider retries, tool schemas, image
    degradation, cache/thinking policy, and budget accounting remain identical
    across loop strategies. Text-only calls are available for summary/final
    passes that intentionally do not expose tools.
    """

    def __init__(self, agent: Any) -> None:
        self.agent = agent

    async def call_with_tools(
        self,
        request: Any,
        state: Any,
        *,
        system_prompt: str,
        messages: List[Dict[str, Any]],
    ) -> tuple[str, List[Dict[str, Any]]]:
        call_llm = getattr(self.agent, "_call_llm", None)
        if callable(call_llm):
            response_text, tool_calls = await call_llm(system_prompt, messages)
            return str(response_text or ""), (
                tool_calls if tool_calls is not None else []
            )

        runtime = getattr(self.agent, "_model_runtime", None)
        call_with_tools = getattr(runtime, "call_with_tools", None)
        if callable(call_with_tools):
            response_text, tool_calls = await call_with_tools(system_prompt, messages)
            return str(response_text or ""), (
                tool_calls if tool_calls is not None else []
            )

        raise RuntimeError(
            "AgentModelService.call_with_tools requires an agent _call_llm "
            "adapter or _model_runtime.call_with_tools so provider policies, "
            "tool schemas, retries, image degradation, and cost accounting "
            "stay centralized."
        )

    async def call_text(
        self,
        request: Any,
        state: Any,
        *,
        system_prompt: str,
        messages: List[Dict[str, Any]],
    ) -> str:
        model = getattr(self.agent, "llm_client", None)
        if model is None or not hasattr(model, "call"):
            raise RuntimeError(
                "AgentModelService.call_text requires an llm_client.call adapter"
            )
        response = await model.call(
            system_prompt=system_prompt,
            messages=messages,
            tools=None,
            temperature=getattr(self.agent, "temperature", None),
        )
        account_cost = getattr(self.agent, "_account_llm_cost", None)
        if callable(account_cost):
            account_cost(response)
        return str((response or {}).get("content") or "")


class AgentOutputService:
    """Response/message adapter over current Agent formatting helpers.

    Final-response sanitation, provider-failure summaries, budget-stop text,
    and auto-appended renderable artifacts all belong here. Loops should emit
    terminal content and let this service decide how to make it user-visible.
    """

    def __init__(self, agent: Any) -> None:
        self.agent = agent

    def add_user_message(self, state: Any, content: Any) -> None:
        state.context.add_message(MessageRole.USER, content)

    def add_assistant_message(self, state: Any, content: str) -> None:
        state.context.add_message(MessageRole.ASSISTANT, content)

    def prepare_final_response(self, text: str, *, state: Any = None) -> str:
        result = sanitize_final_response(text)
        context = getattr(state, "context", None) or self.agent.context
        result = attach_renderable_artifacts_to_response(
            context=context,
            response_text=result,
            settings_getter=get_settings,
        )
        result, manifest = attest_final_response_artifacts(
            context=context,
            response_text=result,
        )
        if state is not None and manifest is not None:
            state.metadata["final_artifact_manifest"] = manifest
        elif state is not None:
            state.metadata.pop("final_artifact_manifest", None)
        return result

    async def prepare_final_response_async(
        self,
        text: str,
        *,
        state: Any = None,
    ) -> str:
        result = sanitize_final_response(text)
        context = getattr(state, "context", None) or self.agent.context
        result = attach_renderable_artifacts_to_response(
            context=context,
            response_text=result,
            settings_getter=get_settings,
        )
        result, manifest = await asyncio.to_thread(
            attest_final_response_artifacts,
            context=context,
            response_text=result,
        )
        if state is not None and manifest is not None:
            state.metadata["final_artifact_manifest"] = manifest
        elif state is not None:
            state.metadata.pop("final_artifact_manifest", None)
        return result

    def budget_hard_stop_response(
        self,
        *,
        best_response: Optional[str],
        budget_snapshot: Mapping[str, Any],
        state: Any = None,
    ) -> str:
        if best_response:
            return self.prepare_final_response(best_response, state=state)
        ceiling = float(budget_snapshot.get("ceiling", 0) or 0)
        spent = float(budget_snapshot.get("spent", 0) or 0)
        return self.prepare_final_response(
            f"Task stopped: cost budget of ${ceiling:.2f} reached "
            f"(spent ${spent:.2f}).",
            state=state,
        )

    async def budget_hard_stop_response_async(
        self,
        *,
        best_response: Optional[str],
        budget_snapshot: Mapping[str, Any],
        state: Any = None,
    ) -> str:
        if best_response:
            text = best_response
        else:
            ceiling = float(budget_snapshot.get("ceiling", 0) or 0)
            spent = float(budget_snapshot.get("spent", 0) or 0)
            text = (
                f"Task stopped: cost budget of ${ceiling:.2f} reached "
                f"(spent ${spent:.2f})."
            )
        return await self.prepare_final_response_async(text, state=state)

    def provider_failure_summary(
        self,
        *,
        best_response: Optional[str],
        error_text: str,
        state: Any = None,
    ) -> str:
        context = getattr(state, "context", None) or self.agent.context
        return build_provider_failure_summary(
            context=context,
            best_response=best_response,
            error_text=error_text,
            build_execution_summary=getattr(
                self.agent,
                "_build_execution_summary",
                None,
            ),
        )

    def stop_summary_instruction(self, *, reason: str, timeout: float = 0.0) -> str:
        if reason == "budget":
            return (
                "[[AGENT_HINT: System]] The task cost budget has been reached. "
                "Provide your final answer NOW based on everything gathered so far. "
                "Summarize your findings completely, and note clearly that the result "
                "is budget-limited and may be partial."
            )
        if reason == "timeout":
            return (
                f"[[AGENT_HINT: System]] Execution timeout ({timeout}s) reached. "
                "Please provide your final answer NOW based on all the information "
                "you have gathered so far. Summarize your findings completely, even if partial."
            )
        if reason == "max_steps":
            return (
                "[[AGENT_HINT: System]] Maximum steps reached. Please provide your "
                "final answer NOW based on all the information you have gathered. "
                "Summarize your findings completely."
            )
        return (
            f"[[AGENT_HINT: System]] Runtime guard stopped the task ({reason}). "
            "Provide your final answer NOW based on all information gathered so far. "
            "Summarize your findings completely, even if partial."
        )


class AgentLoopControlService:
    """Loop-control adapter for cross-cutting run mechanics.

    This keeps the ReAct body and smaller proof loops from hard-coding Agent
    helper calls for compaction, live steering, step limits, schedule hints, and
    plan updates. It is the right place to migrate more loop-wide mechanics out
    of ``Agent`` while preserving behavior.
    """

    def __init__(self, agent: Any) -> None:
        self.agent = agent
        self._last_plan_payload: Optional[Dict[str, Any]] = None

    def update_step(self, state: Any, step: int) -> None:
        state.current_step = step
        state.context.update_state(current_step=step)

    def max_steps(self, request: Any, state: Any) -> int:
        profile = getattr(request, "metadata", {}).get("profile")
        profile_max = getattr(profile, "max_steps", None)
        configured = int(getattr(self.agent, "max_steps", 0) or 0)
        if profile_max is None:
            return configured
        try:
            profile_limit = int(profile_max)
        except (TypeError, ValueError):
            return configured
        if configured <= 0:
            return profile_limit
        return min(configured, profile_limit)

    def timeout_seconds(self, request: Any, state: Any) -> float:
        return float(getattr(self.agent, "timeout", 0) or 0)

    async def maybe_compact(self, request: Any, state: Any) -> None:
        maybe_compact = getattr(self.agent, "_maybe_compact", None)
        if callable(maybe_compact):
            await maybe_compact()

    def inject_live_steers(
        self, request: Any, state: Any, *, step: int
    ) -> Optional[Dict[str, Any]]:
        inject = getattr(self.agent, "_inject_live_steers", None)
        if callable(inject):
            return inject(step=step)
        return None

    def after_tool_calls(
        self,
        request: Any,
        state: Any,
        tool_calls: List[Dict[str, Any]],
    ) -> None:
        if not any(call.get("name") == "create_schedule" for call in tool_calls):
            return
        has_runtime_input = getattr(self.agent, "_has_runtime_human_input_this_run", None)
        if callable(has_runtime_input) and has_runtime_input():
            state.context.add_message(
                MessageRole.USER,
                "[[AGENT_HINT: System]] Schedule created successfully from "
                "runtime human input. Do NOT execute the scheduled work now. "
                "Use response_to_human if you need to acknowledge it, then "
                "continue the primary objective unless the user explicitly "
                "asked to replace or stop it.",
            )
            return
        setattr(self.agent, "_schedule_created_this_run", True)
        state.context.add_message(
            MessageRole.USER,
            "[[AGENT_HINT: System]] Schedule created successfully. Your task is now DONE. "
            "Respond to the user confirming the schedule  - do NOT execute "
            "the scheduled work now. The scheduler will handle it at the scheduled time.",
        )

    def repetitive_action_hint(
        self,
        request: Any,
        state: Any,
        tool_calls: List[Dict[str, Any]],
    ) -> Optional[str]:
        detect = getattr(self.agent, "_detect_repetitive_actions", None)
        if callable(detect):
            return detect(tool_calls)
        return None

    def plan_update_event(self, request: Any, state: Any) -> Optional[Dict[str, Any]]:
        plan = getattr(self.agent, "_current_plan", None)
        if not plan:
            return None
        public_projection = public_plan(plan)
        if public_projection == self._last_plan_payload:
            return None
        payload = plan.to_dict()
        # A follow-up request continues the plan an earlier one left in the
        # workspace. The model needs all of it; whoever watches this run sees
        # only what is left for it to do, and only once it takes the plan up.
        before = getattr(self.agent, "_plan_before_run", None)
        if before is not None:
            plan_then, finished_then = before
            if public_projection == plan_then:
                return None
            payload["steps"] = [
                step for step in payload["steps"]
                if step["status"] not in ("done", "skipped")
                or (step["id"], step["description"]) not in finished_then
            ]
            if not payload["steps"] and self._last_plan_payload is None:
                return None
        self._last_plan_payload = public_projection
        return {"type": "plan_update", "plan": payload}


class AgentCompletionService:
    """Compatibility adapter over the current completion controller/helpers.

    ReAct-like loops use this service to decide whether a no-tool response can
    be accepted, whether reflection should force another action, and how to
    construct continuation guidance. It deliberately shields loop strategies
    from the details of skill validators, artifact audits, memory hints, and
    anti-regression response comparison.
    """

    def __init__(self, agent: Any) -> None:
        self.agent = agent
        self.controller = getattr(agent, "_completion_controller", None)

    @staticmethod
    def _in_finishing_window(time_awareness: Any) -> bool:
        check = getattr(time_awareness, "in_finalization_window", None)
        if not callable(check):
            return False
        try:
            return bool(check())
        except Exception:
            logger.debug(
                "Time-awareness finalization-window check failed",
                exc_info=True,
            )
            return False

    def effective_task(self, request: Any, state: Any) -> str:
        return self.agent._effective_task_for_completion(request.task)

    async def evaluate_completion(
        self,
        request: Any,
        state: Any,
        *,
        response: str,
        step: int,
        reflection_count: int,
        tool_call_count: int,
    ) -> Any:
        effective_task = self.effective_task(request, state)
        if state.execution.metadata.get("_soft_time_closure"):
            if not str(response or "").strip():
                return CompletionDecision(
                    status=CompletionStatus.CONTINUE_WITH_FEEDBACK,
                    feedback=(
                        "[PLAN] SOFT TIME CLOSURE: provide a non-empty final "
                        "response after deterministic completion checks pass."
                    ),
                    reason="soft_time_closure_empty_response",
                    source="soft_time_closure",
                )
            blocker = self.contract_failure_reason(
                request,
                state,
                task=effective_task,
            )
            if blocker:
                return CompletionDecision(
                    status=CompletionStatus.CONTINUE_WITH_FEEDBACK,
                    feedback=(
                        '[PLAN] SOFT TIME CLOSURE: Stop broad exploration or '
                        "expansion of experiments. Re-read the user's request "
                        'and shift the focus to completing the task. If the '
                        'user requests a paper, complete writing, revision, '
                        'review, and final delivery promptly while '
                        'maintaining the established paper quality standards. '
                        'Do not compromise writing quality due to time '
                        'pressure. '
                        f"Current blocker: {blocker}"
                    ),
                    reason="soft_time_closure_incomplete",
                    source="soft_time_closure",
                )
            return CompletionDecision(
                status=CompletionStatus.PASS,
                reason="soft_time_closure_contract_ready",
                confidence=1.0,
                source="soft_time_closure",
            )
        runtime = getattr(self.agent, "_completion_runtime", None)
        reflection_allowance = None
        if runtime is not None:
            completion_facts = runtime.runtime_facts(task=effective_task)
            reflection_context = runtime.build_context(
                task=effective_task,
                response=response,
            )
            reflection_allowance = runtime.reflection_allowance()
        else:
            completion_facts = self.agent._completion_runtime_facts(task=effective_task)
            reflection_context = self.agent._build_completion_context(
                task=effective_task,
                response=response,
            )
        return await self.agent._completion_controller.evaluate_completion(
            task=effective_task,
            response=response,
            step=step,
            reflection_count=reflection_count,
            tool_call_count=tool_call_count,
            reflection_context=reflection_context,
            max_reflections=reflection_allowance,
            **completion_facts,
        )

    def can_continue_after_reflection(self, request: Any, state: Any, *, step: int) -> bool:
        if state.execution.metadata.get("_soft_time_closure"):
            max_steps = int(getattr(self.agent, "max_steps", 0) or 0)
            return max_steps <= 0 or step < max_steps
        return self.agent._budget_policy.can_continue_after_reflection(step=step)

    def is_plan_rejection(self, feedback: Optional[str]) -> bool:
        return bool(feedback and feedback.startswith("[PLAN]"))

    def should_count_reflection(self, next_action: Optional[str]) -> bool:
        return not self.is_plan_rejection(next_action)

    def record_rejection(
        self,
        request: Any,
        state: Any,
        *,
        response: str,
        next_action: Optional[str],
    ) -> Optional[str]:
        if state.execution.metadata.get("_soft_time_closure"):
            return None
        runtime = getattr(self.agent, "_completion_runtime", None)
        if runtime is not None:
            return runtime.record_rejection(
                task=self.effective_task(request, state),
                response=response,
                next_action=next_action,
            )
        return self.agent._record_completion_rejection(
            response=response,
            next_action=next_action,
        )

    def contract_failure_reason(
        self,
        request: Any,
        state: Any,
        *,
        task: Optional[str] = None,
    ) -> Optional[str]:
        runtime = getattr(self.agent, "_completion_runtime", None)
        if runtime is not None:
            return runtime.contract_failure_reason(task or request.task)
        return self.agent._completion_contract_failure_reason(task or request.task)

    async def resolve_terminal_contract(
        self,
        request: Any,
        state: Any,
    ) -> Optional[str]:
        """Resolve terminal side effects and their authoritative check."""

        attempt = state.metadata.get("terminal_contract_attempt")
        if isinstance(attempt, dict):
            issue = attempt.get("issue")
            return str(issue) if issue else None

        attempt = {"issue": "terminal contract preparation was interrupted"}
        state.metadata["terminal_contract_attempt"] = attempt

        def finish(issue: Optional[str]) -> Optional[str]:
            attempt["issue"] = issue
            return issue

        async def run_blocking(operation: Any) -> Any:
            worker = asyncio.create_task(asyncio.to_thread(operation))
            try:
                return await asyncio.shield(worker)
            except asyncio.CancelledError as cancellation:
                while not worker.done():
                    try:
                        await asyncio.shield(worker)
                    except asyncio.CancelledError:
                        continue
                    except Exception:
                        logger.exception(
                            "Terminal contract operation failed during cancellation"
                        )
                        break
                if worker.done() and not worker.cancelled():
                    try:
                        worker.result()
                    except Exception:
                        logger.exception(
                            "Terminal contract operation failed during cancellation"
                        )
                raise cancellation

        flush_usage = getattr(self.agent, "_flush_pending_usage_receipts", None)
        if callable(flush_usage):
            try:
                if await run_blocking(flush_usage) is False:
                    logger.warning("Model usage remains pending; continuing terminal checks")
            except Exception:
                logger.exception("Model usage flush failed; continuing terminal checks")

        executor = getattr(self.agent, "skill_executor", None)
        reconcile = getattr(executor, "reconcile_successful_final_stage", None)
        if callable(reconcile):
            try:
                if await run_blocking(reconcile) is False:
                    return finish("final workflow-stage reconciliation failed")
            except Exception:
                logger.exception(
                    "Failed to reconcile successful final workflow stage"
                )
                return finish("final workflow-stage reconciliation raised")

        terminal_hook = getattr(executor, "run_terminal_hook", None)
        has_terminal_hook = getattr(executor, "has_terminal_hook", None)
        try:
            terminal_hook_declared = (
                bool(has_terminal_hook())
                if callable(has_terminal_hook)
                else callable(terminal_hook)
            )
        except Exception:
            logger.exception("Failed to resolve the terminal hook declaration")
            return finish("terminal hook declaration check raised unexpectedly")
        if not terminal_hook_declared:
            try:
                return finish(self.contract_failure_reason(request, state))
            except Exception:
                logger.exception("Failed to check the terminal completion contract")
                return finish("terminal completion contract check raised unexpectedly")
        try:
            issue = await run_blocking(terminal_hook)
        except Exception:
            logger.exception("Failed to prepare terminal completion contract")
            return finish("terminal skill hook raised unexpectedly")
        if issue:
            return finish(str(issue))
        return finish(None)

    def should_stop_after_contract_failure(
        self,
        request: Any,
        state: Any,
        *,
        step: int,
        blocked_message: Optional[str],
    ) -> bool:
        if state.execution.metadata.get("_soft_time_closure"):
            max_steps = int(getattr(self.agent, "max_steps", 0) or 0)
            return max_steps > 0 and step >= max_steps
        max_steps = int(getattr(self.agent, "max_steps", 0) or 0)
        return bool(blocked_message) or (max_steps > 0 and step >= max_steps - 5)

    async def judge_better_response(
        self,
        request: Any,
        state: Any,
        *,
        task: str,
        response_a: str,
        response_b: str,
    ) -> str:
        runtime = getattr(self.agent, "_completion_runtime", None)
        if runtime is not None:
            return await runtime.judge_better_response(
                task,
                response_a,
                response_b,
            )
        return await self.agent._judge_better_response(task, response_a, response_b)

    async def retrieve_memory_for_continuation(
        self,
        request: Any,
        state: Any,
        *,
        next_action: str,
        response: str,
    ) -> str:
        runtime = getattr(self.agent, "_completion_runtime", None)
        if runtime is not None:
            return await runtime.retrieve_memory_for_continuation(
                next_action=next_action,
                task=request.task,
                agent_response=response,
            )
        return await self.agent._retrieve_memory_for_continuation(
            next_action=next_action,
            task=request.task,
            agent_response=response,
        )

    def clear_contract_block_if_reflection_accepted(self, request: Any, state: Any) -> None:
        try:
            self.agent.skill_executor.clear_completion_contract_block(
                reason="final completion judge accepted"
            )
        except Exception:
            pass

    async def build_continuation_guidance(
        self,
        request: Any,
        state: Any,
        *,
        next_action: Optional[str],
        response: str,
    ) -> str:
        plan = getattr(self.agent, "_current_plan", None)
        has_open_plan = plan is not None and plan.has_incomplete_steps()
        if (next_action and next_action.startswith("[PLAN]")) or has_open_plan:
            return (
                "[[AGENT_HINT: System]] Required workflow work is still unfinished. "
                "The soft time budget is a planning target, not permission to stop "
                "or submit an incomplete handoff. Use tools to execute the next "
                "required stage and resolve the blocker below. Prioritize the "
                "smallest scientifically valid scope, but do not skip required "
                "evidence, fabricate results, or mark unfinished stages complete. "
                "Avoid optional exploration; continue necessary experiments, "
                "validation and paper delivery within the enforced hard limits. "
                "Do not repeat a text-only final response.\n"
                f"Current blocker:\n{next_action or 'Complete the unfinished plan.'}\n"
            )
        time_awareness = getattr(state.execution, "time_awareness", None)
        snapshot = time_awareness.snapshot() if time_awareness is not None else None
        if snapshot is not None and snapshot.remaining_seconds <= 0:
            unresolved = next_action or "Completion checks remain unresolved."
            return (
                "[[AGENT_HINT: Soft Time Closure]] The expected wall-clock "
                'budget is exhausted. Stop broad exploration or expansion of '
                "experiments. Re-read the user's request and shift the focus "
                'to completing the task. If the user requests a paper, '
                'complete writing, revision, review, and final delivery '
                'promptly while maintaining the established paper quality '
                'standards. Do not compromise writing quality due to time '
                'pressure. '
                "Do not submit another partial final response while required "
                "steps remain. Use tools to complete only the shortest necessary "
                "repair, validation, export, review, and workflow-update path; "
                "then finish immediately when deterministic terminal checks pass.\n"
                f"Current deterministic blocker:\n{unresolved}\n"
            )
        if self._in_finishing_window(time_awareness):
            unresolved = next_action or "Completion checks remain unresolved."
            return (
                "[[AGENT_HINT: System]] The task is in its protected finishing "
                'window. Stop broad exploration or expansion of experiments. '
                "Re-read the user's request and shift the focus to completing "
                'the task. If the user requests a paper, complete writing, '
                'revision, review, and final delivery promptly while '
                'maintaining the established paper quality standards. Do not '
                'compromise writing quality due to time pressure. Preserve '
                'resumable artifacts and report unresolved requirements '
                'accurately. Do not invent evidence.'
                f"Current unresolved guidance:\n{unresolved}\n"
            )
        if next_action and not next_action.startswith("[PLAN]"):
            guidance = (
                "[[AGENT_HINT: System]] Self-reflection found the task is not yet complete.\n"
                f"Concrete next steps:\n{next_action}\n\n"
                "Use tool calls to execute these steps. "
                "Do NOT output a text-only response  - make concrete progress with tools. "
                "Partial results based on real data are acceptable.\n"
            )
        elif next_action:
            guidance = (
                f"[[AGENT_HINT: System]] {next_action}\n\n"
                "Use tool calls (write_file, read_file, execute_command, "
                "academic_search) to fix the issue above. "
                "Do NOT output a text-only response  - make concrete "
                "progress with tools.\n"
            )
        else:
            guidance = (
                "[[AGENT_HINT: System]] Based on self-reflection, the task needs more work. "
                "Continue working on the task by calling the appropriate tools. "
                "Do NOT output a text-only response  - use tool calls to make progress. "
                "Partial results based on real data are acceptable.\n"
            )
        exp_hints = await self.retrieve_memory_for_continuation(
            request,
            state,
            next_action=next_action or "",
            response=response,
        )
        if exp_hints:
            guidance += exp_hints
        return guidance

    def build_contract_repair_guidance(
        self,
        request: Any,
        state: Any,
        *,
        contract_failure: str,
    ) -> str:
        time_awareness = getattr(state.execution, "time_awareness", None)
        snapshot = time_awareness.snapshot() if time_awareness is not None else None
        if snapshot is not None and snapshot.remaining_seconds <= 0:
            return (
                "[[AGENT_HINT: Soft Time Closure]] The expected wall-clock "
                "budget is exhausted. Do not start new exploration or a broad "
                "artifact-repair cycle. Continue only the shortest necessary "
                "repair and validation path for this deterministic blocker, "
                "update the workflow state, and finish immediately after it "
                f"passes:\n{contract_failure}\n"
            )
        if self._in_finishing_window(time_awareness):
            return (
                "[[AGENT_HINT: System]] The task is in its protected finishing "
                "window. Do not enter another broad artifact-repair loop. "
                "Preserve the current verified checkpoint and prioritize the "
                "required deliverable, canonical export paths, and only the "
                "small essential checks that fit. If this exact failure cannot "
                "be repaired within the finishing window, report it truthfully "
                "as unresolved instead of delaying finalization:\n"
                f"{contract_failure}\n"
            )
        return (
            "[[AGENT_HINT: System]] The final answer cannot be accepted yet "
            "because deterministic completion checks still fail.\n"
            f"Concrete next steps:\n{contract_failure}\n\n"
            "Use tool calls to repair and revalidate the exact returned artifacts. "
            "Do NOT output another text-only final answer until these checks pass.\n"
        )


class AgentRunFactory:
    """Compatibility run factory for subagents and scheduled executions.

    ``spawn_subagent`` and the scheduler need fresh Agent-like runtimes with
    shared providers but isolated execution state. Keeping that construction
    behind a service lets future runtimes supply child agents without importing
    concrete Agent/bootstrap code into loop strategies.
    """

    def __init__(self, agent: Any) -> None:
        self.agent = agent

    async def create_child_runtime(self, **kwargs: Any) -> Any:
        kind = str(kwargs.get("kind") or "subagent")
        if kind == "subagent":
            config = kwargs["config"]
            parent_exec_ctx = kwargs.get("parent_exec_ctx") or self.agent._exec_ctx
            return self.agent.clone_for_subagent(config, parent_exec_ctx)
        if kind == "scheduler":
            timeout = int(kwargs.get("timeout") or getattr(self.agent, "timeout", 0) or 0)
            return self._create_scheduler_agent(timeout=timeout)
        raise ValueError(f"Unknown child runtime kind: {kind}")

    def _create_scheduler_agent(self, *, timeout: int) -> Any:
        from copanion.core.agent import Agent
        from copanion.skills.executor import SkillExecutor

        main_executor = getattr(self.agent, "skill_executor", None)
        fresh_executor = SkillExecutor(
            agent=None,
            registry=main_executor.registry if main_executor else None,
        )
        exec_agent = Agent(
            llm_client=self.agent.llm_client,
            tools=list(self.agent.tools.values()),
            max_steps=self.agent.max_steps,
            timeout=timeout,
            temperature=self.agent.temperature,
            debug=self.agent.debug,
            memory_manager=self.agent.memory_manager,
            log_dir=self.agent.log_dir,
            skill_executor=fresh_executor,
        )
        fresh_executor.agent = exec_agent
        exec_agent.max_reflections = 1
        if hasattr(self.agent, "_user_preferences"):
            exec_agent._user_preferences = self.agent._user_preferences
        return exec_agent


@dataclass
class LoopServices:
    """Service bundle bound to one ``RunRequest`` / ``RunState`` pair.

    This dataclass is the main dependency-injection seam for loop strategies.
    Production today builds it with ``for_agent()``, wrapping the existing
    ``Agent`` object in compatibility adapters. Tests and future runtimes can
    provide smaller fake services or non-Agent implementations as long as they
    satisfy the same protocols.
    """

    prompts: Optional[PromptService] = None
    conversation: ConversationService = field(default_factory=DefaultConversationService)
    guards: RuntimeGuards = field(default_factory=DefaultRuntimeGuards)
    lifecycle: RunLifecycle = field(default_factory=DefaultRunLifecycle)
    steering: SteeringService = field(default_factory=DefaultSteeringService)
    planning: PlanningService = field(default_factory=DefaultPlanningService)
    tool_plan: ToolPlanService = field(default_factory=DefaultToolPlanService)
    tool_runtime: Optional[ToolRuntime] = None
    model_runtime: Optional[ModelService] = None
    output: Optional[OutputService] = None
    control: Optional[LoopControlService] = None
    run_factory: Optional[RunFactory] = None
    model: Any = None
    tools: Any = None
    completion: Optional[CompletionService] = None
    memory: Any = None
    workspace: Any = None
    skill_runtime: Any = None
    workflow_runtime: Optional[WorkflowRuntime] = None
    compaction: Any = None
    events: Any = None
    training_trace: Any = None
    metadata: Dict[str, Any] = field(default_factory=dict)

    @classmethod
    def for_agent(
        cls,
        agent: Any,
        *,
        profile: Optional[AgentProfile] = None,
    ) -> "LoopServices":
        """Build compatibility services around today's ``Agent`` object.

        This method is intentionally the only place where profile selection is
        translated into active tool filtering and Agent metadata. The rest of
        the loop stack receives ordinary services and does not need to know how
        an ``Agent`` stores prompts, tools, memory, or child-runtime factories.
        """

        prompt_composer = getattr(agent, "_prompt_composer", None)
        allowed_tool_names = None
        if profile is not None:
            allowed_tool_names = allowed_tool_names_for_profile(
                profile,
                getattr(agent, "tools", {}).keys(),
            )
            setattr(agent, "_active_profile", profile)
            setattr(agent, "_active_profile_name", profile.name)
            setattr(agent, "_active_profile_allowed_tools", allowed_tool_names)
        run_factory = AgentRunFactory(agent)
        setattr(agent, "_run_factory", run_factory)
        service_metadata: Dict[str, Any] = {
            "agent": agent,
            "prompt_composer": prompt_composer,
        }
        if profile is not None:
            service_metadata.update(
                {
                    "profile": profile.name,
                    "loop": profile.loop_name,
                    "prompt_policy": profile.prompt_policy,
                    "tool_packs": profile.tool_packs,
                    "memory_policy": profile.memory_policy,
                    "guard_policy": profile.guard_policy,
                    "completion_policy": profile.completion_policy,
                    "tool_filtering": allowed_tool_names is not None,
                    "allowed_tool_count": (
                        len(allowed_tool_names)
                        if allowed_tool_names is not None
                        else None
                    ),
                }
            )
        return cls(
            prompts=prompt_composer,
            lifecycle=AgentRunLifecycle(agent),
            guards=AgentRuntimeGuards(agent, profile=profile),
            steering=AgentSteeringService(agent),
            tool_runtime=AgentToolRuntime(
                agent,
                allowed_tool_names=allowed_tool_names,
            ),
            model_runtime=AgentModelService(agent),
            output=AgentOutputService(agent),
            control=AgentLoopControlService(agent),
            run_factory=run_factory,
            model=getattr(agent, "llm_client", None),
            tools=getattr(agent, "tools", None),
            completion=AgentCompletionService(agent),
            memory=getattr(agent, "memory_manager", None),
            workspace=getattr(agent, "workspace_resolver", None),
            skill_runtime=getattr(agent, "skill_executor", None),
            metadata=service_metadata,
        )
