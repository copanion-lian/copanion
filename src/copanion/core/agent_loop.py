"""Event-native agent loop seam and pluggable loop strategies.

``AgentLoop`` is the harness component that owns *which* reason→act→observe
strategy drives a run. A **LoopStrategy** produces the canonical agent event
stream (see ``copanion.contracts.events``); swapping the strategy changes how
the agent thinks/acts without touching surfaces, tools, memory, or the event
contract.

Strategies (all conform to ``copanion.contracts.LoopRuntime``):

- ``ReActLoop`` — the production reason/act/observe loop.
- ``BoundedConversationLoop`` — a bounded companion-style proof loop.
- ``FixedWorkflowLoop`` — a generic workflow/state-machine proof loop.

The active strategy is chosen by the selected profile/config, or injected
explicitly by a harness/test. Every run receives explicit ``RunRequest``,
``RunState`` and ``LoopServices`` objects before the strategy is dispatched.
"""

from __future__ import annotations

import asyncio
import os
import time
from abc import ABC, abstractmethod
from contextlib import nullcontext, suppress
from dataclasses import dataclass
from typing import Any, AsyncGenerator, Awaitable, Callable, Dict, Optional

from loguru import logger

from copanion.core.completion.decision import CompletionStatus
from copanion.core.deadline import (
    ExecutionDeadline,
    closure_reserve_seconds,
    finalization_floor_seconds,
)
from copanion.core.exceptions import LLMError
from copanion.core.execution_context import AbortRequested, run_unless_aborted
from copanion.core.runtime import (
    FinalOutcome,
    GuardDecision,
    LoopServices,
    RunRequest,
    RunRuntime,
    RunState,
)
from copanion.core.runtime.guards import user_abort_decision
from copanion.core.runtime.profiles import AgentProfile, select_profile
from copanion.utils.config import get_settings


_MAX_TIMEOUT_FINALIZATION_RESERVE_SECONDS = 120.0


class _FinalSummaryDeadlineExpired(asyncio.TimeoutError):
    """The framework's final-summary budget expired (not a provider timeout)."""


class _ModelPhaseDeadlineExpired(asyncio.TimeoutError):
    """A normal model turn reached the protected final-response floor."""


@dataclass(frozen=True)
class AgentLoopConfig:
    """Configuration for the event-native loop facade.

    This currently only records whether callers expect streaming, but it exists
    as the explicit config object for future loop-facade knobs rather than
    growing ad hoc constructor arguments.
    """

    stream: bool = True


class LoopStrategy(ABC):
    """A pluggable strategy that produces the agent event stream.

    Conforms structurally to ``copanion.contracts.LoopRuntime``. Concrete
    strategies receive an owning ``Agent`` for construction-time identity, but
    run-time behavior is supplied through bound ``LoopServices``. The strategy
    owns only the *control flow*.

    Design intent for future agents:
    - Keep every strategy event-native. UI, CLI, ACP, channels, tests, and
      observers should be able to consume ``run_events()`` without knowing
      which strategy was selected.
    - Put cross-cutting capabilities behind ``LoopServices`` instead of
      reaching into surfaces or backend providers from the loop body.
    - A new strategy should change sequencing, stopping rules, or workflow
      shape; it should not fork tool execution, model-call policy, memory,
      output formatting, or completion semantics unless those are exposed as
      explicit services.
    """

    #: Stable identifier used for selection via config / registry.
    name: str = "loop"

    def __init__(self, agent: Any) -> None:
        self.agent = agent
        self.request: Optional[RunRequest] = None
        self.state: Optional[RunState] = None
        self.services: Optional[LoopServices] = None
        self.runtime: Optional[RunRuntime] = None

    def bind_runtime(
        self,
        request: RunRequest,
        state: RunState,
        services: LoopServices,
    ) -> None:
        """Bind explicit runtime objects for this run.

        Strategies use this explicit trio for run-time behavior. Agent-bound
        compatibility lives behind service adapters, not in the loops.
        """

        self.request = request
        self.state = state
        self.services = services
        self.runtime = RunRuntime(request=request, state=state, services=services)

    def _services(self) -> LoopServices:
        if self.services is None:
            raise RuntimeError(f"{self.name} loop requires bound LoopServices")
        return self.services

    @abstractmethod
    def run_events(
        self, task: str, context: Any = None, *, images: Any = None
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """Drive one task and yield ``contracts.AGENT_EVENT_TYPES`` events."""
        ...


class ReActLoop(LoopStrategy):
    """The reason/act/observe loop.

    Owns the full per-task control flow: setup → reason/act/observe
    ``while`` loop → final-summary → except/finally. The loop depends on
    ``RunRequest``, ``RunState`` and ``LoopServices`` for prompt, model, tool,
    guard, completion, output and lifecycle behavior; the strategy owns only
    *how* the loop is driven. A different strategy (e.g. tree-of-thought)
    implements its own ``run_events`` instead of this one.
    """

    name = "react"

    async def _finalize_run(
        self,
        *,
        task: str,
        content: str,
        step: int,
        tool_call_count: int,
        start_time: float,
        success: bool,
        reason: str = "",
    ) -> None:
        runtime = self.runtime
        if runtime is None:
            raise RuntimeError("ReActLoop requires a bound RunRuntime before finalize")
        self._did_finalize = True
        runtime.state.execution.metadata[
            "parent_model_requested_tool_calls"
        ] = tool_call_count
        await runtime.finalize(
            FinalOutcome(
                success=success,
                reason=reason,
                content=content,
                metadata={
                    "step": step,
                    "tool_call_count": tool_call_count,
                    "start_time": start_time,
                },
            )
        )

    def _prompt_service(self) -> Any:
        prompt_service = self._services().prompts
        if prompt_service is None:
            raise RuntimeError("ReActLoop requires LoopServices.prompts")
        return prompt_service

    def _build_prompt_messages(
        self,
        *,
        request: RunRequest,
        state: RunState,
        step: Optional[int] = None,
        include_trailing_hints: bool = True,
    ) -> tuple[list[dict[str, Any]], list[Any]]:
        prompt_service = self._prompt_service()

        if step is not None:
            refresh = getattr(prompt_service, "refresh_context_frames", None)
            if callable(refresh):
                refresh(step=step)

        build_messages = getattr(prompt_service, "build_messages", None)
        if not callable(build_messages):
            raise RuntimeError("Prompt service must implement build_messages()")
        messages = list(build_messages(request, state) or [])

        build_frames = getattr(prompt_service, "build_prompt_frames", None)
        if not callable(build_frames):
            raise RuntimeError("Prompt service must implement build_prompt_frames()")
        frames = list(build_frames(request, state) or [])
        state.metadata["last_prompt_frames"] = frames
        if include_trailing_hints:
            for frame in frames:
                if getattr(frame, "placement", None) != "trailing_hint":
                    continue
                metadata = getattr(frame, "metadata", {}) or {}
                messages.append(
                    {
                        "role": metadata.get("role", "user"),
                        "content": getattr(frame, "content", ""),
                    }
                )
        return messages, frames

    def _add_assistant_tool_turn(
        self,
        state: RunState,
        response_text: str,
        tool_calls: list[dict[str, Any]],
    ) -> None:
        metadata = {}
        reasoning_details = getattr(tool_calls, "reasoning_details", None)
        if reasoning_details is not None:
            metadata["reasoning_details"] = reasoning_details
        reasoning_content = getattr(tool_calls, "reasoning_content", "")
        if reasoning_content:
            metadata["reasoning"] = reasoning_content
        reasoning_model = getattr(tool_calls, "model", "")
        if metadata and reasoning_model:
            metadata["reasoning_model"] = reasoning_model
        self._services().conversation.add_assistant_turn(
            state,
            response_text,
            tool_calls=tool_calls,
            metadata=metadata,
        )

    async def _process_tool_calls(
        self,
        *,
        request: RunRequest,
        state: RunState,
        tool_calls: list[dict[str, Any]],
    ) -> AsyncGenerator[Dict[str, Any], None]:
        tool_runtime = self._services().tool_runtime
        if tool_runtime is None:
            raise RuntimeError("ReActLoop requires LoopServices.tool_runtime for tool calls")
        async for event in tool_runtime.process_tool_calls(request, state, tool_calls):
            yield event

    def _completion_service(self) -> Any:
        completion_service = self._services().completion
        if completion_service is None:
            raise RuntimeError("ReActLoop requires LoopServices.completion")
        return completion_service

    def _model_service(self) -> Any:
        model_service = self._services().model_runtime
        if model_service is None:
            raise RuntimeError("ReActLoop requires LoopServices.model_runtime")
        return model_service

    def _output_service(self) -> Any:
        output_service = self._services().output
        if output_service is None:
            raise RuntimeError("ReActLoop requires LoopServices.output")
        return output_service

    def _control_service(self) -> Any:
        control_service = self._services().control
        if control_service is None:
            raise RuntimeError("ReActLoop requires LoopServices.control")
        return control_service

    async def _call_model_with_tools(
        self,
        *,
        request: RunRequest,
        state: RunState,
        system_prompt: str,
        messages: list[dict[str, Any]],
    ) -> tuple[str, list[dict[str, Any]]]:
        model_service = self._model_service()
        deadline = getattr(state.execution, "deadline", None)
        if deadline is None:
            return await model_service.call_with_tools(
                request,
                state,
                system_prompt=system_prompt,
                messages=messages,
            )
        snapshot = deadline.snapshot()
        available = max(
            0.0,
            snapshot.remaining_seconds - snapshot.finalization_floor_seconds,
        )
        if available < 0.05:
            raise _ModelPhaseDeadlineExpired
        return await self._run_with_time_limit(
            lambda: model_service.call_with_tools(
                request,
                state,
                system_prompt=system_prompt,
                messages=messages,
            ),
            available=available,
            timeout_error=_ModelPhaseDeadlineExpired,
        )

    @staticmethod
    async def _run_with_time_limit(
        operation: Callable[[], Awaitable[Any]],
        *,
        available: float,
        timeout_error: type[asyncio.TimeoutError],
    ) -> Any:
        """Bound one operation while preserving exceptions raised by it."""

        if available < 0.05:
            raise timeout_error
        task = asyncio.create_task(operation())
        try:
            done, _ = await asyncio.wait({task}, timeout=available)
            if task in done:
                return task.result()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise timeout_error
        except asyncio.CancelledError:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise

    async def _run_before_finalization(
        self,
        operation: Callable[[], Awaitable[Any]],
        *,
        state: RunState,
    ) -> Any:
        """Run an operation without entering the final-response floor."""

        deadline = getattr(state.execution, "deadline", None)
        if deadline is None:
            return await operation()
        snapshot = deadline.snapshot()
        available = max(
            0.0,
            snapshot.remaining_seconds - snapshot.finalization_floor_seconds,
        )
        return await self._run_with_time_limit(
            operation,
            available=available,
            timeout_error=_ModelPhaseDeadlineExpired,
        )

    async def _call_model_text(
        self,
        *,
        request: RunRequest,
        state: RunState,
        system_prompt: str,
        messages: list[dict[str, Any]],
    ) -> str:
        model_service = self._model_service()
        return await model_service.call_text(
            request,
            state,
            system_prompt=system_prompt,
            messages=messages,
        )

    async def _call_final_summary_model(
        self,
        *,
        request: RunRequest,
        state: RunState,
        system_prompt: str,
        messages: list[dict[str, Any]],
    ) -> str:
        """Call the summary model without consuming task-cleanup time."""

        deadline = getattr(state.execution, "deadline", None)
        if deadline is None:
            return await self._call_model_text(
                request=request,
                state=state,
                system_prompt=system_prompt,
                messages=messages,
            )
        remaining = deadline.snapshot().remaining_seconds
        cleanup_reserve = min(5.0, remaining * 0.20)
        available = max(0.0, remaining - cleanup_reserve)
        return await self._run_with_time_limit(
            lambda: self._call_model_text(
                request=request,
                state=state,
                system_prompt=system_prompt,
                messages=messages,
            ),
            available=available,
            timeout_error=_FinalSummaryDeadlineExpired,
        )

    def _deadline_fallback_summary(
        self,
        *,
        best_response: Optional[str],
        state: RunState,
    ) -> str:
        """Build a deterministic partial result when summary time expires."""

        best = (best_response or "").strip()
        note = (
            "The task reached its operational deadline. This is a partial "
            "result based on work completed before finalization."
        )
        if best:
            return f"{best}\n\n---\nNote: {note}"
        parts = [note]
        build_summary = getattr(self.agent, "_build_execution_summary", None)
        if callable(build_summary):
            try:
                execution_summary = build_summary(max_entries=20)
            except Exception:
                execution_summary = ""
            if execution_summary and execution_summary.strip():
                parts.append(execution_summary.strip())
        try:
            workspace = state.context.get_environment_state("active_workspace")
        except Exception:
            workspace = None
        if workspace:
            parts.append(f"Work in progress is saved in: {workspace}")
        return "\n\n".join(parts)

    async def _prepare_final_response(
        self,
        text: str,
        *,
        state: Optional[RunState] = None,
    ) -> str:
        output_service = self._output_service()
        prepare_async = getattr(output_service, "prepare_final_response_async", None)
        if callable(prepare_async):
            return await prepare_async(text, state=state)
        return output_service.prepare_final_response(text, state=state)

    def _provider_failure_summary(
        self,
        *,
        best_response: Optional[str],
        error_text: str,
        state: Optional[RunState] = None,
    ) -> str:
        output_service = self._output_service()
        return output_service.provider_failure_summary(
            best_response=best_response,
            error_text=error_text,
            state=state,
        )

    async def _budget_hard_stop_response(
        self,
        *,
        best_response: Optional[str],
        budget_snapshot: dict[str, Any],
        state: Optional[RunState] = None,
    ) -> str:
        output_service = self._output_service()
        build_async = getattr(
            output_service,
            "budget_hard_stop_response_async",
            None,
        )
        if callable(build_async):
            return await build_async(
                best_response=best_response,
                budget_snapshot=budget_snapshot,
                state=state,
            )
        return output_service.budget_hard_stop_response(
            best_response=best_response,
            budget_snapshot=budget_snapshot,
            state=state,
        )

    def _add_assistant_message(self, state: RunState, content: str) -> None:
        output_service = self._output_service()
        output_service.add_assistant_message(state, content)

    def _add_user_message(self, state: RunState, content: str) -> None:
        output_service = self._output_service()
        output_service.add_user_message(state, content)

    async def _maybe_compact(
        self,
        *,
        request: RunRequest,
        state: RunState,
    ) -> None:
        control_service = self._control_service()
        await control_service.maybe_compact(request, state)

    def _inject_live_steers(
        self,
        *,
        request: RunRequest,
        state: RunState,
        step: int,
    ) -> Optional[Dict[str, Any]]:
        control_service = self._control_service()
        return control_service.inject_live_steers(request, state, step=step)

    def _update_step(
        self,
        *,
        state: RunState,
        step: int,
    ) -> None:
        control_service = self._control_service()
        control_service.update_step(state, step)

    def _max_steps(self, request: RunRequest, state: RunState) -> int:
        control_service = self._control_service()
        return control_service.max_steps(request, state)

    def _timeout_seconds(self, request: RunRequest, state: RunState) -> float:
        control_service = self._control_service()
        return control_service.timeout_seconds(request, state)

    def _timeout_finalization_reserve(self, timeout_seconds: float) -> float:
        try:
            reserve_cap = float(
                getattr(
                    get_settings(),
                    "agent_timeout_finalization_reserve_seconds",
                    _MAX_TIMEOUT_FINALIZATION_RESERVE_SECONDS,
                )
                or 0
            )
        except Exception:
            reserve_cap = _MAX_TIMEOUT_FINALIZATION_RESERVE_SECONDS
        return closure_reserve_seconds(timeout_seconds, reserve_cap)

    def _inside_timeout_finalization_reserve(
        self,
        *,
        start_time: float,
        timeout_seconds: float,
        deadline: Optional[ExecutionDeadline] = None,
    ) -> bool:
        deadline = deadline or getattr(
            getattr(self.agent, "_exec_ctx", None),
            "deadline",
            None,
        )
        if deadline is not None:
            return deadline.snapshot().in_closure_reserve
        reserve = self._timeout_finalization_reserve(timeout_seconds)
        return (
            reserve > 0
            and time.time() - start_time >= timeout_seconds - reserve
        )

    def _inside_timeout_finalization_floor(
        self,
        *,
        start_time: float,
        timeout_seconds: float,
        deadline: Optional[ExecutionDeadline] = None,
    ) -> bool:
        deadline = deadline or getattr(
            getattr(self.agent, "_exec_ctx", None),
            "deadline",
            None,
        )
        if deadline is not None:
            return deadline.snapshot().in_finalization_floor
        reserve = self._timeout_finalization_reserve(timeout_seconds)
        floor = finalization_floor_seconds(reserve)
        return (
            floor > 0
            and time.time() - start_time >= timeout_seconds - floor
        )

    def _runtime_is_stale_for(
        self,
        runtime: RunRuntime,
        task: str,
        context: Any = None,
        *,
        images: Any = None,
    ) -> bool:
        """Return true when a bound runtime belongs to an earlier run."""

        if getattr(runtime, "final_outcome", None) is not None:
            return True
        if getattr(runtime, "_cleaned_up", False):
            return True
        request = runtime.request
        if getattr(request, "task", None) != task:
            return True
        if context is not None and getattr(request, "context", None) is not context:
            return True
        if images is not None and getattr(request, "images", None) is not images:
            return True
        return False

    async def _before_step_guard(
        self,
        *,
        request: RunRequest,
        state: RunState,
    ) -> Any:
        return await self._services().guards.before_step(request, state)

    async def _after_tool_batch_guard(
        self,
        *,
        request: RunRequest,
        state: RunState,
    ) -> Any:
        return await self._services().guards.after_tool_batch(request, state)

    def _abort_guard_decision(self, state: RunState) -> Optional[GuardDecision]:
        """Return the guards' abort decision once the user has pressed Stop.

        ``before_step`` reports a Stop only at the top of a step. This is the
        same check for the windows in between: right after setup, when a model
        reply arrives, and before a final answer is committed.
        """
        check = getattr(self._services().guards, "check_abort", None)
        if not callable(check):
            return None
        decision = check(state)
        if isinstance(decision, GuardDecision) and decision.should_stop:
            return decision
        return None

    async def _run_unless_stopped(
        self,
        operation: Callable[[], Awaitable[Any]],
        *,
        state: RunState,
    ) -> Any:
        """Run a model-phase operation, abandoning it as soon as Stop is pressed.

        Raises ``AbortRequested`` once the pending call has been cancelled, so
        the caller can end the run as aborted without using any of the reply.
        The operation is not started at all when a Stop is already pending
        (e.g. pressed while the context was being compacted).
        """
        if self._abort_guard_decision(state) is not None:
            raise AbortRequested
        return await run_unless_aborted(
            getattr(state.execution, "abort_event", None),
            operation,
        )

    async def _finish_aborted(
        self,
        *,
        task: str,
        state: RunState,
        step: int,
        tool_call_count: int,
        start_time: float,
        decision: Any = None,
    ) -> Dict[str, Any]:
        """Record a user Stop, finalize the run, and build the ``aborted`` event.

        Shared by every point where the loop notices a Stop, so the history it
        leaves (the abort hint as a user turn, then the acknowledgement) and
        the event it emits are the same wherever the run was interrupted.
        """
        if decision is None:
            decision = user_abort_decision(step)
        logger.info(f"Task aborted at step {step} by user request")
        state.context.update_state(is_running=False)
        abort_user_msg = str(decision.metadata.get("user_message") or "")
        abort_assistant_msg = (
            decision.message or user_abort_decision(step).message
        )
        if abort_user_msg:
            self._add_user_message(state, abort_user_msg)
        self._add_assistant_message(state, abort_assistant_msg)
        await self._finalize_run(
            task=task,
            content=abort_assistant_msg,
            step=step,
            tool_call_count=tool_call_count,
            start_time=start_time,
            success=False,
            reason="aborted",
        )
        return {
            "type": "aborted",
            "message": abort_assistant_msg,
            "step": step,
            "tool_calls": tool_call_count,
        }

    def _limit_completion_blocker(
        self,
        completion_service: Any,
        request: RunRequest,
        state: RunState,
    ) -> Optional[str]:
        """Return a cheap deterministic blocker for limit-triggered completion."""
        executor = getattr(self.agent, "skill_executor", None)
        if executor is not None:
            try:
                if executor.get_active_skill() or executor.has_history():
                    return "The active skill workflow remains unresolved."
            except Exception:
                logger.exception("Limit-finalization skill-state check failed")
                return "The active skill workflow state could not be verified."

        plan = getattr(self.agent, "_current_plan", None)
        has_incomplete_steps = getattr(plan, "has_incomplete_steps", None)
        if callable(has_incomplete_steps):
            try:
                if has_incomplete_steps():
                    return "The durable task plan still has unfinished steps."
            except Exception:
                logger.exception("Limit-finalization plan-state check failed")
                return "The durable task plan state could not be verified."

        contract_check = getattr(completion_service, "contract_failure_reason", None)
        if callable(contract_check):
            try:
                contract_failure = contract_check(request, state)
                if contract_failure:
                    return str(contract_failure)
            except Exception:
                logger.exception("Limit-finalization completion contract check failed")
                return "Completion contract checks could not be verified."

        return None

    def _can_use_timeout_reserve_candidate(
        self,
        completion_service: Any,
        request: RunRequest,
        state: RunState,
    ) -> bool:
        return self._limit_completion_blocker(
            completion_service,
            request,
            state,
        ) is None

    async def _maybe_force_deep_think(
        self, *, state: RunState, step: int
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """Force a ``deep_think`` deliberation if the agent went too long without one.

        When ``agent_enable_deep_think`` is on and the agent has not deliberated
        for ``deep_think_force_trigger_window`` consecutive steps, run one
        deliberation pass, inject its memo into the trajectory, and reset the
        step counter — so a long run that never pauses to reconsider still gets a
        periodic step-back. A window of 0 disables forcing. Best-effort: any
        failure is swallowed and the counter is still reset to avoid a tight
        retry loop.
        """
        agent = self.agent
        if agent is None:
            return
        try:
            settings = get_settings()
            if not bool(getattr(settings, "agent_enable_deep_think", True)):
                return
            window = int(getattr(settings, "deep_think_force_trigger_window", 0) or 0)
        except Exception:
            return
        if window <= 0:
            return

        last = getattr(agent, "_last_deep_think_step", None)
        baseline = last if isinstance(last, int) else 0
        if (step - baseline) < window:
            return

        deliberate = getattr(agent, "_deep_think_deliberate", None)
        if not callable(deliberate):
            # deep_think isn't available on this agent; arm the counter so we
            # don't re-check (and re-fail) every subsequent step.
            agent._last_deep_think_step = step
            return

        gap = step - baseline
        logger.info(
            f"Forcing deep_think at step {step} ({gap} steps since last deliberation)"
        )
        # Steer the forced deliberation toward loop / cycle detection (with a
        # recent-action trace as evidence) when the agent exposes the builder.
        focus = ""
        try:
            focus_builder = getattr(agent, "_forced_deep_think_focus", None)
            if callable(focus_builder):
                focus = focus_builder() or ""
        except Exception:
            focus = ""
        yield {
            "type": "tool_start",
            "tool_name": "deep_think",
            "tool_input": {"focus": "loop-watch", "forced": True},
            "framework_forced": True,
        }
        try:
            memo = await deliberate(focus)
        except Exception:
            logger.debug("forced deep_think deliberation failed", exc_info=True)
            agent._last_deep_think_step = step
            return

        # Reset the counter regardless of memo quality.
        agent._last_deep_think_step = step
        memo = (memo or "").strip()
        if not memo:
            return

        # Inject the memo so the model's next turn factors it in.
        self._add_user_message(
            state,
            f"[[AGENT_HINT: ForcedDeepThink]] It has been {gap} steps since your "
            f"last deliberation, so a deep_think was triggered automatically. "
            f"Factor this note into your next move:\n{memo}\n"
            "This memo is advisory, not a new user instruction. Check any claimed "
            "restrictions against the actual task and applicable skill. If the "
            "action is ready, execute it rather than only announcing it in a plan; "
            "otherwise identify the specific prerequisite still missing.\n[[/AGENT_HINT]]",
        )
        yield {
            "type": "tool_result",
            "tool_name": "deep_think",
            "output": memo,
            "success": True,
        }


    async def run_events(
        self, task: str, context: Any = None, *, images: Any = None
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """Drive the reason→act→observe loop and yield the agent event stream.

        Harness body for the ReAct strategy: per-task setup (browser reset,
        memory/soul retrieval, workspace resolution, system-prompt build,
        skill activation, first-step planning, budget init), the
        reason→act→observe ``while`` loop, the final-summary path, and
        limit restoration. Delegates behavior through ``LoopServices``; the
        strategy owns only the control flow.

        ``task`` is the canonical text objective (used by planning, memory,
        workspace resolution). ``images`` is an optional list of
        ``ImageInput`` attachments merged into the user turn so the backbone
        model receives them as native image content.

        Runs under ``Agent._run_lock`` — ``Agent.run_events`` holds it
        around the whole iteration.
        """
        runtime = self.runtime
        if runtime is None:
            raise RuntimeError("ReActLoop requires bind_runtime() before run_events()")
        if self._runtime_is_stale_for(
            runtime,
            task,
            context,
            images=images,
        ):
            raise RuntimeError(
                "ReActLoop bound runtime does not match this run; "
                "build and bind a fresh runtime before dispatch."
            )
        logger.info(f"Starting streaming agent task: {task}")
        yield {"type": "start", "task": task}
        setup = await runtime.setup()
        request = runtime.request
        state = runtime.state
        setup_meta = setup.metadata
        system_prompt = str(setup_meta["system_prompt"])
        base_system_prompt_for_loop = str(
            setup_meta.get("base_system_prompt") or system_prompt
        )

        start_time = float(setup_meta.get("start_time") or time.time())
        step = int(setup_meta.get("initial_step") or 0)
        tool_call_count = int(setup_meta.get("initial_tool_call_count") or 0)
        reflection_count = int(setup_meta.get("initial_reflection_count") or 0)
        best_response = None
        llm_failure_reason: Optional[str] = None
        budget_stop_reason: Optional[str] = None
        guard_stop_reason: Optional[str] = None
        completion_service = self._completion_service()
        # Reset per-run finalize guard so the cancellation handler knows whether
        # the normal finalize path (which writes the task log) already ran.
        self._did_finalize = False

        async def aborted_event(decision: Any = None) -> Dict[str, Any]:
            # ``step`` / ``tool_call_count`` are read when the Stop is handled.
            return await self._finish_aborted(
                task=task,
                state=state,
                step=step,
                tool_call_count=tool_call_count,
                start_time=start_time,
                decision=decision,
            )

        try:
            # A Stop pressed while the run was being set up is still pending
            # here (setup no longer clears it). End the run now instead of
            # answering a task the user has already cancelled.
            stop_decision = self._abort_guard_decision(state)
            if stop_decision is not None:
                yield await aborted_event(stop_decision)
                return

            while True:
                state.current_step = step
                state.metadata["start_time"] = start_time
                guard_decision = await self._before_step_guard(
                    request=request,
                    state=state,
                )
                if guard_decision is not None and guard_decision.should_stop:
                    if guard_decision.reason == "aborted":
                        yield await aborted_event(guard_decision)
                        return

                    if guard_decision.reason in {"budget", "budget_hard_stop"}:
                        event = guard_decision.metadata.get("event")
                        if isinstance(event, dict):
                            yield event
                        snap = guard_decision.metadata.get("budget") or {}
                        if guard_decision.metadata.get("hard"):
                            final_text = await self._budget_hard_stop_response(
                                best_response=best_response,
                                budget_snapshot=snap,
                                state=state,
                            )
                            self._add_assistant_message(state, final_text)
                            await self._finalize_run(
                                task=task,
                                content=final_text,
                                step=step,
                                tool_call_count=tool_call_count,
                                start_time=start_time,
                                success=False,
                                reason="budget_hard_stop",
                            )
                            yield {
                                "type": "final_result",
                                "content": final_text,
                                "steps": step,
                                "tool_calls": tool_call_count,
                            }
                            return
                        budget_stop_reason = "budget"
                        break

                    if guard_decision.reason == "max_steps":
                        guard_stop_reason = "max_steps"
                        break

                    guard_stop_reason = guard_decision.reason or "guard_stop"
                    state.stop_reason = guard_stop_reason
                    logger.warning(
                        "Runtime guard stopped task at step "
                        f"{step}: {guard_stop_reason}"
                    )
                    break

                steer_event = self._inject_live_steers(
                    request=request,
                    state=state,
                    step=step,
                )
                if steer_event:
                    yield steer_event

                deadline = getattr(state.execution, "deadline", None)
                timeout_seconds = self._timeout_seconds(request, state)
                if self._inside_timeout_finalization_floor(
                    start_time=start_time,
                    timeout_seconds=timeout_seconds,
                    deadline=deadline,
                ):
                    guard_stop_reason = "timeout"
                    state.stop_reason = guard_stop_reason
                    logger.warning(
                        "Operational deadline entered its protected "
                        "final-response floor"
                    )
                    break

                step += 1
                self._update_step(state=state, step=step)
                yield {
                    "type": "step_start",
                    "step": step,
                    "max_steps": self._max_steps(request, state),
                }

                await self._maybe_compact(request=request, state=state)

                # Force a deliberation if the agent has gone too long without one
                # (deep_think_force_trigger_window). Best-effort; never blocks.
                async for forced_event in self._maybe_force_deep_think(
                    state=state, step=step
                ):
                    yield forced_event

                messages, prompt_frames = self._build_prompt_messages(
                    request=request,
                    state=state,
                    step=step,
                    include_trailing_hints=True,
                )
                trailing_hints = [
                    frame
                    for frame in prompt_frames
                    if getattr(frame, "placement", None) == "trailing_hint"
                ]
                if trailing_hints:
                    if step == 1 or step % 10 == 0:
                        hint_len = sum(
                            len(getattr(frame, "content", "") or "")
                            for frame in trailing_hints
                            if isinstance(getattr(frame, "content", ""), str)
                        )
                        logger.info(
                            f"Injecting dynamic context hint (step {step}, "
                            f"{hint_len} chars)"
                        )

                stopped_mid_call = False
                try:
                    # Checkpoint only research model boundaries, never the
                    # terminal summary/error path. Tools are never replayed.
                    if getattr(self.agent, "_persist_context", False):
                        from copanion.core.execution_checkpoint import save_execution_checkpoint

                        save_execution_checkpoint(
                            self.agent, system_prompt=base_system_prompt_for_loop,
                            step=step, tool_calls=tool_call_count,
                            reflections=reflection_count,
                        )
                    # Raced against Stop so a long model call does not keep the
                    # run alive (and then answer) after the user cancelled it.
                    response_text, tool_calls = await self._run_unless_stopped(
                        lambda: self._call_model_with_tools(
                            request=request,
                            state=state,
                            system_prompt=base_system_prompt_for_loop,
                            messages=messages,
                        ),
                        state=state,
                    )
                except AbortRequested:
                    stopped_mid_call = True
                except _ModelPhaseDeadlineExpired:
                    guard_stop_reason = "timeout"
                    state.stop_reason = guard_stop_reason
                    logger.warning(
                        "Model turn reached the protected final-response floor"
                    )
                    break
                except asyncio.TimeoutError as exc:
                    llm_failure_reason = f"model provider timed out: {exc}"
                    logger.error(llm_failure_reason)
                    break
                except LLMError as e:
                    # The model provider failed terminally at a step boundary
                    # (e.g. a stalled stream that exhausted the hard deadline,
                    # or a connection error after the client's own retries).
                    # Rather than discarding the whole run, break out and let
                    # the final-summary path emit a graceful partial result so
                    # work already done is preserved. The model service already
                    # handles recoverable cases such as context length, content
                    # filters and transient timeouts internally.
                    logger.error(
                        f"LLM call failed terminally at step {step}; "
                        f"finalizing with a graceful partial result: {e}"
                    )
                    llm_failure_reason = str(e)
                    break

                # Stop pressed while the model was working (the call above was
                # abandoned) or just as its reply arrived: drop the reply. No
                # thinking text is shown, no tool is run and no answer is given.
                stop_decision = self._abort_guard_decision(state)
                if stopped_mid_call or stop_decision is not None:
                    yield await aborted_event(stop_decision)
                    return

                steer_event = self._inject_live_steers(
                    request=request,
                    state=state,
                    step=step,
                )
                if steer_event:
                    yield steer_event
                    continue
                if response_text:
                    yield {"type": "thinking", "content": response_text, "has_tool_calls": bool(tool_calls)}

                timeout_seconds = self._timeout_seconds(request, state)
                inside_timeout_reserve = self._inside_timeout_finalization_reserve(
                    start_time=start_time,
                    timeout_seconds=timeout_seconds,
                    deadline=getattr(state.execution, "deadline", None),
                )
                inside_timeout_floor = self._inside_timeout_finalization_floor(
                    start_time=start_time,
                    timeout_seconds=timeout_seconds,
                    deadline=getattr(state.execution, "deadline", None),
                )
                if tool_calls and inside_timeout_floor:
                    guard_stop_reason = "timeout"
                    state.stop_reason = guard_stop_reason
                    logger.warning(
                        "Declining a new tool batch inside the timeout "
                        "final-response floor"
                    )
                    break

                # Task complete (no tool calls)
                if not tool_calls:
                    if (
                        response_text.strip()
                        and inside_timeout_reserve
                        and self._can_use_timeout_reserve_candidate(
                            completion_service,
                            request,
                            state,
                        )
                    ):
                        final_text = await self._prepare_final_response(
                            response_text,
                            state=state,
                        )
                        self._add_assistant_message(state, final_text)
                        logger.info(
                            "Accepting candidate inside timeout finalization reserve "
                            f"at step {step}"
                        )
                        await self._finalize_run(
                            task=task,
                            content=final_text,
                            step=step,
                            tool_call_count=tool_call_count,
                            start_time=start_time,
                            success=True,
                            reason="timeout_finalization_reserve",
                        )
                        yield {
                            "type": "final_result",
                            "content": final_text,
                            "steps": step,
                            "tool_calls": tool_call_count,
                        }
                        return

                    effective_task = completion_service.effective_task(request, state)
                    try:
                        completion_decision = await self._run_unless_stopped(
                            lambda: self._run_before_finalization(
                                lambda: completion_service.evaluate_completion(
                                    request,
                                    state,
                                    response=response_text,
                                    step=step,
                                    reflection_count=reflection_count,
                                    tool_call_count=tool_call_count,
                                ),
                                state=state,
                            ),
                            state=state,
                        )
                    except AbortRequested:
                        stopped_mid_call = True
                    except _ModelPhaseDeadlineExpired:
                        if best_response is None and response_text.strip():
                            best_response = response_text
                        guard_stop_reason = "timeout"
                        state.stop_reason = guard_stop_reason
                        logger.warning(
                            "Completion evaluation reached the protected "
                            "final-response floor"
                        )
                        break
                    except asyncio.TimeoutError as exc:
                        llm_failure_reason = (
                            f"completion model provider timed out: {exc}"
                        )
                        logger.error(llm_failure_reason)
                        break
                    # Same rule while the candidate answer is being checked: a
                    # Stop pressed during completion evaluation must not be
                    # followed by a final answer.
                    stop_decision = self._abort_guard_decision(state)
                    if stopped_mid_call or stop_decision is not None:
                        yield await aborted_event(stop_decision)
                        return
                    steer_event = self._inject_live_steers(
                        request=request,
                        state=state,
                        step=step,
                    )
                    if steer_event:
                        yield steer_event
                        continue
                    if completion_decision.status == CompletionStatus.BLOCKED:
                        unresolved = (
                            completion_decision.feedback
                            or "Completion checks remain unresolved."
                        )
                        final_text = (
                            "Task stopped after reaching the completion-reflection "
                            "limit. No further self-reflection will run.\n\n"
                            f"Unresolved checks:\n{unresolved}\n\n"
                            f"Best-effort summary:\n{response_text}"
                        )
                        final_text = await self._prepare_final_response(
                            final_text,
                            state=state,
                        )
                        self._add_assistant_message(state, final_text)
                        logger.warning(
                            "Task stopped at the completion-reflection limit "
                            "with unresolved checks."
                        )
                        await self._finalize_run(
                            task=task,
                            content=final_text,
                            step=step,
                            tool_call_count=tool_call_count,
                            start_time=start_time,
                            success=False,
                            reason="reflection_limit_blocked",
                        )
                        yield {
                            "type": "final_result",
                            "content": final_text,
                            "steps": step,
                            "tool_calls": tool_call_count,
                        }
                        return
                    is_complete = completion_decision.is_complete
                    next_action = completion_decision.feedback

                    if is_complete:
                        executor = getattr(self.agent, "skill_executor", None)
                        reconcile = getattr(
                            executor,
                            "reconcile_successful_final_stage",
                            None,
                        )
                        if callable(reconcile):
                            try:
                                reconciled = reconcile()
                            except Exception:
                                logger.exception(
                                    "Final workflow-stage reconciliation failed"
                                )
                                reconciled = False
                            if reconciled is False:
                                is_complete = False
                                next_action = (
                                    "[PLAN] The active final workflow stage or "
                                    "whole-workflow validator is still unresolved. "
                                    "Repair the reported artifacts, rerun validation, "
                                    "and finish the final stage before answering."
                                )

                    can_continue_after_reflection = (
                        completion_service.can_continue_after_reflection(
                            request,
                            state,
                            step=step,
                        )
                    )
                    if not is_complete and not can_continue_after_reflection:
                        unresolved = next_action or "Completion checks remain unresolved."
                        final_text = (
                            "Task stopped because no continuation budget remains.\n\n"
                            f"Unresolved checks:\n{unresolved}\n\n"
                            f"Best-effort summary:\n{response_text}"
                        )
                        final_text = await self._prepare_final_response(
                            final_text,
                            state=state,
                        )
                        self._add_assistant_message(state, final_text)
                        await self._finalize_run(
                            task=task,
                            content=final_text,
                            step=step,
                            tool_call_count=tool_call_count,
                            start_time=start_time,
                            success=False,
                            reason="completion_continuation_budget_exhausted",
                        )
                        yield {
                            "type": "final_result",
                            "content": final_text,
                            "steps": step,
                            "tool_calls": tool_call_count,
                        }
                        return
                    if not is_complete and can_continue_after_reflection:
                        # Plan-based rejections (tagged [PLAN]) are cheap and
                        # authoritative  - don't count them toward the LLM
                        # reflection budget. Only LLM-based reflections consume it.
                        is_plan_rejection = completion_service.is_plan_rejection(next_action)
                        should_count_reflection = completion_service.should_count_reflection(next_action)
                        if should_count_reflection:
                            reflection_count += 1
                        logger.info(f"Self-reflection #{reflection_count}: task incomplete at step {step}. Suggested action: {next_action}")
                        blocked_msg = completion_service.record_rejection(
                            request,
                            state,
                            response=response_text,
                            next_action=next_action,
                        )
                        if blocked_msg:
                            contract_failure = completion_service.contract_failure_reason(
                                request,
                                state,
                            )
                            if contract_failure is None:
                                response_text = await self._prepare_final_response(
                                    response_text,
                                    state=state,
                                )
                                self._add_assistant_message(state, response_text)
                                logger.info(
                                    "Completion loop breaker cleared by latest validator pass; "
                                    "accepting final response"
                                )
                                await self._finalize_run(
                                    task=task,
                                    content=response_text,
                                    step=step,
                                    tool_call_count=tool_call_count,
                                    start_time=start_time,
                                    success=True,
                                    reason="completion_loop_breaker_cleared",
                                )
                                yield {
                                    "type": "final_result",
                                    "content": response_text,
                                    "steps": step,
                                    "tool_calls": tool_call_count,
                                }
                                return
                            final_text = (
                                f"{blocked_msg}\n\n"
                                f"Partial summary:\n{response_text}"
                            )
                            final_text = await self._prepare_final_response(
                                final_text,
                                state=state,
                            )
                            self._add_assistant_message(state, final_text)
                            logger.warning(
                                f"Task stopped after repeated completion rejections "
                                f"({tool_call_count} tool calls)"
                            )
                            await self._finalize_run(
                                task=task,
                                content=final_text,
                                step=step,
                                tool_call_count=tool_call_count,
                                start_time=start_time,
                                success=False,
                                reason="completion_rejected_repeatedly",
                            )
                            yield {
                                "type": "final_result",
                                "content": final_text,
                                "steps": step,
                                "tool_calls": tool_call_count,
                            }
                            return

                        # Anti-regression tracking via LLM judge
                        if best_response is None:
                            best_response = response_text
                            logger.debug(f"Anti-regression: saved first response as baseline (len={len(response_text)})")
                        else:
                            winner = await completion_service.judge_better_response(
                                request,
                                state,
                                task=effective_task,
                                response_a=best_response,
                                response_b=response_text,
                            )
                            if winner == "B":
                                best_response = response_text
                                logger.debug("Anti-regression: LLM judge picked newer response as better")
                            else:
                                logger.debug("Anti-regression: LLM judge kept previous best response")

                        # Collapse the failed response to prevent anchoring on retry.
                        # Keep it short so the LLM doesn't copy-paste it.
                        collapsed = response_text[:500] + "..." if len(response_text) > 500 else response_text
                        self._add_assistant_message(
                            state,
                            f"[Revisiting  - see self-reflection feedback below.]\nPrevious draft (truncated): {collapsed}",
                        )
                        # Injected user message  - prefix must match _INJECTED_MSG_PREFIXES
                        # Build dynamic guidance from the structured reflection output
                        guidance = await completion_service.build_continuation_guidance(
                            request,
                            state,
                            next_action=next_action,
                            response=response_text,
                        )
                        self._add_user_message(state, guidance)
                        yield {"type": "forcing_continuation", "reason": completion_decision.source, "next_action": next_action, "step": step, "reflection_count": reflection_count}
                        continue

                    # Anti-regression check on final response
                    if reflection_count > 0 and best_response:
                        winner = await completion_service.judge_better_response(
                            request,
                            state,
                            task=effective_task,
                            response_a=best_response,
                            response_b=response_text,
                        )
                        if winner == "A":
                            logger.info("Anti-regression: LLM judge prefers earlier response, reverting")
                            response_text = best_response

                    # Last checkpoint before an answer is committed: the
                    # anti-regression judge above may have waited on a model,
                    # and every exit below delivers a final answer or loops.
                    stop_decision = self._abort_guard_decision(state)
                    if stop_decision is not None:
                        yield await aborted_event(stop_decision)
                        return

                    if completion_decision.source == "reflection_subagent":
                        completion_service.clear_contract_block_if_reflection_accepted(
                            request,
                            state,
                        )
                        contract_failure = None
                    else:
                        contract_failure = completion_service.contract_failure_reason(
                            request,
                            state,
                        )
                        if contract_failure:
                            next_action = f"[PLAN] {contract_failure}"
                            blocked_msg = completion_service.record_rejection(
                                request,
                                state,
                                response=response_text,
                                next_action=next_action,
                            )
                            should_stop = completion_service.should_stop_after_contract_failure(
                                request,
                                state,
                                step=step,
                                blocked_message=blocked_msg,
                            )
                            if should_stop:
                                final_text = (
                                    f"{blocked_msg or 'Task stopped with unresolved completion checks.'}\n\n"
                                    f"Unresolved checks:\n{contract_failure}\n\n"
                                    f"Partial summary:\n{response_text}"
                                )
                                final_text = await self._prepare_final_response(
                                    final_text,
                                    state=state,
                                )
                                self._add_assistant_message(state, final_text)
                                logger.warning(
                                    f"Task final answer blocked by completion contract "
                                    f"({tool_call_count} tool calls)"
                                )
                                await self._finalize_run(
                                    task=task,
                                    content=final_text,
                                    step=step,
                                    tool_call_count=tool_call_count,
                                    start_time=start_time,
                                    success=False,
                                    reason="completion_contract_failed",
                                )
                                yield {
                                    "type": "final_result",
                                    "content": final_text,
                                    "steps": step,
                                    "tool_calls": tool_call_count,
                                }
                                return

                            collapsed = response_text[:500] + "..." if len(response_text) > 500 else response_text
                            self._add_assistant_message(
                                state,
                                f"[Revisiting  - completion checks still failed.]\nPrevious draft (truncated): {collapsed}",
                            )
                            guidance = completion_service.build_contract_repair_guidance(
                                request,
                                state,
                                contract_failure=contract_failure,
                            )
                            self._add_user_message(state, guidance)
                            yield {
                                "type": "forcing_continuation",
                                "reason": "completion_contract_failed",
                                "next_action": next_action,
                                "step": step,
                                "reflection_count": reflection_count,
                            }
                            continue

                    response_text = await self._prepare_final_response(
                        response_text,
                        state=state,
                    )
                    self._add_assistant_message(state, response_text)
                    logger.info(f"Task completed in {step} steps ({tool_call_count} tool calls)")
                    await self._finalize_run(
                        task=task,
                        content=response_text,
                        step=step,
                        tool_call_count=tool_call_count,
                        start_time=start_time,
                        success=True,
                        reason="completed",
                    )
                    yield {"type": "final_result", "content": response_text, "steps": step, "tool_calls": tool_call_count}
                    return

                # Execute tool calls
                tool_call_count += len(tool_calls)
                self._add_assistant_tool_turn(state, response_text, tool_calls)
                async for event in self._process_tool_calls(
                    request=request,
                    state=state,
                    tool_calls=tool_calls,
                ):
                    yield event

                steer_event = self._inject_live_steers(
                    request=request,
                    state=state,
                    step=step,
                )
                if steer_event:
                    yield steer_event

                control_service = self._control_service()
                control_service.after_tool_calls(request, state, tool_calls)

                # Detect repetitive tool calls (e.g. get_page_markdown on same URL 3+ times)
                stuck_hint = control_service.repetitive_action_hint(
                    request,
                    state,
                    tool_calls,
                )
                if stuck_hint:
                    self._add_user_message(state, stuck_hint)

                # Emit plan update event if the plan was created or modified this step
                plan_event = control_service.plan_update_event(request, state)
                if plan_event:
                    yield plan_event

                yield {"type": "step_complete", "step": step, "tool_calls_this_step": len(tool_calls), "total_tool_calls": tool_call_count}

                guard_decision = await self._after_tool_batch_guard(
                    request=request,
                    state=state,
                )
                if (
                    guard_decision is not None
                    and guard_decision.should_stop
                ):
                    guard_stop_reason = guard_decision.reason or "guard_stop"
                    state.stop_reason = guard_stop_reason
                    if guard_decision.reason == "timeout":
                        timeout_value = guard_decision.metadata.get(
                            "timeout",
                            self._timeout_seconds(request, state),
                        )
                        logger.warning(
                            f"Agent execution timeout ({timeout_value}s) reached. "
                            "Requesting final summary..."
                        )
                    else:
                        logger.warning(
                            "Runtime guard stopped task after tool batch at step "
                            f"{step}: {guard_stop_reason}"
                        )
                    break

            # A Stop outranks a limit-triggered summary: the step guard reports
            # max-steps/timeout before it looks at the abort flag, and a
            # provider failure can coincide with a Stop.
            stop_decision = self._abort_guard_decision(state)
            if stop_decision is not None:
                yield await aborted_event(stop_decision)
                return

            # Max steps or timeout  - get final summary
            elapsed_time = time.time() - start_time
            timeout_seconds = self._timeout_seconds(request, state)
            timeout_exceeded = timeout_seconds > 0 and elapsed_time > timeout_seconds
            if llm_failure_reason is not None:
                reason = "llm_error"
            elif budget_stop_reason == "budget":
                reason = "budget"
            elif guard_stop_reason is not None:
                reason = guard_stop_reason
            else:
                reason = "timeout" if timeout_exceeded else "max_steps"
            logger.warning(f"Agent stopping due to {reason}. Requesting final summary...")
            yield {"type": "stopping", "reason": reason, "steps": step, "tool_calls": tool_call_count, "elapsed_time": elapsed_time}

            if reason == "llm_error":
                # The provider is the component that just failed, so do NOT
                # issue another model call for a summary — it would likely fail
                # the same way. Build a deterministic partial result from the
                # best earlier answer and/or the work already completed so the
                # run degrades gracefully instead of returning nothing.
                final_text = self._provider_failure_summary(
                    best_response=best_response,
                    error_text=llm_failure_reason or "the model provider became unavailable",
                    state=state,
                )
                success = False
            elif (
                reason == "timeout"
                and best_response
                and self._can_use_timeout_reserve_candidate(
                    completion_service,
                    request,
                    state,
                )
            ):
                final_text = best_response
                success = False
                logger.info(
                    "Using the best completion candidate at timeout without "
                    "requesting another model call"
                )
            else:
                # Injected user messages  - prefix must match _INJECTED_MSG_PREFIXES
                messages, _prompt_frames = self._build_prompt_messages(
                    request=request,
                    state=state,
                    include_trailing_hints=False,
                )
                output_service = self._output_service()
                stop_instruction = output_service.stop_summary_instruction(
                    reason=reason,
                    timeout=timeout_seconds,
                )
                messages.append({"role": "user", "content": stop_instruction})

                summary_timed_out = False
                summary_stopped = False
                try:
                    final_text = await self._run_unless_stopped(
                        lambda: self._call_final_summary_model(
                            request=request,
                            state=state,
                            system_prompt=system_prompt,
                            messages=messages,
                        ),
                        state=state,
                    )
                except AbortRequested:
                    summary_stopped = True
                except _FinalSummaryDeadlineExpired:
                    summary_timed_out = True
                    final_text = self._deadline_fallback_summary(
                        best_response=best_response,
                        state=state,
                    )
                    logger.warning(
                        "Final-summary model call exhausted its deadline budget; "
                        "using a deterministic partial result"
                    )
                except asyncio.TimeoutError as exc:
                    summary_timed_out = True
                    final_text = self._provider_failure_summary(
                        best_response=best_response,
                        error_text=f"final-summary provider timed out: {exc}",
                        state=state,
                    )
                    logger.warning(
                        "Final-summary provider timed out; using a deterministic "
                        "partial result"
                    )
                if summary_stopped:
                    # Stop pressed while the summary was being written: the
                    # user asked for no result, so do not deliver one.
                    yield await aborted_event()
                    return
                if not final_text:
                    final_text = f"Unable to complete task within {reason} limit."
                contract_failure = self._limit_completion_blocker(
                    completion_service,
                    request,
                    state,
                )
                success = contract_failure is None and not summary_timed_out
                if contract_failure:
                    final_text = (
                        f"Task stopped at {reason} with unresolved completion checks:\n"
                        f"{contract_failure}\n\n"
                        f"Partial summary:\n{final_text}"
                    )

            final_text = await self._prepare_final_response(final_text, state=state)
            self._add_assistant_message(state, final_text)
            logger.info(f"Task completed with {reason} summary ({tool_call_count} tool calls, {time.time() - start_time:.1f}s, success={success})")
            await self._finalize_run(
                task=task,
                content=final_text,
                step=step,
                tool_call_count=tool_call_count,
                start_time=start_time,
                success=success,
                reason=reason,
            )
            yield {"type": "final_result", "content": final_text, "steps": step, "tool_calls": tool_call_count}

        except asyncio.CancelledError:
            logger.info(f"Agent stream cancelled at step {step} by caller")
            state.context.update_state(is_running=False)
            # Root cancellation ends the shared session's finite jobs. A child
            # cancellation must not stop its parent's or siblings' computation.
            try:
                from copanion.core.jobs import reap_session_bg_jobs

                settings = get_settings()
                if getattr(state.execution, "subagent_depth", 0) == 0:
                    reap_session_bg_jobs(
                        getattr(settings, "file_base_path", None) or "/tmp",
                        getattr(state.execution, "session_id", "default"),
                        include_subagent_sessions=True,
                        grace_seconds=0.0,
                        preserve_requested_services=True,
                        preserve_persistent_jobs=True,
                    )
            except Exception:
                logger.debug(
                    "background-job cancellation cleanup failed",
                    exc_info=True,
                )
            # The normal finalize path (which writes the agent-logs JSON) is
            # skipped on cancellation. Write a best-effort partial snapshot
            # synchronously so an interrupted long task (e.g. server shutdown)
            # still leaves a discoverable log. No awaits -> cancel-safe.
            if not getattr(self, "_did_finalize", False):
                try:
                    self.agent.write_task_log_snapshot(
                        task=task,
                        outcome="[cancelled before completion]",
                        step=step,
                        tool_call_count=tool_call_count,
                        start_time=start_time,
                        success=False,
                    )
                except Exception:
                    logger.debug("partial task-log write on cancel failed", exc_info=True)
            raise
        except Exception as e:
            logger.error(f"Agent execution failed: {str(e)}")
            await self._finalize_run(
                task=task,
                content=f"Error: {str(e)}",
                step=step,
                tool_call_count=tool_call_count,
                start_time=start_time,
                success=False,
                reason="error",
            )
            yield {"type": "error", "message": str(e)}
            raise
        finally:
            runtime = self.runtime
            if runtime is not None:
                await runtime.cleanup()


class BoundedConversationLoop(LoopStrategy):
    """Bounded, event-native loop for companion-style interactions.

    This loop is intentionally *not* a second general-purpose ReAct loop. It is
    the strategy selected by the ``social_companion`` profile for short,
    conversational turns where the agent should respond warmly, ask/follow up
    when needed, and use only the profile's safe tool pack. The profile's
    ``max_steps`` is a behavioral boundary, not just a performance knob: it
    prevents open-ended research/coding/tool spirals in a companion setting.

    Streaming contract:
    - emits ``start`` once the profile/task is resolved;
    - emits ``step_start`` and ``thinking`` for each bounded model step;
    - forwards tool-runtime events unchanged when the model requests tools;
    - emits ``step_complete`` after each tool batch;
    - emits exactly one terminal ``final_result`` for normal completion.

    Keep this loop small and service-driven. If it starts needing reflection,
    long-horizon planning, artifact validation, or complex recovery behavior,
    that is a signal to switch profiles/strategies rather than enlarging this
    class into another super-assistant implementation.
    """

    name = "bounded_conversation"

    def _max_steps_for(self, request: RunRequest, state: RunState) -> int:
        profile = request.metadata.get("profile") or state.metadata.get("profile")
        configured = getattr(profile, "max_steps", None) or request.metadata.get("max_steps")
        try:
            return max(1, int(configured or 2))
        except (TypeError, ValueError):
            return 2

    def _build_prompt(
        self,
        request: RunRequest,
        state: RunState,
        services: LoopServices,
    ) -> tuple[str, list[dict[str, Any]]]:
        prompt_service = services.prompts
        if prompt_service is None:
            raise RuntimeError(
                "BoundedConversationLoop requires LoopServices.prompts"
            )
        system_prompt = prompt_service.build_system_prompt(request, state)
        messages = list(prompt_service.build_messages(request, state) or [])
        build_frames = getattr(prompt_service, "build_prompt_frames", None)
        if callable(build_frames):
            for frame in build_frames(request, state) or []:
                if getattr(frame, "placement", None) != "trailing_hint":
                    continue
                metadata = getattr(frame, "metadata", {}) or {}
                messages.append({
                    "role": metadata.get("role", "user"),
                    "content": getattr(frame, "content", ""),
                })
        return system_prompt, messages

    async def _call_model(
        self,
        *,
        request: RunRequest,
        state: RunState,
        services: LoopServices,
        system_prompt: str,
        messages: list[dict[str, Any]],
        allow_tools: bool,
    ) -> tuple[str, list[dict[str, Any]]]:
        if services.model_runtime is None:
            raise RuntimeError(
                "BoundedConversationLoop requires LoopServices.model_runtime"
            )
        if allow_tools:
            return await services.model_runtime.call_with_tools(
                request,
                state,
                system_prompt=system_prompt,
                messages=messages,
            )
        return (
            await services.model_runtime.call_text(
                request,
                state,
                system_prompt=system_prompt,
                messages=messages,
            ),
            [],
        )

    async def run_events(
        self, task: str, context: Any = None, *, images: Any = None
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """Run a short companion interaction as a bounded event stream."""

        if self.runtime is None:
            raise RuntimeError(
                "BoundedConversationLoop requires bind_runtime() before run_events()"
            )
        request = self.runtime.request
        state = self.runtime.state
        services = self._services()

        task_text = request.task or task
        yield {"type": "start", "task": task_text, "profile": request.profile_name}

        if not task_text.strip():
            profile_name = request.profile_name or "social_companion"
            content = f"Switched to profile `{profile_name}`."
            services.conversation.add_assistant_turn(state, content)
            state.stop_reason = "profile_switched"
            yield {
                "type": "final_result",
                "content": content,
                "steps": 0,
                "tool_calls": 0,
            }
            return

        services.conversation.mark_task_start(state)
        services.conversation.add_user_turn(state, task_text)

        max_steps = self._max_steps_for(request, state)
        tool_call_count = 0
        content = ""

        for step in range(1, max_steps + 1):
            state.current_step = step
            yield {"type": "step_start", "step": step, "max_steps": max_steps}

            system_prompt, messages = self._build_prompt(request, state, services)
            content, tool_calls = await self._call_model(
                request=request,
                state=state,
                services=services,
                system_prompt=system_prompt,
                messages=messages,
                allow_tools=True,
            )
            yield {
                "type": "thinking",
                "content": content,
                "has_tool_calls": bool(tool_calls),
            }

            if not tool_calls:
                services.conversation.add_assistant_turn(state, content)
                state.stop_reason = "completed"
                state.terminal_event = {
                    "type": "final_result",
                    "content": content,
                    "steps": step,
                    "tool_calls": tool_call_count,
                }
                yield state.terminal_event
                return

            services.conversation.add_assistant_turn(
                state,
                content,
                tool_calls=tool_calls,
            )
            tool_call_count += len(tool_calls)
            if services.tool_runtime is None:
                raise RuntimeError(
                    "BoundedConversationLoop requires LoopServices.tool_runtime "
                    "when the model requests tool calls"
                )
            async for event in services.tool_runtime.process_tool_calls(
                request,
                state,
                tool_calls,
            ):
                yield event
            yield {
                "type": "step_complete",
                "step": step,
                "tool_calls_this_step": len(tool_calls),
                "total_tool_calls": tool_call_count,
            }

        system_prompt, messages = self._build_prompt(request, state, services)
        content, _ = await self._call_model(
            request=request,
            state=state,
            services=services,
            system_prompt=system_prompt,
            messages=messages,
            allow_tools=False,
        )
        services.conversation.add_assistant_turn(state, content)
        state.stop_reason = "completed"
        state.terminal_event = {
            "type": "final_result",
            "content": content,
            "steps": max_steps,
            "tool_calls": tool_call_count,
        }
        yield state.terminal_event


class FixedWorkflowLoop(LoopStrategy):
    """Event-native loop for explicit workflow/state-machine profiles.

    This strategy is for profiles where control flow is mostly known before the
    run starts, such as interviews, guided forms, or deterministic workflows.
    A ``WorkflowRuntime`` supplies validation, step definitions, per-step work,
    optional early-stop logic, and finalization. The loop's job is to normalize
    that workflow into the shared event vocabulary.

    Streaming contract:
    - emits ``start`` and an initial ``workflow_status``;
    - emits ``workflow_status`` + ``step_start`` before each workflow step;
    - emits ``step_complete`` after each step result;
    - emits a final ``workflow_status`` and terminal ``final_result`` when the
      workflow completes, or ``error`` when required workflow services are
      missing/invalid.

    Keep workflow-specific policy inside the injected ``WorkflowRuntime``.
    This class should remain a generic adapter from workflow state to Copanion's
    canonical event stream.
    """

    name = "fixed_workflow"

    def _workflow_status_event(
        self,
        *,
        request: RunRequest,
        state: RunState,
        steps: list[Any],
        active_index: Optional[int] = None,
        completed_count: Optional[int] = None,
    ) -> Dict[str, Any]:
        normalized_steps: list[Dict[str, Any]] = []
        for index, step_def in enumerate(steps, start=1):
            if isinstance(step_def, dict):
                step_id = str(step_def.get("id") or f"step_{index}")
                label = str(
                    step_def.get("description")
                    or step_def.get("label")
                    or step_def.get("name")
                    or step_id
                )
                raw_status = str(step_def.get("status") or "todo")
            else:
                step_id = str(getattr(step_def, "id", f"step_{index}"))
                label = str(
                    getattr(step_def, "description", None)
                    or getattr(step_def, "label", None)
                    or getattr(step_def, "name", None)
                    or step_id
                )
                raw_status = str(getattr(step_def, "status", "todo"))
            status = raw_status
            if active_index is not None:
                if index < active_index:
                    status = "done"
                elif index == active_index:
                    status = "doing"
            elif completed_count is not None and index <= completed_count:
                status = "done"
            normalized_steps.append(
                {
                    "id": str(index),
                    "step_id": step_id,
                    "status": status,
                    "label": label,
                }
            )
        complete = sum(
            1 for step in normalized_steps
            if step.get("status") in {"done", "skipped", "skip"}
        )
        return {
            "type": "workflow_status",
            "workflow": {
                "id": request.metadata.get("workflow")
                or request.profile_name
                or self.name,
                "goal": request.task,
                "loop": self.name,
            },
            "steps": normalized_steps,
            "progress": {
                "completed": complete,
                "total": len(normalized_steps),
                "label": (
                    f"{complete}/{len(normalized_steps)} workflow steps"
                    if normalized_steps
                    else ""
                ),
            },
            "current_step": active_index,
            "profile": request.profile_name,
        }

    async def run_events(
        self, task: str, context: Any = None, *, images: Any = None
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """Run an injected workflow runtime and stream status/step events."""

        if self.runtime is None:
            raise RuntimeError(
                "FixedWorkflowLoop requires bind_runtime() before run_events()"
            )
        request = self.runtime.request
        state = self.runtime.state
        services = self._services()
        workflow = services.workflow_runtime

        yield {"type": "start", "task": request.task, "profile": request.profile_name}
        if workflow is None:
            message = (
                "FixedWorkflowLoop requires LoopServices.workflow_runtime before "
                "it can run."
            )
            state.stop_reason = "missing_workflow_runtime"
            yield {"type": "error", "message": message}
            return

        validate = getattr(workflow, "validate_requirements", None)
        if callable(validate):
            errors = validate(request, state, services)
            if errors:
                message = "; ".join(str(error) for error in errors)
                state.stop_reason = "workflow_requirements_failed"
                yield {"type": "error", "message": message}
                return

        services.conversation.mark_task_start(state)
        services.conversation.add_user_turn(state, request.task)

        get_steps = getattr(workflow, "get_steps", None)
        steps = list(get_steps(request, state) if callable(get_steps) else [])
        if not steps:
            message = "FixedWorkflowLoop received no workflow steps."
            state.stop_reason = "empty_workflow"
            yield {"type": "error", "message": message}
            return

        outputs: list[str] = []
        yield self._workflow_status_event(
            request=request,
            state=state,
            steps=steps,
        )
        for index, step_def in enumerate(steps, start=1):
            state.current_step = index
            step_id = (
                step_def.get("id")
                if isinstance(step_def, dict)
                else getattr(step_def, "id", f"step_{index}")
            )
            yield self._workflow_status_event(
                request=request,
                state=state,
                steps=steps,
                active_index=index,
            )
            yield {"type": "step_start", "step": index, "workflow_step": step_id}

            run_step = getattr(workflow, "run_step", None)
            if not callable(run_step):
                message = "Workflow runtime does not implement run_step()."
                state.stop_reason = "workflow_runtime_invalid"
                yield {"type": "error", "message": message}
                return
            result = await run_step(request, state, step_def, services)
            outputs.append(str(result or ""))
            yield {
                "type": "step_complete",
                "step": index,
                "workflow_step": step_id,
                "output": result,
            }

            should_stop = getattr(workflow, "should_stop", None)
            if callable(should_stop) and should_stop(request, state, step_def, result):
                state.stop_reason = "workflow_stopped"
                break

        finalizer = getattr(workflow, "finalize", None)
        if callable(finalizer):
            final = await finalizer(request, state, outputs, services)
        else:
            final = "\n".join(output for output in outputs if output)
        yield self._workflow_status_event(
            request=request,
            state=state,
            steps=steps,
            completed_count=len(outputs),
        )
        services.conversation.add_assistant_turn(state, str(final or ""))
        state.terminal_event = {
            "type": "final_result",
            "content": str(final or ""),
            "steps": state.current_step,
            "tool_calls": 0,
        }
        if state.stop_reason is None:
            state.stop_reason = "completed"
        yield state.terminal_event

# ── Strategy registry / selection ────────────────────────────────────────

_STRATEGIES: Dict[str, type] = {
    ReActLoop.name: ReActLoop,
    BoundedConversationLoop.name: BoundedConversationLoop,
    FixedWorkflowLoop.name: FixedWorkflowLoop,
}


def available_strategies() -> tuple:
    """Return registered loop strategy names."""

    return tuple(_STRATEGIES.keys())


def build_loop_strategy(agent: Any, name: Optional[str]) -> "LoopStrategy":
    """Construct the loop strategy named *name* for *agent*.

    Falls back to ``ReActLoop`` for an empty/unknown name (with a warning), so a
    bad config value can never prevent the agent from running.
    """
    key = (name or "react").strip().lower()
    cls = _STRATEGIES.get(key)
    if cls is None:
        logger.warning(
            f"Unknown AGENT_LOOP_STRATEGY={name!r}; falling back to 'react'. "
            f"Available: {', '.join(available_strategies())}"
        )
        cls = ReActLoop
    return cls(agent)


class AgentLoop:
    """Owns the active :class:`LoopStrategy` and exposes the event stream.

    ``Agent.run_events`` delegates here; this class selects the strategy (from
    the ``AGENT_LOOP_STRATEGY`` setting or an explicit override) and forwards
    its events. The agent remains a facade over whichever strategy is active.

    This is the strategy boundary for the framework. It resolves profiles,
    creates ``RunRequest`` / ``RunState`` / ``LoopServices``, enriches the
    ``start`` event with runtime metadata, and records terminal state. It should
    not grow profile-specific behavior; put that in profiles, services, or a
    concrete ``LoopStrategy``.
    """

    def __init__(
        self,
        agent: Any,
        config: Optional[AgentLoopConfig] = None,
        *,
        strategy: Optional["LoopStrategy"] = None,
        strategy_name: Optional[str] = None,
    ):
        self.agent = agent
        self.config = config or AgentLoopConfig()
        self._explicit_strategy = strategy is not None
        if strategy is not None:
            self.strategy = strategy
        else:
            if strategy_name is None:
                try:
                    from copanion.utils.config import get_settings

                    strategy_name = getattr(get_settings(), "agent_loop_strategy", "react")
                except Exception:
                    strategy_name = "react"
            self.strategy = build_loop_strategy(agent, strategy_name)
        self.current_request: Optional[RunRequest] = None
        self.current_state: Optional[RunState] = None
        self.current_runtime: Optional[RunRuntime] = None
        self.services: Optional[LoopServices] = None
        logger.debug(f"AgentLoop using strategy: {self.strategy.name}")

    @property
    def strategy_name(self) -> str:
        return self.strategy.name

    def _runtime_event_context(
        self,
        request: RunRequest,
        profile: AgentProfile,
        services: LoopServices,
    ) -> Dict[str, Any]:
        allowed_tools = getattr(self.agent, "_active_profile_allowed_tools", None)
        allowed_count = len(allowed_tools) if allowed_tools is not None else None
        return {
            "run_id": request.run_id,
            "session_id": request.session_id,
            "profile": profile.name,
            "loop": request.loop_name,
            "prompt_policy": profile.prompt_policy,
            "tool_packs": list(profile.tool_packs),
            "memory_policy": profile.memory_policy,
            "guard_policy": profile.guard_policy,
            "completion_policy": profile.completion_policy,
            "max_steps": profile.max_steps,
            "profile_switched": bool(request.metadata.get("profile_switched")),
            "external_context": bool(request.metadata.get("external_context")),
            "tool_filtering": allowed_tools is not None,
            "allowed_tool_count": allowed_count,
            "services": {
                "prompts": services.prompts is not None,
                "tool_runtime": services.tool_runtime is not None,
                "completion": services.completion is not None,
                "run_factory": services.run_factory is not None,
                "workflow_runtime": services.workflow_runtime is not None,
            },
        }

    def _enrich_start_event(
        self,
        event: Dict[str, Any],
        *,
        request: RunRequest,
        profile: AgentProfile,
        services: LoopServices,
    ) -> Dict[str, Any]:
        enriched = dict(event)
        runtime = self._runtime_event_context(request, profile, services)
        enriched.setdefault("profile", runtime["profile"])
        enriched.setdefault("loop", runtime["loop"])
        enriched.setdefault("prompt_policy", runtime["prompt_policy"])
        enriched.setdefault("tool_packs", runtime["tool_packs"])
        enriched.setdefault("guard_policy", runtime["guard_policy"])
        enriched.setdefault("completion_policy", runtime["completion_policy"])
        enriched["runtime"] = runtime
        return enriched

    def _build_runtime(
        self,
        task: str,
        context: Any = None,
        *,
        images: Any = None,
    ) -> tuple[RunRequest, RunState, LoopServices, str, AgentProfile]:
        """Create the explicit run vocabulary for the active strategy.

        This is intentionally a compatibility wrapper: production still builds
        Agent-backed service adapters today, while strategies consume
        ``RunRequest`` / ``RunState`` / ``LoopServices`` rather than reaching
        through the Agent facade.
        """

        run_context = context if context is not None else getattr(self.agent, "context", None)
        if run_context is None:
            from copanion.core.context import Context

            run_context = Context()

        execution = getattr(self.agent, "_exec_ctx", None)
        session_id = getattr(self.agent, "_session_id", None) or getattr(
            execution, "session_id", None
        )
        if execution is None:
            from copanion.core.execution_context import ExecutionContext

            execution = ExecutionContext(
                session_id=session_id or "default",
                cwd=getattr(self.agent, "cwd", None) or os.getcwd(),
            )

        try:
            settings = get_settings()
        except Exception:
            settings = None
        current_profile = getattr(self.agent, "_active_profile_name", None)
        profile, effective_task, switched = select_profile(
            task=task,
            settings=settings,
            current_profile=current_profile,
        )
        if switched:
            setattr(self.agent, "_active_profile_name", profile.name)
        elif current_profile is None:
            setattr(self.agent, "_active_profile_name", profile.name)
        loop_name = self.strategy.name if self._explicit_strategy else profile.loop_name

        request = RunRequest(
            task=effective_task,
            session_id=session_id,
            profile_name=profile.name,
            loop_name=loop_name,
            context=run_context,
            images=images,
            metadata={
                "external_context": context is not None,
                "profile_switched": switched,
                "profile": profile,
                "prompt_policy": profile.prompt_policy,
                "tool_packs": profile.tool_packs,
                "memory_policy": profile.memory_policy,
                "guard_policy": profile.guard_policy,
                "completion_policy": profile.completion_policy,
                "temperature": getattr(self.agent, "temperature", None),
            },
        )
        state = RunState(request=request, context=run_context, execution=execution)
        services = LoopServices.for_agent(self.agent, profile=profile)
        state.metadata["prompt_composer"] = services.metadata.get("prompt_composer")
        state.metadata["profile"] = profile
        state.metadata["runtime"] = {
            "profile": profile.name,
            "loop": loop_name,
            "prompt_policy": profile.prompt_policy,
            "tool_packs": profile.tool_packs,
            "memory_policy": profile.memory_policy,
            "guard_policy": profile.guard_policy,
            "completion_policy": profile.completion_policy,
        }
        return request, state, services, effective_task, profile

    def _progress_reporter(self) -> Any:
        reporter = getattr(self.agent, "_progress_reporter", None)
        if reporter is None:
            from copanion.core.progress_report import ProgressReporter

            reporter = ProgressReporter(self.agent)
            self.agent._progress_reporter = reporter
        return reporter

    def _progress_events(
        self,
        *,
        task: str,
        state: RunState,
        trigger: str,
    ) -> list[Dict[str, Any]]:
        try:
            reporter = self._progress_reporter()
            events = list(
                reporter.maybe_auto_report(
                    task=task,
                    step=int(state.current_step or 0),
                    start_time=state.started_at,
                    trigger=trigger,
                )
            )
            for event in events:
                reporter.record_enqueued(event, channel="agent_event_stream")
            return events
        except Exception:
            logger.debug("progress report generation failed", exc_info=True)
            return []

    async def _strategy_events_with_progress(
        self,
        *,
        task: str,
        state: RunState,
        context: Any,
        images: Any,
    ) -> AsyncGenerator[Dict[str, Any], None]:
        """Add a clock heartbeat only when timed reporting is explicitly enabled."""
        reporter = self._progress_reporter()
        execution = getattr(state, "execution", None)
        is_subagent = int(getattr(execution, "subagent_depth", 0) or 0) > 0
        if not reporter.auto_enabled() or is_subagent:
            async for event in self.strategy.run_events(task, context, images=images):
                if isinstance(event, dict) and event.get("type") in {
                    "stopping", "final_result", "error", "aborted",
                }:
                    reporter.mark_finalizing()
                yield event
            return
        try:
            heartbeat = max(
                0.05,
                float(
                    getattr(
                        get_settings(),
                        "progress_report_heartbeat_seconds",
                        60.0,
                    )
                    or 60.0
                ),
            )
        except Exception:
            heartbeat = 60.0

        stream = self.strategy.run_events(task, context, images=images).__aiter__()
        pending: Optional[asyncio.Task[Any]] = None
        next_tick = time.monotonic() + heartbeat
        try:
            while True:
                if pending is None:
                    pending = asyncio.create_task(stream.__anext__())
                timeout = max(0.0, next_tick - time.monotonic())
                done, _ = await asyncio.wait({pending}, timeout=timeout)
                if not done:
                    for event in self._progress_events(
                        task=task,
                        state=state,
                        trigger="heartbeat",
                    ):
                        yield event
                    now = time.monotonic()
                    while next_tick <= now:
                        next_tick += heartbeat
                    continue
                try:
                    event = pending.result()
                except StopAsyncIteration:
                    return
                pending = None
                if isinstance(event, dict) and event.get("type") in {
                    "stopping",
                    "final_result",
                    "error",
                    "aborted",
                }:
                    self._progress_reporter().mark_finalizing()
                yield event
        finally:
            if pending is not None and not pending.done():
                pending.cancel()
                with suppress(asyncio.CancelledError):
                    await pending
            close = getattr(stream, "aclose", None)
            if callable(close):
                await close()

    async def run_events(
        self,
        task: str,
        context: Any = None,
        *,
        images: Any = None,
    ) -> AsyncGenerator[Dict[str, Any], None]:
        request, state, services, effective_task, profile = self._build_runtime(
            task,
            context,
            images=images,
        )
        self.current_request = request
        self.current_state = state
        self.services = services
        if not self._explicit_strategy and self.strategy.name != request.loop_name:
            self.strategy = build_loop_strategy(self.agent, request.loop_name)
            logger.debug(
                f"AgentLoop switched strategy for profile {profile.name}: "
                f"{self.strategy.name}"
            )
        self.strategy.bind_runtime(request, state, services)
        self.current_runtime = self.strategy.runtime

        execution = state.execution
        if getattr(execution, "subagent_depth", 0) == 0:
            timeout_seconds = float(getattr(self.agent, "timeout", 0) or 0)
            if timeout_seconds > 0:
                try:
                    reserve_cap = float(
                        getattr(
                            get_settings(),
                            "agent_timeout_finalization_reserve_seconds",
                            _MAX_TIMEOUT_FINALIZATION_RESERVE_SECONDS,
                        )
                        or 0
                    )
                except Exception:
                    reserve_cap = _MAX_TIMEOUT_FINALIZATION_RESERVE_SECONDS
                execution.deadline = ExecutionDeadline(
                    total_seconds=timeout_seconds,
                    closure_reserve_seconds=closure_reserve_seconds(
                        timeout_seconds,
                        reserve_cap,
                    ),
                )
            else:
                execution.deadline = None
        execution.metadata["run_tool_event_counts"] = {
            "starts": 0,
            "results": 0,
            "errors": 0,
            "profile_blocked": 0,
            "framework_forced_starts": 0,
            "aborted": 0,
        }
        execution.metadata["subagent_tool_calls"] = 0
        if getattr(execution, "subagent_depth", 0) == 0:
            clear_time = getattr(self.agent, "_clear_time_awareness", None)
            if callable(clear_time):
                clear_time()
            execution.metadata["time_reference_allowed"] = False
            self.agent._current_run_created_at = request.created_at

        reporter = self._progress_reporter()
        reporter.start_task(task=effective_task, start_time=state.started_at)

        terminal_cleaned = False
        from copanion.core.model_usage import bind_model_usage_accountant

        accountant = getattr(self.agent, "_account_llm_cost", None)
        def new_usage_scope():
            return (
                bind_model_usage_accountant(accountant)
                if callable(accountant)
                else nullcontext()
            )

        usage_scope = new_usage_scope()
        usage_scope.__enter__()
        try:
            async for event in self._strategy_events_with_progress(
                task=effective_task,
                state=state,
                context=context,
                images=images,
            ):
                if isinstance(event, dict):
                    event_type = event.get("type")
                    counts = execution.metadata["run_tool_event_counts"]
                    if event_type == "tool_start":
                        counts["starts"] += 1
                        if event.get("framework_forced"):
                            counts["framework_forced_starts"] += 1
                    elif event_type == "tool_result":
                        counts["results"] += 1
                    elif event_type == "tool_error":
                        counts["errors"] += 1
                        if event.get("profile_blocked"):
                            counts["profile_blocked"] += 1
                        if event.get("aborted"):
                            counts["aborted"] += 1
                    if event.get("type") == "start":
                        event = self._enrich_start_event(
                            event,
                            request=request,
                            profile=profile,
                            services=services,
                        )
                    if event.get("type") == "step_start":
                        try:
                            state.current_step = int(event.get("step") or state.current_step)
                        except (TypeError, ValueError):
                            pass
                    if event.get("type") in {"final_result", "error", "aborted"}:
                        runtime = self.strategy.runtime
                        outcome = getattr(runtime, "final_outcome", None)
                        if outcome is None and runtime is not None:
                            event_type = str(event.get("type") or "")
                            terminal_success = bool(
                                event.get("success", event_type == "final_result")
                            )
                            terminal_reason = str(
                                event.get("reason")
                                or state.stop_reason
                                or (
                                    "completed"
                                    if terminal_success
                                    else event_type or "failed"
                                )
                            )
                            outcome = FinalOutcome(
                                success=terminal_success,
                                reason=terminal_reason,
                                content=str(
                                    event.get("content")
                                    or event.get("message")
                                    or ""
                                ),
                                metadata={
                                    "step": int(
                                        event.get("steps")
                                        or event.get("step")
                                        or state.current_step
                                        or 0
                                    ),
                                    "tool_call_count": int(
                                        event.get("tool_calls") or 0
                                    ),
                                    "start_time": state.started_at,
                                },
                            )
                            await runtime.finalize(outcome)
                        effective_success = execution.metadata.pop(
                            "lifecycle_effective_success",
                            getattr(outcome, "success", False),
                        )
                        terminal_success = bool(effective_success)
                        terminal_reason = str(
                            execution.metadata.pop(
                                "lifecycle_effective_reason", ""
                            )
                            or getattr(outcome, "reason", "")
                            or event.get("reason")
                            or (
                                "completed"
                                if terminal_success
                                else event.get("type") or "failed"
                            )
                        )
                        event["success"] = terminal_success
                        event["reason"] = terminal_reason
                        start_index = getattr(state.context, "_task_action_start_index", 0)
                        telemetry = {
                            "parent_model_requested_tool_calls": int(
                                event.get("tool_calls")
                                or execution.metadata.get(
                                    "parent_model_requested_tool_calls",
                                    0,
                                )
                                or 0
                            ),
                            "parent_recorded_tool_executions": len(
                                state.context.action_history[start_index:]
                            ),
                            "emitted_tool_starts": counts["starts"],
                            "emitted_tool_results": counts["results"],
                            "emitted_tool_errors": counts["errors"],
                            "total_emitted_tool_events": (
                                counts["starts"]
                                + counts["results"]
                                + counts["errors"]
                            ),
                            "profile_blocked_tool_calls": counts["profile_blocked"],
                            "framework_forced_tool_starts": counts[
                                "framework_forced_starts"
                            ],
                            "aborted_tool_calls": counts["aborted"],
                            "subagent_tool_calls": int(
                                execution.metadata.get("subagent_tool_calls") or 0
                            ),
                        }
                        execution.metadata["run_telemetry"] = telemetry
                        event["telemetry"] = telemetry
                        state.terminal_event = event
                        state.stop_reason = terminal_reason
                        service = getattr(execution, "time_awareness", None)
                        if service is not None and getattr(execution, "subagent_depth", 0) == 0:
                            if terminal_success:
                                persisted = await service.finish()
                                if not persisted:
                                    logger.warning(
                                        "Time-awareness completion checkpoint "
                                        "degraded"
                                    )
                            else:
                                await service.interrupt()
                        terminal_cleaned = True
                usage_scope.__exit__(None, None, None)
                usage_scope = None
                yield event
                usage_scope = new_usage_scope()
                usage_scope.__enter__()
        finally:
            if usage_scope is not None:
                usage_scope.__exit__(None, None, None)
            reporter.mark_finalizing()
            service = getattr(execution, "time_awareness", None)
            if (
                not terminal_cleaned
                and service is not None
                and getattr(execution, "subagent_depth", 0) == 0
            ):
                await service.interrupt()
