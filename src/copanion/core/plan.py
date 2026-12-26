"""Dynamic task planning — lightweight TODO list for multi-step tasks.

The agent creates and maintains a plan via the ``plan_task`` tool.  The plan
is injected into the LLM context every turn so that the agent always knows
what it has done and what is still pending.  Self-reflection also uses the
plan to determine completeness without relying purely on LLM judgment.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Literal, Optional

StepStatus = Literal["todo", "doing", "done", "skipped"]
PlanEvidenceType = Literal[
    "tool_success",
    "artifact_exists",
    "job_completed",
    "stage_activated",
    "manual_reason",
]

_STATUS_ICON: Dict[StepStatus, str] = {
    "todo": "○",
    "doing": "▶",
    "done": "✓",
    "skipped": "–",
}


def _parse_evidence_timestamp(value: object) -> float:
    """Accept stored numeric timestamps and ISO-8601 strings."""
    if value is None or value == "":
        return time.time()
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return time.time()
    try:
        return float(text)
    except ValueError:
        pass
    normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
    # ``datetime.fromisoformat`` on Python < 3.11 rejects timezone offsets
    # without a colon (e.g. ``+0800``).  Normalise ``±HHMM`` → ``±HH:MM`` so
    # ISO-8601 basic-format offsets parse across supported Python versions.
    normalized = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", normalized)
    try:
        return datetime.fromisoformat(normalized).timestamp()
    except ValueError:
        return time.time()


@dataclass
class PlanEvidence:
    """Factual support for a plan-step transition."""

    type: PlanEvidenceType
    ref: str
    timestamp: float = field(default_factory=time.time)
    summary: Optional[str] = None

    def to_dict(self) -> dict:
        d: dict = {
            "type": self.type,
            "ref": self.ref,
            "timestamp": self.timestamp,
        }
        if self.summary:
            d["summary"] = self.summary
        return d

    @classmethod
    def from_dict(cls, data: dict) -> "PlanEvidence":
        return cls(
            type=data.get("type", "manual_reason"),
            ref=str(data.get("ref") or ""),
            timestamp=_parse_evidence_timestamp(data.get("timestamp")),
            summary=data.get("summary"),
        )


@dataclass
class PlanStep:
    """A single step inside a task plan."""

    id: int
    description: str
    status: StepStatus = "todo"
    result: Optional[str] = None
    evidence: List[PlanEvidence] = field(default_factory=list)
    blocked_reason: Optional[str] = None

    def to_dict(self) -> dict:
        d: dict = {"id": self.id, "description": self.description, "status": self.status}
        if self.result:
            d["result"] = self.result
        if self.evidence:
            d["evidence"] = [e.to_dict() for e in self.evidence]
        if self.blocked_reason:
            d["blocked_reason"] = self.blocked_reason
        return d

    @classmethod
    def from_dict(cls, data: dict) -> "PlanStep":
        evidence = []
        for item in data.get("evidence") or []:
            if isinstance(item, dict):
                evidence.append(PlanEvidence.from_dict(item))
        return cls(
            id=data["id"],
            description=data["description"],
            status=data.get("status", "todo"),
            result=data.get("result"),
            evidence=evidence,
            blocked_reason=data.get("blocked_reason"),
        )


@dataclass
class TaskPlan:
    """A lightweight task plan maintained by the agent during execution."""

    goal: str
    steps: List[PlanStep] = field(default_factory=list)
    created_at_step: int = 0
    time_strategy: Optional[str] = None

    # ── Queries ────────────────────────────────────────────────────────

    def has_incomplete_steps(self) -> bool:
        """Return True if any step is still *todo* or *doing*."""
        return any(s.status in ("todo", "doing") for s in self.steps)

    def get_incomplete_descriptions(self) -> List[str]:
        """Return descriptions of steps that are not yet *done* or *skipped*."""
        return [s.description for s in self.steps if s.status in ("todo", "doing")]

    def progress_summary(self) -> str:
        """E.g. '3/5 done'."""
        done = sum(1 for s in self.steps if s.status in ("done", "skipped"))
        return f"{done}/{len(self.steps)} done"

    # ── Mutations ──────────────────────────────────────────────────────

    def update_from_steps(self, raw_steps: List[dict]) -> None:
        """Replace the step list from a list of plain dicts (tool input)."""
        self.steps = [PlanStep.from_dict(s) for s in raw_steps]

    def add_step(self, description: str, status: StepStatus = "todo") -> PlanStep:
        """Append a new step and return it."""
        new_id = max((s.id for s in self.steps), default=0) + 1
        step = PlanStep(id=new_id, description=description, status=status)
        self.steps.append(step)
        return step

    def finished_steps(self) -> frozenset[tuple[int, str]]:
        """Id and wording of every step that is done or skipped."""
        return frozenset(
            (s.id, s.description) for s in self.steps if s.status in ("done", "skipped")
        )

    # ── Rendering ──────────────────────────────────────────────────────

    def render(self) -> str:
        """Compact text representation for injection into LLM messages.

        Designed to be ~15-25 tokens per step.
        """
        lines = [f"## Current Plan: {self.goal}  ({self.progress_summary()})"]
        if self.time_strategy:
            lines.append(f"Time strategy: {self.time_strategy}")
        for s in self.steps:
            icon = _STATUS_ICON.get(s.status, "?")
            line = f"{icon} {s.id}. {s.description}"
            if s.result:
                line += f"  → {s.result}"
            lines.append(line)
        return "\n".join(lines)

    def to_dict(self) -> dict:
        data = {
            "goal": self.goal,
            "steps": [s.to_dict() for s in self.steps],
            "created_at_step": self.created_at_step,
        }
        if self.time_strategy:
            data["time_strategy"] = self.time_strategy
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "TaskPlan":
        """Restore a task plan from a persisted dictionary."""
        try:
            created_at_step = int(data.get("created_at_step") or 0)
        except (TypeError, ValueError):
            created_at_step = 0
        plan = cls(
            goal=str(data.get("goal") or "Task plan"),
            steps=[],
            created_at_step=created_at_step,
            time_strategy=(
                str(data.get("time_strategy") or "").strip() or None
            ),
        )
        raw_steps = data.get("steps") or []
        if isinstance(raw_steps, list):
            plan.update_from_steps([
                step for step in raw_steps
                if isinstance(step, dict)
            ])
        return plan
