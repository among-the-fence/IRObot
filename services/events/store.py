"""Persistence for events. Every function takes an open sqlite3 connection as its first
argument, so call them through ``Database.run`` / ``Database.run_sync``."""
import time
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Dict, List, Optional, Sequence, Tuple

from services.events import recurrence
from services.events.schema import MIGRATIONS, SCOPE

DEFAULT_OPTIONS = [
    # label, emoji, style, adds_to_thread
    ("Accepted", "✅", "success", True),
    ("Declined", "❌", "danger", False),
    ("Tentative", "❓", "primary", True),
]
DEFAULT_REMINDERS = [15]


def migrate(db) -> None:
    db.migrate(SCOPE, MIGRATIONS)


@dataclass
class Option:
    id: int
    label: str
    emoji: Optional[str]
    style: str
    adds_to_thread: bool


@dataclass
class Event:
    id: int
    guild_id: int
    channel_id: int
    title: str
    description: str
    anchor_local: datetime
    timezone: str
    duration_minutes: int
    repeat_unit: str
    repeat_interval: int
    created_by: int
    active: bool
    post_lead_minutes: Optional[int] = None
    mentions: str = ""  # space-separated <@user> / <@&role>
    remind_tentative: bool = False

    def mention_text(self) -> str:
        """The mentions as sent: the @everyone role only pings when written out."""
        return self.mentions.replace(f"<@&{self.guild_id}>", "@everyone")

    def repeat_text(self) -> str:
        return recurrence.describe(self.repeat_unit, self.repeat_interval, self.anchor_local)


@dataclass
class Occurrence:
    id: int
    event_id: int
    idx: int
    start_ts: int
    end_ts: int
    post_at: int
    status: str
    channel_id: Optional[int]
    message_id: Optional[int]
    thread_id: Optional[int]
    title: Optional[str]
    description: Optional[str]
    scheduled_ts: int


def _event(row) -> Event:
    return Event(
        id=row["id"], guild_id=row["guild_id"], channel_id=row["channel_id"],
        title=row["title"], description=row["description"],
        anchor_local=datetime.fromisoformat(row["anchor_local"]), timezone=row["timezone"],
        duration_minutes=row["duration_minutes"], repeat_unit=row["repeat_unit"],
        repeat_interval=row["repeat_interval"], created_by=row["created_by"],
        active=bool(row["active"]), post_lead_minutes=row["post_lead_minutes"],
        mentions=row["mentions"],
        remind_tentative=bool(row["remind_tentative"]),
    )


def _occurrence(row) -> Occurrence:
    return Occurrence(**{k: row[k] for k in Occurrence.__dataclass_fields__})


def _option(row) -> Option:
    return Option(row["id"], row["label"], row["emoji"], row["style"], bool(row["adds_to_thread"]))


# ---- events -----------------------------------------------------------------------------

def create_event(conn, *, guild_id: int, channel_id: int, title: str, description: str,
                 anchor_local: datetime, timezone: str, duration_minutes: int,
                 repeat_unit: str, repeat_interval: int, created_by: int,
                 options: Sequence[Tuple[str, Optional[str], str, bool]] = DEFAULT_OPTIONS,
                 reminders: Sequence[int] = DEFAULT_REMINDERS,
                 post_lead_minutes: Optional[int] = None, mentions: str = "",
                 now_ts: Optional[int] = None) -> Tuple[int, int]:
    """Create an event, its options and reminders, and its first (immediately postable)
    occurrence. Returns (event_id, occurrence_id)."""
    if not options:
        raise ValueError("an event needs at least one RSVP option")
    now_ts = int(time.time()) if now_ts is None else now_ts
    first = recurrence.occurrence_start(anchor_local, timezone, repeat_unit, repeat_interval, 0)
    cur = conn.execute(
        "INSERT INTO events (guild_id, channel_id, title, description, anchor_local, timezone,"
        " duration_minutes, repeat_unit, repeat_interval, created_by, created_at, post_lead_minutes, mentions)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (guild_id, channel_id, title, description, anchor_local.isoformat(), timezone,
         duration_minutes, repeat_unit, repeat_interval, created_by, now_ts,
         post_lead_minutes, mentions),
    )
    event_id = cur.lastrowid
    for pos, (label, emoji, style, adds) in enumerate(options):
        conn.execute(
            "INSERT INTO event_options (event_id, position, label, emoji, style, adds_to_thread)"
            " VALUES (?,?,?,?,?,?)", (event_id, pos, label, emoji, style, int(adds)))
    for minutes in reminders:
        conn.execute("INSERT OR IGNORE INTO event_reminders VALUES (?,?)", (event_id, minutes))
    start_ts = int(first.timestamp())
    occ_id = _insert_occurrence(conn, event_id, 0, start_ts, duration_minutes, now_ts)
    return event_id, occ_id


def _insert_occurrence(conn, event_id, idx, start_ts, duration_minutes, post_at) -> int:
    # past occurrences move to negative indexes, so a changed schedule can count from 0 again
    conn.execute("UPDATE occurrences SET idx=-id WHERE event_id=? AND status='finished'", (event_id,))
    return conn.execute(
        "INSERT INTO occurrences (event_id, idx, start_ts, end_ts, post_at, scheduled_ts)"
        " VALUES (?,?,?,?,?,?)",
        (event_id, idx, start_ts, start_ts + duration_minutes * 60, post_at, start_ts)).lastrowid


def _next_slot(event: Event, after_ts: int, now_ts: int) -> Optional[Tuple[int, int]]:
    """(index, start) of the first slot in the schedule that's later than after_ts and not over."""
    if event.repeat_unit == "none":
        return None
    idx = -1
    while True:
        idx = recurrence.next_index(event.anchor_local, event.timezone, event.repeat_unit,
                                    event.repeat_interval, idx, event.duration_minutes, now_ts)
        start_ts = int(recurrence.occurrence_start(
            event.anchor_local, event.timezone, event.repeat_unit, event.repeat_interval, idx).timestamp())
        if start_ts > after_ts:
            return idx, start_ts


def _post_at(start_ts: int, lead_minutes: Optional[int], now_ts: int) -> int:
    return now_ts if lead_minutes is None else max(now_ts, start_ts - lead_minutes * 60)


def get_event(conn, event_id: int) -> Optional[Event]:
    row = conn.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
    return _event(row) if row else None


def update_event(conn, event_id: int, **fields) -> None:
    """Edit title/description/channel_id/duration_minutes. Schedule edits go through
    ``reschedule_event`` because they must also move the pending occurrence."""
    allowed = {"title", "description", "channel_id", "duration_minutes"}
    bad = set(fields) - allowed
    if bad:
        raise ValueError(f"cannot update: {sorted(bad)}")
    if not fields:
        return
    sets = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(f"UPDATE events SET {sets} WHERE id = ?", (*fields.values(), event_id))


def next_start(conn, event_id: int, now_ts: Optional[int] = None) -> Optional[int]:
    """Start of the next event in the series that hasn't been posted yet."""
    now_ts = int(time.time()) if now_ts is None else now_ts
    live = current_occurrence(conn, event_id)
    if live and live.status == "pending":
        return live.start_ts
    slot = _next_slot(get_event(conn, event_id), live.scheduled_ts if live else now_ts, now_ts)
    return slot[1] if slot else None


def move_occurrence(conn, occ_id: int, start_ts: int, end_ts: int) -> None:
    """Change the time of one event, leaving the rest of its series alone."""
    occ = get_occurrence(conn, occ_id)
    conn.execute("UPDATE occurrences SET start_ts=?, end_ts=? WHERE id=?", (start_ts, end_ts, occ_id))
    if start_ts != occ.start_ts:  # don't ping again when the time didn't move
        conn.execute("DELETE FROM reminders_sent WHERE occurrence_id=?", (occ_id,))


def set_override(conn, occ_id: int, title: str, description: str) -> None:
    """Give one event its own title and description."""
    conn.execute("UPDATE occurrences SET title=?, description=? WHERE id=?", (title, description, occ_id))


def update_series_details(conn, event_id: int, title: str, description: str) -> None:
    """Retitle future events. The one already posted keeps what it had; a one-off just changes."""
    event = get_event(conn, event_id)
    live = current_occurrence(conn, event_id)
    if live and live.status == "posted":
        if event.repeat_unit == "none":
            conn.execute("UPDATE occurrences SET title=NULL, description=NULL WHERE id=?", (live.id,))
        else:
            conn.execute("UPDATE occurrences SET title=COALESCE(title, ?), description=COALESCE(description, ?)"
                         " WHERE id=?", (event.title, event.description, live.id))
    update_event(conn, event_id, title=title, description=description)


def reschedule_series(conn, event_id: int, *, anchor_local: datetime, repeat_unit: str,
                      repeat_interval: int, duration_minutes: int, now_ts: Optional[int] = None) -> None:
    """Set the schedule from the next event on. An already-posted event in a repeating series
    keeps its time; a one-off, or an event still waiting to be posted, moves."""
    now_ts = int(time.time()) if now_ts is None else now_ts
    was_one_off = get_event(conn, event_id).repeat_unit == "none"
    conn.execute(
        "UPDATE events SET anchor_local=?, repeat_unit=?, repeat_interval=?, duration_minutes=? WHERE id=?",
        (anchor_local.isoformat(), repeat_unit, repeat_interval, duration_minutes, event_id))
    event = get_event(conn, event_id)
    live = current_occurrence(conn, event_id)
    if not live or (live.status == "posted" and not was_one_off):
        return
    start_ts = int(recurrence.occurrence_start(
        anchor_local, event.timezone, repeat_unit, repeat_interval, 0).timestamp())
    move_occurrence(conn, live.id, start_ts, start_ts + duration_minutes * 60)
    conn.execute("UPDATE occurrences SET scheduled_ts=? WHERE id=?", (start_ts, live.id))
    if live.status == "pending":
        conn.execute("UPDATE occurrences SET post_at=? WHERE id=?",
                     (_post_at(start_ts, event.post_lead_minutes, now_ts), live.id))


def set_posting(conn, event_id: int, channel_id: int, lead_minutes: Optional[int],
                now_ts: Optional[int] = None) -> None:
    """Where future events post, and how long before they start."""
    now_ts = int(time.time()) if now_ts is None else now_ts
    conn.execute("UPDATE events SET channel_id=?, post_lead_minutes=? WHERE id=?",
                 (channel_id, lead_minutes, event_id))
    live = current_occurrence(conn, event_id)
    if live and live.status == "pending":
        conn.execute("UPDATE occurrences SET post_at=? WHERE id=?",
                     (_post_at(live.start_ts, lead_minutes, now_ts), live.id))


def set_mentions(conn, event_id: int, mentions: str) -> None:
    conn.execute("UPDATE events SET mentions=? WHERE id=?", (mentions, event_id))


def set_remind_tentative(conn, event_id: int, remind: bool) -> None:
    conn.execute("UPDATE events SET remind_tentative=? WHERE id=?", (int(remind), event_id))


def set_reminder(conn, event_id: int, minutes: int, now_ts: Optional[int] = None) -> None:
    """Replace the event's reminder (0 = none). If the new one is already due for the live
    occurrence it's marked sent, so changing a setting never pings people on the spot."""
    now_ts = int(time.time()) if now_ts is None else now_ts
    conn.execute("DELETE FROM event_reminders WHERE event_id = ?", (event_id,))
    if not minutes:
        return
    conn.execute("INSERT INTO event_reminders VALUES (?,?)", (event_id, minutes))
    live = current_occurrence(conn, event_id)
    if live and live.start_ts - minutes * 60 <= now_ts:
        mark_reminder_sent(conn, live.id, minutes)


def replace_options(conn, event_id: int, options: Sequence[Tuple[str, Optional[str], str, bool]]) -> None:
    """Change the RSVP buttons. Options that keep their label keep their id, emoji and
    responses; responses to removed options are dropped."""
    old = {o.label.lower(): o for o in list_options(conn, event_id)}
    for pos, (label, emoji, style, adds) in enumerate(options):
        kept = old.pop(label.lower(), None)
        if kept:
            conn.execute(
                "UPDATE event_options SET position=?, label=?, emoji=?, style=?, adds_to_thread=? WHERE id=?",
                (pos, label, kept.emoji or emoji, style, int(adds), kept.id))
        else:
            conn.execute(
                "INSERT INTO event_options (event_id, position, label, emoji, style, adds_to_thread)"
                " VALUES (?,?,?,?,?,?)", (event_id, pos, label, emoji, style, int(adds)))
    for gone in old.values():
        conn.execute("DELETE FROM event_options WHERE id = ?", (gone.id,))


def delete_event(conn, event_id: int) -> None:
    conn.execute("DELETE FROM events WHERE id = ?", (event_id,))


def list_options(conn, event_id: int) -> List[Option]:
    rows = conn.execute(
        "SELECT * FROM event_options WHERE event_id = ? ORDER BY position", (event_id,)).fetchall()
    return [_option(r) for r in rows]


def list_reminders(conn, event_id: int) -> List[int]:
    rows = conn.execute(
        "SELECT minutes_before FROM event_reminders WHERE event_id = ? ORDER BY minutes_before DESC",
        (event_id,)).fetchall()
    return [r[0] for r in rows]


def list_active_events(conn, guild_id: int) -> List[Event]:
    rows = conn.execute(
        "SELECT * FROM events WHERE guild_id = ? AND active = 1 ORDER BY id", (guild_id,)).fetchall()
    return [_event(r) for r in rows]


# ---- occurrences ------------------------------------------------------------------------

def get_occurrence(conn, occ_id: int) -> Optional[Occurrence]:
    row = conn.execute("SELECT * FROM occurrences WHERE id = ?", (occ_id,)).fetchone()
    return _occurrence(row) if row else None


def occurrence_for_message(conn, message_id: int) -> Optional[Occurrence]:
    row = conn.execute("SELECT * FROM occurrences WHERE message_id = ?", (message_id,)).fetchone()
    return _occurrence(row) if row else None


def current_occurrence(conn, event_id: int) -> Optional[Occurrence]:
    """The pending or posted occurrence for an event, if any."""
    row = conn.execute(
        "SELECT * FROM occurrences WHERE event_id = ? AND status != 'finished' ORDER BY idx DESC LIMIT 1",
        (event_id,)).fetchone()
    return _occurrence(row) if row else None


def due_to_post(conn, now_ts: int) -> List[Occurrence]:
    rows = conn.execute(
        "SELECT o.* FROM occurrences o JOIN events e ON e.id = o.event_id"
        " WHERE o.status = 'pending' AND o.post_at <= ? AND e.active = 1 ORDER BY o.post_at",
        (now_ts,)).fetchall()
    return [_occurrence(r) for r in rows]


def mark_posted(conn, occ_id: int, channel_id: int, message_id: int) -> None:
    conn.execute(
        "UPDATE occurrences SET status='posted', channel_id=?, message_id=? WHERE id=?",
        (channel_id, message_id, occ_id))


def set_thread(conn, occ_id: int, thread_id: int) -> None:
    conn.execute("UPDATE occurrences SET thread_id=? WHERE id=?", (thread_id, occ_id))


def due_to_finish(conn, now_ts: int) -> List[Occurrence]:
    rows = conn.execute(
        "SELECT * FROM occurrences WHERE status = 'posted' AND end_ts <= ? ORDER BY end_ts",
        (now_ts,)).fetchall()
    return [_occurrence(r) for r in rows]


def finish_occurrence(conn, occ_id: int, now_ts: Optional[int] = None) -> Optional[int]:
    """Mark an occurrence finished and, if the event repeats, queue the next one to post
    right away. Returns the new occurrence id, or None for one-offs / deleted events."""
    now_ts = int(time.time()) if now_ts is None else now_ts
    occ = get_occurrence(conn, occ_id)
    conn.execute("UPDATE occurrences SET status='finished' WHERE id=?", (occ_id,))
    event = get_event(conn, occ.event_id)
    if not event or not event.active:
        return None
    slot = _next_slot(event, occ.scheduled_ts, now_ts)
    if slot is None:
        conn.execute("UPDATE events SET active = 0 WHERE id = ?", (event.id,))
        return None
    idx, start_ts = slot
    return _insert_occurrence(conn, event.id, idx, start_ts, event.duration_minutes,
                              _post_at(start_ts, event.post_lead_minutes, now_ts))


# ---- rsvps ------------------------------------------------------------------------------

def set_rsvp(conn, occ_id: int, user_id: int, option_id: int,
             now_ts: Optional[int] = None) -> Tuple[Optional[int], Optional[int]]:
    """Record a click. Clicking your current option clears it. Returns (old, new) option ids,
    either of which may be None."""
    now_ts = int(time.time()) if now_ts is None else now_ts
    row = conn.execute("SELECT option_id FROM rsvps WHERE occurrence_id=? AND user_id=?",
                       (occ_id, user_id)).fetchone()
    old = row["option_id"] if row else None
    if old == option_id:
        conn.execute("DELETE FROM rsvps WHERE occurrence_id=? AND user_id=?", (occ_id, user_id))
        return old, None
    conn.execute(
        "INSERT INTO rsvps (occurrence_id, user_id, option_id, updated_at) VALUES (?,?,?,?)"
        " ON CONFLICT(occurrence_id, user_id) DO UPDATE SET option_id=excluded.option_id,"
        " updated_at=excluded.updated_at", (occ_id, user_id, option_id, now_ts))
    return old, option_id


def get_rsvps(conn, occ_id: int) -> Dict[int, List[int]]:
    """option_id -> user ids, in the order they responded."""
    rows = conn.execute(
        "SELECT option_id, user_id FROM rsvps WHERE occurrence_id=? ORDER BY updated_at, rowid",
        (occ_id,)).fetchall()
    out: Dict[int, List[int]] = {}
    for r in rows:
        out.setdefault(r["option_id"], []).append(r["user_id"])
    return out


def thread_member_ids(conn, occ_id: int) -> List[int]:
    """Users whose current RSVP is on an option flagged adds_to_thread."""
    rows = conn.execute(
        "SELECT r.user_id FROM rsvps r JOIN event_options o ON o.id = r.option_id"
        " WHERE r.occurrence_id=? AND o.adds_to_thread=1 ORDER BY r.updated_at, r.rowid",
        (occ_id,)).fetchall()
    return [r[0] for r in rows]


def reminder_member_ids(conn, occ_id: int) -> List[int]:
    """Who gets pinged: people attending (the green option, e.g. Accepted), plus maybes (the
    other joining options) if the event asks for that."""
    rows = conn.execute(
        "SELECT r.user_id FROM rsvps r JOIN event_options o ON o.id = r.option_id"
        " JOIN events e ON e.id = o.event_id"
        " WHERE r.occurrence_id=? AND (o.style='success' OR (e.remind_tentative AND o.style='primary'))"
        " ORDER BY r.updated_at, r.rowid",
        (occ_id,)).fetchall()
    return [r[0] for r in rows]


def option_adds_to_thread(conn, option_id: Optional[int]) -> bool:
    if option_id is None:
        return False
    row = conn.execute("SELECT adds_to_thread FROM event_options WHERE id=?", (option_id,)).fetchone()
    return bool(row and row[0])


# ---- reminders --------------------------------------------------------------------------

def due_reminders(conn, now_ts: int) -> List[Tuple[Occurrence, int]]:
    """(occurrence, minutes_before) pairs whose reminder window has opened, the event hasn't
    started, and which haven't been sent yet."""
    rows = conn.execute(
        "SELECT o.*, r.minutes_before AS mb FROM occurrences o"
        " JOIN event_reminders r ON r.event_id = o.event_id"
        " WHERE o.status = 'posted' AND o.start_ts > ? AND o.start_ts - r.minutes_before * 60 <= ?"
        " AND NOT EXISTS (SELECT 1 FROM reminders_sent s"
        "   WHERE s.occurrence_id = o.id AND s.minutes_before = r.minutes_before)"
        " ORDER BY o.start_ts", (now_ts, now_ts)).fetchall()
    return [(_occurrence(r), r["mb"]) for r in rows]


def mark_reminder_sent(conn, occ_id: int, minutes_before: int) -> None:
    conn.execute("INSERT OR IGNORE INTO reminders_sent VALUES (?,?)", (occ_id, minutes_before))


# ---- combined reads used by the Discord layer ------------------------------------------

@dataclass
class EventState:
    event: Event
    occ: Occurrence
    options: List[Option]
    rsvps: Dict[int, List[int]]


def load_state(conn, occ_id: int) -> Optional[EventState]:
    occ = get_occurrence(conn, occ_id)
    event = get_event(conn, occ.event_id) if occ else None
    if not event:
        return None
    event = replace(event, title=occ.title or event.title,
                    description=event.description if occ.description is None else occ.description)
    return EventState(event, occ, list_options(conn, event.id), get_rsvps(conn, occ_id))


def list_posted(conn) -> List[Occurrence]:
    rows = conn.execute(
        "SELECT * FROM occurrences WHERE status = 'posted' AND message_id IS NOT NULL").fetchall()
    return [_occurrence(r) for r in rows]


@dataclass
class RsvpResult:
    state: EventState
    was_in_thread: bool
    now_in_thread: bool


def rsvp_click(conn, occ_id: int, user_id: int, option_id: int,
               now_ts: Optional[int] = None) -> Optional[RsvpResult]:
    """Apply an RSVP click atomically. None if the occurrence is gone/over or the option
    doesn't belong to this event."""
    occ = get_occurrence(conn, occ_id)
    if not occ or occ.status != "posted":
        return None
    if option_id not in {o.id for o in list_options(conn, occ.event_id)}:
        return None
    old, new = set_rsvp(conn, occ_id, user_id, option_id, now_ts)
    return RsvpResult(load_state(conn, occ_id), option_adds_to_thread(conn, old),
                      option_adds_to_thread(conn, new))
