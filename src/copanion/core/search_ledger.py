"""Durable trial ledger for search and hyperparameter workflows."""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

TrialStatus = Literal["running", "completed", "failed", "excluded"]


@dataclass
class TrialRecord:
    trial_id: str
    config: dict[str, Any]
    status: TrialStatus
    started_at: float
    ended_at: float | None = None
    metric_name: str = "metric"
    metric_value: float | None = None
    cost_seconds: float | None = None
    gpu_name: str | None = None
    failure_class: str | None = None
    artifact_paths: list[str] = field(default_factory=list)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TrialRecord":
        return cls(
            trial_id=str(data["trial_id"]),
            config=dict(data.get("config") or {}),
            status=data.get("status", "running"),
            started_at=float(data.get("started_at") or time.time()),
            ended_at=data.get("ended_at"),
            metric_name=str(data.get("metric_name") or "metric"),
            metric_value=data.get("metric_value"),
            cost_seconds=data.get("cost_seconds"),
            gpu_name=data.get("gpu_name"),
            failure_class=data.get("failure_class"),
            artifact_paths=list(data.get("artifact_paths") or []),
        )


class SearchLedger:
    def __init__(self, workspace: str | Path):
        self.workspace = Path(workspace)
        self.path = self.workspace / ".copanion" / "search_ledger.json"
        self.trials: dict[str, TrialRecord] = {}
        self._load()

    def _load(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            self.trials = {}
            return
        self.trials = {
            str(t["trial_id"]): TrialRecord.from_dict(t)
            for t in data.get("trials", [])
            if isinstance(t, dict) and t.get("trial_id")
        }

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps({"trials": [asdict(t) for t in self.trials.values()]}, indent=2, sort_keys=True),
            encoding="utf-8",
        )

    def record_trial_start(self, config: dict[str, Any], trial_id: str | None = None, metric_name: str = "metric") -> TrialRecord:
        trial_id = trial_id or f"trial_{uuid.uuid4().hex[:12]}"
        rec = TrialRecord(
            trial_id=trial_id,
            config=dict(config),
            status="running",
            started_at=time.time(),
            metric_name=metric_name,
        )
        self.trials[trial_id] = rec
        self._save()
        return rec

    def record_trial_result(self, trial_id: str, metric_value: float, artifacts: list[str] | None = None) -> TrialRecord:
        rec = self.trials[trial_id]
        rec.status = "completed"
        rec.ended_at = time.time()
        rec.metric_value = float(metric_value)
        rec.cost_seconds = rec.ended_at - rec.started_at
        rec.artifact_paths = list(artifacts or rec.artifact_paths)
        self._save()
        return rec

    def record_trial_failure(self, trial_id: str, failure_class: str, artifacts: list[str] | None = None) -> TrialRecord:
        rec = self.trials[trial_id]
        rec.status = "failed"
        rec.ended_at = time.time()
        rec.cost_seconds = rec.ended_at - rec.started_at
        rec.failure_class = failure_class
        rec.artifact_paths = list(artifacts or rec.artifact_paths)
        self._save()
        return rec

    def best_so_far(self, metric_name: str = "metric", maximize: bool = True) -> TrialRecord | None:
        completed = [
            t for t in self.trials.values()
            if t.status == "completed" and t.metric_name == metric_name and t.metric_value is not None
        ]
        if not completed:
            return None
        return max(completed, key=lambda t: t.metric_value) if maximize else min(completed, key=lambda t: t.metric_value)

    def marginal_improvement(self, window: int = 5, maximize: bool = True) -> float:
        completed = [t for t in self.trials.values() if t.status == "completed" and t.metric_value is not None]
        completed.sort(key=lambda t: t.ended_at or t.started_at)
        if len(completed) < 2:
            return float("inf")
        recent = completed[-max(2, window):]
        values = [float(t.metric_value) for t in recent]
        return (max(values) - values[0]) if maximize else (values[0] - min(values))

    def should_continue(self, max_trials: int, max_seconds: int, min_delta: float, patience: int) -> tuple[bool, str]:
        now = time.time()
        all_trials = list(self.trials.values())
        if len(all_trials) >= max_trials:
            return False, f"max_trials reached ({len(all_trials)}/{max_trials})"
        if all_trials and now - min(t.started_at for t in all_trials) >= max_seconds:
            return False, f"max_seconds reached ({max_seconds})"
        completed = [t for t in all_trials if t.status == "completed" and t.metric_value is not None]
        if len(completed) >= patience:
            recent = sorted(completed, key=lambda t: t.ended_at or t.started_at)[-patience:]
            # Patience is about whether the incumbent improved during the
            # recent window, not the spread of scores inside the window.
            # An early best followed by flat worse trials should stop.
            prior = [
                t for t in completed
                if (t.ended_at or t.started_at) < (recent[0].ended_at or recent[0].started_at)
            ]
            if prior:
                baseline = max(float(t.metric_value) for t in prior)
                improvement = max(float(t.metric_value) for t in recent) - baseline
            else:
                vals = [float(t.metric_value) for t in recent]
                improvement = vals[-1] - vals[0]
            if improvement < min_delta:
                return False, f"no improvement >= {min_delta} over last {patience} completed trials"
        return True, "budget remains"
