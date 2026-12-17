"""Explicit wall-clock awareness for one logical task.

The service is deliberately dormant until an LLM planner decision or the
``set_time_budget`` tool activates it. It does not parse user text or enforce a
deadline itself; the runtime projects its snapshot onto the shared execution
deadline. It creates no persistence for tasks without an explicit constraint.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

from loguru import logger


def render_time_hints(execution: Any, *, plan_time_strategy: str | None = None) -> list[str]:
    """Share the live task time context between the worker and completion reviewers.

    State when no explicit task budget is set. An operational deadline or
    external process timeout is not an implicit task budget.
    """
    hints: list[str] = []
    service = getattr(execution, "time_awareness", None)
    if service is not None:
        try:
            hint = service.render_hint(plan_time_strategy=plan_time_strategy)
            if hint:
                hints.append(hint)
        except Exception:
            logger.debug("[time-awareness] dynamic hint failed", exc_info=True)
    if service is None or not service.active:
        hints.append(
            "No explicit time budget is set. Determine the next steps based on "
            "the task objectives, evidence quality, and expected benefit."
        )
    deadline = getattr(execution, "deadline", None)
    if deadline is not None:
        try:
            hint = deadline.render_hint()
            if hint:
                hints.append(hint)
        except Exception:
            logger.debug("[deadline] dynamic hint failed", exc_info=True)
    return hints


# Share of the budget still unspent above which converging is treated as
# leaving allocated quality on the table rather than as finishing efficiently.
_AMPLE_REMAINING_FRACTION = 0.5
_FINALIZATION_REMAINING_FRACTION = 0.2
_SHORT_TASK_FINALIZATION_MAX_FRACTION = 0.4
_MIN_FINALIZATION_GUIDANCE_SECONDS = 60.0


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp must include a timezone")
    return parsed.astimezone(timezone.utc)


@dataclass(frozen=True)
class TimeSnapshot:
    total_seconds: float
    elapsed_seconds: float
    remaining_seconds: float
    source: str
    revision: int


@dataclass(frozen=True)
class TimeConstraintDecision:
    """Validated semantic decision emitted by an existing LLM turn."""

    kind: str
    source: str
    duration_seconds: Optional[float] = None
    deadline_utc: Optional[datetime] = None

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "TimeConstraintDecision":
        if value.get("operation") != "activate":
            raise ValueError("time constraint operation must be 'activate'")

        kind = str(value.get("kind") or "")
        if kind not in {"max_duration", "absolute_deadline"}:
            raise ValueError("unsupported time constraint kind")

        source = str(value.get("source") or "").strip()
        if source != "current_user_request":
            raise ValueError(
                "time constraint source must be current_user_request"
            )

        duration: Optional[float] = None
        deadline: Optional[datetime] = None
        if kind == "max_duration":
            raw_duration = value.get("duration_seconds")
            if isinstance(raw_duration, bool):
                raise ValueError("duration_seconds must be a number")
            try:
                duration = float(raw_duration)
            except (TypeError, ValueError) as exc:
                raise ValueError("duration_seconds must be a number") from exc
            if not math.isfinite(duration) or duration <= 0:
                raise ValueError("duration_seconds must be finite and positive")
        else:
            raw_deadline = value.get("deadline_utc")
            if not isinstance(raw_deadline, str) or not raw_deadline.strip():
                raise ValueError("deadline_utc is required")
            deadline = _parse_utc(raw_deadline)

        return cls(
            kind=kind,
            source=source,
            duration_seconds=duration,
            deadline_utc=deadline,
        )


@dataclass
class _Ledger:
    total_seconds: float
    started_at_utc: str
    source: str
    revision: int = 1


class TimeAwarenessService:
    """Small typed wall-clock ledger with optional atomic checkpoints."""

    def __init__(
        self,
        checkpoint_path: str | Path | None = None,
        *,
        expected_provenance_hash: str | None = None,
    ) -> None:
        self._checkpoint_path = Path(checkpoint_path) if checkpoint_path else None
        self._ledger: Optional[_Ledger] = None
        self._status = "active"
        self._persisted_token: Optional[str] = None
        self._provenance_hash = expected_provenance_hash
        self._lock = asyncio.Lock()

    @property
    def active(self) -> bool:
        return self._ledger is not None

    @property
    def checkpoint_path(self) -> Optional[Path]:
        return self._checkpoint_path

    def set_provenance(self, activation_payload: Mapping[str, Any]) -> str:
        """Bind future checkpoints to the typed LLM/tool activation payload."""

        canonical = json.dumps(
            activation_payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        self._provenance_hash = hashlib.sha256(
            canonical.encode("utf-8")
        ).hexdigest()
        return self._provenance_hash

    @property
    def provenance_hash(self) -> Optional[str]:
        return self._provenance_hash

    def restore_provenance_hash(self, value: Optional[str]) -> None:
        self._provenance_hash = value

    def export_state(self) -> Optional[dict[str, Any]]:
        """Return a read-only subprocess view of the active ledger."""

        if self._ledger is None:
            return None
        return {
            "schema_version": 1,
            "status": self._status,
            "ledger": asdict(self._ledger),
            "activation_payload_hash": self._provenance_hash,
        }

    async def activate(
        self,
        *,
        minutes: float,
        source: str,
        started_at_utc: datetime | None = None,
    ) -> TimeSnapshot:
        """Activate or replace the explicit task budget.

        ``minutes=0`` disables the ledger.  Callers must obtain ``minutes`` and
        ``source`` from typed LLM/tool output; this method never examines text.
        """

        value = float(minutes)
        if not math.isfinite(value) or value < 0:
            raise ValueError("minutes must be a finite non-negative number")

        async with self._lock:
            previous = (
                self._ledger,
                self._status,
                self._persisted_token,
            )
            if value == 0:
                if self._ledger is None:
                    return TimeSnapshot(0.0, 0.0, 0.0, source, 0)
                self._status = "disabled"
                try:
                    await self._write_checkpoint()
                except Exception:
                    (
                        self._ledger,
                        self._status,
                        self._persisted_token,
                    ) = previous
                    raise
                self._ledger = None
                await self._delete_checkpoint()
                return TimeSnapshot(0.0, 0.0, 0.0, source, 0)

            started_value = started_at_utc or _utc_now()
            if started_value.tzinfo is None:
                raise ValueError("started_at_utc must include a timezone")
            started = started_value.astimezone(timezone.utc)
            revision = self._ledger.revision + 1 if self._ledger else 1
            self._ledger = _Ledger(
                total_seconds=value * 60.0,
                started_at_utc=started.isoformat(),
                source=str(source or "explicit_user"),
                revision=revision,
            )
            self._status = "active"
            try:
                await self._write_checkpoint()
            except Exception:
                (
                    self._ledger,
                    self._status,
                    self._persisted_token,
                ) = previous
                raise
            return self.snapshot()

    async def activate_from_decision(
        self,
        decision: Mapping[str, Any],
        *,
        started_at_utc: datetime,
    ) -> TimeSnapshot:
        """Activate from validated structured LLM output, never raw text."""

        parsed = TimeConstraintDecision.from_mapping(decision)
        started = started_at_utc.astimezone(timezone.utc)
        if parsed.kind == "max_duration":
            total_seconds = parsed.duration_seconds or 0.0
        else:
            assert parsed.deadline_utc is not None
            total_seconds = (parsed.deadline_utc - started).total_seconds()
            if total_seconds <= 0:
                raise ValueError("deadline_utc must be after the task start")
        return await self.activate(
            minutes=total_seconds / 60.0,
            source=parsed.source,
            started_at_utc=started,
        )

    async def revise(
        self,
        *,
        operation: str,
        source: str,
        minutes: float | None = None,
        deadline_utc: str | None = None,
        started_at_utc: datetime | None = None,
    ) -> TimeSnapshot:
        """Apply a typed model/tool revision to the enforced constraint."""

        if operation == "disable":
            return await self.activate(minutes=0, source=source)

        if operation in {"activate", "set_total"}:
            if minutes is None:
                raise ValueError("minutes is required for set_total")
            started = (
                started_at_utc
                or (
                    _parse_utc(self._ledger.started_at_utc)
                    if self._ledger is not None
                    else _utc_now()
                )
            )
            return await self.activate(
                minutes=minutes,
                source=source,
                started_at_utc=started,
            )

        if operation == "extend_by":
            if minutes is None:
                raise ValueError("minutes is required for extend_by")
            if not math.isfinite(float(minutes)) or float(minutes) <= 0:
                raise ValueError("minutes must be finite and positive")
            ledger = self._ledger
            if ledger is None:
                raise ValueError("cannot extend an inactive time constraint")
            return await self.activate(
                minutes=(ledger.total_seconds / 60.0) + float(minutes),
                source=source,
                started_at_utc=_parse_utc(ledger.started_at_utc),
            )

        if operation == "set_deadline":
            if not deadline_utc:
                raise ValueError("deadline_utc is required for set_deadline")
            anchor = (
                _parse_utc(self._ledger.started_at_utc)
                if self._ledger is not None
                else (started_at_utc or _utc_now()).astimezone(timezone.utc)
            )
            deadline = _parse_utc(deadline_utc)
            total_seconds = (deadline - anchor).total_seconds()
            if total_seconds <= 0:
                raise ValueError("deadline_utc must be after the task start")
            return await self.activate(
                minutes=total_seconds / 60.0,
                source=source,
                started_at_utc=anchor,
            )

        raise ValueError("unsupported time constraint operation")

    def snapshot(self) -> Optional[TimeSnapshot]:
        ledger = self._ledger
        if ledger is None:
            return None
        elapsed = max(
            0.0,
            (_utc_now() - _parse_utc(ledger.started_at_utc)).total_seconds(),
        )
        return TimeSnapshot(
            total_seconds=ledger.total_seconds,
            elapsed_seconds=elapsed,
            remaining_seconds=max(0.0, ledger.total_seconds - elapsed),
            source=ledger.source,
            revision=ledger.revision,
        )

    def _remaining_fraction(self, snapshot: "TimeSnapshot") -> float:
        if snapshot.total_seconds <= 0:
            return 0.0
        return snapshot.remaining_seconds / snapshot.total_seconds

    @staticmethod
    def _finalization_window_seconds(total_seconds: float) -> float:
        """Scale advisory finishing time without extending the hard ceiling."""

        total = max(0.0, float(total_seconds))
        return min(
            total * _SHORT_TASK_FINALIZATION_MAX_FRACTION,
            max(
                total * _FINALIZATION_REMAINING_FRACTION,
                _MIN_FINALIZATION_GUIDANCE_SECONDS,
            ),
        )

    def has_ample_remaining(self) -> bool:
        """True when most of an explicit time budget is still unspent."""
        snapshot = self.snapshot()
        if snapshot is None:
            return False
        return self._remaining_fraction(snapshot) >= _AMPLE_REMAINING_FRACTION

    def in_finalization_window(self) -> bool:
        """Return whether advisory planning should switch to finishing work."""

        snapshot = self.snapshot()
        return bool(
            snapshot is not None
            and snapshot.remaining_seconds > 0
            and snapshot.remaining_seconds
            <= self._finalization_window_seconds(snapshot.total_seconds)
        )

    def render_hint(self, *, plan_time_strategy: str | None = None) -> Optional[str]:
        snapshot = self.snapshot()
        if snapshot is None:
            return None
        total_min = snapshot.total_seconds / 60.0
        elapsed_min = snapshot.elapsed_seconds / 60.0
        remaining_min = snapshot.remaining_seconds / 60.0
        strategy = (
            f"\nYour current plan's time strategy: {plan_time_strategy.strip()}"
            if plan_time_strategy and plan_time_strategy.strip()
            else ""
        )
        decision_guidance = (
            'The expected time is exhausted. Enter closure mode. Stop broad '
            "exploration or expansion of experiments. Re-read the user's "
            'request and shift the focus to completing the task. If the user '
            'requests a paper, complete writing, revision, review, and final '
            'delivery promptly while maintaining the established paper '
            'quality standards. Do not compromise writing quality due to time '
            'pressure. Continue the required task steps until completion '
            'checks pass, then finish promptly.'
            if snapshot.remaining_seconds <= 0
            else (
                "Finish early only when the request and its completion checks "
                "are satisfied. While required plan items or validation failures "
                "remain, use available time for the highest-value bounded next "
                "action, preserving verification time according to the current "
                "plan. Never pad elapsed time or spend budget without expected "
                "quality gain."
            )
        )
        if 0 < snapshot.remaining_seconds and (
            self._remaining_fraction(snapshot) >= _AMPLE_REMAINING_FRACTION
        ):
            decision_guidance += (
                " Most of this budget is still unspent. It was allocated for "
                "depth, so treat weak, partial, or underpowered results as work "
                "still to do rather than as findings to report: broaden the "
                "ideas or methods explored, strengthen thin evidence, and "
                "resolve open questions while the time exists."
            )
        elif self.in_finalization_window():
            decision_guidance += (
                ' MODEL-OWNED TIME CHECKPOINT: The task is inside its '
                'finalization window. Stop broad exploration or expansion of '
                "experiments. Re-read the user's request and shift the focus "
                'to completing the task. If the user requests a paper, '
                'complete writing, revision, review, and final delivery '
                'promptly while maintaining the established paper quality '
                'standards. Do not compromise writing quality due to time '
                'pressure. Preserve resumable artifacts.'
            )
        return (
            "## Time Awareness (adaptive execution guidance)\n"
            f"Explicit budget: {total_min:.0f} min | "
            f"Elapsed: {elapsed_min:.0f} min | Remaining: {remaining_min:.0f} min\n"
            "This is a ceiling, not a quota or target duration, and should be "
            "treated as a quality envelope. Use this feedback to adapt the "
            "plan and next actions as conditions change. Expiry of typed task "
            "time enters constrained closure; independent operational and cost "
            "limits remain hard. "
            f"{decision_guidance}{strategy}"
        )

    def completion_summary(self) -> str:
        snapshot = self.snapshot()
        if snapshot is None:
            return ""
        summary = (
            f"- Time: {snapshot.remaining_seconds / 60.0:.0f} min remaining of "
            f"{snapshot.total_seconds / 60.0:.0f} min "
            f"({snapshot.elapsed_seconds / 60.0:.0f} min elapsed)."
        )
        if snapshot.remaining_seconds <= 0:
            summary += (
                " The expected time is exhausted; complete only the shortest "
                "required closure path and avoid new exploration or reflection."
            )
        elif self._remaining_fraction(snapshot) >= _AMPLE_REMAINING_FRACTION:
            summary += (
                " Most of the budget is unused. Finishing now is only correct if "
                "more time could not materially improve the result; if any "
                "result is weak, partial, or underpowered, that headroom should "
                "be spent deepening the work instead."
            )
        return summary

    async def load(self) -> bool:
        """Load an existing explicit checkpoint. Missing files stay dormant."""

        path = self._checkpoint_path
        if path is None or not path.is_file():
            return False
        raw = await asyncio.to_thread(path.read_text, encoding="utf-8")
        data: Any = json.loads(raw)
        if not isinstance(data, dict) or int(data.get("schema_version", 0)) != 1:
            raise ValueError("unsupported time-awareness checkpoint")
        status = str(data.get("status") or "active")
        if status not in {"active", "interrupted"}:
            return False
        stored_provenance = data.get("activation_payload_hash")
        if (
            self._provenance_hash is not None
            and stored_provenance != self._provenance_hash
        ):
            raise ValueError("time-awareness provenance mismatch")
        ledger_data = data.get("ledger")
        if not isinstance(ledger_data, dict):
            raise ValueError("invalid time-awareness checkpoint")
        ledger = _Ledger(
            total_seconds=float(ledger_data["total_seconds"]),
            started_at_utc=str(ledger_data["started_at_utc"]),
            source=str(ledger_data["source"]),
            revision=int(ledger_data.get("revision", 1)),
        )
        if ledger.total_seconds <= 0 or not math.isfinite(ledger.total_seconds):
            raise ValueError("invalid time-awareness total")
        _parse_utc(ledger.started_at_utc)
        async with self._lock:
            self._ledger = ledger
            self._status = "active"
            self._persisted_token = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        return True

    async def finish(self) -> bool:
        """Mark this logical task complete before its terminal event is shown."""

        if self._ledger is None:
            return True
        async with self._lock:
            previous_status = self._status
            self._status = "completed"
            try:
                await self._write_checkpoint()
            except Exception:
                self._status = previous_status
                return False
        return True

    async def interrupt(self) -> bool:
        """Persist an unfinished ledger so a trusted resume can restore it."""

        if self._ledger is None:
            return True
        async with self._lock:
            previous_status = self._status
            self._status = "interrupted"
            try:
                await self._write_checkpoint()
            except Exception:
                self._status = previous_status
                return False
        return True

    async def _write_checkpoint(self) -> None:
        path = self._checkpoint_path
        ledger = self._ledger
        if path is None or ledger is None:
            return
        payload = {
            "schema_version": 1,
            "status": self._status,
            "ledger": asdict(ledger),
            "updated_at_utc": _utc_now().isoformat(),
        }
        if self._provenance_hash is not None:
            payload["activation_payload_hash"] = self._provenance_hash
        text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
        self._persisted_token = await asyncio.to_thread(
            self._write_atomic,
            path,
            text,
            self._persisted_token,
        )

    async def _delete_checkpoint(self) -> None:
        path = self._checkpoint_path
        if path is None:
            return
        try:
            await asyncio.to_thread(
                self._delete_if_current,
                path,
                self._persisted_token,
            )
            self._persisted_token = None
        except OSError:
            pass

    @staticmethod
    def _write_atomic(
        path: Path,
        text: str,
        expected_token: Optional[str],
    ) -> str:
        path.parent.mkdir(parents=True, exist_ok=True)
        with TimeAwarenessService._file_lock(path):
            current_token = None
            try:
                current_token = hashlib.sha256(path.read_bytes()).hexdigest()
            except FileNotFoundError:
                pass
            if current_token != expected_token:
                raise RuntimeError("time-awareness checkpoint changed by another writer")
            tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(text)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp, path)
            finally:
                try:
                    tmp.unlink()
                except FileNotFoundError:
                    pass
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    @staticmethod
    def _delete_if_current(path: Path, expected_token: Optional[str]) -> None:
        with TimeAwarenessService._file_lock(path):
            try:
                current_token = hashlib.sha256(path.read_bytes()).hexdigest()
            except FileNotFoundError:
                return
            if current_token == expected_token:
                path.unlink()

    @staticmethod
    @contextmanager
    def _file_lock(path: Path):
        """Hold a process-safe lock for one checkpoint compare-and-replace."""

        lock_path = path.with_suffix(path.suffix + ".lock")
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if os.name == "nt":
                import msvcrt

                if os.path.getsize(lock_path) == 0:
                    os.write(fd, b"\0")
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                if os.name == "nt":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
