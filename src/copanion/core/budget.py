"""Per-task cost budget — Budget & Policy (cost cascade).

This module adds a *first-class* cost budget to the agent loop. Historically
``core/budget_policy.py`` only guarded step / reflection / retry counts; this
module guards **money spent per task** (USD).

Design (see refactor spec §6 and ``docs/conventions.md`` → "Cost Budget
Cascade"):

- **Precedence cascade** (highest wins) when resolving a task's ceiling:
    1. **Per-task explicit** — a typed first-step LLM planner decision or a
       value set via ``set_cost_budget``; applies only to this task and is
       retained in task-local metadata.
     2. **User preference** — ``max_task_cost_usd`` persisted from a typed
         planner decision or ``set_cost_budget`` call with
         ``scope="all_future_tasks"``; overrides the config default for all
         future tasks.
    3. **Config default** — ``MAX_TASK_COST_USD`` from ``.env`` / ``Settings``.

    The cascade resolves the persistent starting ceiling. Free-form intent,
    including scope and currency conversion, is interpreted semantically by
    the LLM and returned through a typed planner decision or tool call. Python
    validates that structured output and updates the live meter in place.

- **Accumulator** — ``BudgetMeter`` tracks ``spent_usd`` fed by per-call cost
  (computed with the same ``estimate_cost`` math that drives ``TokenTracker``).
  The meter lives on ``ExecutionContext`` so subagents share the parent's
  budget (fan-out can't multiply spend past the ceiling).

- **Enforcement** — the loop checks the meter before each LLM step; on breach
  it either finishes-and-summarizes gracefully or aborts, per
  ``BUDGET_BREACH_BEHAVIOR``.

A ceiling of ``0`` (or negative) means **unlimited** — the guard is dormant.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any, Callable, Dict, Optional

from loguru import logger

from copanion.utils.token_tracker import estimate_cost


# ── Accumulator ──────────────────────────────────────────────────────────


@dataclass
class BudgetMeter:
    """Tracks spend against a resolved per-task ceiling (USD).

    Shared across a task and its subagents via ``ExecutionContext.budget`` so
    orchestrator→worker fan-out accrues against one ceiling. A non-positive
    ``ceiling_usd`` disables enforcement (treated as unlimited).
    """

    ceiling_usd: float
    hard_stop_multiplier: float = 1.1
    spent_usd: float = 0.0

    @property
    def enabled(self) -> bool:
        return self.ceiling_usd > 0

    def add(self, cost_usd: float) -> None:
        if cost_usd and cost_usd > 0:
            self.spent_usd += float(cost_usd)

    def update_ceiling(self, ceiling_usd: float) -> None:
        """Set a new ceiling mid-task (e.g. from the ``set_cost_budget`` tool).

        Spend accumulated so far is preserved; enforcement re-evaluates against
        the new cap on the next loop iteration. A non-positive value disables
        enforcement (treated as unlimited). Because the meter is shared by
        reference via ``ExecutionContext.budget``, updating it here also
        re-caps any subagents fanning out under the same task.
        """
        self.ceiling_usd = max(0.0, float(ceiling_usd))

    def remaining(self) -> float:
        if not self.enabled:
            return float("inf")
        return max(0.0, self.ceiling_usd - self.spent_usd)

    def would_exceed(self, next_call_estimate: float = 0.0) -> bool:
        """True if spend (plus an optional next-call estimate) reaches the ceiling."""
        if not self.enabled:
            return False
        return (self.spent_usd + max(0.0, next_call_estimate)) >= self.ceiling_usd

    def is_hard_exceeded(self) -> bool:
        """True if spend has blown past the ceiling × hard-stop multiplier."""
        if not self.enabled:
            return False
        return self.spent_usd >= self.ceiling_usd * self.hard_stop_multiplier

    def snapshot(self) -> Dict[str, float]:
        rem = self.remaining()
        return {
            "spent": round(self.spent_usd, 4),
            "ceiling": round(self.ceiling_usd, 4),
            "remaining": (round(rem, 4) if rem != float("inf") else -1.0),
        }


@dataclass
class BudgetSlice:
    """Local subagent ceiling that delegates all spend to a shared task meter."""

    parent: BudgetMeter
    ceiling_usd: float
    hard_stop_multiplier: float = 1.1
    local_spent_usd: float = 0.0

    @classmethod
    def from_remaining_fraction(
        cls,
        parent: BudgetMeter,
        fraction: float,
    ) -> "BudgetSlice":
        fraction = max(0.0, min(float(fraction), 1.0))
        return cls(
            parent=parent,
            ceiling_usd=max(0.0, parent.remaining() * fraction),
        )

    @property
    def enabled(self) -> bool:
        return self.parent.enabled and self.ceiling_usd > 0

    @property
    def spent_usd(self) -> float:
        return self.local_spent_usd

    def add(self, cost_usd: float) -> None:
        if cost_usd and cost_usd > 0:
            self.local_spent_usd += float(cost_usd)
        self.parent.add(cost_usd)

    def update_ceiling(self, ceiling_usd: float) -> None:
        self.ceiling_usd = max(0.0, float(ceiling_usd))

    def remaining(self) -> float:
        if not self.enabled:
            return self.parent.remaining()
        return max(0.0, min(
            self.ceiling_usd - self.spent_usd,
            self.parent.remaining(),
        ))

    def would_exceed(self, next_call_estimate: float = 0.0) -> bool:
        estimate = max(0.0, next_call_estimate)
        return self.parent.would_exceed(estimate) or (
            self.enabled and self.spent_usd + estimate >= self.ceiling_usd
        )

    def is_hard_exceeded(self) -> bool:
        return self.parent.is_hard_exceeded() or (
            self.enabled
            and self.spent_usd >= self.ceiling_usd * self.hard_stop_multiplier
        )

    def snapshot(self) -> Dict[str, float]:
        remaining = self.remaining()
        return {
            "spent": round(self.spent_usd, 4),
            "ceiling": round(self.ceiling_usd, 4),
            "remaining": round(remaining, 4),
            "parent_spent": round(self.parent.spent_usd, 4),
            "parent_ceiling": round(self.parent.ceiling_usd, 4),
            "parent_remaining": round(self.parent.remaining(), 4),
        }


# ── Controller (BudgetResolver) ──────────────────────────────────────────


class TaskBudget:
    """Resolves the per-task ceiling via the cascade and mints ``BudgetMeter``s.

    Conforms to ``copanion.contracts.BudgetResolver``. One instance lives on
    the (main) Agent; subagents reuse the parent's meter rather than their own
    controller.
    """

    def __init__(
        self,
        *,
        default_ceiling_usd: float,
        hard_stop_multiplier: float = 1.1,
        breach_behavior: str = "graceful",
        enabled: bool = True,
        prefs_provider: Optional[Callable[[], Any]] = None,
    ) -> None:
        self.default_ceiling_usd = float(default_ceiling_usd or 0.0)
        self.hard_stop_multiplier = float(hard_stop_multiplier or 1.1)
        self.breach_behavior = (breach_behavior or "graceful").strip().lower()
        self.enabled = bool(enabled)
        self._prefs_provider = prefs_provider
        self._meter: Optional[BudgetMeter] = None

    # -- preference access -------------------------------------------------

    def _prefs(self) -> Any:
        if self._prefs_provider is None:
            return None
        try:
            return self._prefs_provider()
        except Exception:
            return None

    def _pref_ceiling(self) -> Optional[float]:
        prefs = self._prefs()
        if prefs is None:
            return None
        try:
            raw = prefs.get("max_task_cost_usd")
        except Exception:
            return None
        if raw is None:
            return None
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(value) or value < 0:
            logger.warning("[budget] ignoring invalid max_task_cost_usd preference")
            return None
        return value

    def _persist_pref(self, amount: float) -> bool:
        prefs = self._prefs()
        if prefs is None:
            logger.warning("[budget] no user preference store is available")
            return False
        try:
            result = prefs.set("max_task_cost_usd", float(amount))
            if result is False:
                return False
            logger.info(f"[budget] persisted user preference max_task_cost_usd=${amount:.2f}")
            return True
        except Exception as e:
            logger.warning(f"[budget] failed to persist max_task_cost_usd: {e}")
            return False

    def set_persistent_ceiling(self, amount_usd: float) -> bool:
        """Persist a ceiling as the ``max_task_cost_usd`` user preference.

        The current task's live meter is updated separately by the planner or
        tool. Return whether the durable preference was actually written.
        """
        return self._persist_pref(float(amount_usd))

    # -- cascade -----------------------------------------------------------

    def resolve_ceiling(self) -> float:
        """Resolve a task's *starting* ceiling from the persistent cascade.

        Precedence: user preference (``max_task_cost_usd``) > config default.
        Typed LLM planner decisions and tool calls re-cap the returned live
        meter outside this persistent-layer resolver.
        """
        if not self.enabled:
            return 0.0

        # (1) Persisted user preference.
        pref = self._pref_ceiling()
        if pref is not None:
            return pref

        # (2) Config default.
        return self.default_ceiling_usd

    def start_task(self) -> BudgetMeter:
        """Resolve the ceiling and return a fresh meter for the current task."""
        ceiling = self.resolve_ceiling()
        self._meter = BudgetMeter(
            ceiling_usd=ceiling,
            hard_stop_multiplier=self.hard_stop_multiplier,
        )
        return self._meter

    # -- BudgetResolver protocol -------------------------------------------

    def remaining(self) -> float:
        return self._meter.remaining() if self._meter is not None else float("inf")

    def would_exceed(self, next_call_estimate: float = 0.0) -> bool:
        if self._meter is None:
            return False
        return self._meter.would_exceed(next_call_estimate)


def cost_of_usage(usage: Optional[Dict[str, Any]], *, model: str) -> float:
    """Compute the USD cost of one LLM call from its ``usage`` dict.

    Mirrors ``TokenTracker.record`` so the budget meter and the daily token
    tracker always agree on per-call cost. Returns ``0.0`` on missing data.
    """
    if not usage or not model:
        return 0.0
    try:
        return estimate_cost(
            model=model,
            input_tokens=int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0),
            cached_input_tokens=int(usage.get("cached_input_tokens", 0) or 0),
            output_tokens=int(usage.get("output_tokens") or usage.get("completion_tokens") or 0),
            cache_creation_tokens=int(usage.get("cache_creation_tokens", 0) or 0),
            image_input_tokens=int(usage.get("image_input_tokens", 0) or 0),
        )
    except Exception as e:  # never let cost accounting break the loop
        logger.debug(f"[budget] cost_of_usage failed: {e}")
        return 0.0
