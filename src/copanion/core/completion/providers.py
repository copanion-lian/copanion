"""Completion policy providers backed by existing agent capabilities."""

from __future__ import annotations

from typing import Any, Sequence

from copanion.core.completion.reflection import split_hard_blocks
from copanion.core.policy import PolicyContext, PolicySeverity, PolicySignal


class ArtifactQualityPolicyProvider:
    """Compatibility adapter for externally supplied artifact checks.

    The core agent no longer registers this provider by default. Artifact
    quality policy is skill-owned via completion criteria and skill
    validators; this adapter remains for tests or integrations that
    explicitly provide a generic ``_artifact_quality_signals`` hook.
    """

    name = "artifact_quality"

    def __init__(self, agent: Any):
        self.agent = agent

    def collect(self, context: PolicyContext) -> Sequence[PolicySignal]:
        hook = getattr(self.agent, "_artifact_quality_signals", None)
        if not callable(hook):
            return []
        raw_signals = hook(context.task)
        return [_coerce_legacy_signal(raw, source=self.name) for raw in raw_signals]


class SkillValidationPolicyProvider:
    """Expose active skill validation as typed policy signals."""

    name = "skill_validation"

    def __init__(self, agent: Any):
        self.agent = agent

    def collect(self, context: PolicyContext) -> Sequence[PolicySignal]:
        if self.agent._is_scoped_followup_answer_task(context.task):
            return []
        skill_executor = getattr(self.agent, "skill_executor", None)
        if not skill_executor:
            return []
        try:
            has_history = skill_executor.has_history()
        except Exception:
            has_history = False
        if not (skill_executor.get_active_skill() or has_history):
            return []
        reason = (
            "skill_completion"
            if context.state.get("completion_scope") == "skill"
            else "task_completion"
        )
        try:
            validation_msg = skill_executor.validate_completion(reason=reason)
        except TypeError:
            # Backward-compat with executors whose validate_completion does not
            # accept the reason keyword.
            validation_msg = skill_executor.validate_completion()
        except Exception as exc:
            validation_msg = f"Skill validation could not run: {exc}"
        if not validation_msg:
            try:
                block_reason = skill_executor.completion_contract_block_reason()
            except Exception:
                block_reason = None
            if not block_reason:
                return []
            validation_msg = block_reason
        code = "skill_validation"
        repeat_key = getattr(skill_executor, "validation_repeat_key", None)
        if callable(repeat_key):
            try:
                active = skill_executor.get_active_skill()
                active_name = getattr(active, "name", None)
                stage_key, message_key = repeat_key(
                    current_skill_name=active_name,
                    validation_msg=validation_msg,
                )
                code = ":".join(
                    part
                    for part in ("skill_validation", stage_key, message_key)
                    if part
                )
            except Exception:
                pass
        hard_messages = split_hard_blocks(validation_msg)
        if hard_messages:
            return [
                PolicySignal(
                    code=f"{code}:H{index}",
                    severity=PolicySeverity.BLOCK,
                    source=self.name,
                    message=message[:1000],
                    suggested_action=message[:1000],
                )
                for index, message in enumerate(hard_messages, 1)
            ]
        return [PolicySignal(
            code=code,
            severity=PolicySeverity.WARN,
            source=self.name,
            message=validation_msg[:1000],
            suggested_action=validation_msg[:1000],
        )]


def _coerce_legacy_signal(raw: dict[str, Any], *, source: str) -> PolicySignal:
    return PolicySignal(
        code=str(raw.get("check") or "policy_signal"),
        severity=str(raw.get("severity") or "info"),
        source=source,
        message=str(raw.get("message") or ""),
        suggested_action=(
            str(raw.get("suggested_action"))
            if raw.get("suggested_action")
            else None
        ),
        metadata={
            key: value
            for key, value in raw.items()
            if key not in {"check", "severity", "message", "suggested_action"}
        },
    )
