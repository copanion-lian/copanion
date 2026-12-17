"""Conservative health assessment for long-running background jobs.

The monitor deliberately separates observation from control.  It summarizes
durable liveness and metric evidence for the agent, but never terminates a job
or changes an experiment plan.  Destructive decisions remain explicit tool
actions (or an independently configured hard runtime cap).
"""

from __future__ import annotations

import json
import math
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

HealthState = Literal[
    "warming_up",
    "healthy",
    "plateau",
    "degrading",
    "stalled",
    "unhealthy",
    "completed",
    "failed",
    "unknown",
]

_CRITICAL_LOG_PATTERNS = (
    re.compile(r"traceback \(most recent call last\)", re.IGNORECASE),
    re.compile(r"\b(?:cuda )?out of memory\b|\boom\b", re.IGNORECASE),
    re.compile(r"\bdevice-side assert\b", re.IGNORECASE),
    re.compile(r"\bsegmentation fault\b", re.IGNORECASE),
)

# A multi-day JSONL metrics file can grow without bound. Health checks only
# need a recent trend window, so never load an arbitrarily large file merely
# to assess it. Small JSON arrays/history objects remain supported in full.
_MAX_METRIC_READ_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True)
class JobHealthAssessment:
    state: HealthState
    summary: str
    recommended_action: str
    next_check_seconds: int
    reasons: tuple[str, ...] = ()
    metric_name: str | None = None
    latest_metric: float | None = None
    best_metric: float | None = None
    metric_samples: int = 0
    last_activity_age_seconds: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def normalize_health_policy(value: object) -> dict[str, Any]:
    """Validate the small, job-agnostic metric policy accepted by tools."""

    if value in (None, {}):
        return {}
    if not isinstance(value, Mapping):
        raise ValueError("health_policy must be an object")

    metric = str(value.get("primary_metric") or "").strip()
    direction = str(value.get("direction") or "minimize").strip().lower()
    aliases = {"min": "minimize", "max": "maximize"}
    direction = aliases.get(direction, direction)
    if direction not in {"minimize", "maximize"}:
        raise ValueError("health_policy.direction must be minimize or maximize")
    if not metric and "direction" in value:
        raise ValueError("health_policy.primary_metric is required with direction")

    min_delta = _finite_float(value.get("min_delta", 0.0), "min_delta")
    if min_delta < 0:
        raise ValueError("health_policy.min_delta must be non-negative")
    warmup = _bounded_int(value.get("warmup_samples", 3), "warmup_samples", 1, 1000)
    patience = _bounded_int(
        value.get("patience_samples", 5),
        "patience_samples",
        2,
        1000,
    )

    expected_raw = value.get("expected_update_seconds")
    expected = None
    if expected_raw is not None:
        expected = _finite_float(expected_raw, "expected_update_seconds")
        if expected <= 0:
            raise ValueError(
                "health_policy.expected_update_seconds must be positive"
            )

    return {
        "primary_metric": metric or None,
        "direction": direction,
        "min_delta": min_delta,
        "warmup_samples": warmup,
        "patience_samples": patience,
        "expected_update_seconds": expected,
    }


def assess_job_health(
    *,
    process_alive: bool,
    status: str,
    log_file: str | None,
    progress_file: str | None,
    metrics_file: str | None,
    health_policy: Mapping[str, Any] | None = None,
    default_stall_seconds: float = 600.0,
    now: float | None = None,
) -> JobHealthAssessment:
    """Summarize liveness and metric trends without taking control actions."""

    current_time = time.time() if now is None else float(now)
    policy = normalize_health_policy(health_policy)
    activity_age = _last_activity_age(
        (log_file, progress_file, metrics_file),
        now=current_time,
    )
    log_tail = _read_tail(log_file)

    if status == "completed":
        return JobHealthAssessment(
            state="completed",
            summary="The job completed.",
            recommended_action="Validate its artifacts and recorded metrics.",
            next_check_seconds=0,
            last_activity_age_seconds=activity_age,
        )
    if status in {"failed", "cancelled"} or not process_alive:
        state: HealthState = "failed" if status == "failed" else "unknown"
        return JobHealthAssessment(
            state=state,
            summary=f"The job is not running (durable status: {status}).",
            recommended_action=(
                "Inspect the exit record and log, then resume from the latest "
                "valid checkpoint if the failure is recoverable."
            ),
            next_check_seconds=0,
            reasons=(status,),
            last_activity_age_seconds=activity_age,
        )

    critical = [
        pattern.pattern
        for pattern in _CRITICAL_LOG_PATTERNS
        if pattern.search(log_tail)
    ]
    if critical:
        return JobHealthAssessment(
            state="unhealthy",
            summary="The live job log contains a critical failure signature.",
            recommended_action=(
                "Inspect the surrounding log and checkpoint state now. Stop or "
                "restart only after confirming the failure is current."
            ),
            next_check_seconds=60,
            reasons=tuple(critical),
            last_activity_age_seconds=activity_age,
        )

    expected = policy.get("expected_update_seconds")
    stall_after = max(
        30.0,
        (
            float(expected) * 2.0
            if isinstance(expected, (int, float))
            else float(default_stall_seconds)
        ),
    )
    if activity_age is not None and activity_age >= stall_after:
        return JobHealthAssessment(
            state="stalled",
            summary=(
                f"No log, progress, metric, or heartbeat file changed for "
                f"{activity_age:.0f}s."
            ),
            recommended_action=(
                "Inspect GPU/CPU utilization and the latest checkpoint before "
                "deciding whether to stop; a quiet kernel alone is not proof of failure."
            ),
            next_check_seconds=60,
            reasons=(f"activity age {activity_age:.0f}s >= {stall_after:.0f}s",),
            last_activity_age_seconds=activity_age,
        )

    metric_name = policy.get("primary_metric")
    warmup = int(policy.get("warmup_samples") or 3)
    patience = int(policy.get("patience_samples") or 5)
    values = _metric_values(
        metrics_file,
        str(metric_name or ""),
        limit=max(500, warmup + patience),
    )
    if metric_name and values:
        finite_values = [value for value in values if math.isfinite(value)]
        if len(finite_values) != len(values):
            return JobHealthAssessment(
                state="unhealthy",
                summary=f"The primary metric {metric_name!r} contains NaN or infinity.",
                recommended_action=(
                    "Inspect the current batch and latest valid checkpoint; stop "
                    "or restart only after confirming numerical failure."
                ),
                next_check_seconds=60,
                reasons=("non-finite primary metric",),
                metric_name=str(metric_name),
                metric_samples=len(values),
                last_activity_age_seconds=activity_age,
            )

        direction = str(policy.get("direction") or "minimize")
        latest = finite_values[-1]
        best = min(finite_values) if direction == "minimize" else max(finite_values)
        min_delta = float(policy.get("min_delta") or 0.0)
        if len(finite_values) < warmup + patience:
            return JobHealthAssessment(
                state="warming_up",
                summary=(
                    f"Collected {len(finite_values)} {metric_name!r} samples; "
                    "more evidence is needed for a trend decision."
                ),
                recommended_action="Continue and review after more metric samples arrive.",
                next_check_seconds=_review_interval(expected, "warming_up"),
                metric_name=str(metric_name),
                latest_metric=latest,
                best_metric=best,
                metric_samples=len(finite_values),
                last_activity_age_seconds=activity_age,
            )

        # Compare the latest patience window with the immediately preceding
        # window. An old lucky optimum should not hide a genuine recovery or
        # make an improving current run look permanently plateaued.
        baseline_start = max(0, len(finite_values) - (2 * patience))
        earlier = finite_values[baseline_start:-patience]
        recent = finite_values[-patience:]
        earlier_best = min(earlier) if direction == "minimize" else max(earlier)
        recent_best = min(recent) if direction == "minimize" else max(recent)
        improvement = (
            earlier_best - recent_best
            if direction == "minimize"
            else recent_best - earlier_best
        )
        worsening = _consistently_worsening(recent, direction, min_delta)
        if worsening:
            return JobHealthAssessment(
                state="degrading",
                summary=(
                    f"{metric_name!r} worsened consistently over the latest "
                    f"{patience} samples."
                ),
                recommended_action=(
                    "Inspect companion metrics and the training log soon. Do not "
                    "stop from this trend alone; confirm it persists beyond noise."
                ),
                next_check_seconds=_review_interval(expected, "degrading"),
                reasons=("consistent adverse primary-metric trend",),
                metric_name=str(metric_name),
                latest_metric=latest,
                best_metric=best,
                metric_samples=len(finite_values),
                last_activity_age_seconds=activity_age,
            )
        if improvement <= min_delta:
            return JobHealthAssessment(
                state="plateau",
                summary=(
                    f"{metric_name!r} has not improved by more than {min_delta:g} "
                    f"over the latest {patience} samples."
                ),
                recommended_action=(
                    "Review the experiment's own early-stopping policy, secondary "
                    "metrics, and checkpoint quality before intervening."
                ),
                next_check_seconds=_review_interval(expected, "plateau"),
                reasons=("primary metric patience window exhausted",),
                metric_name=str(metric_name),
                latest_metric=latest,
                best_metric=best,
                metric_samples=len(finite_values),
                last_activity_age_seconds=activity_age,
            )
        return JobHealthAssessment(
            state="healthy",
            summary=(
                f"{metric_name!r} improved by {improvement:g} across the latest "
                f"{patience}-sample review window."
            ),
            recommended_action="Continue; the next review can be less frequent.",
            next_check_seconds=_review_interval(expected, "healthy"),
            metric_name=str(metric_name),
            latest_metric=latest,
            best_metric=best,
            metric_samples=len(finite_values),
            last_activity_age_seconds=activity_age,
        )

    if metric_name:
        return JobHealthAssessment(
            state="unknown",
            summary=f"No numeric samples for the primary metric {metric_name!r} yet.",
            recommended_action=(
                "Continue briefly, then verify that the metrics writer uses the "
                "configured key and emits JSON, JSONL, or a JSON history object."
            ),
            next_check_seconds=_review_interval(expected, "warming_up"),
            reasons=("configured primary metric not observed",),
            metric_name=str(metric_name),
            last_activity_age_seconds=activity_age,
        )

    if activity_age is None:
        return JobHealthAssessment(
            state="unknown",
            summary="The process is alive but no observable health files exist yet.",
            recommended_action=(
                "Continue briefly, then require a log, heartbeat, or metrics file "
                "before treating a multi-day run as healthy."
            ),
            next_check_seconds=300,
        )
    return JobHealthAssessment(
        state="healthy",
        summary=f"The process is alive and observable activity is {activity_age:.0f}s old.",
        recommended_action=(
            "Continue. Configure a primary metric for trend-aware plateau and "
            "degradation reviews."
        ),
        next_check_seconds=_review_interval(expected, "healthy"),
        last_activity_age_seconds=activity_age,
    )


def _metric_values(
    path: str | None,
    metric_name: str,
    *,
    limit: int = 500,
) -> list[float]:
    if not path or not metric_name:
        return []
    records = _read_metric_records(path, limit=limit)
    values: list[float] = []
    for record in records:
        value = _nested_value(record, metric_name)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        values.append(float(value))
    return values


def _read_metric_records(path: str, limit: int = 500) -> list[dict[str, Any]]:
    try:
        metric_path = Path(path)
        size = metric_path.stat().st_size
        with metric_path.open("rb") as handle:
            if size > _MAX_METRIC_READ_BYTES:
                handle.seek(size - _MAX_METRIC_READ_BYTES)
                raw_bytes = handle.read(_MAX_METRIC_READ_BYTES)
                # The first record may be a partial JSONL line.
                _, separator, raw_bytes = raw_bytes.partition(b"\n")
                if not separator:
                    return []
            else:
                raw_bytes = handle.read()
        raw = raw_bytes.decode("utf-8", errors="replace")
    except OSError:
        return []
    records: list[dict[str, Any]] = []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        data = None
    if isinstance(data, list):
        records = [item for item in data if isinstance(item, dict)]
    elif isinstance(data, dict):
        for key in ("history", "metrics", "records"):
            nested = data.get(key)
            if isinstance(nested, list):
                records = [item for item in nested if isinstance(item, dict)]
                break
        else:
            records = [data]
    else:
        for line in raw.splitlines():
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict):
                records.append(item)
    return records[-max(1, int(limit)) :]


def _nested_value(record: Mapping[str, Any], dotted_name: str) -> object:
    value: object = record
    for part in dotted_name.split("."):
        if not isinstance(value, Mapping):
            return None
        value = value.get(part)
    return value


def _last_activity_age(paths: Sequence[str | None], *, now: float) -> float | None:
    mtimes: list[float] = []
    for raw in paths:
        if not raw:
            continue
        try:
            mtimes.append(Path(raw).stat().st_mtime)
        except OSError:
            continue
    if not mtimes:
        return None
    return max(0.0, now - max(mtimes))


def _read_tail(path: str | None, max_bytes: int = 8192) -> str:
    if not path:
        return ""
    try:
        with Path(path).open("rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            handle.seek(max(0, size - max_bytes))
            return handle.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def _review_interval(expected: object, state: str) -> int:
    base = float(expected) if isinstance(expected, (int, float)) else 300.0
    if state == "healthy":
        value = max(300.0, base * 2.0)
    elif state == "warming_up":
        value = min(900.0, max(60.0, base))
    else:
        value = min(900.0, max(60.0, base))
    return int(min(3600.0, value))


def _consistently_worsening(
    values: Sequence[float],
    direction: str,
    min_delta: float,
) -> bool:
    if len(values) < 3:
        return False
    tolerance = max(0.0, min_delta)
    if direction == "minimize":
        return all(right > left + tolerance for left, right in zip(values, values[1:]))
    return all(right < left - tolerance for left, right in zip(values, values[1:]))


def _finite_float(value: object, name: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"health_policy.{name} must be numeric")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"health_policy.{name} must be numeric") from exc
    if not math.isfinite(number):
        raise ValueError(f"health_policy.{name} must be finite")
    return number


def _bounded_int(value: object, name: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool):
        raise ValueError(f"health_policy.{name} must be an integer")
    try:
        numeric = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"health_policy.{name} must be an integer") from exc
    if not math.isfinite(numeric) or not numeric.is_integer():
        raise ValueError(f"health_policy.{name} must be an integer")
    number = int(numeric)
    if number < minimum or number > maximum:
        raise ValueError(
            f"health_policy.{name} must be between {minimum} and {maximum}"
        )
    return number
