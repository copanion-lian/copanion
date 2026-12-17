"""LLM-facing scheduler tools — allow the agent to manage schedules during conversation."""

import json
from typing import Any, Dict

from loguru import logger

from copanion.core.agent import Tool


class CreateScheduleTool(Tool):
    """Create a new scheduled task."""

    def __init__(self, scheduler):
        self._scheduler = scheduler

    @property
    def name(self) -> str:
        return "create_schedule"

    @property
    def description(self) -> str:
        return (
            "Create a new scheduled task that runs automatically. "
            "Supports cron expressions (e.g., '0 9 * * 1-5' for weekdays at 9am) "
            "or one-shot scheduling (ISO datetime). "
            "The task prompt will be executed by the agent at the scheduled times."
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "Human-readable name for the scheduled task",
                },
                "prompt": {
                    "type": "string",
                    "description": "The task prompt to execute at the scheduled time",
                },
                "schedule": {
                    "type": "string",
                    "description": (
                        "The schedule expression. Use ONE of these formats:\n"
                        "- ISO DATETIME (for one-time tasks): e.g. '2026-04-14T15:00:00'. "
                        "Use schedule_type='once'. For relative expressions like "
                        "'in 5 minutes', 'in 2 hours', YOU MUST compute the absolute "
                        "ISO datetime yourself (current time + offset) and pass that.\n"
                        "- CRON (for recurring/periodic tasks): '0 9 * * *' (daily 9am), "
                        "'0 */2 * * *' (every 2 hours), "
                        "'30 14 * * 1-5' (weekdays 2:30pm). "
                        "Only use cron when the user explicitly wants RECURRING execution "
                        "(e.g., 'every day', 'every hour', 'weekly')."
                    ),
                },
                "schedule_type": {
                    "type": "string",
                    "enum": ["cron", "once"],
                    "description": (
                        "'once' for one-time tasks (e.g., 'in 5 minutes', "
                        "'remind me at 3pm', 'do X in 1 hour'). "
                        "'cron' ONLY for explicitly recurring tasks "
                        "(e.g., 'every morning', 'daily at 9am', 'every hour'). "
                        "Default to 'once' unless the user clearly wants repetition."
                    ),
                    "default": "once",
                },
                "timezone": {
                    "type": "string",
                    "description": (
                        "IANA timezone for the schedule (e.g., 'America/New_York', "
                        "'Asia/Shanghai', 'Europe/London'). "
                        "If not specified, uses the system's local timezone."
                    ),
                },
                "timing_mode": {
                    "type": "string",
                    "enum": ["execute_at", "deliver_at"],
                    "description": (
                        "How to interpret the schedule time. "
                        "'execute_at': start the task AT the scheduled time "
                        "(e.g., 'search at 10am', 'run this at 9pm'). "
                        "'deliver_at': ensure the result is READY BY the scheduled time "
                        "(e.g., 'send me news at 10am', 'have a report ready by 9am')."
                    ),
                    "default": "execute_at",
                },
                "description": {
                    "type": "string",
                    "description": "Optional longer description of the task",
                },
                "delivery_webhook": {
                    "type": "string",
                    "description": "Optional webhook URL to POST results to",
                },
            },
            "required": ["name", "prompt", "schedule"],
        }

    async def execute(self, **kwargs) -> str:
        try:
            # Auto-detect originating channel from agent context.
            # When the tool is invoked from a Feishu/Teams session, the
            # ChannelManager sets context.channel_info before agent.run().
            # For CLI or web portal, channel_info won't exist — delivery
            # falls back to WebSocket / mailbox as before.
            delivery_channel = None
            delivery_chat_id = None
            delivery_session_id = None
            agent = getattr(self._scheduler, 'agent', None)
            if agent:
                delivery_session_id = getattr(agent, '_session_id', None)
                ctx = getattr(agent, 'context', None)
                if ctx:
                    channel_info = getattr(ctx, 'channel_info', None)
                    if channel_info:
                        delivery_channel = channel_info.get('channel')
                        delivery_chat_id = channel_info.get('chat_id')

            task = self._scheduler.create_task(
                name=kwargs["name"],
                prompt=kwargs["prompt"],
                schedule=kwargs["schedule"],
                schedule_type=kwargs.get("schedule_type", "cron"),
                timezone_str=kwargs.get("timezone", ""),
                description=kwargs.get("description"),
                timing_mode=kwargs.get("timing_mode"),
                delivery_webhook=kwargs.get("delivery_webhook"),
                delivery_channel=delivery_channel,
                delivery_chat_id=delivery_chat_id,
                delivery_session_id=delivery_session_id,
            )

            tz_name = task.get_timezone()
            from copanion.scheduler.evaluator import CronEvaluator

            if task.schedule_type == "cron":
                human = CronEvaluator.human_readable(task.schedule, tz_name)
            else:
                human = f"Once at {task.schedule}"

            result = {
                "status": "created",
                "task_id": task.id,
                "name": task.name,
                "schedule": human,
                "timing_mode": task.timing_mode,
                "timezone": tz_name,
                "next_run_at": task.next_run_at,
            }
            return json.dumps(result, indent=2)
        except ValueError as e:
            return json.dumps({"error": str(e)})
        except Exception as e:
            logger.error(f"Failed to create schedule: {e}")
            return json.dumps({"error": f"Failed to create schedule: {e}"})


class ListSchedulesTool(Tool):
    """List all scheduled tasks."""

    def __init__(self, scheduler):
        self._scheduler = scheduler

    @property
    def name(self) -> str:
        return "list_schedules"

    @property
    def description(self) -> str:
        return "List all scheduled tasks with their status, next run time, and last execution details."

    @property
    def input_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "enabled_only": {
                    "type": "boolean",
                    "description": "Only show enabled tasks",
                    "default": False,
                },
            },
        }

    async def execute(self, **kwargs) -> str:
        try:
            tasks = self._scheduler.list_tasks(
                enabled_only=kwargs.get("enabled_only", False)
            )
            if not tasks:
                return json.dumps({"tasks": [], "message": "No scheduled tasks found"})

            task_list = []
            for task in tasks:
                tz_name = task.get_timezone()
                from copanion.scheduler.evaluator import CronEvaluator

                if task.schedule_type == "cron":
                    human = CronEvaluator.human_readable(task.schedule, tz_name)
                else:
                    human = f"Once at {task.schedule}"

                task_list.append({
                    "id": task.id,
                    "name": task.name,
                    "schedule": human,
                    "timing_mode": task.timing_mode,
                    "enabled": task.enabled,
                    "next_run_at": task.next_run_at,
                    "last_run_at": task.last_run_at,
                    "last_status": task.last_status,
                    "run_count": task.run_count,
                })

            return json.dumps({"tasks": task_list, "total": len(task_list)}, indent=2)
        except Exception as e:
            logger.error(f"Failed to list schedules: {e}")
            return json.dumps({"error": str(e)})


class DeleteScheduleTool(Tool):
    """Delete a scheduled task."""

    def __init__(self, scheduler):
        self._scheduler = scheduler

    @property
    def name(self) -> str:
        return "delete_schedule"

    @property
    def description(self) -> str:
        return "Delete a scheduled task by its ID. Use list_schedules first to find the task ID."

    @property
    def input_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "The ID of the scheduled task to delete",
                },
            },
            "required": ["task_id"],
        }

    async def execute(self, **kwargs) -> str:
        task_id = kwargs["task_id"]
        deleted = self._scheduler.delete_task(task_id)
        if deleted:
            return json.dumps({"status": "deleted", "task_id": task_id})
        return json.dumps({"error": f"Task not found: {task_id}"})


class GetScheduleHistoryTool(Tool):
    """Get execution history for a scheduled task."""

    def __init__(self, scheduler):
        self._scheduler = scheduler

    @property
    def name(self) -> str:
        return "get_schedule_history"

    @property
    def description(self) -> str:
        return "Get the execution history for a scheduled task, showing past runs, their status, duration, and results."

    @property
    def input_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "The ID of the scheduled task",
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of records to return (default: 10)",
                    "default": 10,
                },
            },
            "required": ["task_id"],
        }

    async def execute(self, **kwargs) -> str:
        try:
            task_id = kwargs["task_id"]
            limit = kwargs.get("limit", 10)
            records = self._scheduler.get_history(task_id, limit=limit)

            if not records:
                return json.dumps({
                    "task_id": task_id,
                    "records": [],
                    "message": "No execution history found",
                })

            record_list = []
            for record in records:
                record_list.append({
                    "id": record.id,
                    "started_at": record.started_at,
                    "finished_at": record.finished_at,
                    "status": record.status,
                    "duration_seconds": record.duration_seconds,
                    "result_summary": record.result_summary,
                    "error_message": record.error_message,
                })

            return json.dumps({
                "task_id": task_id,
                "records": record_list,
                "total": len(record_list),
            }, indent=2)
        except Exception as e:
            logger.error(f"Failed to get schedule history: {e}")
            return json.dumps({"error": str(e)})


class ToggleScheduleTool(Tool):
    """Enable or disable a scheduled task."""

    def __init__(self, scheduler):
        self._scheduler = scheduler

    @property
    def name(self) -> str:
        return "toggle_schedule"

    @property
    def description(self) -> str:
        return "Enable or disable a scheduled task. If enabled, it will be disabled, and vice versa."

    @property
    def input_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "The ID of the scheduled task to toggle",
                },
            },
            "required": ["task_id"],
        }

    async def execute(self, **kwargs) -> str:
        task_id = kwargs["task_id"]
        task = self._scheduler.toggle_task(task_id)
        if task:
            status = "enabled" if task.enabled else "disabled"
            return json.dumps({
                "status": status,
                "task_id": task_id,
                "name": task.name,
                "enabled": task.enabled,
            })
        return json.dumps({"error": f"Task not found: {task_id}"})


def create_scheduler_tools(scheduler) -> list:
    """Create all scheduler tools for registration with the agent.

    Args:
        scheduler: SchedulerManager instance

    Returns:
        List of Tool instances
    """
    return [
        CreateScheduleTool(scheduler),
        ListSchedulesTool(scheduler),
        DeleteScheduleTool(scheduler),
        GetScheduleHistoryTool(scheduler),
        ToggleScheduleTool(scheduler),
    ]
