"""Runtime guard contracts and compatibility adapters."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol

from loguru import logger


_WORKFLOW_HEARTBEAT_INTERVAL_SECONDS = 60.0
_WORKFLOW_HEARTBEAT_FAILURE_RETRY_SECONDS = 5.0
_UNBOUNDED_SOFT_CLOSURE_MAX_STEPS = 100


@dataclass(frozen=True)
class UsageSnapshot:
    """Provider usage facts that guards can inspect after a model call.

    The type is deliberately provider-neutral so budget/safety policies do not
    need to know which LLM client produced the numbers.
    """

    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_prompt_tokens: int = 0
    cost_usd: float = 0.0
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PlanningUpdate:
    """Structured notification that a plan changed or made progress.

    Future guards can use this to detect stalled workflows or suspicious plan
    churn without coupling directly to the planner implementation.
    """

    kind: str
    progress_signal: str = "unknown"
    metadata: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class GuardDecision:
    """Decision returned by guard checkpoints.

    Loops treat guards as policy decisions, not exceptions. A guard can allow
    execution to continue, ask the loop to retry in future implementations, or
    stop with a reason and metadata that can be surfaced as an event or summary
    instruction.
    """

    action: str = "continue"  # continue, retry, stop
    reason: str = ""
    message: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)

    @property
    def should_stop(self) -> bool:
        return self.action == "stop"


def user_abort_decision(step: int = 0) -> GuardDecision:
    """The stop decision for a user abort (Stop button / ``Agent.abort()``).

    Single source for the two messages every abort path records, so a run
    stopped during setup or in the middle of a model call leaves the same
    conversation history as one stopped at a step boundary.
    """
    return GuardDecision(
        action="stop",
        reason="aborted",
        message="Understood! Task aborted. I'm ready for your next task.",
        metadata={
            "step": step,
            "user_message": (
                "[[AGENT_HINT: Abort]] Stop executing, I don't want the "
                "results now and will assign a new task."
            ),
        },
    )


class RuntimeGuards(Protocol):
    """Policy checkpoints around model/tool/planning work.

    Guard implementations own budget, abort, timeout, max-step, and future
    safety limits. Loop strategies call these checkpoints at stable moments so
    stopping policy can evolve without editing each strategy body.
    """

    async def before_step(self, request: Any, state: Any) -> GuardDecision: ...

    async def after_model_call(
        self, request: Any, state: Any, usage: UsageSnapshot
    ) -> GuardDecision: ...

    async def after_tool_batch(self, request: Any, state: Any) -> GuardDecision: ...

    async def after_planning_update(
        self, request: Any, state: Any, update: PlanningUpdate
    ) -> GuardDecision: ...

    def check_abort(self, state: Any) -> GuardDecision: ...


class DefaultRuntimeGuards:
    """No-op guard implementation for tests and simple non-Agent runtimes.

    It lets proof loops run with a complete service bundle while opting out of
    budget, abort, timeout, and max-step enforcement.
    """

    async def before_step(self, request: Any, state: Any) -> GuardDecision:
        return GuardDecision()

    async def after_model_call(
        self, request: Any, state: Any, usage: UsageSnapshot
    ) -> GuardDecision:
        return GuardDecision()

    async def after_tool_batch(self, request: Any, state: Any) -> GuardDecision:
        return GuardDecision()

    async def after_planning_update(
        self, request: Any, state: Any, update: PlanningUpdate
    ) -> GuardDecision:
        return GuardDecision()

    def check_abort(self, state: Any) -> GuardDecision:
        return GuardDecision()


class AgentRuntimeGuards:
    """Compatibility guard service over current Agent stop policies.

    It enforces profile-aware max steps, user aborts, cost-budget breaches, and
    effective deadlines using the same Agent fields that the monolithic loop
    used before the refactor. Before deadline exhaustion it emits a one-time
    advisory transition into bounded finalization. The return value is a
    ``GuardDecision`` so loops can share one guidance/stop/summarize path.
    """

    def __init__(self, agent: Any, *, profile: Any = None) -> None:
        self.agent = agent
        self.profile = profile

    def _abort_decision(self, state: Any) -> GuardDecision:
        if not getattr(self.agent, "_abort_flag", False):
            return GuardDecision()
        return user_abort_decision(int(getattr(state, "current_step", 0) or 0))

    def check_abort(self, state: Any) -> GuardDecision:
        """Abort-only checkpoint for the moments between step boundaries.

        ``before_step`` sees a Stop only at the top of a step. The loop also
        asks here right after setup and around its model calls, so a Stop
        pressed in those windows ends the run instead of being answered first.
        """
        return self._abort_decision(state)

    def _cost_budget_decision(self, state: Any) -> GuardDecision:
        meter = getattr(getattr(self.agent, "_exec_ctx", None), "budget", None)
        if meter is None or not getattr(meter, "enabled", False):
            return GuardDecision()
        if not meter.would_exceed():
            return GuardDecision()
        step = int(getattr(state, "current_step", 0) or 0)
        snap = meter.snapshot()
        hard = meter.is_hard_exceeded() or (
            getattr(
                getattr(self.agent, "_budget_controller", None),
                "breach_behavior",
                "",
            )
            == "hard"
        )
        if not getattr(self.agent, "_budget_breach_announced", False):
            self.agent._budget_breach_announced = True
            logger.warning(
                f"[budget] ceiling reached: spent ${snap['spent']:.2f} "
                f"of ${snap['ceiling']:.2f} — "
                f"{'aborting' if hard else 'summarizing'}"
            )
        return GuardDecision(
            action="stop",
            reason="budget_hard_stop" if hard else "budget",
            metadata={
                "budget": snap,
                "hard": hard,
                "step": step,
                "event": {
                    "type": "budget",
                    "spent": snap["spent"],
                    "ceiling": snap["ceiling"],
                    "remaining": snap["remaining"],
                    "step": step,
                    "action": "abort" if hard else "summarize",
                },
            },
        )

    def _enter_soft_time_closure(
        self,
        state: Any,
        *,
        total_seconds: float,
        elapsed_seconds: float,
    ) -> GuardDecision:
        execution = getattr(state, "execution", None)
        metadata = getattr(execution, "metadata", {})
        if metadata.get("_soft_time_closure"):
            return GuardDecision()

        metadata["_soft_time_closure"] = True
        metadata["_soft_time_closure_started_step"] = int(
            getattr(state, "current_step", 0) or 0
        )
        sync_deadline = getattr(self.agent, "_sync_execution_deadline", None)
        if callable(sync_deadline):
            sync_deadline()
        else:
            deadline = getattr(execution, "deadline", None)
            if deadline is not None:
                deadline.disable()

        deadline = getattr(execution, "deadline", None)
        source = str(metadata.get("_execution_deadline_source") or "")
        if (
            deadline is not None
            and getattr(deadline, "active", True)
            and source == "operational_timeout"
            and deadline.snapshot().remaining_seconds <= 0
        ):
            return GuardDecision(
                action="stop",
                reason="timeout",
                metadata={
                    "total_seconds": deadline.snapshot().total_seconds,
                    "elapsed_seconds": deadline.snapshot().elapsed_seconds,
                    "step": getattr(state, "current_step", 0),
                    "deadline_source": "operational_timeout",
                },
            )

        return GuardDecision(
            reason="soft_time_closure",
            message=(
                "[[AGENT_HINT: Soft Time Closure]] The expected wall-clock "
                'budget is exhausted. Stop broad exploration or expansion of '
                "experiments. Re-read the user's request and shift the focus "
                'to completing the task. If the user requests a paper, '
                'complete writing, revision, review, and final delivery '
                'promptly while maintaining the established paper quality '
                'standards. Do not compromise writing quality due to time '
                'pressure. Do not stop with unfinished required steps. '
                'Continue the existing durable plan from its first incomplete '
                'required step '
                "using the shortest complete path: make only necessary bounded "
                "repairs, run required validation/export/review checks, update "
                "workflow state, and finish as soon as the deterministic "
                "terminal contract passes. For execute_command, declare the "
                "matching closure_purpose; shell calls without a bounded closure "
                "purpose are blocked. Cost and operational safety limits remain "
                "hard."
            ),
            metadata={
                "total_seconds": total_seconds,
                "elapsed_seconds": elapsed_seconds,
                "step": getattr(state, "current_step", 0),
                "deadline_source": "typed_time",
            },
        )

    def _time_budget_decision(self, state: Any) -> GuardDecision:
        execution = getattr(state, "execution", None)
        metadata = getattr(execution, "metadata", {})
        deadline = getattr(execution, "deadline", None)
        if deadline is not None and getattr(deadline, "active", True):
            snapshot = deadline.snapshot()
            if snapshot.remaining_seconds > 0:
                return GuardDecision()
            source = str(
                metadata.get(
                    "_execution_deadline_source", ""
                )
            )
            if source == "typed_time":
                return self._enter_soft_time_closure(
                    state,
                    total_seconds=snapshot.total_seconds,
                    elapsed_seconds=snapshot.elapsed_seconds,
                )
            return GuardDecision(
                action="stop",
                reason="timeout",
                metadata={
                    "total_seconds": snapshot.total_seconds,
                    "elapsed_seconds": snapshot.elapsed_seconds,
                    "step": getattr(state, "current_step", 0),
                    "deadline_source": source or "operational_timeout",
                },
            )

        if metadata.get("_soft_time_closure"):
            return GuardDecision()
        service = getattr(execution, "time_awareness", None)
        snapshot = service.snapshot() if service is not None else None
        if snapshot is None or snapshot.remaining_seconds > 0:
            return GuardDecision()
        return self._enter_soft_time_closure(
            state,
            total_seconds=snapshot.total_seconds,
            elapsed_seconds=snapshot.elapsed_seconds,
        )

    @staticmethod
    def _deadline_finalization_decision(state: Any) -> GuardDecision:
        """Emit one advisory phase transition before the hard deadline."""

        execution = getattr(state, "execution", None)
        if execution is None or getattr(execution, "subagent_depth", 0) > 0:
            return GuardDecision()
        metadata = getattr(execution, "metadata", {})

        deadline = getattr(execution, "deadline", None)
        deadline_snapshot = None
        if deadline is not None and getattr(deadline, "active", True):
            deadline_snapshot = deadline.snapshot()
            if (
                deadline_snapshot.remaining_seconds <= 0
                or deadline_snapshot.in_finalization_floor
            ):
                return GuardDecision()

        service = getattr(execution, "time_awareness", None)
        in_typed_window = False
        typed_window = getattr(service, "in_finalization_window", None)
        if callable(typed_window):
            try:
                in_typed_window = bool(typed_window())
            except Exception:
                in_typed_window = False
        in_closure_reserve = bool(
            deadline_snapshot is not None
            and deadline_snapshot.in_closure_reserve
        )
        source = str(metadata.get("_execution_deadline_source") or "")
        if source == "typed_time":
            in_finalization_window = in_typed_window or in_closure_reserve
        elif source == "operational_timeout":
            in_finalization_window = in_closure_reserve
        elif deadline_snapshot is None:
            in_finalization_window = in_typed_window
        else:
            # An unclassified enforceable deadline uses its own closure reserve
            # rather than a potentially non-effective advisory ledger.
            in_finalization_window = in_closure_reserve
        if not in_finalization_window:
            metadata.pop("_deadline_finalization_hint_sent", None)
            return GuardDecision()
        if metadata.get("_deadline_finalization_hint_sent"):
            return GuardDecision()

        metadata["_deadline_finalization_hint_sent"] = True
        source = source or (
            "typed_time" if deadline_snapshot is None else "operational_timeout"
        )
        remaining_seconds = (
            deadline_snapshot.remaining_seconds
            if deadline_snapshot is not None
            else None
        )
        return GuardDecision(
            reason="deadline_finalization",
            message=(
                "[[AGENT_HINT: Deadline Finalization]] The task has entered its "
                'protected finishing window. Stop broad exploration or '
                "expansion of experiments. Re-read the user's request and "
                'shift the focus to completing the task. If the user requests '
                'a paper, complete writing, revision, review, and final '
                'delivery promptly while maintaining the established paper '
                'quality standards. Do not compromise writing quality due to '
                'time pressure. Preserve resumable checkpoints. Do not invent '
                'missing evidence. '
                "If a required check cannot fit, report it precisely in the final "
                "response. The hard deadline remains active."
            ),
            metadata={
                "deadline_source": source,
                "remaining_seconds": remaining_seconds,
                "step": getattr(state, "current_step", 0),
            },
        )

    async def _heartbeat_workflow_state(self, state: Any) -> None:
        execution = getattr(state, "execution", None)
        executor = getattr(self.agent, "skill_executor", None)
        async_hook = getattr(executor, "run_workflow_heartbeat_hook_async", None)
        hook = getattr(executor, "run_workflow_heartbeat_hook", None)
        if execution is None or not (callable(async_hook) or callable(hook)):
            return
        deadline = getattr(execution, "deadline", None)
        if deadline is not None and deadline.snapshot().in_closure_reserve:
            return
        now = time.monotonic()
        last = float(execution.metadata.get("_workflow_heartbeat_at", 0.0) or 0.0)
        failed_at = float(
            execution.metadata.get("_workflow_heartbeat_failed_at", 0.0) or 0.0
        )
        if now - last < _WORKFLOW_HEARTBEAT_INTERVAL_SECONDS:
            return
        if now - failed_at < _WORKFLOW_HEARTBEAT_FAILURE_RETRY_SECONDS:
            return
        try:
            if callable(async_hook):
                await async_hook(workspace=execution.workspace_root)
            else:
                await asyncio.to_thread(hook, workspace=execution.workspace_root)
            execution.metadata["_workflow_heartbeat_at"] = time.monotonic()
            execution.metadata.pop("_workflow_heartbeat_failed_at", None)
        except asyncio.CancelledError:
            raise
        except Exception:
            execution.metadata["_workflow_heartbeat_failed_at"] = time.monotonic()
            logger.debug("Workflow heartbeat hook failed", exc_info=True)

    async def before_step(self, request: Any, state: Any) -> GuardDecision:
        execution = getattr(state, "execution", None)
        time_decision = self._time_budget_decision(state)
        if time_decision.should_stop:
            return time_decision
        finalization_decision = self._deadline_finalization_decision(state)

        step = int(getattr(state, "current_step", 0) or 0)
        agent_max_steps = int(getattr(self.agent, "max_steps", 0) or 0)
        profile_max_steps = int(getattr(self.profile, "max_steps", 0) or 0)
        max_steps = agent_max_steps
        if profile_max_steps > 0:
            max_steps = (
                min(agent_max_steps, profile_max_steps)
                if agent_max_steps > 0
                else profile_max_steps
            )
        if max_steps > 0 and step >= max_steps:
            return GuardDecision(
                action="stop",
                reason="max_steps",
                metadata={
                    "step": step,
                    "max_steps": max_steps,
                    "agent_max_steps": agent_max_steps,
                    "profile_max_steps": profile_max_steps or None,
                },
            )
        if (
            max_steps <= 0
            and execution.metadata.get("_soft_time_closure")
        ):
            started_step = int(
                execution.metadata.get(
                    "_soft_time_closure_started_step", step
                )
                or step
            )
            if step >= started_step + _UNBOUNDED_SOFT_CLOSURE_MAX_STEPS:
                return GuardDecision(
                    action="stop",
                    reason="max_steps",
                    metadata={
                        "step": step,
                        "max_steps": started_step
                        + _UNBOUNDED_SOFT_CLOSURE_MAX_STEPS,
                        "agent_max_steps": agent_max_steps,
                        "profile_max_steps": profile_max_steps or None,
                        "soft_time_closure_fallback": True,
                    },
                )

        abort_decision = self._abort_decision(state)
        if abort_decision.should_stop:
            return abort_decision
        budget_decision = self._cost_budget_decision(state)
        if budget_decision.should_stop:
            return budget_decision

        return time_decision if time_decision.message else finalization_decision

    async def after_model_call(
        self, request: Any, state: Any, usage: UsageSnapshot
    ) -> GuardDecision:
        time_decision = self._time_budget_decision(state)
        if time_decision.should_stop or time_decision.message:
            return time_decision
        abort_decision = self._abort_decision(state)
        if abort_decision.should_stop:
            return abort_decision
        return self._cost_budget_decision(state)

    async def after_tool_batch(self, request: Any, state: Any) -> GuardDecision:
        time_decision = self._time_budget_decision(state)
        if time_decision.should_stop:
            return time_decision
        if time_decision.message:
            return time_decision
        await self._heartbeat_workflow_state(state)
        time_decision = self._time_budget_decision(state)
        if time_decision.should_stop:
            return time_decision
        finalization_decision = self._deadline_finalization_decision(state)
        if finalization_decision.message:
            return finalization_decision

        deadline = getattr(getattr(state, "execution", None), "deadline", None)
        if deadline is not None and getattr(deadline, "active", True):
            return GuardDecision()

        # Compatibility fallback for callers that have not created the shared
        # monotonic deadline yet.
        timeout = float(getattr(self.agent, "timeout", 0) or 0)
        start_time_value = state.metadata.get("start_time")
        if start_time_value is None:
            start_time_value = getattr(state, "started_at", time.time())
        start_time = float(start_time_value)
        elapsed_time = time.time() - start_time
        if timeout > 0 and elapsed_time > timeout:
            return GuardDecision(
                action="stop",
                reason="timeout",
                metadata={
                    "timeout": timeout,
                    "elapsed_time": elapsed_time,
                    "step": getattr(state, "current_step", 0),
                },
            )
        return GuardDecision()

    async def after_planning_update(
        self, request: Any, state: Any, update: PlanningUpdate
    ) -> GuardDecision:
        return GuardDecision()
