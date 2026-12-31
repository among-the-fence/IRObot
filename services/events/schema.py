"""Schema migrations for the events feature. Append only; never edit a shipped entry."""

SCOPE = "events"

MIGRATIONS = [
    """
    CREATE TABLE events (
        id               INTEGER PRIMARY KEY,
        guild_id         INTEGER NOT NULL,
        channel_id       INTEGER NOT NULL,
        title            TEXT NOT NULL,
        description      TEXT NOT NULL DEFAULT '',
        -- wall-clock start of the first occurrence in `timezone`, ISO 8601, no offset
        anchor_local     TEXT NOT NULL,
        timezone         TEXT NOT NULL,
        duration_minutes INTEGER NOT NULL,
        repeat_unit      TEXT NOT NULL DEFAULT 'none',   -- none | daily | weekly | monthly
        repeat_interval  INTEGER NOT NULL DEFAULT 1,
        created_by       INTEGER NOT NULL,
        created_at       INTEGER NOT NULL,
        active           INTEGER NOT NULL DEFAULT 1
    );

    CREATE TABLE event_options (
        id             INTEGER PRIMARY KEY,
        event_id       INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
        position       INTEGER NOT NULL,
        label          TEXT NOT NULL,
        emoji          TEXT,
        style          TEXT NOT NULL DEFAULT 'secondary',
        adds_to_thread INTEGER NOT NULL DEFAULT 0
    );

    CREATE TABLE event_reminders (
        event_id       INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
        minutes_before INTEGER NOT NULL,
        PRIMARY KEY (event_id, minutes_before)
    );

    CREATE TABLE occurrences (
        id          INTEGER PRIMARY KEY,
        event_id    INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
        idx         INTEGER NOT NULL,                  -- nth occurrence of the event, from 0
        start_ts    INTEGER NOT NULL,                  -- UTC epoch seconds
        end_ts      INTEGER NOT NULL,
        post_at     INTEGER NOT NULL,                  -- when the embed should be posted
        status      TEXT NOT NULL DEFAULT 'pending',   -- pending | posted | finished
        channel_id  INTEGER,
        message_id  INTEGER,
        thread_id   INTEGER,
        UNIQUE (event_id, idx)
    );
    CREATE INDEX occurrences_status ON occurrences(status);
    CREATE INDEX occurrences_message ON occurrences(message_id);

    CREATE TABLE rsvps (
        occurrence_id INTEGER NOT NULL REFERENCES occurrences(id) ON DELETE CASCADE,
        user_id       INTEGER NOT NULL,
        option_id     INTEGER NOT NULL REFERENCES event_options(id) ON DELETE CASCADE,
        updated_at    INTEGER NOT NULL,
        PRIMARY KEY (occurrence_id, user_id)
    );

    CREATE TABLE reminders_sent (
        occurrence_id  INTEGER NOT NULL REFERENCES occurrences(id) ON DELETE CASCADE,
        minutes_before INTEGER NOT NULL,
        PRIMARY KEY (occurrence_id, minutes_before)
    );
    """,
    """
    ALTER TABLE events ADD COLUMN post_lead_minutes INTEGER;   -- NULL = post when the last one ends
    ALTER TABLE occurrences ADD COLUMN title TEXT;             -- NULL = use the series title
    ALTER TABLE occurrences ADD COLUMN description TEXT;
    ALTER TABLE occurrences ADD COLUMN scheduled_ts INTEGER;   -- slot in the series, even if moved
    UPDATE occurrences SET scheduled_ts = start_ts;
    """,
    """
    ALTER TABLE events ADD COLUMN mentions TEXT NOT NULL DEFAULT '';  -- pinged when a post goes up
    """,
    """
    ALTER TABLE events ADD COLUMN remind_tentative INTEGER NOT NULL DEFAULT 0;
    """,
]
