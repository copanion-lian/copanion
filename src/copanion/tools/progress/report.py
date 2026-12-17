"""``report_progress`` tool for sparse, agent-decided milestone reports.

After the primary agent saves its progress record, this tool immediately
schedules the report agent without a first-report floor or interval cooldown.
Reports run asynchronously while the primary task continues.
"""

import re
from typing import Any, Dict, Iterable, Optional

from loguru import logger

from copanion.core.execution_context import ExecutionContext
from copanion.tools.base import BaseTool, create_json_schema, create_string_property


class ReportProgressTool(BaseTool):
    """Trigger a milestone or barrier report and save a full report to disk."""

    def __init__(self, agent: Any) -> None:
        self._agent = agent
        self._pending_events: Dict[str, Dict[str, Any]] = {}

    @property
    def name(self) -> str:
        return "report_progress"

    @property
    def description(self) -> str:
        return (
            "Immediately trigger the report agent during a long-running task. "
            "For research, first save the cumulative progress and evidence in "
            "progress/current.json. Call when there is meaningful progress or a "
            "material barrier, including a critical bug that remains unresolved "
            "after sustained attempts or a prolonged period without meaningful "
            "progress. Use trigger='milestone' or trigger='barrier'. Do not wait "
            "for a round to finish or for a timer. Report asynchronously and "
            "continue working. Avoid repeated reports of unchanged routine work."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return create_json_schema(
            properties={
                "milestone": create_string_property(
                    description=(
                        "Concise progress or barrier summary. For a persistent "
                        "barrier, include impact, attempts made, and how long "
                        "progress has stalled when known. No private reasoning."
                    ),
                ),
                "trigger": create_string_property(
                    description="Why the report is needed; defaults to milestone.",
                    enum=["milestone", "barrier"],
                    default="milestone",
                ),
            },
            required=["milestone"],
            description="Immediately report meaningful progress or a persistent barrier",
        )

    async def execute(self, **kwargs: Any) -> str:
        return await self.execute_with_context(None, **kwargs)

    async def execute_with_context(
        self,
        exec_ctx: Optional[ExecutionContext],
        **kwargs: Any,
    ) -> str:
        milestone = str(kwargs.get("milestone") or "").strip()
        if not milestone:
            return "report_progress: no update sent because 'milestone' was empty."
        trigger = kwargs.get("trigger", "milestone")
        if trigger not in ("milestone", "barrier"):
            return "report_progress: 'trigger' must be 'milestone' or 'barrier'."
        if exec_ctx is not None and int(getattr(exec_ctx, "subagent_depth", 0) or 0) > 0:
            return "report_progress: subagent update suppressed."

        reporter = self._get_reporter()
        if reporter is None:
            return "report_progress: reporter unavailable; no update sent."
        try:
            result = reporter.record_manual_report(
                task=self._task_text(),
                milestone=milestone,
                trigger=trigger,
            )
        except Exception:
            logger.debug("report_progress: record_manual_report failed", exc_info=True)
            return "report_progress: report generation failed; no update sent."
        if not result.emitted or result.event is None:
            return result.message
        self._pending_events[result.report_id] = result.event
        if result.event.get("progress_pending"):
            return (
                f"Report agent scheduled [report_id={result.report_id}]. "
                "It will generate and publish the report in the background. "
                "Continue the task without waiting or repeating this update."
            )
        saved = f" Full report saved to {result.path}." if result.path else ""
        return (
            f"Progress update queued [report_id={result.report_id}]."
            + saved
            + " Continue the task; do not repeat this update."
        )

    def stream_events(
        self,
        tool_input: Dict[str, Any],
        output: str,
    ) -> Iterable[Dict[str, Any]]:
        match = re.search(r"\[report_id=([0-9a-f]+)\]", output or "")
        if match is None:
            return
        event = self._pending_events.pop(match.group(1), None)
        if event is None or event.get("progress_pending"):
            return
        reporter = self._get_reporter()
        if reporter is not None:
            reporter.record_enqueued(event, channel="tool_event_stream")
        yield event

    # ── helpers ──────────────────────────────────────────────────────
    def _get_reporter(self) -> Any:
        reporter = getattr(self._agent, "_progress_reporter", None)
        if reporter is None:
            try:
                from copanion.core.progress_report import ProgressReporter

                reporter = ProgressReporter(self._agent)
                self._agent._progress_reporter = reporter
            except Exception:
                return None
        return reporter

    def _task_text(self) -> str:
        try:
            return str(getattr(self._agent.context.state, "current_task", "") or "")
        except Exception:
            return ""
