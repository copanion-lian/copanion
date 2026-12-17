"""Run request value objects for the loop-runtime seam.

These types are intentionally small. They give loop strategies and services a
stable vocabulary without changing the existing ``Agent.run_events`` API.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional


def _new_run_id() -> str:
    return uuid.uuid4().hex


@dataclass(frozen=True)
class RunRequest:
    """Immutable description of one user-requested run.

    ``RunRequest`` is the stable input packet for loop strategies and services.
    It preserves the public ``Agent.run_events(task, context, images=...)``
    shape while making profile, loop, session, and multimodal metadata explicit
    for runtimes that should not reach back into ``Agent``.
    """

    task: str
    run_id: str = field(default_factory=_new_run_id)
    session_id: Optional[str] = None
    profile_name: str = "super_assistant"
    loop_name: str = "react"
    context: Any = None
    images: Any = None
    metadata: Mapping[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
