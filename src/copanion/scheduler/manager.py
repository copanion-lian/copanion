"""SchedulerManager — top-level orchestrator for scheduled tasks."""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set

from loguru import logger

from copanion.scheduler.delivery import DeliveryManager
from copanion.scheduler.engine import ExecutionEngine
from copanion.scheduler.evaluator import CronEvaluator
from copanion.scheduler.models import ExecutionRecord, ScheduledTask
from copanion.scheduler.store import TaskStore


def calculate_start_time(
    task: ScheduledTask,
    scheduled_time: datetime,
    default_lead: int = 300,
) -> datetime:
    """Calculate when to start execution for a deliver_at task.

    Args:
        task: The scheduled task
        scheduled_time: The cron-derived time (= desired delivery time)
        default_lead: Default lead time in seconds for first run (5 min)

    Returns:
        The time to start execution
    """
    if task.timing_mode == "execute_at":
        return scheduled_time  # No pre-execution

    # deliver_at mode: start early. For first runs, use the configured
    # lead because there is no per-task duration history yet.
    if task.avg_duration_seconds > 0:
        # Use historical average with 1.5x safety margin, capped at 15 min
        lead_time = min(task.avg_duration_seconds * 1.5, 15 * 60)
    else:
        lead_time = default_lead

    return scheduled_time - timedelta(seconds=lead_time)


class SchedulerManager:
    """Manages scheduled tasks lifecycle.

    This is the central orchestrator that:
    - Runs a background loop checking for due tasks
    - Calculates next run times (with pre-execution for deliver_at)
    - Executes tasks via ExecutionEngine
    - Queues results for delivery via DeliveryManager
    - Provides CRUD operations for tasks

    NOTE on deliver_at lead-time safety:
    For deliver_at tasks, ``calculate_start_time`` subtracts lead time from
    the requested delivery slot. If that start time is already past but the
    delivery slot is still ahead, the scheduler starts immediately and holds
    delivery until the requested slot. After a run, the next cron lookup is
    anchored after the completed delivery slot to avoid re-running it.
    """

    def __init__(
        self,
        agent: Any,
        store_path: str = "./scheduler_store",
        check_interval: int = 30,
        max_concurrent: int = 3,
        default_timeout: int = 600,
        default_timing_mode: str = "execute_at",
        default_lead: int = 300,
        default_timezone: str = "",
        ws_connections: Optional[Set] = None,
        stale_threshold: int = 14400,
    ):
        """Initialize SchedulerManager.

        Args:
            agent: The Agent instance
            store_path: Directory for JSON persistence
            check_interval: Seconds between due-task checks
            max_concurrent: Max concurrent scheduled executions
            default_timeout: Default per-task timeout in seconds
            default_timing_mode: Default timing mode for new tasks
            default_lead: Default lead time for deliver_at first run
            default_timezone: IANA timezone for schedules; empty = auto-detect via tzlocal
            ws_connections: Set of active WebSocket connections
            stale_threshold: Skip tasks overdue by more than this many seconds (0=never skip)
        """
        self.agent = agent
        self.store = TaskStore(store_path)
        self.evaluator = CronEvaluator()
        self.engine = ExecutionEngine(agent)
        self.delivery = DeliveryManager(
            store_path, ws_connections, task_store=self.store, agent=agent
        )
        self.check_interval = check_interval
        self.max_concurrent = max_concurrent
        self.default_timeout = default_timeout
        self.default_timing_mode = default_timing_mode
        self.default_lead = default_lead
        self.stale_threshold = stale_threshold
        self._running = False
        self._task: Optional[asyncio.Task] = None
        self._active_executions = 0
        self._execution_tasks: Set[asyncio.Task] = set()

        # Resolve the effective default timezone
        if default_timezone:
            self.default_timezone = default_timezone
        else:
            try:
                import tzlocal
                self.default_timezone = str(tzlocal.get_localzone())
            except Exception:
                self.default_timezone = "UTC"

    async def start(self) -> None:
        """Start the scheduler background loop."""
        if self._running:
            logger.warning("Scheduler is already running")
            return
        self._running = True

        # Recalculate next_run_at for all tasks on startup
        self._recalculate_all_next_runs()

        self._task = asyncio.create_task(self._run_loop())
        logger.info(
            f"Scheduler started (interval={self.check_interval}s, "
            f"max_concurrent={self.max_concurrent})"
        )

    async def stop(self) -> None:
        """Stop the scheduler gracefully."""
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        if self._execution_tasks:
            for task in list(self._execution_tasks):
                task.cancel()
            await asyncio.gather(*self._execution_tasks, return_exceptions=True)
            self._execution_tasks.clear()
            self._active_executions = 0
        logger.info("Scheduler stopped")

    async def _run_loop(self) -> None:
        """Main scheduler loop — checks every N seconds for due tasks.

        Comparisons use UTC internally; each task's next_run_at
        is stored as a timezone-aware ISO datetime so the check
        is a simple `now >= next_run_at` in UTC.
        """
        while self._running:
            try:
                now = datetime.now(timezone.utc)

                # 1. Atomically claim tasks that need to START now.
                #    claim_due_tasks() clears next_run_at under a file lock
                #    so a second server process won't pick up the same task.
                due_tasks = self.store.claim_due_tasks(now)
                for task in due_tasks:
                    # Skip stale tasks — e.g., a "remind me in 2 min" that
                    # was scheduled hours ago while the CLI was closed.
                    if self.stale_threshold > 0 and task.next_run_at is None:
                        # next_run_at was cleared by claim; check created/updated
                        # times to estimate when it was actually due.
                        pass  # Can't check — already claimed.  Check below.

                    if self.stale_threshold > 0:
                        # Estimate staleness from the task's last scheduled time.
                        # claim_due_tasks() clears next_run_at, but we can infer
                        # from task metadata when it was supposed to run.
                        stale_seconds = 0
                        if hasattr(task, "_claimed_next_run_at"):
                            try:
                                scheduled_time = datetime.fromisoformat(
                                    task._claimed_next_run_at
                                )
                                if scheduled_time.tzinfo is None:
                                    scheduled_time = scheduled_time.replace(
                                        tzinfo=timezone.utc
                                    )
                                stale_seconds = (now - scheduled_time).total_seconds()
                            except (ValueError, TypeError):
                                pass
                        if stale_seconds > self.stale_threshold:
                            logger.info(
                                f"Skipping stale task '{task.name}' — "
                                f"overdue by {stale_seconds/3600:.1f}h "
                                f"(threshold: {self.stale_threshold/3600:.1f}h)"
                            )
                            self._update_after_execution(task, None)
                            continue

                    if self._active_executions >= self.max_concurrent:
                        # Leave the claimed task due for a later loop. This
                        # avoids recording false "skipped" runs just because
                        # all scheduler workers are busy.
                        logger.info(
                            f"Deferring task '{task.name}' — "
                            f"max concurrent ({self.max_concurrent}) reached"
                        )
                        self._restore_claimed_task(task)
                        continue

                    self._active_executions += 1
                    worker = asyncio.create_task(self._execute_claimed_task(task))
                    self._execution_tasks.add(worker)
                    worker.add_done_callback(self._execution_tasks.discard)

                # 2. Flush any pending deliveries whose deliver_at has passed
                await self.delivery.flush_pending(now)

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Scheduler loop error: {e}")

            await asyncio.sleep(self.check_interval)

    async def _execute_claimed_task(self, task: ScheduledTask) -> None:
        """Execute a claimed task and update persistence/delivery state."""
        try:
            deliver_at = self._delivery_time_for_claimed_task(task)
            record = await self.engine.execute(task)
            self._update_after_execution(task, record)

            # deliver_at tasks may finish before the requested delivery time.
            # DeliveryManager will hold them until then; overdue results flush
            # immediately on the follow-up flush.
            await self.delivery.queue(task, record, deliver_at=deliver_at)
            await self.delivery.flush_pending(datetime.now(timezone.utc))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Scheduled task worker failed for '{task.name}': {e}")
            self._restore_claimed_task(task)
        finally:
            self._active_executions -= 1

    def _parse_once_schedule(self, task: ScheduledTask) -> datetime:
        """Parse a one-shot schedule in the task timezone."""
        from zoneinfo import ZoneInfo

        run_at = datetime.fromisoformat(task.schedule)
        if run_at.tzinfo is None:
            run_at = run_at.replace(tzinfo=ZoneInfo(task.get_timezone()))
        return run_at

    def _effective_start_time(
        self, task: ScheduledTask, delivery_time: datetime
    ) -> datetime:
        """Return a start time, clamped to now when the lead is already past."""
        start_time = calculate_start_time(task, delivery_time, self.default_lead)
        now_utc = datetime.now(timezone.utc)
        if (
            task.timing_mode == "deliver_at"
            and delivery_time.astimezone(timezone.utc) > now_utc
            and start_time.astimezone(timezone.utc) <= now_utc
        ):
            return now_utc
        return start_time

    def _set_one_shot_next_run(
        self, task: ScheduledTask, *, disable_past: bool
    ) -> None:
        """Apply one-shot execute_at/deliver_at timing to task.next_run_at."""
        run_at = self._parse_once_schedule(task)
        if (
            disable_past
            and run_at.astimezone(timezone.utc) <= datetime.now(timezone.utc)
        ):
            task.enabled = False
            task.next_run_at = None
        elif task.timing_mode == "deliver_at":
            start_time = self._effective_start_time(task, run_at)
            task.next_run_at = start_time.astimezone(timezone.utc).isoformat()
        else:
            task.next_run_at = run_at.astimezone(timezone.utc).isoformat()

    def _delivery_time_for_claimed_task(self, task: ScheduledTask) -> Optional[str]:
        """Return the requested delivery time for a claimed deliver_at task."""
        if task.timing_mode != "deliver_at":
            return None

        try:
            if task.schedule_type == "once":
                delivery_time = self._parse_once_schedule(task)
            elif task.schedule_type == "cron":
                claimed = getattr(task, "_claimed_next_run_at", None)
                if not claimed:
                    return None
                claimed_time = datetime.fromisoformat(claimed)
                if claimed_time.tzinfo is None:
                    claimed_time = claimed_time.replace(tzinfo=timezone.utc)
                delivery_time = self.evaluator.next_run(
                    task.schedule,
                    task.get_timezone(),
                    after=claimed_time - timedelta(seconds=1),
                )
            else:
                return None
            task._claimed_delivery_at = delivery_time.astimezone(
                timezone.utc
            ).isoformat()
            return task._claimed_delivery_at
        except Exception as e:
            logger.warning(
                f"Failed to derive delivery time for task '{task.name}': {e}"
            )
            return None

    def _next_future_start(
        self, task: ScheduledTask, after: Optional[datetime] = None
    ) -> datetime:
        """Return the next start time that is strictly in the future.

        For ``deliver_at`` tasks the lead-time subtraction can push
        ``start_time`` into the past. If the delivery slot is still ahead,
        start immediately; otherwise advance to the next slot.
        """
        tz_name = task.get_timezone()
        now_utc = datetime.now(timezone.utc)
        next_cron = self.evaluator.next_run(task.schedule, tz_name, after=after)
        start_time = self._effective_start_time(task, next_cron)
        while (
            start_time.astimezone(timezone.utc) <= now_utc
            and next_cron.astimezone(timezone.utc) <= now_utc
        ):
            next_cron = self.evaluator.next_run(
                task.schedule, tz_name, after=next_cron
            )
            start_time = self._effective_start_time(task, next_cron)
        return start_time

    def _restore_claimed_task(self, task: ScheduledTask) -> None:
        """Put a claimed-but-unexecuted task back into the due queue."""
        task.next_run_at = (
            getattr(task, "_claimed_next_run_at", None)
            or datetime.now(timezone.utc).isoformat()
        )
        self.store.update_task(task)

    def _recalculate_all_next_runs(self) -> None:
        """Recalculate next_run_at for all enabled tasks.

        Called on startup to ensure schedules are fresh after a restart.
        """
        tasks = self.store.load_tasks()
        changed = False
        for task in tasks.values():
            if not task.enabled:
                continue
            if task.schedule_type == "cron":
                try:
                    start_time = self._next_future_start(task)
                    task.next_run_at = start_time.astimezone(timezone.utc).isoformat()
                    changed = True
                except Exception as e:
                    logger.error(
                        f"Failed to recalculate next_run for '{task.name}': {e}"
                    )
            elif task.schedule_type == "once":
                try:
                    self._set_one_shot_next_run(task, disable_past=True)
                    changed = True
                except ValueError:
                    pass

        if changed:
            self.store.save_tasks(tasks)

    def _update_after_execution(
        self, task: ScheduledTask, record: Optional[ExecutionRecord]
    ) -> None:
        """Update task metadata and schedule next run after execution."""
        now_iso = datetime.now(timezone.utc).isoformat()
        task.last_run_at = now_iso
        task.run_count += 1
        task.updated_at = now_iso

        if record is not None:
            task.last_status = record.status
            task.last_result_summary = record.result_summary
            # Store execution record
            self.store.add_execution_record(record)
        else:
            task.last_status = "skipped_stale"
            task.last_result_summary = "Skipped: overdue beyond stale threshold"

        if task.schedule_type == "once":
            # One-shot task — disable after execution
            task.enabled = False
            task.next_run_at = None
        elif task.schedule_type == "cron":
            # Calculate next run time — must be strictly in the future
            # to avoid re-triggering the same slot (deliver_at lead bug).
            try:
                after = getattr(task, "_claimed_delivery_at", None)
                after_dt = datetime.fromisoformat(after) if after else None
                start_time = self._next_future_start(task, after=after_dt)
                task.next_run_at = start_time.astimezone(timezone.utc).isoformat()
            except Exception as e:
                logger.error(
                    f"Failed to calculate next run for '{task.name}': {e}"
                )
                task.next_run_at = None

        self.store.update_task(task)

    # ─── CRUD Operations ──────────────────────────────────────────

    def create_task(
        self,
        name: str,
        prompt: str,
        schedule: str,
        schedule_type: str = "cron",
        timezone_str: str = "",
        description: Optional[str] = None,
        tags: Optional[List[str]] = None,
        timing_mode: Optional[str] = None,
        delivery_webhook: Optional[str] = None,
        delivery_channel: Optional[str] = None,
        delivery_chat_id: Optional[str] = None,
        delivery_session_id: Optional[str] = None,
        timeout: Optional[int] = None,
        max_retries: int = 0,
    ) -> ScheduledTask:
        """Create a new scheduled task.

        Args:
            name: Human-readable task name
            prompt: The prompt to send to agent.run()
            schedule: Cron expression or ISO datetime
            schedule_type: 'cron' or 'once'
            timezone_str: IANA timezone name (empty = auto-detect)
            description: Optional description
            tags: Optional tags
            timing_mode: 'execute_at' or 'deliver_at'
            delivery_webhook: Optional webhook URL
            timeout: Per-execution timeout (seconds)
            max_retries: Number of retries on failure

        Returns:
            The created ScheduledTask
        """
        # Validate cron expression
        if schedule_type == "cron" and not self.evaluator.is_valid_cron(schedule):
            raise ValueError(f"Invalid cron expression: {schedule}")

        now_iso = datetime.now(timezone.utc).isoformat()
        task = ScheduledTask(
            id=str(uuid.uuid4()),
            name=name,
            prompt=prompt,
            schedule=schedule,
            schedule_type=schedule_type,
            timezone=timezone_str,
            enabled=True,
            created_at=now_iso,
            updated_at=now_iso,
            description=description,
            tags=tags or [],
            timing_mode=timing_mode or self.default_timing_mode,
            delivery_webhook=delivery_webhook,
            delivery_channel=delivery_channel,
            delivery_chat_id=delivery_chat_id,
            delivery_session_id=delivery_session_id,
            timeout=timeout or self.default_timeout,
            max_retries=max_retries,
        )

        # Calculate first next_run_at
        tz_name = task.get_timezone()
        if schedule_type == "cron":
            next_cron = self.evaluator.next_run(schedule, tz_name)
            start_time = calculate_start_time(task, next_cron, self.default_lead)
            task.next_run_at = start_time.astimezone(timezone.utc).isoformat()
        elif schedule_type == "once":
            # Parse the ISO datetime
            try:
                self._set_one_shot_next_run(task, disable_past=False)
            except ValueError:
                raise ValueError(
                    f"Invalid datetime for one-shot schedule: {schedule}"
                )

        # Persist
        tasks = self.store.load_tasks()
        tasks[task.id] = task
        self.store.save_tasks(tasks)

        human = (
            self.evaluator.human_readable(schedule, tz_name)
            if schedule_type == "cron"
            else f"Once at {schedule}"
        )
        logger.info(f"Created schedule '{name}' ({human}), id={task.id}")

        return task

    def list_tasks(
        self, enabled_only: bool = False, tag: Optional[str] = None
    ) -> List[ScheduledTask]:
        """List all scheduled tasks.

        Args:
            enabled_only: Only return enabled tasks
            tag: Filter by tag

        Returns:
            List of tasks
        """
        tasks = list(self.store.load_tasks().values())
        if enabled_only:
            tasks = [t for t in tasks if t.enabled]
        if tag:
            tasks = [t for t in tasks if tag in t.tags]
        return tasks

    def get_task(self, task_id: str) -> Optional[ScheduledTask]:
        """Get a task by ID."""
        tasks = self.store.load_tasks()
        return tasks.get(task_id)

    def update_task(
        self, task_id: str, **kwargs
    ) -> Optional[ScheduledTask]:
        """Update a task's fields.

        Args:
            task_id: Task ID
            **kwargs: Fields to update

        Returns:
            Updated task, or None if not found
        """
        tasks = self.store.load_tasks()
        task = tasks.get(task_id)
        if not task:
            return None

        for key, value in kwargs.items():
            if hasattr(task, key):
                setattr(task, key, value)

        task.updated_at = datetime.now(timezone.utc).isoformat()

        # Recalculate next_run_at if schedule changed
        if "schedule" in kwargs or "timezone" in kwargs or "timing_mode" in kwargs:
            if task.schedule_type == "cron" and task.enabled:
                try:
                    start_time = self._next_future_start(task)
                    task.next_run_at = start_time.astimezone(timezone.utc).isoformat()
                except Exception as e:
                    logger.error(f"Failed to recalculate next_run: {e}")
            elif task.schedule_type == "once" and task.enabled:
                try:
                    self._set_one_shot_next_run(task, disable_past=True)
                except Exception as e:
                    logger.error(f"Failed to recalculate next run: {e}")

        tasks[task_id] = task
        self.store.save_tasks(tasks)
        return task

    def delete_task(self, task_id: str) -> bool:
        """Delete a task by ID.

        Returns:
            True if found and deleted
        """
        return self.store.delete_task(task_id)

    def toggle_task(self, task_id: str) -> Optional[ScheduledTask]:
        """Toggle a task's enabled state.

        Returns:
            Updated task, or None if not found
        """
        tasks = self.store.load_tasks()
        task = tasks.get(task_id)
        if not task:
            return None

        task.enabled = not task.enabled
        task.updated_at = datetime.now(timezone.utc).isoformat()

        if task.enabled and task.schedule_type == "cron":
            # Recalculate next run when re-enabling
            try:
                start_time = self._next_future_start(task)
                task.next_run_at = start_time.astimezone(timezone.utc).isoformat()
            except Exception:
                pass
        elif task.enabled and task.schedule_type == "once":
            try:
                self._set_one_shot_next_run(task, disable_past=True)
            except ValueError:
                pass

        tasks[task_id] = task
        self.store.save_tasks(tasks)
        return task

    def get_history(
        self, task_id: str, limit: int = 20
    ) -> List[ExecutionRecord]:
        """Get execution history for a task.

        Args:
            task_id: Task ID
            limit: Maximum records to return

        Returns:
            List of execution records (most recent first)
        """
        return self.store.get_execution_history(task_id, limit)

    async def run_now(self, task_id: str) -> Optional[ExecutionRecord]:
        """Manually trigger a task to run immediately.

        Args:
            task_id: Task ID

        Returns:
            Execution record, or None if task not found
        """
        task = self.get_task(task_id)
        if not task:
            return None

        record = await self.engine.execute(task)
        self._update_after_execution(task, record)

        if record.status == "success":
            await self.delivery.queue(task, record)

        return record
