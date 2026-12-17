"""``escalate_blocked`` — structured escalation when a step cannot proceed.

When the agent has tried multiple recovery strategies for a single plan
step and is still failing, calling this tool:

1. Writes a diagnostic dump (`blocked_steps/<step_id>.md`) into the
   active workspace, capturing what was tried and why it failed.
2. Marks the corresponding plan step as ``skipped`` (or leaves the plan
   alone when no plan exists), with a reason that the self-reflection
   layer treats as legitimate failure handling — *not* as silent
   give-up.
3. Returns the blocker to the agent as a semantic replanning checkpoint.

This is the framework's "release valve" so genuinely blocked steps can
exit the failure loop without halting the whole task.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

from loguru import logger

from copanion.core.agent import Tool
from copanion.core.plan import PlanStep


_VALID_RECOMMENDED = {"skip_step", "ask_human"}


class EscalateBlockedTool(Tool):
    """Emit a structured diagnostic and mark a plan step as blocked/skipped.

    The agent should call this tool **only** after at least 3 distinct
    recovery attempts have failed.  It is the structured alternative to
    silently looping until the reflection budget runs out.
    """

    def __init__(
        self,
        get_plan: Callable[[], Any],
        set_plan: Callable[[Any], None],
        get_workspace_dir: Optional[Callable[[], Optional[str]]] = None,
        request_terminal_stop: Optional[Callable[[str], None]] = None,
    ):
        """
        Args:
            get_plan: Returns the current ``TaskPlan`` (or ``None``).
            set_plan: Stores an updated ``TaskPlan`` on the agent.
            get_workspace_dir: Returns the active workspace directory
                where the diagnostic should be written, or ``None`` to
                fall back to the current working directory.
            request_terminal_stop: Deprecated compatibility parameter. It is
                intentionally ignored because blocked-step escalation is
                non-terminal.
        """
        self._get_plan = get_plan
        self._set_plan = set_plan
        self._get_workspace_dir = get_workspace_dir
        del request_terminal_stop

    @property
    def name(self) -> str:
        return "escalate_blocked"

    @property
    def description(self) -> str:
        return (
            "Escalate a plan step that cannot be completed after multiple "
            "recovery attempts. Writes a structured diagnostic to the "
            "workspace and (optionally) marks the step as `skipped` so the "
            "task can advance. It never stops the run. Use the diagnostic to "
            "reassess the goal and remaining budget, then choose a viable "
            "recovery such as repair, narrowing unsupported material, pivoting, "
            "continuing another step, or asking the user."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "step_id": {
                    "type": "integer",
                    "description": (
                        "ID of the blocked plan step. Use 0 if there is no "
                        "active plan."
                    ),
                },
                "summary": {
                    "type": "string",
                    "description": (
                        "One-sentence summary of what is blocked and why."
                    ),
                },
                "attempts": {
                    "type": "array",
                    "description": (
                        "List of recovery attempts already tried (3+ "
                        "required). Each entry is a short string."
                    ),
                    "items": {"type": "string"},
                },
                "last_error": {
                    "type": "string",
                    "description": "Verbatim final error message (truncated to ~500 chars).",
                },
                "hypotheses": {
                    "type": "array",
                    "description": "Likely root causes (1-3 short strings).",
                    "items": {"type": "string"},
                },
                "recommended_action": {
                    "type": "string",
                    "enum": sorted(_VALID_RECOMMENDED),
                    "description": (
                        "What the framework should do. `skip_step` marks "
                        "the step skipped and continues; `ask_human` "
                        "records that human input would help. Neither action "
                        "stops the run."
                    ),
                },
            },
            "required": [
                "summary",
                "attempts",
                "last_error",
                "recommended_action",
            ],
        }

    async def execute(
        self,
        summary: str,
        attempts: List[str],
        last_error: str,
        recommended_action: str,
        step_id: int = 0,
        hypotheses: Optional[List[str]] = None,
    ) -> str:
        if recommended_action not in _VALID_RECOMMENDED:
            return (
                f"Error: invalid recommended_action `{recommended_action}`. "
                f"Must be one of {sorted(_VALID_RECOMMENDED)}."
            )

        if not isinstance(attempts, list) or len(attempts) < 3:
            return (
                "Error: `attempts` must list at least 3 prior recovery "
                "attempts. Try at least 3 different strategies (different "
                "tool, different inputs, shell fallback) before escalating. "
                "If you genuinely have no more strategies, list the 3 things "
                "you considered and why each is infeasible."
            )

        hypotheses = hypotheses or []
        last_error = (last_error or "")[:500]

        # 1. Write diagnostic to workspace
        workspace = None
        if self._get_workspace_dir:
            try:
                workspace = self._get_workspace_dir()
            except Exception as e:  # pragma: no cover - defensive
                logger.debug(f"escalate_blocked: get_workspace_dir failed: {e}")

        diag_path: Optional[str] = None
        if workspace:
            try:
                diag_dir = os.path.join(workspace, "blocked_steps")
                os.makedirs(diag_dir, exist_ok=True)
                ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                fname = f"step_{step_id:03d}_{ts}.md"
                diag_path = os.path.join(diag_dir, fname)
                with open(diag_path, "w", encoding="utf-8") as fh:
                    fh.write(_render_diagnostic(
                        step_id=step_id,
                        summary=summary,
                        attempts=attempts,
                        last_error=last_error,
                        hypotheses=hypotheses,
                        recommended_action=recommended_action,
                    ))
            except OSError as e:
                logger.warning(f"escalate_blocked: failed to write diagnostic: {e}")
                diag_path = None

        # 2. Update plan, if any
        plan = self._get_plan()
        plan_msg = ""
        if plan is not None and step_id:
            target: Optional[PlanStep] = None
            for st in plan.steps:
                if st.id == step_id:
                    target = st
                    break
            if target is not None:
                other_incomplete = any(
                    step.id != step_id and step.status in {"todo", "doing"}
                    for step in plan.steps
                )
                if other_incomplete:
                    reason = f"escalated: {summary}"
                    if recommended_action == "ask_human":
                        reason = f"needs human input: {summary}"
                    target.status = "skipped"
                    target.result = reason
                    self._set_plan(plan)
                    plan_msg = f" Plan step {step_id} marked `skipped`."
                else:
                    plan_msg = (
                        f" Plan step {step_id} remains active because escalation "
                        "cannot make the overall plan terminal; use `plan_task` "
                        "after semantic replanning."
                    )
            else:
                plan_msg = f" Warning: step {step_id} not found in current plan."

        diag_msg = f" Diagnostic written to `{diag_path}`." if diag_path else ""

        return (
            f"Escalation recorded ({recommended_action})."
            f"{plan_msg}{diag_msg} The run remains active. Reassess the overall "
            "goal, remaining budget, and valid artifacts; then repair, narrow or "
            "remove unsupported material, pivot, continue another step, or ask "
            "the user. Do not repeat the unchanged failing operation."
        )


def _render_diagnostic(
    *,
    step_id: int,
    summary: str,
    attempts: List[str],
    last_error: str,
    hypotheses: List[str],
    recommended_action: str,
) -> str:
    """Render the markdown body for the diagnostic file."""
    lines = [
        f"# Blocked step diagnostic — step {step_id}",
        "",
        f"- **Recorded:** {datetime.now().isoformat(timespec='seconds')}",
        f"- **Recommended action:** `{recommended_action}`",
        "",
        "## Summary",
        "",
        summary.strip(),
        "",
        "## Recovery attempts tried",
        "",
    ]
    for i, a in enumerate(attempts, 1):
        lines.append(f"{i}. {a}")
    lines += [
        "",
        "## Last error (truncated)",
        "",
        "```",
        last_error,
        "```",
        "",
        "## Hypotheses",
        "",
    ]
    if hypotheses:
        for h in hypotheses:
            lines.append(f"- {h}")
    else:
        lines.append("_(none provided)_")
    lines.append("")
    return "\n".join(lines)


__all__ = ["EscalateBlockedTool"]
