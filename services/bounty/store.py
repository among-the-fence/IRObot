"""Persistence for bounties, station notes and the channels they post to. Every function takes an
open sqlite3 connection as its first argument (see util.db.Database.run)."""
import time
from typing import Optional

SCOPE = "bounty"

# Append only; never edit a shipped entry.
MIGRATIONS = [
    """
    CREATE TABLE bounties (
        id           INTEGER PRIMARY KEY,
        guild_id     INTEGER NOT NULL,
        channel_id   INTEGER NOT NULL,
        message_id   INTEGER,
        priority     TEXT NOT NULL,                 -- high | med | low
        title        TEXT NOT NULL,
        details      TEXT NOT NULL DEFAULT '',
        requester_id INTEGER NOT NULL,
        for_id       INTEGER,
        claimer_id   INTEGER,
        closer_id    INTEGER,
        status       TEXT NOT NULL DEFAULT 'open',  -- open | claimed | done | cancelled
        created_at   INTEGER NOT NULL
    );

    CREATE TABLE notes (
        id          INTEGER PRIMARY KEY,
        guild_id    INTEGER NOT NULL,
        channel_id  INTEGER NOT NULL,
        message_id  INTEGER,
        headline    TEXT NOT NULL,
        body        TEXT NOT NULL,
        author_id   INTEGER NOT NULL,
        author_name TEXT NOT NULL,
        retired_by  TEXT,                           -- NULL while the note still applies
        created_at  INTEGER NOT NULL
    );

    CREATE TABLE board_channels (
        guild_id   INTEGER NOT NULL,
        kind       TEXT NOT NULL,                   -- bounty | note
        channel_id INTEGER NOT NULL,
        PRIMARY KEY (guild_id, kind)
    );
    """,
    """
    ALTER TABLE bounties ADD COLUMN resolution TEXT NOT NULL DEFAULT '';  -- closer's comment
    """,
]

_TABLES = {"bounty": "bounties", "note": "notes"}


def migrate(db) -> None:
    db.migrate(SCOPE, MIGRATIONS)


def set_channel(conn, guild_id: int, kind: str, channel_id: int) -> None:
    conn.execute(
        "INSERT INTO board_channels (guild_id, kind, channel_id) VALUES (?, ?, ?) "
        "ON CONFLICT(guild_id, kind) DO UPDATE SET channel_id = excluded.channel_id",
        (guild_id, kind, channel_id))


def get_channel(conn, guild_id: int, kind: str) -> Optional[int]:
    row = conn.execute("SELECT channel_id FROM board_channels WHERE guild_id = ? AND kind = ?",
                       (guild_id, kind)).fetchone()
    return row["channel_id"] if row else None


def create_bounty(conn, *, guild_id, channel_id, priority, title, details, requester_id, for_id=None) -> int:
    return conn.execute(
        "INSERT INTO bounties (guild_id, channel_id, priority, title, details, requester_id, for_id, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (guild_id, channel_id, priority, title, details, requester_id, for_id, int(time.time()))).lastrowid


def create_note(conn, *, guild_id, channel_id, headline, body, author_id, author_name) -> int:
    return conn.execute(
        "INSERT INTO notes (guild_id, channel_id, headline, body, author_id, author_name, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (guild_id, channel_id, headline, body, author_id, author_name, int(time.time()))).lastrowid


def get(conn, kind: str, item_id: int):
    return conn.execute(f"SELECT * FROM {_TABLES[kind]} WHERE id = ?", (item_id,)).fetchone()


def set_message(conn, kind: str, item_id: int, message_id: int) -> None:
    conn.execute(f"UPDATE {_TABLES[kind]} SET message_id = ? WHERE id = ?", (message_id, item_id))


def delete(conn, kind: str, item_id: int) -> None:
    conn.execute(f"DELETE FROM {_TABLES[kind]} WHERE id = ?", (item_id,))


def refusal_for(row, action: str, user_id: int, is_manager: bool = False) -> Optional[str]:
    """Why this user can't apply this action to the bounty as it stands, or None if they can."""
    if row is None:
        return "That bounty no longer exists."
    if row["status"] in ("done", "cancelled"):
        return "That bounty is already closed."
    involved = user_id in (row["claimer_id"], row["requester_id"])
    if action == "claim":
        return None if row["status"] == "open" else "Someone already picked that one up."
    if action == "release":
        if not involved and not is_manager:
            return "Only the person who picked it up or who asked for it can release it."
        return None if row["status"] == "claimed" else "Nobody has picked that one up."
    if action == "complete":
        return None if involved else (
            "Only the person who picked it up or who asked for it can complete it. Claim it first.")
    if action == "cancel":
        if user_id != row["requester_id"] and not is_manager:
            return "Only the person who asked for it can cancel it."
        return None
    raise ValueError(action)


def act(conn, bounty_id: int, action: str, user_id: int, is_manager: bool = False, resolution: str = ""):
    """Apply a button press. Returns (bounty, None), or (bounty, why it was refused). The write lock
    is taken before reading, so of two simultaneous presses only one can win."""
    conn.execute("BEGIN IMMEDIATE")
    row = get(conn, "bounty", bounty_id)
    refusal = refusal_for(row, action, user_id, is_manager)
    if refusal:
        return row, refusal
    if action == "claim":
        conn.execute("UPDATE bounties SET status = 'claimed', claimer_id = ? WHERE id = ?", (user_id, bounty_id))
    elif action == "release":
        conn.execute("UPDATE bounties SET status = 'open', claimer_id = NULL WHERE id = ?", (bounty_id,))
    else:
        conn.execute("UPDATE bounties SET status = ?, closer_id = ?, resolution = ? WHERE id = ?",
                     ("done" if action == "complete" else "cancelled", user_id, resolution, bounty_id))
    return get(conn, "bounty", bounty_id), None


def retire_note(conn, note_id: int, by_name: str):
    conn.execute("UPDATE notes SET retired_by = ? WHERE id = ? AND retired_by IS NULL", (by_name, note_id))
    return get(conn, "note", note_id)


def open_bounties(conn, guild_id: int):
    return conn.execute(
        "SELECT * FROM bounties WHERE guild_id = ? AND status IN ('open', 'claimed') AND message_id IS NOT NULL "
        "ORDER BY CASE priority WHEN 'high' THEN 0 WHEN 'med' THEN 1 ELSE 2 END, created_at, id",
        (guild_id,)).fetchall()


def live_cards(conn):
    """(kind, row) for every posted card that still has working buttons."""
    bounties = conn.execute(
        "SELECT * FROM bounties WHERE status IN ('open', 'claimed') AND message_id IS NOT NULL").fetchall()
    notes = conn.execute(
        "SELECT * FROM notes WHERE retired_by IS NULL AND message_id IS NOT NULL").fetchall()
    return [("bounty", r) for r in bounties] + [("note", r) for r in notes]
