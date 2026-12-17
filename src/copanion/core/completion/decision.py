"""Small completion-decision primitives for the agent loop.

The runtime core should not know why a task is complete.  It should only ask
a policy layer and then handle one of three generic outcomes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping, Optional, Sequence

from copanion.core.policy import PolicySignal


class CompletionStatus(str, Enum):
    """Generic completion outcomes understood by the agent loop."""

    PASS = "pass"
    CONTINUE_WITH_FEEDBACK = "continue_with_feedback"
    BLOCKED = "blocked"


@dataclass(frozen=True)
class CompletionDecision:
    """The only completion shape the agent loop should need to understand."""

    status: CompletionStatus
    feedback: Optional[str] = None
    reason: Optional[str] = None
    confidence: Optional[float] = None
    source: str = "completion_policy"
    policy_signals: Sequence[PolicySignal] = field(default_factory=tuple)

    @property
    def is_complete(self) -> bool:
        return self.status == CompletionStatus.PASS

    @property
    def should_continue(self) -> bool:
        return self.status == CompletionStatus.CONTINUE_WITH_FEEDBACK


@dataclass(frozen=True)
class CompletionContext:
    """Bounded evidence packet for semantic completion judging.

    The main agent loop should not encode completion rules, but it should pass
    the policy layer the evidence needed to judge context-dependent tasks.
    Keep this packet compact and structured; the reflection policy decides how
    much of it to render or inspect.
    """

    task_prompt: str
    final_response: str
    conversation_history: Sequence[Mapping[str, Any]] = field(default_factory=tuple)
    action_trajectory: Sequence[Mapping[str, Any]] = field(default_factory=tuple)
    execution_summary: str = ""
    plan_state: str = ""
    skill_state: str = ""
    workspace_summary: str = ""
    recent_artifacts: Sequence[str] = field(default_factory=tuple)
    approval_events: Sequence[Mapping[str, Any]] = field(default_factory=tuple)
    tool_errors: Sequence[Mapping[str, Any]] = field(default_factory=tuple)
    time_snapshot: Optional[Mapping[str, Any]] = None
    is_followup: bool = False


@dataclass(frozen=True)
class ReflectionTriggerContext:
    """Facts used to decide whether a semantic reflection subagent is worth it."""

    task: str
    response: str
    step: int
    reflection_count: int
    max_reflections: int
    tool_call_count: int
    action_count: int
    completion_scope: str = "task"
    force_llm_judge: bool = False
    schedule_created: bool = False
    has_skill_activity: bool = False
    has_open_plan: bool = False
    has_completion_criteria: bool = False
    has_completion_validator: bool = False
    has_explicit_deliverable_request: bool = False
    has_explicit_output_constraints: bool = False
    state: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ReflectionTriggerDecision:
    """Whether to launch the semantic judge and why."""

    should_reflect: bool
    reason: str


@dataclass(frozen=True)
class ReflectionTriggerPolicy:
    """Cost gate for semantic reflection.

    Short, ordinary tasks do not need a second LLM pass.  Semantic reflection is
    reserved for explicit skill contracts, skill workflows, or longer action
    trajectories where a detached judge has useful evidence to inspect.
    """

    min_actions_for_final_reflection: int = 10

    def decide(self, context: ReflectionTriggerContext) -> ReflectionTriggerDecision:
        if (
            context.schedule_created
            and not context.force_llm_judge
            and context.completion_scope != "skill"
        ):
            return ReflectionTriggerDecision(False, "schedule_created")
        if context.force_llm_judge:
            return ReflectionTriggerDecision(True, "forced")
        if context.completion_scope == "skill":
            return ReflectionTriggerDecision(True, "skill_checkpoint")
        if context.has_completion_criteria:
            return ReflectionTriggerDecision(True, "skill_completion_criteria")
        if context.has_completion_validator:
            return ReflectionTriggerDecision(True, "skill_completion_validator")
        if context.has_skill_activity:
            return ReflectionTriggerDecision(True, "skill_workflow_state")
        if context.has_open_plan:
            return ReflectionTriggerDecision(True, "open_plan_state")
        if context.has_explicit_deliverable_request:
            return ReflectionTriggerDecision(True, "explicit_deliverable_request")
        if context.has_explicit_output_constraints:
            return ReflectionTriggerDecision(True, "explicit_output_constraints")
        if context.action_count >= self.min_actions_for_final_reflection:
            return ReflectionTriggerDecision(True, "long_action_trajectory")
        if context.tool_call_count >= self.min_actions_for_final_reflection:
            return ReflectionTriggerDecision(True, "many_tool_calls")
        if context.step >= self.min_actions_for_final_reflection:
            return ReflectionTriggerDecision(True, "long_agent_loop")
        return ReflectionTriggerDecision(False, "short_low_risk_trajectory")
