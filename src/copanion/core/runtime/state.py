"""Mutable per-run state for the loop-runtime seam."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

from copanion.core.context import Context
from copanion.core.execution_context import ExecutionContext
from copanion.core.runtime.request import RunRequest


@dataclass
class RunState:
    """Mutable state shared by loop services for one run.

    ``Context`` and ``ExecutionContext`` remain the canonical stores for
    conversation and ambient tool/runtime state. ``RunState`` coordinates them
    and carries seam-local metadata.
    """

    request: RunRequest
    context: Context
    execution: ExecutionContext
    started_at: float = field(default_factory=time.time)
    current_step: int = 0
    terminal_event: Optional[Dict[str, Any]] = None
    stop_reason: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)

    @property
    def elapsed_seconds(self) -> float:
        return time.time() - self.started_at
