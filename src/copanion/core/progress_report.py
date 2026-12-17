"""Proactive progress reports for long-horizon tasks (Pillar 5).

A long-running task should not leave the user in the dark. ``ProgressReporter``
generates a structured report under the active task workspace at
``.copanion/progress-reports/``, then emits one substantive user update.

Two callers share this one reporter (attached to the agent as
``agent._progress_reporter``):

* the ``report_progress`` tool immediately reports agent-decided milestones
  and persistent barriers after the agent updates ``progress/current.json``;
* the agent loop optionally provides a time-based safety net (off by default).

The user-visible content is built deterministically from the durable plan,
stage results, elapsed time, and cost. All disk I/O is best-effort and
exception-isolated.
"""

from __future__ import annotations

import copy
import json
import os
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from loguru import logger

from copanion.tools.progress import ProgressPublicationManager
from copanion.utils.config import get_settings

_STATUS_ICON = {"done": "✓", "doing": "▶", "todo": "○", "skipped": "–"}


@dataclass(frozen=True)
class ProgressReportResult:
    emitted: bool
    reason: str
    message: str
    path: Optional[str] = None
    event: Optional[Dict[str, Any]] = None
    report_id: str = ""


def slugify_task(text: str, max_len: int = 60) -> str:
    """Filesystem-safe slug for a task description."""
    lowered = (text or "").strip().lower()
    slug = re.sub(r"[^a-z0-9]+", "-", lowered).strip("-")
    slug = slug[:max_len].rstrip("-")
    return slug or "task"


def format_duration(seconds: float) -> str:
    """Human-friendly duration, e.g. ``1h 12m`` or ``45s``."""
    seconds = int(max(0, seconds))
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


class ProgressReporter:
    """Generates + persists progress reports and returns channel-push events."""

    def __init__(self, agent: Any) -> None:
        self._agent = agent
        self.progress_manager = ProgressPublicationManager(agent, self._push_event)
        self._last_report_at: float = 0.0
        self._task_start_time: Optional[float] = None
        self._task_text: str = ""
        self._report_root: Optional[Path] = None
        self._report_dirs: Dict[str, Path] = {}
        self._reported_completed: set[str] = set()
        self._finalizing = False

    # ── config accessors (defensive) ────────────────────────────────
    def enabled(self) -> bool:
        try:
            return bool(getattr(get_settings(), "progress_reports_enabled", True))
        except Exception:
            return False

    def _is_subagent(self) -> bool:
        """True when this reporter's agent is a spawned sub-agent (depth > 0)."""
        try:
            exec_ctx = getattr(self._agent, "_exec_ctx", None)
            return exec_ctx is not None and int(getattr(exec_ctx, "subagent_depth", 0) or 0) > 0
        except Exception:
            return False

    def auto_enabled(self) -> bool:
        """Timed reporting is an explicit opt-in; manual reports remain enabled."""
        try:
            return self.enabled() and bool(
                getattr(get_settings(), "progress_report_auto_enabled", False)
            )
        except Exception:
            return False

    def _min_task_seconds(self) -> int:
        try:
            return int(getattr(get_settings(), "progress_report_min_task_seconds", 7200) or 0)
        except Exception:
            return 7200

    def _min_interval(self) -> int:
        try:
            return int(getattr(get_settings(), "progress_report_min_interval_seconds", 3600) or 0)
        except Exception:
            return 3600

    def _report_dir(self) -> Optional[Path]:
        if self._report_root is not None:
            return self._report_root
        try:
            settings = get_settings()
            configured = getattr(settings, "progress_report_dir", None)
            if configured:
                self._report_root = (
                    Path(str(configured))
                    / datetime.now().strftime("%Y-%m-%d")
                    / slugify_task(self._task_text)
                )
            else:
                exec_ctx = getattr(self._agent, "_exec_ctx", None)
                workspace = getattr(exec_ctx, "workspace_root", None)
                if workspace:
                    self._report_root = (
                        Path(str(workspace)) / ".copanion" / "progress-reports"
                    )
                else:
                    base = (
                        os.environ.get("FILE_BASE_PATH")
                        or getattr(settings, "file_base_path", "")
                        or ""
                    )
                    if not base:
                        return None
                    self._report_root = (
                        Path(str(base))
                        / "syncup-reports"
                        / datetime.now().strftime("%Y-%m-%d")
                        / slugify_task(self._task_text)
                    )
            return self._report_root
        except Exception:
            return None

    def _reset_task(self, task: str, start_time: float) -> None:
        if start_time == self._task_start_time:
            return
        self._task_text = task
        self._task_start_time = start_time
        self._report_root = None
        self._last_report_at = 0.0
        self._reported_completed.clear()
        self._finalizing = False
        self.progress_manager.reset()

    def start_task(
        self,
        *,
        task: str,
        start_time: float,
    ) -> None:
        """Initialize shared cadence state for one task."""
        self._reset_task(task, start_time)

    def mark_finalizing(self) -> None:
        self._finalizing = True

    def _should_report(
        self,
        *,
        task: str,
        now: float,
        start_time: float,
        plan: Any,
        immediate: bool = False,
    ) -> Tuple[bool, str]:
        """Apply time gates only to automatic reports."""
        self._reset_task(task, start_time)
        if self._finalizing:
            return False, "finalizing"
        if immediate:
            return True, "emit"
        if self._plan_is_complete(plan):
            return False, "finalizing"
        if max(0.0, now - start_time) < self._min_task_seconds():
            return False, "first_report_floor"
        if self._last_report_at and (now - self._last_report_at) < self._min_interval():
            return False, "cooldown"
        return True, "emit"

    @staticmethod
    def _plan_is_complete(plan: Any) -> bool:
        try:
            steps = list(getattr(plan, "steps", None) or [])
            statuses = [str(getattr(step, "status", "")) for step in steps]
            return bool(statuses) and all(
                status in {"done", "skipped"} for status in statuses
            )
        except Exception:
            return False

    # ── public: time-based auto report (called from the loop) ───────
    def maybe_auto_report(
        self,
        *,
        task: str,
        step: int,
        start_time: float,
        trigger: str = "time",
    ) -> List[Dict[str, Any]]:
        """Return a (possibly empty) list of channel-push events.

        The first-report floor and cooldown apply only to automatic reports.
        State resets per task so a long-lived agent process cannot carry a
        previous task's suppression state into the next one.
        """
        if not self.auto_enabled():
            return []
        # Only the top-level agent reports to the user. Sub-agents run this same
        # loop on internal sub-tasks; their progress must not leak to the user
        # channel, so they never auto-report.
        if self._is_subagent():
            return []
        now = time.time()
        elapsed = max(0.0, now - float(start_time or now))
        plan = getattr(self._agent, "_current_plan", None)
        should_report, _ = self._should_report(
            task=task,
            now=now,
            start_time=float(start_time or now),
            plan=plan,
        )
        if not should_report:
            return []

        try:
            result = self._emit_report(
                task=task,
                step=step,
                elapsed=elapsed,
                plan=plan,
                milestone="",
                trigger=trigger,
                now=now,
            )
        except Exception:
            logger.debug("progress report build/write failed", exc_info=True)
            return []
        return [result.event] if result.event is not None else []

    # ── public: agent-decided milestone report (called from the tool) ─
    def record_manual_report(
        self,
        *,
        task: str,
        milestone: str,
        step: Optional[int] = None,
        trigger: str = "milestone",
    ) -> ProgressReportResult:
        """Immediately schedule an agent-decided milestone or barrier report."""
        if trigger not in {"milestone", "barrier"}:
            return ProgressReportResult(False, "invalid_trigger", "Invalid progress trigger.")
        if not self.enabled():
            return ProgressReportResult(False, "disabled", "Progress reports are disabled.")
        if self._is_subagent():
            return ProgressReportResult(False, "subagent", "Subagents do not report progress.")
        if self._task_start_time is None:
            return ProgressReportResult(False, "not_started", "Progress reporting has not started.")
        plan = getattr(self._agent, "_current_plan", None)
        now = time.time()
        start_time = float(self._task_start_time)
        should_report, reason = self._should_report(
            task=task,
            now=now,
            start_time=start_time,
            plan=plan,
            immediate=True,
        )
        if not should_report:
            self._record_telemetry(
                {
                    "event": "report_suppressed",
                    "trigger": trigger,
                    "reason": reason,
                    "milestone": milestone[:500],
                }
            )
            return ProgressReportResult(
                emitted=False,
                reason=reason,
                message=f"Progress update suppressed: {reason}.",
            )
        elapsed = max(0.0, now - start_time)
        return self._emit_report(
            task=task,
            step=step,
            elapsed=elapsed,
            plan=plan,
            milestone=milestone,
            trigger=trigger,
            now=now,
        )

    def _emit_report(
        self,
        *,
        task: str,
        step: Optional[int],
        elapsed: float,
        plan: Any,
        milestone: str,
        trigger: str,
        now: float,
    ) -> ProgressReportResult:
        report_md, push_text = self._build(
            task=task,
            step=step,
            elapsed=elapsed,
            plan=plan,
            milestone=milestone,
        )
        path = self._write(task, report_md)
        self._last_report_at = now
        self._remember_completed(plan)
        report_id = uuid.uuid4().hex
        if path:
            self._report_dirs[report_id] = Path(path).parent
            if len(self._report_dirs) > 256:
                self._report_dirs.pop(next(iter(self._report_dirs)))
        progress_context = self.progress_manager.build_context(
            task=task,
            step=step,
            elapsed=elapsed,
            milestone=milestone,
            revision_floor=self._report_index(path) - 1,
        )
        if progress_context is not None:
            scheduled = self.progress_manager.schedule(
                progress_context, path, report_id, trigger
            )
            if scheduled:
                event = self.progress_manager.pending_event(
                    progress_context,
                    report_id=report_id,
                    trigger=trigger,
                )
            else:
                event = self._push_event(
                    push_text,
                    path,
                    report_id=report_id,
                    trigger=trigger,
                )
        else:
            event = self._push_event(
                push_text,
                path,
                report_id=report_id,
                trigger=trigger,
            )
        telemetry = {
            "event": "report_created",
            "report_id": report_id,
            "trigger": trigger,
            "path": path,
            "elapsed_seconds": round(elapsed, 3),
            "task_cost_usd": self._spent_usd(),
        }
        if step is not None:
            telemetry["step"] = step
        self._record_telemetry(telemetry)
        return ProgressReportResult(
            emitted=True,
            reason="emit",
            message=push_text,
            path=path,
            event=event,
            report_id=report_id,
        )

    def latest_progress_card(self) -> Optional[Dict[str, Any]]:
        return self.progress_manager.latest_card()

    # ── report construction ─────────────────────────────────────────
    def _build(
        self,
        *,
        task: str,
        step: Optional[int],
        elapsed: float,
        plan: Any,
        milestone: str = "",
    ) -> Tuple[str, str]:
        task_text = (task or "").strip()
        new_completed, current, next_up = self._progress_details(plan)
        lines: List[str] = ["# Progress update", ""]
        lines.append(f"- Task: {task_text[:200]}")
        meta = f"- Elapsed: {format_duration(elapsed)}"
        if step is not None:
            meta += f" | step {step}"
        cost = self._spent_usd()
        if cost is not None:
            meta += f" | cost ${cost:.2f}"
        lines.append(meta)
        if milestone:
            lines.append(f"- Milestone: {milestone.strip()[:300]}")

        lines.extend(["", "## Since the last update"])
        if new_completed:
            lines.extend(f"- {item}" for item in new_completed)
        else:
            lines.append("- Work continued within the current stage; no additional plan stage closed yet.")
        lines.extend(
            [
                "",
                "## Current work",
                f"- {current or 'Work is continuing; no structured active stage is available.'}",
            ]
        )
        lines.extend(
            [
                "",
                "## Next",
                f"- {next_up or 'Continue the current task and report the next material result.'}",
            ]
        )

        progress_summary = ""
        plan_steps = []
        try:
            plan_steps = list(getattr(plan, "steps", None) or [])
        except Exception:
            plan_steps = []
        if plan_steps:
            try:
                progress_summary = str(plan.progress_summary())
            except Exception:
                progress_summary = ""
            lines.append("")
            lines.append(f"## Plan ({progress_summary})" if progress_summary else "## Plan")
            for s in plan_steps:
                icon = _STATUS_ICON.get(str(getattr(s, "status", "")), "?")
                desc = str(getattr(s, "description", "") or "")
                lines.append(f"- {icon} {desc}")

        stage_block = self._skill_stage_summary()
        if stage_block:
            lines.append("")
            lines.append("## Skill pipeline")
            lines.append(stage_block)

        report_md = "\n".join(lines).rstrip() + "\n"

        headline = milestone.strip() if milestone else (current or progress_summary or "Work is continuing.")
        completed_text = "; ".join(new_completed[:3]) or "No additional plan stage has closed since the previous update."
        cost_text = f" Cost so far: ${cost:.2f}." if cost is not None else ""
        push_text = (
            f"Progress update ({format_duration(elapsed)} elapsed).\n\n"
            f"{headline[:700]}\n\n"
            f"Completed since the last update: {completed_text[:700]}\n"
            f"Current work: {(current or 'Work is continuing; no structured active stage is available.')[:500]}\n"
            f"Next: {(next_up or 'Continue the current task and report the next material result.')[:500]}"
            f"{cost_text}"
        )
        return report_md, push_text

    def _progress_details(self, plan: Any) -> Tuple[List[str], str, str]:
        completed: List[str] = []
        current = ""
        next_up = ""
        try:
            for step in list(getattr(plan, "steps", None) or []):
                status = str(getattr(step, "status", ""))
                description = str(getattr(step, "description", "") or "").strip()
                result = str(getattr(step, "result", "") or "").strip()
                key = str(getattr(step, "id", "") or description)
                detail = description
                if result:
                    detail += f" — {result[:300]}"
                if status == "done" and key not in self._reported_completed:
                    completed.append(detail)
                elif status == "skipped" and key not in self._reported_completed:
                    completed.append(f"Skipped: {detail}")
                elif status == "doing" and not current:
                    current = detail
                elif status == "todo" and not next_up:
                    next_up = description
        except Exception:
            pass
        return completed, current, next_up

    def _remember_completed(self, plan: Any) -> None:
        try:
            for step in list(getattr(plan, "steps", None) or []):
                if str(getattr(step, "status", "")) in {"done", "skipped"}:
                    description = str(getattr(step, "description", "") or "")
                    self._reported_completed.add(
                        str(getattr(step, "id", "") or description)
                    )
        except Exception:
            pass

    def _spent_usd(self) -> Optional[float]:
        try:
            exec_ctx = getattr(self._agent, "_exec_ctx", None)
            budget = getattr(exec_ctx, "budget", None) if exec_ctx is not None else None
            if budget is not None:
                value = getattr(budget, "spent_usd", None)
                if value is not None:
                    return float(value)
        except Exception:
            pass
        return None

    def _skill_stage_summary(self) -> str:
        try:
            executor = getattr(self._agent, "skill_executor", None)
            if executor is None:
                return ""
            wf = getattr(executor, "_workflow_state", None)
            if not isinstance(wf, dict):
                return ""
            steps = wf.get("steps") or []
            if not steps:
                return ""
            out: List[str] = []
            for s in steps:
                if not isinstance(s, dict):
                    continue
                icon = _STATUS_ICON.get(str(s.get("status", "todo")), "?")
                label = str(s.get("id") or s.get("skill") or "").strip()
                if label:
                    out.append(f"- {icon} {label}")
            return "\n".join(out)
        except Exception:
            return ""

    # ── event metadata and persistence ──────────────────────────────
    def _download_rel(self, path: Optional[str]) -> Optional[str]:
        """Path relative to FILE_BASE_PATH for the ``/download`` endpoint.

        Returns None when the report lives outside the served root (the
        endpoint only serves files under FILE_BASE_PATH) so the frontend
        simply omits the download link.
        """
        if not path:
            return None
        try:
            settings = get_settings()
            base = os.environ.get("FILE_BASE_PATH") or getattr(settings, "file_base_path", "") or ""
            if not base:
                return None
            base_resolved = Path(str(base)).resolve()
            return str(Path(path).resolve().relative_to(base_resolved))
        except Exception:
            return None

    def _push_event(
        self,
        push_text: str,
        path: Optional[str],
        *,
        report_id: str,
        trigger: str,
        progress_card: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Build the channel-push event, attaching download metadata if any.

        Only a path *relative* to FILE_BASE_PATH is exposed (consumed by the
        WebUI to build a ``/download`` link). The absolute server path is
        deliberately NOT included so it never leaks to other channels.
        """
        event: Dict[str, Any] = {
            "type": "human_response",
            "content": push_text,
            "report_id": report_id,
            "report_trigger": trigger,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        exec_ctx = getattr(self._agent, "_exec_ctx", None)
        event["report_session_id"] = str(getattr(exec_ctx, "session_id", "") or "")
        event["report_task_id"] = str(getattr(exec_ctx, "task_id", "") or "")
        if progress_card:
            event["progress_card"] = copy.deepcopy(progress_card)
            event["action_contracts"] = copy.deepcopy(
                progress_card.get("action_contracts") or []
            )
        rel = self._download_rel(path)
        if rel:
            event["report_rel"] = rel
            event["report_name"] = os.path.basename(path or "")
        return event

    def record_enqueued(
        self,
        event: Dict[str, Any],
        *,
        channel: str,
    ) -> None:
        if not event.get("report_id"):
            return
        self._record_telemetry(
            {
                "event": "report_enqueued",
                "report_id": str(event.get("report_id") or ""),
                "trigger": str(event.get("report_trigger") or ""),
                "channel": channel,
                "session_id": str(event.get("report_session_id") or ""),
                "task_id": str(event.get("report_task_id") or ""),
            }
        )

    def record_delivery(
        self,
        event: Dict[str, Any],
        *,
        status: str,
        error: str = "",
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        if not event.get("report_id"):
            return
        self._record_telemetry(
            {
                "event": "report_delivery",
                "report_id": str(event.get("report_id") or ""),
                "trigger": str(event.get("report_trigger") or ""),
                "status": status,
                "error": error[:500],
                "session_id": str(event.get("report_session_id") or ""),
                "task_id": str(event.get("report_task_id") or ""),
                **(details or {}),
            },
            out_dir=self._event_report_dir(event),
        )

    def _event_report_dir(self, event: Dict[str, Any]) -> Optional[Path]:
        report_id = str(event.get("report_id") or "")
        if report_id in self._report_dirs:
            return self._report_dirs[report_id]
        relative = str(event.get("report_rel") or "")
        if relative:
            try:
                settings = get_settings()
                base_value = (
                    os.environ.get("FILE_BASE_PATH")
                    or getattr(settings, "file_base_path", "")
                    or ""
                )
                if base_value:
                    base = Path(str(base_value)).resolve()
                    report = (base / relative).resolve()
                    report.relative_to(base)
                    return report.parent
            except Exception:
                pass
        return self._report_dir()

    def _record_telemetry(
        self,
        payload: Dict[str, Any],
        *,
        out_dir: Optional[Path] = None,
    ) -> None:
        out_dir = out_dir or self._report_dir()
        if out_dir is None:
            return
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            exec_ctx = getattr(self._agent, "_exec_ctx", None)
            row = {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "session_id": str(getattr(exec_ctx, "session_id", "") or ""),
                "task_id": str(getattr(exec_ctx, "task_id", "") or ""),
                **payload,
            }
            with (out_dir / "events.jsonl").open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        except Exception:
            logger.debug("progress report telemetry write failed", exc_info=True)

    def _write(self, task: str, report_md: str) -> Optional[str]:
        base = self._report_dir()
        if base is None:
            return None
        try:
            out_dir = base
            out_dir.mkdir(parents=True, exist_ok=True)
            idx = self._next_report_index(out_dir)
            ts = datetime.now().strftime("%Y%m%d-%H%M%S")
            path = out_dir / f"{idx:03d}-{ts}.md"
            path.write_text(report_md, encoding="utf-8")
            logger.info(f"Syncup report written: {path}")
            return str(path)
        except Exception:
            logger.debug("Failed to write progress report", exc_info=True)
            return None

    @staticmethod
    def _next_report_index(out_dir: Path) -> int:
        """Next zero-padded sequence number for ordered syncup reports
        (``001-``, ``002-``, …) within one report folder."""
        nums: List[int] = []
        try:
            for p in out_dir.glob("*.md"):
                m = re.match(r"(\d+)-", p.name)
                if m:
                    nums.append(int(m.group(1)))
        except OSError:
            pass
        return (max(nums) + 1) if nums else 1

    @staticmethod
    def _report_index(path: Optional[str]) -> int:
        match = re.match(r"(\d+)-", Path(path).name) if path else None
        return int(match.group(1)) if match else 1
