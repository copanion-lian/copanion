"""ExperienceUpdateSubagent — extracts experiences from agent logs and syncs user edits."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from loguru import logger

from copanion.memory.experience.prompts import (
    EXPERIENCE_EXTRACTION_PROMPT,
    EXPERIENCE_MERGE_PROMPT,
    EXTRACTION_SYSTEM_PROMPT,
    MERGE_SYSTEM_PROMPT,
)
from copanion.memory.experience.store import ExperienceStore
from copanion.memory.experience.types import UpdateReport
from copanion.utils.json_repair import robust_json_parse


class ExperienceUpdateSubagent:
    """Extracts experiences from agent logs and syncs user edits.

    Runs as a non-blocking background task. The main agent never waits for this.
    """

    def __init__(
        self,
        experience_store: ExperienceStore,
        llm_client: Any,  # OpenAIClient
        log_dir: str | Path,
        max_per_extraction: int = 3,
        min_tool_calls: int = 5,
        min_duration: int = 30,
        dedup_threshold: float = 0.85,
        update_interval_days: int = 1,
        skill_promoter: Optional[Any] = None,
    ):
        self._store = experience_store
        self._llm = llm_client
        self._log_dir = Path(log_dir)
        self._max_per_extraction = max_per_extraction
        self._min_tool_calls = min_tool_calls
        self._min_duration = min_duration
        self._dedup_threshold = dedup_threshold
        self._update_interval_days = update_interval_days
        self._skill_promoter = skill_promoter
        self._running_lock = asyncio.Lock()

    # ── Public entry points ─────────────────────────────────────────

    async def run(self) -> UpdateReport:
        """Batch update: sync disk + extract from all new logs.

        Acquires _running_lock; returns empty report if already running.
        """
        acquired = self._running_lock.locked()
        if acquired:
            logger.debug("Experience update already in progress, skipping")
            return UpdateReport()

        # Use a non-blocking acquire to handle the race between locked() and acquire
        try:
            await asyncio.wait_for(self._running_lock.acquire(), timeout=0.1)
        except asyncio.TimeoutError:
            logger.debug("Experience update already in progress, skipping")
            return UpdateReport()

        try:
            return await self._run_impl()
        finally:
            self._running_lock.release()

    async def extract_from_single_log(self, log_path: Path) -> UpdateReport:
        """Process a single log file (used by unit tests and on-demand).

        Also guarded by _running_lock.
        """
        try:
            await asyncio.wait_for(self._running_lock.acquire(), timeout=0.1)
        except asyncio.TimeoutError:
            logger.debug("Experience update already in progress, skipping single-log extraction")
            return UpdateReport()

        try:
            report = UpdateReport()
            try:
                raw = log_path.read_text(encoding="utf-8")
                log_data = json.loads(raw)
            except Exception as e:
                report.errors.append(f"{log_path.name}: parse error: {e}")
                return report

            if self._is_trivial_log(log_data):
                report.logs_skipped += 1
                return report

            report.logs_processed += 1
            summary = self._summarize_log(log_data)
            candidates = await self._extract_experiences_batch([summary])

            for candidate in candidates[: self._max_per_extraction]:
                name = candidate.get("name", "")
                if not name:
                    continue
                try:
                    await self._store_candidate(candidate, report)
                except Exception as e:
                    logger.warning(f"Failed to store experience candidate '{name}': {e}")
                    report.errors.append(f"store '{name}': {e}")
            return report
        finally:
            self._running_lock.release()

    # ── Internal implementation ─────────────────────────────────────

    async def _run_impl(self) -> UpdateReport:
        report = UpdateReport()

        # Step 1: sync user edits from disk
        try:
            sync_report = await self._store.sync_from_disk()
            report.sync = sync_report
        except Exception as e:
            logger.warning(f"Experience disk sync failed: {e}")
            report.errors.append(f"sync: {e}")

        # Step 2: determine log processing window
        last_update = await self._store.get_last_batch_update_time()
        # Bounded lookback: max 7 days
        earliest = datetime.now(timezone.utc) - timedelta(days=7)
        since = max(last_update, earliest) if last_update else earliest

        # Step 3: scan logs
        log_files = self._scan_logs(since)
        if not log_files:
            logger.debug("No new log files to process for experience extraction")
            await self._store.set_last_batch_update_time(datetime.now(timezone.utc))
            return report

        # Step 4: load and filter logs, build compact summaries
        task_summaries: List[dict] = []
        for log_path in log_files:
            try:
                raw = log_path.read_text(encoding="utf-8")
                log_data = json.loads(raw)
            except Exception as e:
                report.logs_skipped += 1
                report.errors.append(f"{log_path.name}: parse error: {e}")
                continue

            if self._is_trivial_log(log_data):
                report.logs_skipped += 1
                continue

            report.logs_processed += 1
            task_summaries.append(self._summarize_log(log_data))

        if not task_summaries:
            logger.debug("All logs were trivial — no experience extraction needed")
            await self._store.set_last_batch_update_time(datetime.now(timezone.utc))
            return report

        # Step 5: send ALL summaries to LLM in one batch call
        candidates = await self._extract_experiences_batch(task_summaries)

        # Step 6: deduplicate and store
        for candidate in candidates[: self._max_per_extraction]:
            name = candidate.get("name", "")
            if not name:
                continue
            try:
                # Collect source tasks from all summaries
                await self._store_candidate(candidate, report)
            except Exception as e:
                logger.warning(f"Failed to store experience candidate '{name}': {e}")
                report.errors.append(f"store '{name}': {e}")

        # Step 7: record batch timestamp
        await self._store.set_last_batch_update_time(datetime.now(timezone.utc))

        logger.info(
            f"Experience update complete: extracted={len(report.extracted)}, "
            f"merged={len(report.merged)}, logs={report.logs_processed}, "
            f"skipped={report.logs_skipped}"
        )

        # Step 8 (optional): promote reinforced experiences to candidate skills.
        # Runs after extraction/merge so freshly-bumped reinforcement counts are
        # visible. Best-effort — never let promotion break the update pass.
        if self._skill_promoter is not None:
            try:
                await self._skill_promoter.run()
            except Exception as e:
                logger.warning(f"Skill promotion pass failed: {e}")
                report.errors.append(f"promotion: {e}")

        return report

    def _scan_logs(self, since: datetime) -> List[Path]:
        """Find log files created after `since`."""
        if not self._log_dir.exists():
            return []

        log_files = []
        for day_dir in sorted(self._log_dir.iterdir()):
            if not day_dir.is_dir():
                continue
            # Parse directory date
            try:
                dir_date = datetime.strptime(day_dir.name, "%Y-%m-%d").replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            # Skip directories older than our window (with 1-day buffer)
            if dir_date.date() < (since - timedelta(days=1)).date():
                continue
            for log_file in sorted(day_dir.glob("task_*.json")):
                # Use file modification time as a proxy
                mtime = datetime.fromtimestamp(log_file.stat().st_mtime, tz=timezone.utc)
                if mtime >= since:
                    log_files.append(log_file)

        return log_files

    def _is_trivial_log(self, log_data: dict) -> bool:
        """Return True if the log should be skipped."""
        tool_calls = log_data.get("tool_calls", 0)
        duration = log_data.get("duration_seconds", 0)
        success = log_data.get("success", False)

        # Failed early
        if not success and tool_calls < 3:
            return True
        # Too simple
        if tool_calls < self._min_tool_calls:
            return True
        # Very short
        if duration < self._min_duration:
            return True
        return False

    @staticmethod
    def _summarize_log(log_data: dict) -> dict:
        """Build a compact summary of a single log for batch extraction.

        Keeps only the fields the LLM needs to identify reusable patterns.
        Strips raw messages to stay within context limits.

        For long runs (100+ actions), prioritises interesting events:
        errors, retries, validation failures, and key transitions over
        routine tool calls.
        """
        # Extract the most informative tool names used
        action_history = log_data.get("action_history", [])
        tools_used = []
        seen = set()
        for a in action_history:
            name = a.get("tool_name", "") if isinstance(a, dict) else ""
            if name and name not in seen:
                tools_used.append(name)
                seen.add(name)
            if len(tools_used) >= 30:
                break

        skill_sequence = []
        plan_milestones = []
        artifact_cues = []

        def _add_unique(target: list, value: str, limit: int) -> None:
            value = str(value or "").strip()
            if not value or value in target:
                return
            if len(target) < limit:
                target.append(value)

        def _scrub_path_cue(path: str) -> str:
            """Keep artifact intent without retaining user-specific roots."""
            p = str(path or "").strip()
            if not p:
                return ""
            p = p.strip("`'\"),.;]")
            try:
                # Preserve the last few components so the extractor sees
                # artifact type/purpose but not the user's filesystem layout.
                return "/".join(Path(p).parts[-4:])
            except Exception:
                return p[-160:]

        artifact_pattern = re.compile(
            r"(?:/[\w .:/@+~=-]+/[\w .:@+~=-]+\."
            r"(?:md|json|jsonl|csv|tsv|parquet|ipynb|png|jpg|jpeg|pdf|tex|bib|html|py|sh))"
        )

        def _add_artifact_cues_from_text(text: str, limit: int = 12) -> None:
            for match in artifact_pattern.finditer(str(text or "")):
                cue = _scrub_path_cue(match.group(0))
                if cue:
                    _add_unique(artifact_cues, cue, limit)

        _add_artifact_cues_from_text(log_data.get("outcome", ""))

        for a in action_history:
            if not isinstance(a, dict):
                continue
            tool = a.get("tool_name", "")
            tool_input = a.get("tool_input") if isinstance(a.get("tool_input"), dict) else {}
            tool_output = str(a.get("tool_output", ""))
            _add_artifact_cues_from_text(tool_output)

            if tool in {"activate_skill", "deactivate_skill"}:
                skill = tool_input.get("skill_name")
                if skill:
                    _add_unique(skill_sequence, f"{tool}:{skill}", 20)
                elif "Skill '" in tool_output:
                    parts = tool_output.split("Skill '", 1)[-1].split("'", 1)
                    if parts:
                        _add_unique(skill_sequence, f"{tool}:{parts[0]}", 20)

            if tool == "plan_task":
                steps = tool_input.get("steps") or []
                for step in steps:
                    if not isinstance(step, dict):
                        continue
                    status = step.get("status", "")
                    desc = step.get("description", "")
                    result = step.get("result", "")
                    if status in {"doing", "done"} and desc:
                        cue = f"{status}: {desc}"
                        if result:
                            cue += f" -> {str(result)[:180]}"
                        _add_unique(plan_milestones, cue, 12)

            artifacts = a.get("artifacts") or []
            if isinstance(artifacts, list):
                for artifact in artifacts:
                    if isinstance(artifact, dict):
                        path = artifact.get("path") or artifact.get("file")
                    else:
                        path = artifact
                    cue = _scrub_path_cue(path)
                    if cue:
                        _add_unique(artifact_cues, cue, 12)

            if tool == "write_file":
                path = tool_input.get("path")
                cue = _scrub_path_cue(path)
                if cue:
                    _add_unique(artifact_cues, cue, 12)

        # Build a compact action trace.
        # For short runs (≤30 actions): include all.
        # For long runs: include first 5, last 5, and up to 20
        # "interesting" events in between (errors, validation,
        # skill transitions, deactivation messages with hints).
        action_trace = []

        def _format_action(a: dict) -> str:
            tool = a.get("tool_name", "")
            output = str(a.get("tool_output", ""))[:150]
            error = a.get("error", "")
            if error:
                return f"  {tool} → ERROR: {str(error)[:100]}"
            elif output:
                return f"  {tool} → {output}"
            return f"  {tool}"

        def _interest_priority(a: dict) -> int:
            """Score how interesting an event is for experience extraction.

            Returns 0 (not interesting), 1 (routine workflow), or
            2 (error/recovery — high priority).  Higher scores are
            included first when the cap is reached.
            """
            if not isinstance(a, dict):
                return 0
            if a.get("error"):
                return 2  # errors are always high priority
            tool = a.get("tool_name", "")
            output = str(a.get("tool_output", "")).lower()[:500]

            # High priority: validation failures, blocks, retries, bypasses
            for keyword in ("hard block", "soft block", "failed",
                            "bypass", "retry", "killed",
                            "validation failed", "not found"):
                if keyword in output:
                    return 2

            # Medium priority: stage transitions, planning, human interaction
            if tool in ("activate_skill", "deactivate_skill"):
                # Only interesting if output mentions failure/warning
                if any(kw in output for kw in ("failed", "warning", "bypass", "block")):
                    return 2
                return 1
            if tool in ("plan_task", "ask_human"):
                return 1
            if tool == "execute_command":
                # Only interesting if output suggests errors or is substantial
                if any(kw in output for kw in ("error", "fail", "timeout", "traceback")):
                    return 2
                return 0

            # Low-value keywords that were too broad (e.g. "dataset" matches
            # every academic_search result mentioning datasets):
            # Only flag these if they appear in error-like context
            if any(kw in output for kw in ("error", "warning", "timeout")):
                return 1

            return 0

        if len(action_history) <= 30:
            for a in action_history:
                if isinstance(a, dict):
                    action_trace.append(_format_action(a))
        else:
            # First 5 (setup)
            for a in action_history[:5]:
                if isinstance(a, dict):
                    action_trace.append(_format_action(a))
            action_trace.append(f"  ... ({len(action_history) - 10} actions omitted, showing interesting events) ...")
            # Collect ALL interesting events, then sort by priority
            # so high-priority (errors/recovery) events aren't crowded
            # out by routine stage transitions
            scored_events = []
            for a in action_history[5:-5]:
                if isinstance(a, dict):
                    priority = _interest_priority(a)
                    if priority > 0:
                        scored_events.append((priority, a))
            # Sort by priority descending, take top 40
            scored_events.sort(key=lambda x: x[0], reverse=True)
            interesting_count = 0
            for _prio, a in scored_events[:40]:
                action_trace.append(_format_action(a))
                interesting_count += 1
            if interesting_count == 0:
                action_trace.append("  (no errors, retries, or notable events in middle)")
            # Last 5 (final outcome)
            action_trace.append("  ... (final actions) ...")
            for a in action_history[-5:]:
                if isinstance(a, dict):
                    action_trace.append(_format_action(a))

        summary = {
            "task": log_data.get("task", "")[:500],
            "outcome": log_data.get("outcome", "")[:800],
            "success": log_data.get("success", False),
            "tool_calls": log_data.get("tool_calls", 0),
            "duration_seconds": log_data.get("duration_seconds", 0),
            "tools_used": tools_used,
        }
        if skill_sequence:
            summary["skill_sequence"] = skill_sequence
        if plan_milestones:
            summary["plan_milestones"] = plan_milestones
        if artifact_cues:
            summary["artifact_cues"] = artifact_cues
        if action_trace:
            summary["action_trace"] = action_trace

        return summary

    async def _extract_experiences_batch(self, task_summaries: List[dict]) -> List[dict]:
        """Send all task summaries to LLM in one batch call.

        The LLM sees all recent tasks together and can identify:
        - Patterns within a single complex task
        - Patterns that recur across multiple tasks
        - Long-horizon workflows that span multiple log files
        """
        # Format summaries as readable text
        summary_lines = []
        for i, s in enumerate(task_summaries, 1):
            lines = [
                f"### Task {i}",
                f"- Goal: {s['task']}",
                f"- Outcome: {s['outcome']}",
                f"- Success: {s['success']}",
                f"- Tool calls: {s['tool_calls']}, Duration: {s['duration_seconds']:.0f}s",
                f"- Tools used: {', '.join(s.get('tools_used', []))}",
            ]
            skill_sequence = s.get("skill_sequence")
            if skill_sequence:
                lines.append("- Skill/workflow sequence:")
                lines.extend(f"  {item}" for item in skill_sequence[:20])
            plan_milestones = s.get("plan_milestones")
            if plan_milestones:
                lines.append("- Plan milestones:")
                lines.extend(f"  {item}" for item in plan_milestones[:12])
            artifact_cues = s.get("artifact_cues")
            if artifact_cues:
                lines.append("- Artifact cues:")
                lines.extend(f"  {item}" for item in artifact_cues[:12])
            trace = s.get("action_trace")
            if trace:
                lines.append("- Action trace:")
                lines.extend(trace)  # Include all trace lines (already filtered to interesting events)
            summary_lines.append("\n".join(lines))

        task_summaries_text = "\n\n".join(summary_lines)

        # Truncate if too long
        if len(task_summaries_text) > 80_000:
            task_summaries_text = task_summaries_text[:80_000] + "\n\n[... truncated]"

        prompt = EXPERIENCE_EXTRACTION_PROMPT.replace(
            "{task_summaries}", task_summaries_text
        ).replace(
            "{max_per_extraction}", str(self._max_per_extraction)
        )

        try:
            response = await self._llm.call(
                system_prompt=EXTRACTION_SYSTEM_PROMPT,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.3,
            )
            text = response.get("content", "").strip()
            candidates = robust_json_parse(
                text, expect="array", log_label="experience.extract"
            )
            if candidates is None:
                logger.warning(
                    f"Experience extraction returned unparseable JSON "
                    f"(response length {len(text)})"
                )
                return []
            if isinstance(candidates, dict):
                candidates = [candidates]
            if not isinstance(candidates, list):
                return []
            return candidates
        except Exception as e:
            logger.warning(f"Experience extraction LLM call failed: {e}")
            return []

    async def _store_candidate(
        self,
        candidate: dict,
        report: UpdateReport,
    ) -> None:
        """Deduplicate and store a single experience candidate."""
        name = candidate.get("name", "").strip()
        description = candidate.get("description", "").strip()
        content = candidate.get("content", "").strip()
        tags = candidate.get("tags", [])
        if isinstance(tags, str):
            tags = [tags]

        if not name or not content:
            return

        # Deduplication: check for similar existing experience
        existing_name = await self._deduplicate(description)
        if existing_name:
            # Merge into existing
            await self._merge_experience(existing_name, content)
            report.merged.append(existing_name)
        else:
            # Create new
            await self._store.add(
                name=name,
                content=content,
                description=description,
                tags=tags,
            )
            report.extracted.append(name)

    async def _deduplicate(self, description: str) -> Optional[str]:
        """Check if a similar experience already exists."""
        if not description:
            return None

        matches = await self._store.search(
            query=description,
            k=1,
            min_similarity=self._dedup_threshold,
        )
        if matches:
            return matches[0].name
        return None

    async def _merge_experience(self, existing_name: str, new_content: str) -> None:
        """Merge new insights into an existing experience via LLM."""
        existing = await self._store.get(existing_name)
        if not existing:
            return

        prompt = EXPERIENCE_MERGE_PROMPT.replace(
            "{existing_content}", existing.content
        ).replace(
            "{new_content}", new_content
        )

        try:
            response = await self._llm.call(
                system_prompt=MERGE_SYSTEM_PROMPT,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.3,
            )
            merged_content = response.get("content", "").strip()
            # Strip leading prose if LLM adds it despite instructions
            if merged_content and not merged_content.startswith("---"):
                fm_start = merged_content.find("---")
                if fm_start >= 0 and fm_start < 200:
                    merged_content = merged_content[fm_start:]
            if merged_content and len(merged_content) > 50:
                await self._store.update_content(existing_name, merged_content)
                # A successful merge means this lesson was learned again —
                # reinforce it so the skill promoter can spot hot lessons.
                try:
                    await self._store.increment_reinforcement(existing_name)
                except Exception:
                    logger.debug(
                        f"reinforcement bump failed for {existing_name}", exc_info=True
                    )
                logger.info(f"Experience merged into: {existing_name}")
        except Exception as e:
            logger.warning(f"Experience merge LLM call failed for {existing_name}: {e}")
