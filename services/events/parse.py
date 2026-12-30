"""Parsing and validation of the text users type into the event modals. Pure functions;
every failure is a ValueError whose message is safe to show the user."""
import re
from datetime import datetime
from typing import List, Optional, Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import dateparser

from services.events.store import DEFAULT_OPTIONS

MAX_OPTIONS = 5  # one button row; Edit/Delete take the second
MAX_LABEL = 80   # Discord's button label limit
MAX_DURATION_MINUTES = 14 * 24 * 60
DEFAULT_DURATION_MINUTES = 60  # used when End is left blank

_START_FORMATS = [
    "%Y-%m-%d %H:%M", "%Y-%m-%d %I:%M %p", "%Y-%m-%d %I:%M%p", "%Y-%m-%d %I %p", "%Y-%m-%d %I%p",
    "%m/%d/%Y %H:%M", "%m/%d/%Y %I:%M %p", "%m/%d/%Y %I:%M%p", "%m/%d/%Y %I %p", "%m/%d/%Y %I%p",
]
_DURATION = re.compile(r"^(\d+(?:\.\d+)?)\s*(h|hr|hrs|hour|hours|m|min|mins|minute|minutes)?$")


def parse_start(text: str) -> datetime:
    """Local wall-clock start, e.g. '2026-12-09 20:00' or '12/9/2026 8:00 PM'."""
    cleaned = re.sub(r"\s+", " ", (text or "").strip()).upper()
    for fmt in _START_FORMATS:
        try:
            return datetime.strptime(cleaned, fmt)
        except ValueError:
            continue
    raise ValueError("Couldn't read that start time. Use `YYYY-MM-DD HH:MM` (24h), "
                     "e.g. `2026-12-09 20:00` or `2026-12-09 8:00 PM`.")


def _natural(text: str, base_local: datetime) -> Optional[datetime]:
    """Natural-language date/time ('Friday 8pm', 'Dec 15 8pm') relative to a naive local base.
    Ambiguous dates resolve to the future and numeric dates are month-first."""
    return dateparser.parse(text, settings={
        "RELATIVE_BASE": base_local,
        "PREFER_DATES_FROM": "future",
        "DATE_ORDER": "MDY",
        "RETURN_AS_TIMEZONE_AWARE": False,
    })


def _local_now(tz: str, now: Optional[datetime]) -> datetime:
    return now or datetime.now(ZoneInfo(tz)).replace(tzinfo=None, second=0, microsecond=0)


def parse_when(text: str, tz: str, now: Optional[datetime] = None) -> datetime:
    """Start time as naive local wall-clock in ``tz``. Exact formats first, then natural language."""
    try:
        return parse_start(text)
    except ValueError:
        pass
    found = _natural((text or "").strip(), _local_now(tz, now)) if (text or "").strip() else None
    if not found:
        raise ValueError("Couldn't read that start time. Try `Friday 8pm`, `tomorrow 7:30pm`, "
                         "`Dec 15 8pm` or `2026-12-15 20:00`.")
    return found.replace(second=0, microsecond=0)


def parse_end(text: Optional[str], start_local: datetime) -> int:
    """Duration in minutes from an End field: blank (default), a length ('2 hours', '90m'),
    or a clock time / date ('10pm', 'Dec 16 11pm') measured from the start."""
    cleaned = (text or "").strip()
    if not cleaned:
        return DEFAULT_DURATION_MINUTES
    try:
        return parse_duration(cleaned)
    except ValueError:
        pass
    end = _natural(cleaned, start_local)
    if not end:
        raise ValueError("Couldn't read that end time. Try `10pm`, `2 hours` or `Dec 16 11pm`.")
    minutes = int(round((end.replace(second=0, microsecond=0) - start_local).total_seconds() / 60))
    if minutes < 5:
        raise ValueError("The end has to be at least 5 minutes after the start.")
    if minutes > MAX_DURATION_MINUTES:
        raise ValueError("The end has to be after the start and within 14 days of it.")
    return minutes


def parse_duration(text: str) -> int:
    """Minutes. A bare number means hours: '3', '1.5', '90m', '2h'."""
    match = _DURATION.match((text or "").strip().lower())
    if not match:
        raise ValueError("Couldn't read that duration. Try `3` (hours), `1.5`, `90m` or `2h`.")
    value = float(match.group(1))
    unit = match.group(2) or "h"
    minutes = int(round(value * (60 if unit.startswith("h") else 1)))
    if minutes < 5:
        raise ValueError("Duration must be at least 5 minutes.")
    if minutes > MAX_DURATION_MINUTES:
        raise ValueError("Duration can be at most 14 days.")
    return minutes


def parse_timezone(text: str) -> str:
    name = (text or "").strip()
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise ValueError(f"Unknown timezone `{name}`. Use an IANA name like `America/Chicago`.")
    return name


def parse_options(text: Optional[str]) -> List[Tuple[str, Optional[str], str, bool]]:
    """Comma-separated RSVP labels. A leading `~` means that option does NOT add people to
    the event thread. Blank means the default Accepted / Declined / Tentative set."""
    parts = [p.strip() for p in (text or "").split(",") if p.strip()]
    if not parts:
        return list(DEFAULT_OPTIONS)
    if len(parts) > MAX_OPTIONS:
        raise ValueError(f"At most {MAX_OPTIONS} RSVP options.")
    options, seen, first_joining = [], set(), True
    for part in parts:
        joins = not part.startswith("~")
        label = part.lstrip("~").strip()
        if not label:
            raise ValueError("RSVP options can't be empty.")
        if len(label) > MAX_LABEL:
            raise ValueError(f"RSVP option `{label[:20]}...` is longer than {MAX_LABEL} characters.")
        if label.lower() in seen:
            raise ValueError(f"Duplicate RSVP option `{label}`.")
        seen.add(label.lower())
        if not joins:
            style = "danger"
        elif first_joining:
            style, first_joining = "success", False
        else:
            style = "primary"
        options.append((label, None, style, joins))
    return options


def local_input(ts: int, tz: str) -> str:
    """Format an epoch for prefilling the start field of the edit modal."""
    return datetime.fromtimestamp(ts, ZoneInfo(tz)).strftime("%Y-%m-%d %H:%M")
