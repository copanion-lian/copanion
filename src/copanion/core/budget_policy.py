"""Configurable runtime budgets and retry thresholds."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class BudgetPolicy:
    """Named limits used by the generic agent loop and completion controller.

    This object centralizes thresholds that were historically scattered as
    inline magic numbers. Defaults preserve the current broad behavior while
    giving tests and skills a single override point.
    """

    max_steps: int = 100
    max_reflections: int = 3
    final_step_margin: int = 5
    max_plan_rejections: int = 3
    max_no_plan_rejections: int = 3
    unvisited_rejections_before_force: int = 6
    min_steps_between_force: int = 5
    hard_block_force_safety_cap: int = 20
    skill_validation_soft_cap: int = 3
    skill_validation_hard_cap: int = 15
    skill_validation_wedge_cap: int = 5
    repeated_completion_rejections_before_stop: int = 3
    repeated_tool_warn_after: int = 3
    repeated_tool_block_after: int = 8

    def can_continue_after_reflection(self, *, step: int) -> bool:
        return step < self.max_steps - self.final_step_margin

    def should_force_workflow_progress(
        self,
        *,
        total_rejections: int,
        steps_since_force: int,
    ) -> bool:
        return (
            total_rejections > self.unvisited_rejections_before_force
            and steps_since_force >= self.min_steps_between_force
        )

    def should_preserve_current_hard_block(self, *, total_rejections: int) -> bool:
        return total_rejections <= self.hard_block_force_safety_cap
