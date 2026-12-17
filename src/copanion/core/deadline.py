"""Monotonic operational deadline shared by an agent and its tools."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True)
class DeadlineSnapshot:
    total_seconds: float
    elapsed_seconds: float
    remaining_seconds: float
    closure_reserve_seconds: float
    finalization_floor_seconds: float
    work_remaining_seconds: float
    validation_remaining_seconds: float

    @property
    def in_closure_reserve(self) -> bool:
        return self.remaining_seconds <= self.closure_reserve_seconds

    @property
    def in_finalization_floor(self) -> bool:
        return self.remaining_seconds <= self.finalization_floor_seconds

    @property
    def foreground_remaining_seconds(self) -> float:
        """Time available to a bounded foreground action in this phase."""

        if self.in_closure_reserve:
            return self.validation_remaining_seconds
        return self.work_remaining_seconds


def closure_reserve_seconds(total_seconds: float, cap_seconds: float) -> float:
    """Return a bounded reserve that scales with the task's duration."""

    total = max(0.0, float(total_seconds))
    cap = max(0.0, float(cap_seconds))
    if total <= 0 or cap <= 0:
        return 0.0
    # Short tasks cannot afford a large fixed reserve; long tasks should still
    # keep enough time for validation, a small repair, cleanup, and delivery.
    adaptive = max(30.0, total * 0.10)
    return min(cap, adaptive, total * 0.20)


def finalization_floor_seconds(closure_seconds: float) -> float:
    """Reserve a small tail of the closure window for the final response."""

    reserve = max(0.0, float(closure_seconds))
    return min(30.0, reserve * 0.50)


class ExecutionDeadline:
    """One hard runtime and a protected closure window.

    The clock is monotonic, so wall-clock corrections cannot extend or shorten
    a running task. This object does not cancel work itself; tools use it to
    bound operations and the loop uses it to enter finalization deliberately.
    """

    def __init__(
        self,
        *,
        total_seconds: float,
        closure_reserve_seconds: float,
        initial_elapsed_seconds: float = 0.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._clock = clock
        self.reset(
            total_seconds=total_seconds,
            closure_reserve_seconds=closure_reserve_seconds,
            initial_elapsed_seconds=initial_elapsed_seconds,
        )

    def reset(
        self,
        *,
        total_seconds: float,
        closure_reserve_seconds: float,
        initial_elapsed_seconds: float = 0.0,
    ) -> None:
        """Reconfigure the shared deadline without breaking child references."""

        total = float(total_seconds)
        reserve = float(closure_reserve_seconds)
        initial_elapsed = float(initial_elapsed_seconds)
        if not math.isfinite(total) or total <= 0:
            raise ValueError("total_seconds must be finite and positive")
        if not math.isfinite(reserve) or reserve < 0:
            raise ValueError("closure_reserve_seconds must be finite and non-negative")
        if not math.isfinite(initial_elapsed) or initial_elapsed < 0:
            raise ValueError("initial_elapsed_seconds must be finite and non-negative")
        self.total_seconds = total
        self.closure_reserve_seconds = min(reserve, total)
        self.finalization_floor_seconds = finalization_floor_seconds(
            self.closure_reserve_seconds
        )
        self._started_at = self._clock() - initial_elapsed
        self._active = True

    @property
    def active(self) -> bool:
        return self._active

    def disable(self) -> None:
        """Disable enforcement in place so shared child references stay valid."""

        self._active = False

    def snapshot(self) -> DeadlineSnapshot:
        if not self._active:
            return DeadlineSnapshot(
                total_seconds=math.inf,
                elapsed_seconds=0.0,
                remaining_seconds=math.inf,
                closure_reserve_seconds=0.0,
                finalization_floor_seconds=0.0,
                work_remaining_seconds=math.inf,
                validation_remaining_seconds=0.0,
            )
        elapsed = max(0.0, self._clock() - self._started_at)
        remaining = max(0.0, self.total_seconds - elapsed)
        closure_remaining = min(remaining, self.closure_reserve_seconds)
        return DeadlineSnapshot(
            total_seconds=self.total_seconds,
            elapsed_seconds=elapsed,
            remaining_seconds=remaining,
            closure_reserve_seconds=self.closure_reserve_seconds,
            finalization_floor_seconds=self.finalization_floor_seconds,
            work_remaining_seconds=max(
                0.0,
                remaining - self.closure_reserve_seconds,
            ),
            validation_remaining_seconds=max(
                0.0,
                closure_remaining - self.finalization_floor_seconds,
            ),
        )

    def limit_work_seconds(self, requested_seconds: float) -> int:
        """Clamp new or background work to the pre-closure window."""

        requested = max(0.0, float(requested_seconds))
        available = self.snapshot().work_remaining_seconds
        return max(0, int(min(requested, available)))

    def limit_foreground_seconds(self, requested_seconds: float) -> int:
        """Clamp a foreground action to the current work/validation phase."""

        requested = max(0.0, float(requested_seconds))
        available = self.snapshot().foreground_remaining_seconds
        return max(0, int(min(requested, available)))

    def render_hint(self) -> str:
        if not self._active:
            return ""
        snap = self.snapshot()
        return (
            "## Operational Deadline\n"
            f"Hard runtime remaining: {snap.remaining_seconds:.0f}s; "
            f"new-work window: {snap.work_remaining_seconds:.0f}s; "
            f"validation/repair time: {snap.validation_remaining_seconds:.0f}s; "
            f"final-response floor: {snap.finalization_floor_seconds:.0f}s. "
            "Do not launch work whose expected runtime exceeds the new-work "
            "window. Prefer resumable anytime work that atomically commits a "
            "valid best-so-far artifact. During the validation window, run only "
            "bounded checks or small repairs; during the final-response floor, "
            "stop using tools and answer with the best validated result."
        )
