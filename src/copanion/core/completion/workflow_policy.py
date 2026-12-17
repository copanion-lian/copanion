"""Workflow-specific completion policy checks."""

from __future__ import annotations

from typing import Optional


class WorkflowPolicyChecks:
    """Small deterministic policies used around completion reflection."""

    def is_plan_rejection(self, next_action: Optional[str]) -> bool:
        return bool(next_action and next_action.startswith("[PLAN]"))

    def consumes_reflection_budget(self, next_action: Optional[str]) -> bool:
        return not self.is_plan_rejection(next_action)
