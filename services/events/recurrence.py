"""Pure recurrence math. Occurrences keep the same local wall-clock time across DST changes."""
import calendar
from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

UNITS = ("none", "daily", "weekly", "monthly")


def _add_months(dt: datetime, months: int) -> datetime:
    total = dt.year * 12 + (dt.month - 1) + months
    year, month = divmod(total, 12)
    month += 1
    day = min(dt.day, calendar.monthrange(year, month)[1])  # Jan 31 + 1mo -> Feb 28/29
    return dt.replace(year=year, month=month, day=day)


def occurrence_start(anchor_local: datetime, tz: str, unit: str, interval: int, idx: int) -> datetime:
    """Aware start time of the idx-th occurrence (idx 0 is the anchor itself)."""
    if unit not in UNITS:
        raise ValueError(f"unknown repeat unit: {unit}")
    if idx > 0 and unit == "none":
        raise ValueError("one-off events have a single occurrence")
    if interval < 1:
        raise ValueError("repeat interval must be at least 1")
    if unit == "daily":
        local = anchor_local + timedelta(days=interval * idx)
    elif unit == "weekly":
        local = anchor_local + timedelta(weeks=interval * idx)
    elif unit == "monthly":
        local = _add_months(anchor_local, interval * idx)
    else:
        local = anchor_local
    return local.replace(tzinfo=ZoneInfo(tz))


def next_index(anchor_local: datetime, tz: str, unit: str, interval: int,
               last_idx: int, duration_minutes: int, now_ts: int) -> Optional[int]:
    """Index of the next occurrence that hasn't already ended, or None for one-offs.

    Skips occurrences that ended while the bot was down so it never posts stale events.
    """
    if unit == "none":
        return None
    idx = last_idx + 1
    while True:
        start = occurrence_start(anchor_local, tz, unit, interval, idx)
        if int(start.timestamp()) + duration_minutes * 60 > now_ts:
            return idx
        idx += 1


def describe(unit: str, interval: int, anchor_local: datetime) -> str:
    if unit == "none":
        return "One-time event"
    if unit == "daily":
        return "Repeats daily" if interval == 1 else f"Repeats every {interval} days"
    if unit == "weekly":
        day = anchor_local.strftime("%A")
        return f"Repeats weekly on {day}" if interval == 1 else f"Repeats every {interval} weeks on {day}"
    return "Repeats monthly" if interval == 1 else f"Repeats every {interval} months"
