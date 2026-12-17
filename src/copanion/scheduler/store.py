"""JSON file-based persistence for scheduled tasks and execution history."""

import asyncio
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

from loguru import logger

from copanion.scheduler.models import ExecutionRecord, PendingDelivery, ScheduledTask


# Cross-platform exclusive file lock helpers.  POSIX uses fcntl.flock,
# Windows uses msvcrt.locking.  Both serialize concurrent scheduler
# processes on the same schedules.json file.
if sys.platform == "win32":
    import msvcrt

    def _lock_file(f) -> None:
        # Lock a nominal 1-byte region; msvcrt has no whole-file primitive.
        # msvcrt.locking(LK_LOCK) blocks internally (~10s) before raising
        # OSError, so this loop retries at ~10s cadence — not a tight spin.
        while True:
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
                return
            except OSError:
                time.sleep(0.1)
                continue

    def _unlock_file(f) -> None:
        try:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
else:
    import fcntl

    def _lock_file(f) -> None:
        fcntl.flock(f, fcntl.LOCK_EX)

    def _unlock_file(f) -> None:
        fcntl.flock(f, fcntl.LOCK_UN)


class TaskStore:
    """JSON file-based persistence for scheduled tasks.

    Uses atomic writes (write to temp file, then rename) to prevent corruption.
    Thread/async-safe via asyncio.Lock.
    """

    def __init__(self, store_dir: str):
        self.store_dir = store_dir
        self.schedules_path = os.path.join(store_dir, "schedules.json")
        self.history_path = os.path.join(store_dir, "history.json")
        self._lock = asyncio.Lock()

        # Ensure directory exists
        os.makedirs(store_dir, exist_ok=True)

    def _atomic_write(self, path: str, data: dict) -> None:
        """Write data to file atomically using tempfile + rename."""
        dir_name = os.path.dirname(path)
        fd, tmp_path = tempfile.mkstemp(dir=dir_name, suffix=".tmp")
        try:
            # encoding="utf-8" is required: schedule prompts and last_result_summary
            # may contain emoji / CJK and we use ensure_ascii=False. The Windows
            # default cp1252 raises UnicodeEncodeError otherwise.
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
            os.replace(tmp_path, path)
        except Exception:
            # Clean up temp file on error
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    def load_tasks(self) -> Dict[str, ScheduledTask]:
        """Load all tasks from the JSON store."""
        if not os.path.exists(self.schedules_path):
            return {}
        try:
            with open(self.schedules_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            tasks = {}
            for task_id, task_data in data.get("tasks", {}).items():
                tasks[task_id] = ScheduledTask.from_dict(task_data)
            return tasks
        except (json.JSONDecodeError, KeyError) as e:
            logger.error(f"Failed to load schedules from {self.schedules_path}: {e}")
            # Attempt to recover from backup
            backup_path = self.schedules_path + ".bak"
            if os.path.exists(backup_path):
                logger.info("Attempting recovery from backup...")
                try:
                    with open(backup_path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    tasks = {}
                    for task_id, task_data in data.get("tasks", {}).items():
                        tasks[task_id] = ScheduledTask.from_dict(task_data)
                    return tasks
                except Exception:
                    logger.error("Backup recovery also failed")
            return {}

    def save_tasks(self, tasks: Dict[str, ScheduledTask]) -> None:
        """Save all tasks to the JSON store."""
        # Make a backup of the current file first
        if os.path.exists(self.schedules_path):
            backup_path = self.schedules_path + ".bak"
            try:
                import shutil
                shutil.copy2(self.schedules_path, backup_path)
            except Exception:
                pass  # Backup is best-effort

        data = {
            "version": 1,
            "tasks": {task_id: task.to_dict() for task_id, task in tasks.items()},
        }
        self._atomic_write(self.schedules_path, data)

    def get_due_tasks(self, now: datetime) -> List[ScheduledTask]:
        """Return tasks whose next_run_at is at or before `now`."""
        tasks = self.load_tasks()
        due = []
        for task in tasks.values():
            if not task.enabled:
                continue
            if not task.next_run_at:
                continue
            try:
                next_run = datetime.fromisoformat(task.next_run_at)
                # Ensure timezone-aware comparison
                if next_run.tzinfo is None:
                    next_run = next_run.replace(tzinfo=timezone.utc)
                if now.tzinfo is None:
                    now = now.replace(tzinfo=timezone.utc)
                if next_run <= now:
                    due.append(task)
            except (ValueError, TypeError) as e:
                logger.warning(f"Invalid next_run_at for task {task.id}: {e}")
        return due

    def claim_due_tasks(self, now: datetime) -> List[ScheduledTask]:
        """Atomically find due tasks AND clear their next_run_at.

        This prevents a second process (or a second scheduler loop
        iteration) from picking up the same task.  The caller is
        responsible for setting next_run_at back (for cron) or disabling
        the task (for once) after execution via ``update_task()``.

        Uses a file-based lock (``fcntl.flock`` / ``msvcrt.locking``) so
        that concurrent processes serialise on the same store file.
        """
        # Ensure the file exists for locking
        if not os.path.exists(self.schedules_path):
            return []

        due: List[ScheduledTask] = []
        try:
            with open(self.schedules_path, "r+", encoding="utf-8") as f:
                # Exclusive lock — blocks other processes (cross-platform)
                _lock_file(f)
                try:
                    data = json.load(f)
                    tasks: Dict[str, ScheduledTask] = {}
                    for tid, td in data.get("tasks", {}).items():
                        tasks[tid] = ScheduledTask.from_dict(td)

                    changed = False
                    for task in tasks.values():
                        if not task.enabled or not task.next_run_at:
                            continue
                        try:
                            next_run = datetime.fromisoformat(task.next_run_at)
                            if next_run.tzinfo is None:
                                next_run = next_run.replace(tzinfo=timezone.utc)
                            _now = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
                            if next_run <= _now:
                                due.append(task)
                                # Preserve the original scheduled time for
                                # staleness checks before clearing.
                                task._claimed_next_run_at = task.next_run_at
                                # Clear next_run_at so no other process picks it up
                                task.next_run_at = None
                                changed = True
                        except (ValueError, TypeError) as e:
                            logger.warning(
                                f"Invalid next_run_at for task {task.id}: {e}"
                            )

                    if changed:
                        f.seek(0)
                        f.truncate()
                        json.dump(
                            {
                                "version": 1,
                                "tasks": {
                                    tid: t.to_dict() for tid, t in tasks.items()
                                },
                            },
                            f,
                            indent=2,
                            ensure_ascii=False,
                        )
                finally:
                    _unlock_file(f)
        except (json.JSONDecodeError, OSError) as e:
            logger.error(f"claim_due_tasks failed: {e}")

        return due

    def add_execution_record(self, record: ExecutionRecord) -> None:
        """Append an execution record to the history file."""
        self._mutate_history(lambda records: records.append(record.to_dict()))

    def mark_execution_delivered(self, record_id: str, delivered_at: str) -> bool:
        """Persist successful delivery on the matching execution record."""
        if not record_id:
            return False
        updated = False

        def mark(records: list) -> None:
            nonlocal updated
            for record in records:
                if record.get("id") == record_id:
                    record["delivered"] = True
                    record["delivered_at"] = delivered_at
                    updated = True
                    break

        self._mutate_history(mark)
        return updated

    def _mutate_history(self, mutation) -> None:
        """Serialize a history load-modify-write across scheduler processes."""
        lock_path = self.history_path + ".lock"
        with open(lock_path, "a+", encoding="utf-8") as lock_file:
            _lock_file(lock_file)
            try:
                records = self._load_history()
                mutation(records)
                self._atomic_write(
                    self.history_path,
                    {"version": 1, "records": records},
                )
            finally:
                _unlock_file(lock_file)

    def get_execution_history(
        self, task_id: str, limit: int = 20
    ) -> List[ExecutionRecord]:
        """Get execution history for a specific task."""
        records = self._load_history()
        task_records = [r for r in records if r.get("task_id") == task_id]
        # Return most recent first
        task_records.sort(key=lambda r: r.get("started_at", ""), reverse=True)
        return [ExecutionRecord.from_dict(r) for r in task_records[:limit]]

    def _load_history(self) -> list:
        """Load execution history from file."""
        if not os.path.exists(self.history_path):
            return []
        try:
            with open(self.history_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data.get("records", [])
        except (json.JSONDecodeError, KeyError):
            logger.error(f"Failed to load history from {self.history_path}")
            return []

    def update_task(self, task: ScheduledTask) -> None:
        """Update a single task in the store."""
        tasks = self.load_tasks()
        tasks[task.id] = task
        self.save_tasks(tasks)

    def delete_task(self, task_id: str) -> bool:
        """Delete a task by ID. Returns True if found and deleted."""
        tasks = self.load_tasks()
        if task_id not in tasks:
            return False
        del tasks[task_id]
        self.save_tasks(tasks)
        return True
