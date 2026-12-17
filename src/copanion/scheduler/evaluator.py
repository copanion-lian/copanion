"""Cron expression evaluation with timezone support."""

from datetime import datetime, timezone, timedelta
from typing import Optional

from loguru import logger


class CronEvaluator:
    """Evaluates cron expressions and one-shot schedules.

    All methods are timezone-aware. croniter accepts a `tzinfo` object,
    so we convert the IANA timezone string to a `ZoneInfo` and pass it
    through.  This ensures '0 9 * * 1-5' in 'America/New_York' fires
    at 09:00 ET regardless of the server's own timezone.
    """

    @staticmethod
    def _get_tz(tz_name: str):
        """Resolve an IANA timezone string to a ZoneInfo object."""
        from zoneinfo import ZoneInfo

        return ZoneInfo(tz_name)

    @staticmethod
    def is_valid_cron(expression: str) -> bool:
        """Check if a cron expression is valid.

        Args:
            expression: Cron expression string (e.g., '0 9 * * 1-5')

        Returns:
            True if the expression is valid
        """
        try:
            from croniter import croniter

            croniter(expression)
            return True
        except (ValueError, KeyError, TypeError):
            return False

    @staticmethod
    def next_run(
        expression: str, tz_name: str, after: Optional[datetime] = None
    ) -> datetime:
        """Calculate the next run time in the given timezone.

        Uses croniter with tzinfo so DST transitions are handled correctly.

        Args:
            expression: Cron expression string
            tz_name: IANA timezone name (e.g., 'America/New_York')
            after: Base time to calculate from (default: now in the given tz)

        Returns:
            Next run time as a timezone-aware datetime
        """
        from croniter import croniter

        tz = CronEvaluator._get_tz(tz_name)
        base = after or datetime.now(tz)
        # Ensure base is in the correct timezone
        if base.tzinfo is None:
            base = base.replace(tzinfo=tz)
        else:
            base = base.astimezone(tz)
        cron = croniter(expression, base)
        return cron.get_next(datetime).astimezone(tz)

    @staticmethod
    def next_run_iso(expression: str, tz_name: str, after: Optional[datetime] = None) -> str:
        """Calculate next run time and return as ISO format string.

        Args:
            expression: Cron expression string
            tz_name: IANA timezone name
            after: Base time to calculate from

        Returns:
            ISO format datetime string
        """
        return CronEvaluator.next_run(expression, tz_name, after).isoformat()

    @staticmethod
    def is_due(next_run_at: str, now: datetime) -> bool:
        """Check if a task is due based on its next_run_at.

        Args:
            next_run_at: ISO datetime string of next scheduled run
            now: Current time (timezone-aware)

        Returns:
            True if the task should run now
        """
        try:
            next_run = datetime.fromisoformat(next_run_at)
            if next_run.tzinfo is None:
                next_run = next_run.replace(tzinfo=timezone.utc)
            if now.tzinfo is None:
                now = now.replace(tzinfo=timezone.utc)
            return next_run <= now
        except (ValueError, TypeError) as e:
            logger.warning(f"Invalid next_run_at '{next_run_at}': {e}")
            return False

    @staticmethod
    def human_readable(expression: str, tz_name: str = "") -> str:
        """Convert cron expression to a human-readable string.

        Provides a basic interpretation of common cron patterns.

        Args:
            expression: Cron expression string
            tz_name: Optional timezone name to append

        Returns:
            Human-readable description
        """
        parts = expression.strip().split()
        if len(parts) != 5:
            return expression

        minute, hour, dom, month, dow = parts
        tz_suffix = f" ({tz_name})" if tz_name else ""

        # Common patterns
        if minute == "*" and hour == "*":
            return f"Every minute{tz_suffix}"
        if minute == "0" and hour == "*":
            return f"Every hour at :00{tz_suffix}"
        if minute != "*" and hour != "*" and dom == "*" and month == "*":
            time_str = f"{int(hour):02d}:{int(minute):02d}"
            if dow == "*":
                return f"Every day at {time_str}{tz_suffix}"
            elif dow == "1-5":
                return f"Weekdays at {time_str}{tz_suffix}"
            elif dow == "0,6":
                return f"Weekends at {time_str}{tz_suffix}"
            else:
                day_names = {
                    "0": "Sunday", "1": "Monday", "2": "Tuesday",
                    "3": "Wednesday", "4": "Thursday", "5": "Friday",
                    "6": "Saturday", "7": "Sunday",
                }
                if dow in day_names:
                    return f"Every {day_names[dow]} at {time_str}{tz_suffix}"
                return f"At {time_str} on day-of-week {dow}{tz_suffix}"
        if minute == "0" and hour == "0" and dom == "1" and month == "*" and dow == "*":
            return f"Monthly on the 1st at midnight{tz_suffix}"

        return f"Cron: {expression}{tz_suffix}"
