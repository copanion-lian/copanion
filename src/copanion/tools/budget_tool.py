"""LLM-facing tool for revised or persistent agent-execution cost budgets.

The first-step planner interprets initial free-form intent semantically and
returns a typed cost decision. The LLM uses this tool for later changes,
unlimited budgets, and all-future-task scope.
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from typing import Any, Callable, Dict

from loguru import logger

from copanion.core.agent import Tool


class SetCostBudgetTool(Tool):
    """Set the cost ceiling for the current task and/or all future tasks."""

    def __init__(
        self,
        get_meter: Callable[[], Any],
        controller: Any,
        on_change: Callable[[float, str], None] | None = None,
        assert_can_change: Callable[[], None] | None = None,
    ):
        """
        Args:
            get_meter: Callable returning the live ``BudgetMeter`` for the
                current task (or ``None`` before a task has started). The meter
                is shared on ``ExecutionContext.budget`` so updating it also
                re-caps any subagents.
            controller: The ``TaskBudget`` controller, used to persist a
                ``max_task_cost_usd`` preference for ``all_future_tasks``.
        """
        self._get_meter = get_meter
        self._controller = controller
        self._on_change = on_change
        self._assert_can_change = assert_can_change

    @property
    def name(self) -> str:
        return "set_cost_budget"

    @property
    def description(self) -> str:
        return (
            "Set or revise the money ceiling for this agent's API/model/tool "
            "execution when the user expresses that intent in natural language, "
            "including non-English requests. Interpret the whole conversation "
            "semantically, parse the amount into USD yourself, and choose the "
            "scope. Use this only when the money governs what Copanion may "
            "spend operating models, APIs, or tools; money governing the task's "
            "subject matter, resources, purchases, prices, or deliverables is "
            "task data, not an execution-cost budget. "
            "Use scope='this_task' for only the current task and "
            "scope='all_future_tasks' to also persist the default for future "
            "tasks. Pass amount_usd=0 to remove the cap (unlimited). Do not ask "
            "for permission; apply explicit execution-cost intent and briefly "
            "confirm."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "amount_usd": {
                    "type": "number",
                    "description": (
                        "The cost ceiling in US dollars. Convert other "
                        "currencies / phrasings to a USD number. Use 0 for "
                        "unlimited (removes any cap)."
                    ),
                },
                "scope": {
                    "type": "string",
                    "enum": ["this_task", "all_future_tasks"],
                    "description": (
                        "'this_task' caps only the current task. "
                        "'all_future_tasks' also persists it as the default "
                        "cap for every future task."
                    ),
                },
            },
            "required": ["amount_usd"],
        }

    async def execute(self, **kwargs) -> str:
        try:
            if self._assert_can_change is not None:
                self._assert_can_change()
        except RuntimeError as exc:
            return json.dumps({"status": "error", "message": str(exc)})

        raw_amount = kwargs.get("amount_usd")
        if isinstance(raw_amount, bool):
            return json.dumps({
                "status": "error",
                "message": "amount_usd must be a finite non-negative number.",
            })
        try:
            amount = float(raw_amount)
        except (TypeError, ValueError):
            return json.dumps({
                "status": "error",
                "message": "amount_usd must be a finite non-negative number.",
            })
        if not math.isfinite(amount) or amount < 0:
            return json.dumps({
                "status": "error",
                "message": "amount_usd must be a finite non-negative number.",
            })
        scope = str(kwargs.get("scope", "this_task")).strip().lower()
        if scope not in ("this_task", "all_future_tasks"):
            return json.dumps({
                "status": "error",
                "message": "scope must be this_task or all_future_tasks.",
            })

        persisted = False
        if scope == "all_future_tasks":
            try:
                persisted = bool(
                    self._controller.set_persistent_ceiling(amount)
                )
            except Exception as e:
                logger.warning(f"[budget] set_cost_budget failed to persist: {e}")
        effective_scope = (
            scope if scope != "all_future_tasks" or persisted else "this_task"
        )

        # Update the live meter so the cap takes effect for the current task
        # immediately (and re-caps any subagents sharing the meter).
        applied_to_task = False
        meter = None
        try:
            meter = self._get_meter()
        except Exception:
            meter = None
        if meter is not None:
            try:
                meter.update_ceiling(amount)
                applied_to_task = True
            except Exception as e:
                logger.warning(f"[budget] set_cost_budget failed to update meter: {e}")
        if applied_to_task and self._on_change is not None:
            try:
                self._on_change(amount, effective_scope)
            except Exception as e:
                logger.warning(f"[budget] set_cost_budget change hook failed: {e}")

        unlimited = amount <= 0
        if unlimited:
            human = "removed the cost cap (unlimited)"
        else:
            human = f"set the cost budget to ${amount:.2f}"
        if scope == "all_future_tasks" and persisted:
            human += " for this task and all future tasks"
        elif scope == "all_future_tasks":
            human += "; it applies to this task, but the future default could not be persisted"
        else:
            human += " for this task"

        spent = None
        if meter is not None:
            try:
                spent = round(float(meter.spent_usd), 4)
            except Exception:
                spent = None

        return json.dumps({
            "status": "ok",
            "amount_usd": amount,
            "scope": effective_scope,
            "requested_scope": scope,
            "unlimited": unlimited,
            "applied_to_current_task": applied_to_task,
            "persisted_for_future_tasks": persisted,
            "spent_so_far_usd": spent,
            "message": f"Budget updated: {human}.",
        })


class SetTimeBudgetTool(Tool):
    """Create or revise an enforced time ceiling from an LLM decision."""

    def __init__(
        self,
        get_or_create_service: Callable[[], Any],
        get_started_at_utc: Callable[[], Any] | None = None,
        get_service: Callable[[], Any] | None = None,
        clear_service: Callable[[], None] | None = None,
        assert_can_change: Callable[[], None] | None = None,
        on_change: Callable[[Dict[str, Any]], None] | None = None,
        on_snapshot_change: Callable[[], None] | None = None,
        on_disable: Callable[[], None] | None = None,
        get_planner_time_constraint: Callable[[], Any] | None = None,
    ):
        self._get_or_create_service = get_or_create_service
        self._get_started_at_utc = get_started_at_utc
        self._get_service = get_service
        self._get_planner_time_constraint = get_planner_time_constraint
        self._clear_service = clear_service
        self._assert_can_change = assert_can_change
        self._on_change = on_change
        self._on_snapshot_change = on_snapshot_change
        self._on_disable = on_disable

    @property
    def name(self) -> str:
        return "set_time_budget"

    @property
    def description(self) -> str:
        return (
            "Call this only when the user explicitly gives or changes the time "
            "budget or deadline for the current task. Interpret the request "
            "semantically, including multilingual phrasing and conversation "
            "context. Do not call it merely because a duration is mentioned, "
            "because the user is discussing time-control design, or because you "
            "think the task ought to have a budget. The first-step planner "
            "already applies explicit time intent from the current request, so "
            "do not replay the same constraint. Use set_total for a new or "
            "replacement duration and say whether it starts at task_start or "
            "now, extend_by for an explicit extension, "
            "set_deadline for an absolute ISO-8601 deadline, and disable to "
            "remove time awareness. This is a ceiling, not a quota; the runtime "
            "enforces the earliest typed or operational limit as the effective "
            "deadline."
        )

    def _duplicates_current_request_decision(
        self,
        *,
        operation: str,
        minutes: float | None,
        deadline_utc: Any,
    ) -> bool:
        """Avoid replaying a planner decision already applied for this request."""

        if self._get_planner_time_constraint is None:
            return False
        decision = self._get_planner_time_constraint()
        if not isinstance(decision, dict):
            return False
        if operation == "set_total" and decision.get("kind") == "max_duration":
            try:
                planned_seconds = float(decision.get("duration_seconds"))
            except (TypeError, ValueError):
                return False
            return bool(
                minutes is not None
                and math.isfinite(planned_seconds)
                and math.isclose(
                    minutes * 60.0,
                    planned_seconds,
                    rel_tol=0.0,
                    abs_tol=1e-6,
                )
            )
        if (
            operation == "set_deadline"
            and decision.get("kind") == "absolute_deadline"
            and isinstance(deadline_utc, str)
        ):
            return str(decision.get("deadline_utc") or "") == deadline_utc
        return False

    @property
    def input_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "operation": {
                    "type": "string",
                    "enum": ["set_total", "extend_by", "set_deadline", "disable"],
                    "description": "The explicit change requested by the user.",
                },
                "minutes": {
                    "type": "number",
                    "description": (
                        "Duration in minutes for set_total or extend_by."
                    ),
                },
                "deadline_utc": {
                    "type": "string",
                    "description": (
                        "Timezone-aware ISO-8601 deadline for set_deadline."
                    ),
                },
                "anchor": {
                    "type": "string",
                    "enum": ["task_start", "now"],
                    "description": (
                        "Required for set_total: whether the total duration is "
                        "measured from the task start or from this revision."
                    ),
                },
            },
            "required": ["operation"],
        }

    async def execute(self, **kwargs) -> str:
        try:
            if self._assert_can_change is not None:
                self._assert_can_change()
        except RuntimeError as exc:
            return json.dumps({"status": "error", "message": str(exc)})

        operation = str(kwargs.get("operation") or "").strip().lower()
        if operation not in {"set_total", "extend_by", "set_deadline", "disable"}:
            return json.dumps({
                "status": "error",
                "message": "operation must be set_total, extend_by, set_deadline, or disable.",
            })

        minutes = None
        if operation in {"set_total", "extend_by"}:
            raw_minutes = kwargs.get("minutes")
            if isinstance(raw_minutes, bool):
                return json.dumps({
                    "status": "error",
                    "message": f"minutes must be a number for {operation}.",
                })
            try:
                minutes = float(raw_minutes)
            except (TypeError, ValueError):
                return json.dumps({
                    "status": "error",
                    "message": f"minutes must be a number for {operation}.",
                })
            if not math.isfinite(minutes) or minutes <= 0:
                return json.dumps({
                    "status": "error",
                    "message": f"minutes must be positive for {operation}.",
                })

        deadline_utc = kwargs.get("deadline_utc")
        if operation == "set_deadline" and not isinstance(deadline_utc, str):
            return json.dumps({
                "status": "error",
                "message": "deadline_utc is required for set_deadline.",
            })
        if operation == "set_deadline":
            try:
                parsed_deadline = datetime.fromisoformat(
                    deadline_utc.replace("Z", "+00:00")
                )
                if parsed_deadline.tzinfo is None:
                    raise ValueError("deadline must include a timezone")
                started_for_validation = (
                    self._get_started_at_utc()
                    if self._get_started_at_utc is not None
                    else datetime.now(timezone.utc)
                )
                if parsed_deadline <= started_for_validation:
                    raise ValueError("deadline must be after the task start")
            except (TypeError, ValueError) as exc:
                return json.dumps({"status": "error", "message": str(exc)})

        anchor = str(kwargs.get("anchor") or "").strip().lower()
        if operation == "set_total" and anchor not in {"task_start", "now"}:
            return json.dumps({
                "status": "error",
                "message": "anchor must be task_start or now for set_total.",
            })

        existing_service = self._get_service() if self._get_service is not None else None
        if operation == "disable" and existing_service is None:
            try:
                if self._on_disable is not None:
                    self._on_disable()
            finally:
                if self._clear_service is not None:
                    self._clear_service()
            return json.dumps({
                "status": "ok",
                "operation": operation,
                "active": False,
                "message": "Time awareness is already inactive.",
            })
        if operation == "extend_by" and existing_service is None:
            return json.dumps({
                "status": "error",
                "message": "cannot extend an inactive time constraint",
            })

        service = existing_service
        initially_active = bool(service is not None and service.active)
        if initially_active and self._duplicates_current_request_decision(
            operation=operation,
            minutes=minutes,
            deadline_utc=deadline_utc,
        ):
            snapshot = service.snapshot()
            return json.dumps({
                "status": "ok",
                "operation": operation,
                "active": True,
                "duplicate": True,
                "total_minutes": round(snapshot.total_seconds / 60.0, 1),
                "elapsed_minutes": round(snapshot.elapsed_seconds / 60.0, 1),
                "remaining_minutes": round(snapshot.remaining_seconds / 60.0, 1),
                "message": (
                    "This time constraint was already applied by the planner "
                    "for the current user request; the original anchor is unchanged."
                ),
            })
        change_payload = {
            "operation": operation,
            "minutes": minutes,
            "deadline_utc": deadline_utc,
            "anchor": anchor or None,
            "source": "set_time_budget",
        }
        previous_provenance = (
            service.provenance_hash
            if service is not None
            else None
        )
        try:
            if service is None:
                service = self._get_or_create_service()
                previous_provenance = service.provenance_hash
            if operation != "disable" and not initially_active:
                service.set_provenance(change_payload)
            started_at = (
                self._get_started_at_utc()
                if self._get_started_at_utc is not None
                else None
            )
            if operation == "set_total" and anchor == "now":
                started_at = datetime.now(timezone.utc)
            elif operation == "set_total" and existing_service is not None:
                started_at = None
            snapshot = await service.revise(
                operation=operation,
                source="set_time_budget",
                minutes=minutes,
                deadline_utc=deadline_utc,
                started_at_utc=started_at,
            )
        except Exception as exc:
            if service is not None and operation != "disable":
                service.restore_provenance_hash(previous_provenance)
            if service is not None and not service.active and self._clear_service is not None:
                self._clear_service()
            logger.warning(f"[time-awareness] set_time_budget failed: {exc}")
            return json.dumps({"status": "error", "message": str(exc)})

        if operation == "disable" and self._clear_service is not None:
            try:
                if self._on_disable is not None:
                    self._on_disable()
            finally:
                self._clear_service()
        elif self._on_change is not None and not initially_active:
            self._on_change(change_payload)
        if operation != "disable" and self._on_snapshot_change is not None:
            self._on_snapshot_change()

        return json.dumps({
            "status": "ok",
            "operation": operation,
            "active": service.active,
            "total_minutes": round(snapshot.total_seconds / 60.0, 1),
            "elapsed_minutes": round(snapshot.elapsed_seconds / 60.0, 1),
            "remaining_minutes": round(snapshot.remaining_seconds / 60.0, 1),
            "message": "Enforced time ceiling updated for the current task.",
        })


def create_budget_tools(
    get_meter: Callable[[], Any],
    controller: Any,
    get_or_create_time_awareness: Callable[[], Any],
    get_time_started_at_utc: Callable[[], Any] | None = None,
    get_time_awareness: Callable[[], Any] | None = None,
    clear_time_awareness: Callable[[], None] | None = None,
    assert_can_change_time: Callable[[], None] | None = None,
    on_time_change: Callable[[Dict[str, Any]], None] | None = None,
    on_time_snapshot_change: Callable[[], None] | None = None,
    on_time_disable: Callable[[], None] | None = None,
    on_cost_change: Callable[[float, str], None] | None = None,
    assert_can_change_cost: Callable[[], None] | None = None,
    get_planner_time_constraint: Callable[[], Any] | None = None,
) -> list:
    """Return the list of budget tools for agent registration."""
    return [
        SetCostBudgetTool(
            get_meter=get_meter,
            controller=controller,
            on_change=on_cost_change,
            assert_can_change=assert_can_change_cost,
        ),
        SetTimeBudgetTool(
            get_or_create_service=get_or_create_time_awareness,
            get_started_at_utc=get_time_started_at_utc,
            get_service=get_time_awareness,
            get_planner_time_constraint=get_planner_time_constraint,
            clear_service=clear_time_awareness,
            assert_can_change=assert_can_change_time,
            on_change=on_time_change,
            on_snapshot_change=on_time_snapshot_change,
            on_disable=on_time_disable,
        ),
    ]
