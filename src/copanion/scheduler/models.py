"""Data models for the Scheduler module."""

import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional


def normalize_timezone(tz_str: str) -> str:
    """Normalize a timezone string to an IANA timezone name.

    Handles UTC offset notation like 'UTC+8', 'UTC-5', 'UTC+5:30',
    'GMT+8', '+08:00' etc., converting them to 'Etc/GMT-N' (note the
    sign inversion in IANA Etc/GMT convention).

    For half-hour offsets (e.g., UTC+5:30), returns a well-known IANA name
    since Etc/GMT only supports integer offsets.

    If already a valid IANA name, returns as-is.
    """
    if not tz_str:
        return tz_str

    s = tz_str.strip()

    # Already a standard IANA name (contains '/')
    if '/' in s and not s.startswith(('UTC', 'GMT')):
        return s

    # Exact matches
    if s.upper() in ('UTC', 'GMT', 'UTC+0', 'UTC-0', 'GMT+0', 'GMT-0'):
        return 'UTC'

    # Match patterns like UTC+8, UTC-5, GMT+8, UTC+05:30, +08:00, -5
    m = re.match(
        r'^(?:UTC|GMT)?\s*([+-])\s*(\d{1,2})(?::(\d{2}))?$', s, re.IGNORECASE
    )
    if m:
        sign = m.group(1)
        hours = int(m.group(2))
        minutes = int(m.group(3) or '0')

        if minutes == 0:
            # Etc/GMT uses INVERTED sign: UTC+8 = Etc/GMT-8
            etc_sign = '-' if sign == '+' else '+'
            return f'Etc/GMT{etc_sign}{hours}'
        else:
            # Half-hour offsets — map to well-known IANA names
            offset_key = f"{sign}{hours}:{minutes:02d}"
            half_hour_map = {
                '+5:30': 'Asia/Kolkata',
                '+3:30': 'Asia/Tehran',
                '+4:30': 'Asia/Kabul',
                '+9:30': 'Australia/Darwin',
                '+10:30': 'Australia/Lord_Howe',
                '+5:45': 'Asia/Kathmandu',
                '+6:30': 'Asia/Yangon',
                '+8:45': 'Australia/Eucla',
                '-3:30': 'America/St_Johns',
                '-9:30': 'Pacific/Marquesas',
            }
            if offset_key in half_hour_map:
                return half_hour_map[offset_key]
            # Fallback: return the original string and let ZoneInfo handle it
            return s

    # Not recognized — return as-is (may be a valid IANA name like 'US/Eastern')
    return s


@dataclass
class ScheduledTask:
    """A scheduled task definition."""

    id: str = ""
    name: str = ""
    prompt: str = ""
    schedule: str = ""  # Cron expression or ISO datetime for one-shot
    schedule_type: str = "cron"  # "cron" or "once"
    timezone: str = ""  # IANA timezone; empty = auto-detect local
    enabled: bool = True

    # Metadata
    created_at: str = ""
    updated_at: str = ""
    description: Optional[str] = None
    tags: List[str] = field(default_factory=list)

    # Execution tracking
    last_run_at: Optional[str] = None
    next_run_at: Optional[str] = None
    run_count: int = 0
    last_status: Optional[str] = None  # "success", "error", "timeout", "skipped"
    last_result_summary: Optional[str] = None

    # Timing & delivery
    timing_mode: str = "execute_at"  # "execute_at" or "deliver_at"
    delivery_webhook: Optional[str] = None
    delivery_channel: Optional[str] = None   # e.g. "feishu", "teams"
    delivery_chat_id: Optional[str] = None   # originating chat_id for channel delivery
    delivery_session_id: Optional[str] = None  # originating WebUI/session id

    # Configuration
    timeout: int = 600
    max_retries: int = 0

    # Pre-execution tracking (for deliver_at mode)
    avg_duration_seconds: float = 0.0
    last_duration_seconds: float = 0.0

    def get_timezone(self) -> str:
        """Return the task's timezone, falling back to the system local timezone."""
        if self.timezone:
            return normalize_timezone(self.timezone)
        try:
            import tzlocal
            return str(tzlocal.get_localzone())
        except Exception:
            return "UTC"

    def to_dict(self) -> Dict[str, Any]:
        """Serialize to dictionary."""
        return {
            "id": self.id,
            "name": self.name,
            "prompt": self.prompt,
            "schedule": self.schedule,
            "schedule_type": self.schedule_type,
            "timezone": self.timezone,
            "enabled": self.enabled,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "description": self.description,
            "tags": self.tags,
            "last_run_at": self.last_run_at,
            "next_run_at": self.next_run_at,
            "run_count": self.run_count,
            "last_status": self.last_status,
            "last_result_summary": self.last_result_summary,
            "timing_mode": self.timing_mode,
            "delivery_webhook": self.delivery_webhook,
            "delivery_channel": self.delivery_channel,
            "delivery_chat_id": self.delivery_chat_id,
            "delivery_session_id": self.delivery_session_id,
            "timeout": self.timeout,
            "max_retries": self.max_retries,
            "avg_duration_seconds": self.avg_duration_seconds,
            "last_duration_seconds": self.last_duration_seconds,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ScheduledTask":
        """Deserialize from dictionary."""
        return cls(
            id=data.get("id", ""),
            name=data.get("name", ""),
            prompt=data.get("prompt", ""),
            schedule=data.get("schedule", ""),
            schedule_type=data.get("schedule_type", "cron"),
            timezone=data.get("timezone", ""),
            enabled=data.get("enabled", True),
            created_at=data.get("created_at", ""),
            updated_at=data.get("updated_at", ""),
            description=data.get("description"),
            tags=data.get("tags", []),
            last_run_at=data.get("last_run_at"),
            next_run_at=data.get("next_run_at"),
            run_count=data.get("run_count", 0),
            last_status=data.get("last_status"),
            last_result_summary=data.get("last_result_summary"),
            timing_mode=data.get("timing_mode", "execute_at"),
            delivery_webhook=data.get("delivery_webhook"),
            delivery_channel=data.get("delivery_channel"),
            delivery_chat_id=data.get("delivery_chat_id"),
            delivery_session_id=data.get("delivery_session_id"),
            timeout=data.get("timeout", 600),
            max_retries=data.get("max_retries", 0),
            avg_duration_seconds=data.get("avg_duration_seconds", 0.0),
            last_duration_seconds=data.get("last_duration_seconds", 0.0),
        )


@dataclass
class ExecutionRecord:
    """Record of a single scheduled task execution."""

    id: str = ""
    task_id: str = ""
    started_at: str = ""
    finished_at: Optional[str] = None
    status: str = "running"  # "running", "success", "error", "timeout", "skipped"
    result_summary: Optional[str] = None
    full_result: Optional[str] = None  # Full result for delivery (not truncated)
    error_message: Optional[str] = None
    duration_seconds: Optional[float] = None
    tool_calls_count: int = 0
    delivered: bool = False
    delivered_at: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        """Serialize to dictionary."""
        return {
            "id": self.id,
            "task_id": self.task_id,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "status": self.status,
            "result_summary": self.result_summary,
            "error_message": self.error_message,
            "duration_seconds": self.duration_seconds,
            "tool_calls_count": self.tool_calls_count,
            "delivered": self.delivered,
            "delivered_at": self.delivered_at,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ExecutionRecord":
        """Deserialize from dictionary."""
        return cls(
            id=data.get("id", ""),
            task_id=data.get("task_id", ""),
            started_at=data.get("started_at", ""),
            finished_at=data.get("finished_at"),
            status=data.get("status", "running"),
            result_summary=data.get("result_summary"),
            error_message=data.get("error_message"),
            duration_seconds=data.get("duration_seconds"),
            tool_calls_count=data.get("tool_calls_count", 0),
            delivered=data.get("delivered", False),
            delivered_at=data.get("delivered_at"),
        )


@dataclass
class PendingDelivery:
    """A result waiting to be delivered to the user."""

    id: str = ""
    execution_record_id: str = ""
    task_id: str = ""
    task_name: str = ""
    executed_at: str = ""
    deliver_at: Optional[str] = None  # Hold until this time; None = immediate
    result: str = ""
    status: str = "success"  # success, error, timeout
    error: Optional[str] = None
    delivered: bool = False
    duration_seconds: float = 0.0
    tool_calls_count: int = 0
    delivery_channel: Optional[str] = None
    delivery_chat_id: Optional[str] = None
    delivery_session_id: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        """Serialize to dictionary."""
        return {
            "id": self.id,
            "execution_record_id": self.execution_record_id,
            "task_id": self.task_id,
            "task_name": self.task_name,
            "executed_at": self.executed_at,
            "deliver_at": self.deliver_at,
            "result": self.result,
            "status": self.status,
            "error": self.error,
            "delivered": self.delivered,
            "duration_seconds": self.duration_seconds,
            "tool_calls_count": self.tool_calls_count,
            "delivery_channel": self.delivery_channel,
            "delivery_chat_id": self.delivery_chat_id,
            "delivery_session_id": self.delivery_session_id,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "PendingDelivery":
        """Deserialize from dictionary."""
        return cls(
            id=data.get("id", ""),
            execution_record_id=data.get("execution_record_id", ""),
            task_id=data.get("task_id", ""),
            task_name=data.get("task_name", ""),
            executed_at=data.get("executed_at", ""),
            deliver_at=data.get("deliver_at"),
            result=data.get("result", ""),
            status=data.get("status", "success"),
            error=data.get("error"),
            delivered=data.get("delivered", False),
            duration_seconds=data.get("duration_seconds", 0.0),
            tool_calls_count=data.get("tool_calls_count", 0),
            delivery_channel=data.get("delivery_channel"),
            delivery_chat_id=data.get("delivery_chat_id"),
            delivery_session_id=data.get("delivery_session_id"),
        )
