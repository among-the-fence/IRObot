"""Parsing and validation of the text users type into the event modals. Pure functions;
every failure is a ValueError whose message is safe to show the user."""
import re
from datetime import datetime, timedelta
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


_TIME = re.compile(
    r"(?<![\d/:.-])(?:"
    r"(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>[ap]\.?m\.?|[ap])(?![a-z])"  # 8pm, 8:30 p.m., 8p
    r"|(?P<ch>\d{1,2})(?P<cm>\d{2})\s*(?P<cap>[ap]m?)(?![a-z])"                # 830pm
    r"|(?P<h24>\d{1,2}):(?P<m24>\d{2})"                                         # 20:00, 8:30
    r"|(?P<word>noon|midnight)"
    r")(?![\d/:-])")
# A number with no am/pm only counts as a time after 'at' or a day word, so 'jan 5' stays a date
_BARE_HOUR = re.compile(
    r"(?P<lead>^|\bat |\b(?:today|tomorrow|(?:mon|tues|wednes|thurs|fri|satur|sun)day|mon|tue|wed|thu|fri|sat|sun) )"
    r"(?P<hour>\d{1,2})$")
_RANGE = re.compile(r"\d\s*(?:[ap]m?)?\s*(?:-|to )\s*\d{1,2}(?::\d{2})?\s*[ap]m?\b")


def _tidy(text: str) -> str:
    cleaned = (text or "").lower().replace("@", " at ").replace(",", " ")
    cleaned = re.sub(r"\b(?:tmrw|tmr|tomorow|tommorow|tommorrow)\b", "tomorrow", cleaned)
    cleaned = re.sub(r"\btonite\b", "tonight", cleaned)
    return " ".join(cleaned.split())


def _clock(hour: int, minute: int, meridiem: Optional[str]) -> Tuple[int, int]:
    """24h (hour, minute). Without am/pm, 1-11 means evening: these are mostly game nights."""
    if minute > 59 or hour > 23 or (meridiem and not 1 <= hour <= 12):
        raise ValueError(f"`{hour}:{minute:02d}` isn't a valid time.")
    if meridiem:
        hour = hour % 12 + (12 if meridiem.startswith("p") else 0)
    elif 1 <= hour <= 11:
        hour += 12
    return hour, minute


def _split_time(text: str) -> Tuple[Optional[Tuple[int, int]], str]:
    """Pull the clock time out of tidied text; returns ((hour, minute) or None, what's left)."""
    match = _TIME.search(text)
    if match:
        g = match.groupdict()
        if g["word"]:
            found = (12, 0) if g["word"] == "noon" else (0, 0)
        elif g["ap"]:
            found = _clock(int(g["h"]), int(g["m"] or 0), g["ap"])
        elif g["cap"]:
            found = _clock(int(g["ch"]), int(g["cm"]), g["cap"])
        else:
            # a leading zero ('08:30') means the person is writing 24h time
            hour = int(g["h24"])
            found = (hour, int(g["m24"])) if g["h24"].startswith("0") else _clock(hour, int(g["m24"]), None)
        return found, f"{text[:match.start()]} {text[match.end():]}"
    bare = _BARE_HOUR.search(text)
    if bare:
        return _clock(int(bare["hour"]), 0, None), text[:bare.start("hour")]
    return None, text


_DAY = r"(?:(?:mon|tues|wednes|thurs|fri|satur|sun)day|mon|tue|wed|thu|fri|sat|sun)"
_REPEATING = re.compile(rf"\b(?:(?P<every>every(?: other)?|weekly(?: on)?) (?P<day>{_DAY})s?|(?P<plural>{_DAY})s)\b")


def _drop_repeat_words(text: str) -> str:
    """'every wednesday' / 'wednesdays' -> 'wednesday', so the rest parses as a normal date."""
    return _REPEATING.sub(lambda m: m["day"] or m["plural"], text)


def repeat_hint(text: str) -> Tuple[str, int]:
    """(unit, interval) the start text implies, to preselect the Repeat dropdown."""
    match = _REPEATING.search(_tidy(text))
    if not match:
        return "none", 1
    return "weekly", 2 if match["every"] == "every other" else 1


def parse_when(text: str, tz: str, now: Optional[datetime] = None) -> datetime:
    """Start time as naive local wall-clock in ``tz``. Exact formats first, then natural language."""
    try:
        return parse_start(text)
    except ValueError:
        pass
    error = ValueError("Couldn't read that start time. Try `Friday 8pm`, `tomorrow 7:30pm`, "
                       "`Dec 15 8pm` or `2026-12-15 20:00`.")
    cleaned = _drop_repeat_words(_tidy(text))
    if not cleaned:
        raise error
    now = _local_now(tz, now)
    if cleaned.startswith("in "):  # 'in 2 hours'
        found = _natural(cleaned, now)
        if not found:
            raise error
        return found.replace(second=0, microsecond=0)
    if re.search(r"\b(?:[ecmp][sd]?t|utc|gmt)\b", cleaned):
        raise ValueError(f"Leave off the timezone. Times here are {tz}.")
    if _RANGE.search(cleaned):
        raise ValueError("Put just the start time here, and the end time in **End**.")

    clock, rest = _split_time(cleaned)
    evening = re.search(r"\b(?:tonight|night|evening)\b", rest)
    rest = re.sub(r"\btonight\b", "today", rest)
    rest = re.sub(r"\b(?:at|on|next|this|night|evening)\b", " ", rest)
    rest = " ".join(rest.split())
    if not clock:
        if not evening:
            raise ValueError("Add a time, e.g. `Friday 8pm`.")
        clock = (20, 0)

    midnight = now.replace(hour=0, minute=0)
    weekday = now.strftime("%A").lower()
    if not rest or rest in (weekday, weekday[:3]):  # just a time, or today's weekday
        found = now.replace(hour=clock[0], minute=clock[1])
        if found <= now:
            found += timedelta(days=7 if rest else 1)
        return found
    day = _natural(rest, midnight)
    if not day:
        raise error
    return day.replace(hour=clock[0], minute=clock[1], second=0, microsecond=0)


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
    cleaned = re.sub(r"^(?:(?:ends?|until|till|til|to|at)\b\s*|-\s*)+", "", _tidy(cleaned))
    bare = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?", cleaned)
    if bare and int(bare[1]) <= 12:  # 'til 11': the next 11 o'clock after the start
        first = start_local.replace(hour=int(bare[1]) % 12, minute=0) + timedelta(minutes=int(bare[2] or 0))
        end = next(t for t in (first + timedelta(hours=12 * i) for i in range(3)) if t > start_local)
    else:
        end = _natural(cleaned, start_local)
    if not end:
        raise ValueError("Couldn't read that end time. Try `10pm`, `2 hours` or `Dec 16 11pm`.")
    minutes = int(round((end.replace(second=0, microsecond=0) - start_local).total_seconds() / 60))
    if minutes < 5:
        raise ValueError("The end has to be at least 5 minutes after the start.")
    if minutes > MAX_DURATION_MINUTES:
        raise ValueError("The end has to be after the start and within 14 days of it.")
    return minutes


def format_lead(minutes: Optional[int]) -> str:
    if minutes is None:
        return ""
    days, rest = divmod(minutes, 1440)
    hours, mins = divmod(rest, 60)
    parts = [(days, "day"), (hours, "hour"), (mins, "minute")]
    return " ".join(f"{n} {word}{'s' if n != 1 else ''}" for n, word in parts if n)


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
