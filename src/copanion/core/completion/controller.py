"""Completion/reflection control helpers for the agent loop."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Awaitable, Callable, Optional, Sequence

from loguru import logger

from copanion.core.budget_policy import BudgetPolicy
from copanion.core.completion.judge import CompletionJudge, ReflectFn
from copanion.core.completion.decision import (
    CompletionContext,
    CompletionDecision,
    CompletionStatus,
    ReflectionTriggerContext,
    ReflectionTriggerPolicy,
)
from copanion.core.continuation_planner import ContinuationPlanner, MemoryHintFn
from copanion.core.policy import PolicyAggregator, PolicyContext, PolicySignal
from copanion.core.completion.workflow_policy import WorkflowPolicyChecks

JudgeBetterFn = Callable[[str, str, str], Awaitable[str]]


@dataclass
class ReflectionDecision:
    is_complete: bool
    next_action: Optional[str] = None
    reflection_count: int = 0
    best_response: Optional[str] = None
    guidance: Optional[str] = None
    revisit_message: Optional[str] = None
    policy_signals: Sequence[PolicySignal] = ()

    @property
    def should_continue(self) -> bool:
        return not self.is_complete and bool(self.guidance)


class CompletionController:
    """Coordinate completion reflection and retry guidance."""

    def __init__(
        self,
        *,
        reflect: Optional[ReflectFn] = None,
        completion_judge: Optional[CompletionJudge] = None,
        judge_better: JudgeBetterFn,
        retrieve_memory_hints: MemoryHintFn,
        continuation_planner: Optional[ContinuationPlanner] = None,
        workflow_policy: Optional[WorkflowPolicyChecks] = None,
        policy_aggregator: Optional[PolicyAggregator] = None,
        budget_policy: Optional[BudgetPolicy] = None,
        reflection_trigger_policy: Optional[ReflectionTriggerPolicy] = None,
        disable_reflection: bool = False,
    ):
        if completion_judge is None:
            if reflect is None:
                raise ValueError("CompletionController requires reflect or completion_judge")
            completion_judge = CompletionJudge(reflect)
        self._completion_judge = completion_judge
        self._judge_better = judge_better
        self._retrieve_memory_hints = retrieve_memory_hints
        self._continuation_planner = continuation_planner or ContinuationPlanner()
        self._workflow_policy = workflow_policy or WorkflowPolicyChecks()
        self._policy_aggregator = policy_aggregator or PolicyAggregator()
        self._budget_policy = budget_policy or BudgetPolicy()
        self._reflection_trigger_policy = (
            reflection_trigger_policy or ReflectionTriggerPolicy()
        )
        # When True, completion reflection is fully disabled: every completion
        # checkpoint passes immediately, trusting the LLM's own judgement (the
        # response is returned as soon as it stops calling tools, and skill
        # stages advance without a reflection gate). See
        # ``Settings.disable_completion_reflection``.
        self._disable_reflection = bool(disable_reflection)

    def set_budget_policy(self, budget_policy: BudgetPolicy) -> None:
        """Replace runtime budget policy after skill-specific limit changes."""
        self._budget_policy = budget_policy

    def set_reflection_disabled(self, disabled: bool) -> None:
        """Enable or disable completion reflection at runtime.

        This is used by narrow child runtimes that intentionally trust the
        first no-tool response, while preserving the normal controller behavior
        for full agents and skill-bearing subagents.
        """
        self._disable_reflection = bool(disabled)

    @property
    def reflection_disabled(self) -> bool:
        """True when completion reflection is globally disabled (trust the LLM).

        Exposed so the agent loop's deterministic completion-contract gate can
        also stand down — otherwise a skill validator could still block the
        final answer while the reflection judge is off, contradicting the
        ``disable_completion_reflection`` setting.
        """
        return self._disable_reflection

    async def reflect(
        self,
        *,
        task: str,
        response: str,
        step: int,
        reflection_count: int,
        tool_call_count: int,
        schedule_created: bool,
    ) -> tuple[bool, Optional[str]]:
        """Run completion reflection, respecting schedule-created stop signals."""
        if self._disable_reflection:
            return True, None
        if schedule_created:
            return True, None
        return await self._completion_judge.judge(
            task=task,
            response=response,
            step=step,
            reflection_count=reflection_count,
            tool_call_count=tool_call_count,
        )

    async def evaluate_completion(
        self,
        *,
        task: str,
        response: str,
        step: int,
        reflection_count: int,
        tool_call_count: int,
        action_count: int,
        schedule_created: bool = False,
        completion_scope: str = "task",
        force_llm_judge: bool = False,
        has_skill_activity: bool = False,
        has_open_plan: bool = False,
        has_completion_criteria: bool = False,
        has_completion_validator: bool = False,
        has_explicit_deliverable_request: bool = False,
        has_explicit_output_constraints: bool = False,
        validation_already_passed: bool = False,
        max_reflections: Optional[int] = None,
        reflection_context: Optional[CompletionContext] = None,
    ) -> CompletionDecision:
        """Return a generic completion decision for the main agent loop.

        This is the intended boundary between the core loop and heavier
        completion machinery. The trigger policy keeps short, low-risk tasks
        out of the semantic judge while preserving explicit skill contracts.
        """
        # Global escape hatch: when reflection is disabled, every checkpoint
        # passes immediately (trust the LLM). This overrides force_llm_judge and
        # any skill completion criteria — the whole feature is off.
        if self._disable_reflection:
            return CompletionDecision(
                status=CompletionStatus.PASS,
                reason="completion_reflection_disabled",
                confidence=0.5,
                source="reflection_disabled",
            )
        limit = (
            self._budget_policy.max_reflections
            if max_reflections is None
            else max_reflections
        )
        limit_reached = reflection_count >= limit
        signals: list[PolicySignal] = []
        blockers: list[PolicySignal] = []
        if limit_reached:
            signals = await asyncio.to_thread(
                self.collect_policy_signals,
                task=task,
                response=response,
                step=step,
                reflection_count=reflection_count,
                tool_call_count=tool_call_count,
                state={
                    "completion_scope": completion_scope,
                    "reflection_limit": limit,
                },
            )
            blockers = self._policy_aggregator.blocking(signals)
            # An unfinished durable plan says nothing about whether a single
            # stage is done: the remaining steps are exactly what runs after
            # this stage closes. Only let it block a whole-task decision.
            plan_blocks = has_open_plan and completion_scope != "skill"
            if not plan_blocks and not blockers:
                logger.info(
                    "Completion reflection limit reached with no deterministic "
                    "blockers; accepting the response without another judge call."
                )
                return CompletionDecision(
                    status=CompletionStatus.PASS,
                    reason="reflection_limit_reached_without_blockers",
                    confidence=0.8,
                    source="reflection_limit",
                    policy_signals=tuple(signals),
                )
            feedback_parts = [
                signal.message for signal in blockers if signal.message
            ]
            if plan_blocks:
                feedback_parts.append(
                    "The durable task plan still contains unfinished steps."
                )
            feedback = "\n".join(feedback_parts) or (
                "Review the unresolved completion evidence and decide the "
                "smallest concrete next action."
            )
            logger.info(
                "Completion reflection limit reached with unresolved evidence; "
                "returning continuation guidance without another judge call."
            )
            return CompletionDecision(
                status=CompletionStatus.CONTINUE_WITH_FEEDBACK,
                feedback=f"[PLAN] {feedback}",
                reason="reflection_limit_reached_with_unresolved_evidence",
                confidence=0.8,
                source="reflection_limit",
                policy_signals=tuple(blockers),
            )
        trigger = self._reflection_trigger_policy.decide(
            ReflectionTriggerContext(
                task=task,
                response=response,
                step=step,
                reflection_count=reflection_count,
                max_reflections=limit,
                tool_call_count=tool_call_count,
                action_count=action_count,
                completion_scope=completion_scope,
                force_llm_judge=force_llm_judge,
                schedule_created=schedule_created,
                has_skill_activity=has_skill_activity,
                has_open_plan=has_open_plan,
                has_completion_criteria=has_completion_criteria,
                has_completion_validator=has_completion_validator,
                has_explicit_deliverable_request=has_explicit_deliverable_request,
                has_explicit_output_constraints=has_explicit_output_constraints,
            )
        )
        if not trigger.should_reflect:
            return CompletionDecision(
                status=CompletionStatus.PASS,
                reason=trigger.reason,
                confidence=0.7,
                source="reflection_trigger",
            )

        is_complete, next_action = await self._completion_judge.judge(
            task=task,
            response=response,
            step=step,
            reflection_count=reflection_count,
            tool_call_count=tool_call_count,
            max_reflections=limit,
            force_llm_judge=force_llm_judge,
            completion_scope=completion_scope,
            validation_already_passed=validation_already_passed,
            reflection_context=reflection_context,
        )
        if is_complete:
            return CompletionDecision(
                status=CompletionStatus.PASS,
                feedback=next_action if completion_scope == "skill" else None,
                reason=trigger.reason,
                confidence=0.9,
                source="reflection_subagent",
            )
        return CompletionDecision(
            status=CompletionStatus.CONTINUE_WITH_FEEDBACK,
            feedback=next_action,
            reason=trigger.reason,
            confidence=0.9,
            source="reflection_subagent",
        )

    def collect_policy_signals(
        self,
        *,
        task: str,
        response: str = "",
        step: int = 0,
        reflection_count: int = 0,
        tool_call_count: int = 0,
        state: Optional[dict] = None,
    ) -> list[PolicySignal]:
        """Collect deterministic policy signals through the generic seam."""
        return self._policy_aggregator.collect(
            PolicyContext(
                task=task,
                response=response,
                step=step,
                reflection_count=reflection_count,
                tool_call_count=tool_call_count,
                state=state or {},
            )
        )

    async def prepare_retry(
        self,
        *,
        task: str,
        response: str,
        next_action: Optional[str],
        reflection_count: int,
        best_response: Optional[str],
        policy_signals: Sequence[PolicySignal] = (),
    ) -> ReflectionDecision:
        """Update reflection counters, best-response state, and guidance."""
        if self._workflow_policy.consumes_reflection_budget(next_action):
            reflection_count += 1
        logger.info(
            f"Self-reflection #{reflection_count}: task incomplete. "
            f"Suggested action: {next_action}"
        )

        best_response = await self._update_best_response(
            task=task,
            best_response=best_response,
            response=response,
        )
        guidance = await self._continuation_planner.build_guidance(
            task=task,
            response=response,
            next_action=next_action,
            retrieve_memory_hints=self._retrieve_memory_hints,
        )
        revisit_message = self._continuation_planner.build_revisit_message(response)

        return ReflectionDecision(
            is_complete=False,
            next_action=next_action,
            reflection_count=reflection_count,
            best_response=best_response,
            guidance=guidance,
            revisit_message=revisit_message,
            policy_signals=policy_signals,
        )

    async def choose_final_response(
        self,
        *,
        task: str,
        response: str,
        reflection_count: int,
        best_response: Optional[str],
    ) -> str:
        """Return the best final response after anti-regression judging."""
        if reflection_count > 0 and best_response:
            winner = await self._judge_better(task, best_response, response)
            if winner == "A":
                logger.info("Anti-regression: LLM judge prefers earlier response, reverting")
                return best_response
        return response

    async def _update_best_response(
        self,
        *,
        task: str,
        best_response: Optional[str],
        response: str,
    ) -> str:
        if best_response is None:
            logger.debug(
                f"Anti-regression: saved first response as baseline (len={len(response)})"
            )
            return response

        winner = await self._judge_better(task, best_response, response)
        if winner == "B":
            logger.debug("Anti-regression: LLM judge picked newer response as better")
            return response
        logger.debug("Anti-regression: LLM judge kept previous best response")
        return best_response

    def build_revisit_message(self, response: str) -> str:
        """Build the assistant-history message used before retrying."""
        return self._continuation_planner.build_revisit_message(response)

    def build_continuation_guidance(self, next_action: Optional[str]) -> str:
        """Build the synthetic user hint that drives the next agent turn."""
        return self._continuation_planner.build_base_guidance(next_action)
