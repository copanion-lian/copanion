"""Temporal query parsing and time-based memory retrieval."""

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import List, Optional, Tuple

from loguru import logger


@dataclass
class TimeRange:
    """A time range for filtering memories."""
    
    start: datetime
    end: datetime
    description: str  # Human-readable description
    
    def contains(self, dt: datetime) -> bool:
        """Check if a datetime falls within this range."""
        return self.start <= dt <= self.end
    
    def __repr__(self) -> str:
        return f"TimeRange({self.description}: {self.start} to {self.end})"


class TemporalQueryParser:
    """Parse natural language time expressions from queries.
    
    Supports expressions like:
    - "yesterday", "today", "last week"
    - "yesterday afternoon", "this morning"
    - "3 days ago", "last month"
    - "on Monday", "last Friday"
    - Chinese: "昨天", "上周", "三天前"
    """
    
    # Time of day ranges (hour ranges)
    TIME_OF_DAY = {
        # English
        "morning": (6, 12),
        "afternoon": (12, 18),
        "evening": (18, 22),
        "night": (22, 6),  # Wraps around
        # Chinese
        "早上": (6, 12),
        "上午": (6, 12),
        "中午": (11, 13),
        "下午": (12, 18),
        "晚上": (18, 24),
        "傍晚": (17, 20),
    }
    
    # Day offsets
    DAY_PATTERNS = {
        # English
        r"\btoday\b": 0,
        r"\byesterday\b": -1,
        r"\bthe day before yesterday\b": -2,
        r"\btomorrow\b": 1,
        # Chinese
        r"今天": 0,
        r"昨天": -1,
        r"前天": -2,
        r"明天": 1,
    }
    
    # Relative time patterns (English)
    RELATIVE_PATTERNS_EN = [
        (r"(\d+)\s*days?\s*ago", lambda m: -int(m.group(1)), "day"),
        (r"(\d+)\s*weeks?\s*ago", lambda m: -int(m.group(1)) * 7, "day"),
        (r"(\d+)\s*hours?\s*ago", lambda m: -int(m.group(1)), "hour"),
        (r"(\d+)\s*minutes?\s*ago", lambda m: -int(m.group(1)), "minute"),
        (r"last\s*week", lambda m: -7, "day"),
        (r"last\s*month", lambda m: -30, "day"),
        (r"this\s*week", lambda m: 0, "week"),
        (r"this\s*month", lambda m: 0, "month"),
    ]
    
    # Relative time patterns (Chinese)
    RELATIVE_PATTERNS_CN = [
        (r"(\d+|[一二三四五六七八九十]+)天前", lambda m: -_parse_chinese_number(m.group(1)), "day"),
        (r"(\d+|[一二三四五六七八九十]+)周前", lambda m: -_parse_chinese_number(m.group(1)) * 7, "day"),
        (r"(\d+|[一二三四五六七八九十]+)小时前", lambda m: -_parse_chinese_number(m.group(1)), "hour"),
        (r"上周", lambda m: -7, "day"),
        (r"上个月", lambda m: -30, "day"),
        (r"这周", lambda m: 0, "week"),
        (r"这个月", lambda m: 0, "month"),
    ]
    
    # Weekday patterns
    WEEKDAYS_EN = {
        "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
        "friday": 4, "saturday": 5, "sunday": 6,
    }
    
    WEEKDAYS_CN = {
        "周一": 0, "周二": 1, "周三": 2, "周四": 3,
        "周五": 4, "周六": 5, "周日": 6, "周天": 6,
        "星期一": 0, "星期二": 1, "星期三": 2, "星期四": 3,
        "星期五": 4, "星期六": 5, "星期日": 6, "星期天": 6,
    }
    
    def __init__(self, reference_time: Optional[datetime] = None):
        """Initialize parser with reference time (defaults to now)."""
        self.reference_time = reference_time or datetime.now()
    
    def parse(self, query: str) -> Optional[TimeRange]:
        """Parse temporal expressions from a query.
        
        Args:
            query: The user's query text
            
        Returns:
            TimeRange if temporal expression found, None otherwise
        """
        query_lower = query.lower()
        
        # Try to find day reference first
        day_offset = None
        time_of_day = None
        description_parts = []
        
        # Check for specific day patterns
        for pattern, offset in self.DAY_PATTERNS.items():
            if re.search(pattern, query_lower if pattern.isascii() else query):
                day_offset = offset
                # Get the matched word for description
                match = re.search(pattern, query_lower if pattern.isascii() else query)
                if match:
                    description_parts.append(match.group(0))
                break
        
        # Check for relative patterns (English)
        if day_offset is None:
            for pattern, offset_fn, unit in self.RELATIVE_PATTERNS_EN:
                match = re.search(pattern, query_lower)
                if match:
                    offset_value = offset_fn(match)
                    if unit == "hour":
                        return self._create_hour_range(offset_value, match.group(0))
                    elif unit == "minute":
                        return self._create_minute_range(offset_value, match.group(0))
                    elif unit == "week":
                        return self._create_week_range(0, match.group(0))
                    elif unit == "month":
                        return self._create_month_range(0, match.group(0))
                    else:
                        day_offset = offset_value
                        description_parts.append(match.group(0))
                    break
        
        # Check for relative patterns (Chinese)
        if day_offset is None:
            for pattern, offset_fn, unit in self.RELATIVE_PATTERNS_CN:
                match = re.search(pattern, query)
                if match:
                    offset_value = offset_fn(match)
                    if unit == "hour":
                        return self._create_hour_range(offset_value, match.group(0))
                    elif unit == "week":
                        return self._create_week_range(0, match.group(0))
                    elif unit == "month":
                        return self._create_month_range(0, match.group(0))
                    else:
                        day_offset = offset_value
                        description_parts.append(match.group(0))
                    break
        
        # Check for weekday references
        if day_offset is None:
            # English weekdays
            for weekday_name, weekday_num in self.WEEKDAYS_EN.items():
                if weekday_name in query_lower:
                    # Check if "last" is mentioned
                    is_last = "last" in query_lower
                    day_offset = self._get_weekday_offset(weekday_num, is_last)
                    description_parts.append(f"{'last ' if is_last else ''}{weekday_name}")
                    break
            
            # Chinese weekdays
            if day_offset is None:
                for weekday_name, weekday_num in self.WEEKDAYS_CN.items():
                    if weekday_name in query:
                        is_last = "上" in query
                        day_offset = self._get_weekday_offset(weekday_num, is_last)
                        description_parts.append(f"{'上' if is_last else ''}{weekday_name}")
                        break
        
        # Check for time of day
        for time_name, (start_hour, end_hour) in self.TIME_OF_DAY.items():
            if time_name in (query_lower if time_name.isascii() else query):
                time_of_day = (start_hour, end_hour)
                description_parts.append(time_name)
                break
        
        # If we found any temporal reference, create the range
        if day_offset is not None or time_of_day is not None:
            return self._create_time_range(
                day_offset=day_offset or 0,
                time_of_day=time_of_day,
                description=" ".join(description_parts),
            )
        
        return None
    
    def _get_weekday_offset(self, target_weekday: int, is_last: bool) -> int:
        """Calculate day offset to reach a specific weekday."""
        current_weekday = self.reference_time.weekday()
        
        # Days since target weekday
        days_back = (current_weekday - target_weekday) % 7
        
        if days_back == 0 and is_last:
            days_back = 7  # Last occurrence of same weekday
        elif is_last:
            days_back += 0  # Already in the past
        
        return -days_back
    
    def _create_time_range(
        self,
        day_offset: int,
        time_of_day: Optional[Tuple[int, int]],
        description: str,
    ) -> TimeRange:
        """Create a TimeRange from day offset and time of day."""
        target_date = self.reference_time.date() + timedelta(days=day_offset)
        
        if time_of_day:
            start_hour, end_hour = time_of_day
            if end_hour < start_hour:  # Night wraps around
                # For "night", use current day evening to next day morning
                start = datetime.combine(target_date, datetime.min.time().replace(hour=start_hour))
                end = datetime.combine(target_date + timedelta(days=1), datetime.min.time().replace(hour=end_hour))
            else:
                start = datetime.combine(target_date, datetime.min.time().replace(hour=start_hour))
                end = datetime.combine(target_date, datetime.min.time().replace(hour=end_hour))
        else:
            # Full day
            start = datetime.combine(target_date, datetime.min.time())
            end = datetime.combine(target_date, datetime.max.time())
        
        return TimeRange(start=start, end=end, description=description)
    
    def _create_hour_range(self, hours_offset: int, description: str) -> TimeRange:
        """Create a range around a specific hour offset."""
        target_time = self.reference_time + timedelta(hours=hours_offset)
        # Create a 1-hour window
        start = target_time - timedelta(minutes=30)
        end = target_time + timedelta(minutes=30)
        return TimeRange(start=start, end=end, description=description)
    
    def _create_minute_range(self, minutes_offset: int, description: str) -> TimeRange:
        """Create a range around a specific minute offset."""
        target_time = self.reference_time + timedelta(minutes=minutes_offset)
        # Create a 10-minute window
        start = target_time - timedelta(minutes=5)
        end = target_time + timedelta(minutes=5)
        return TimeRange(start=start, end=end, description=description)
    
    def _create_week_range(self, week_offset: int, description: str) -> TimeRange:
        """Create a range for a week."""
        # Get start of current week (Monday)
        current_weekday = self.reference_time.weekday()
        week_start = self.reference_time.date() - timedelta(days=current_weekday + (7 * -week_offset))
        week_end = week_start + timedelta(days=6)
        
        return TimeRange(
            start=datetime.combine(week_start, datetime.min.time()),
            end=datetime.combine(week_end, datetime.max.time()),
            description=description,
        )
    
    def _create_month_range(self, month_offset: int, description: str) -> TimeRange:
        """Create a range for a month."""
        # Simple approximation using 30-day months
        target_date = self.reference_time.date() + timedelta(days=30 * month_offset)
        month_start = target_date.replace(day=1)
        
        # Get end of month
        if month_start.month == 12:
            next_month = month_start.replace(year=month_start.year + 1, month=1)
        else:
            next_month = month_start.replace(month=month_start.month + 1)
        month_end = next_month - timedelta(days=1)
        
        return TimeRange(
            start=datetime.combine(month_start, datetime.min.time()),
            end=datetime.combine(month_end, datetime.max.time()),
            description=description,
        )


def _parse_chinese_number(s: str) -> int:
    """Parse a Chinese number string to integer."""
    if s.isdigit():
        return int(s)
    
    chinese_nums = {
        "一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
        "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
    }
    
    if s in chinese_nums:
        return chinese_nums[s]
    
    # Handle numbers like "十五" (15), "二十三" (23)
    if "十" in s:
        parts = s.split("十")
        tens = chinese_nums.get(parts[0], 1) if parts[0] else 1
        ones = chinese_nums.get(parts[1], 0) if len(parts) > 1 and parts[1] else 0
        return tens * 10 + ones
    
    return 1  # Default


def filter_by_time_range(
    memories: List,
    time_range: TimeRange,
) -> List:
    """Filter memories by time range.
    
    Args:
        memories: List of memory objects with created_at attribute
        time_range: TimeRange to filter by
        
    Returns:
        Filtered list of memories within the time range
    """
    return [m for m in memories if time_range.contains(m.created_at)]
