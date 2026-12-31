import os
import tempfile
import unittest
from datetime import datetime

from services.events import recurrence, store
from util.db import Database

TZ = "America/Chicago"
# Wed 2026-12-09 20:00 Central (CST, UTC-6)
ANCHOR = datetime(2026, 12, 9, 20, 0)
ANCHOR_TS = 1796868000


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.db = Database(os.path.join(self.dir.name, "sub", "t.db"))

    def tearDown(self):
        self.dir.cleanup()

    def test_migrations_are_scoped_and_idempotent(self):
        self.assertEqual(self.db.migrate("a", ["CREATE TABLE a1 (x)", "CREATE TABLE a2 (x)"]), 2)
        self.assertEqual(self.db.migrate("a", ["CREATE TABLE a1 (x)", "CREATE TABLE a2 (x)"]), 2)
        self.assertEqual(self.db.migrate("b", ["CREATE TABLE b1 (x)"]), 1)
        # appending a migration only runs the new one
        self.assertEqual(
            self.db.migrate("a", ["CREATE TABLE a1 (x)", "CREATE TABLE a2 (x)", "CREATE TABLE a3 (x)"]), 3)

    def test_failed_migration_does_not_advance_version(self):
        with self.assertRaises(Exception):
            self.db.migrate("c", ["CREATE TABLE c1 (x)", "THIS IS NOT SQL"])
        self.assertEqual(self.db.migrate("c", ["CREATE TABLE c1 (x)", "CREATE TABLE c2 (x)"]), 2)

    def test_run_sync_rolls_back_on_error(self):
        self.db.migrate("t", ["CREATE TABLE t (x)"])

        def boom(conn):
            conn.execute("INSERT INTO t VALUES (1)")
            raise RuntimeError

        with self.assertRaises(RuntimeError):
            self.db.run_sync(boom)
        self.assertEqual(self.db.run_sync(lambda c: c.execute("SELECT COUNT(*) FROM t").fetchone()[0]), 0)


class RecurrenceTests(unittest.TestCase):
    def test_weekly_keeps_wall_clock_across_dst(self):
        # US clocks spring forward on 2027-03-14, between these two Wednesdays
        anchor = datetime(2027, 3, 10, 20, 0)  # Wednesday before
        before = recurrence.occurrence_start(anchor, TZ, "weekly", 1, 0)
        after = recurrence.occurrence_start(anchor, TZ, "weekly", 1, 1)
        self.assertEqual((before.hour, after.hour), (20, 20))
        self.assertEqual(after.timestamp() - before.timestamp(), 7 * 86400 - 3600)

    def test_monthly_clamps_to_month_end(self):
        anchor = datetime(2027, 1, 31, 18, 0)
        got = [recurrence.occurrence_start(anchor, TZ, "monthly", 1, i).date().isoformat() for i in range(3)]
        self.assertEqual(got, ["2027-01-31", "2027-02-28", "2027-03-31"])

    def test_interval(self):
        a = recurrence.occurrence_start(ANCHOR, TZ, "weekly", 2, 1)
        self.assertEqual(a.date().isoformat(), "2026-12-23")

    def test_one_off_has_only_index_zero(self):
        with self.assertRaises(ValueError):
            recurrence.occurrence_start(ANCHOR, TZ, "none", 1, 1)

    def test_next_index_skips_missed_occurrences(self):
        # bot was down for ~3 weeks after occurrence 0
        now = ANCHOR_TS + 21 * 86400 + 3600
        self.assertEqual(recurrence.next_index(ANCHOR, TZ, "weekly", 1, 0, 300, now), 3)

    def test_next_index_none_for_one_off(self):
        self.assertIsNone(recurrence.next_index(ANCHOR, TZ, "none", 1, 0, 300, ANCHOR_TS))

    def test_describe(self):
        self.assertEqual(recurrence.describe("weekly", 1, ANCHOR), "Repeats weekly on Wednesday")
        self.assertEqual(recurrence.describe("none", 1, ANCHOR), "One-time event")


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.db = Database(os.path.join(self.dir.name, "t.db"))
        store.migrate(self.db)

    def tearDown(self):
        self.dir.cleanup()

    def make(self, unit="weekly", now=ANCHOR_TS - 86400, **kw):
        return self.db.run_sync(
            lambda c: store.create_event(
                c, guild_id=1, channel_id=2, title="Game Night", description="gaming",
                anchor_local=ANCHOR, timezone=TZ, duration_minutes=300,
                repeat_unit=unit, repeat_interval=1, created_by=99, now_ts=now, **kw))

    def q(self, fn, *a, **k):
        return self.db.run_sync(fn, *a, **k)

    def test_create_makes_postable_occurrence(self):
        event_id, occ_id = self.make()
        occ = self.q(store.get_occurrence, occ_id)
        self.assertEqual((occ.start_ts, occ.end_ts), (ANCHOR_TS, ANCHOR_TS + 300 * 60))
        self.assertEqual([o.id for o in self.q(store.due_to_post, ANCHOR_TS)], [occ_id])
        self.assertEqual([o.label for o in self.q(store.list_options, event_id)],
                         ["Accepted", "Declined", "Tentative"])

    def test_rsvp_switch_toggle_and_thread_membership(self):
        event_id, occ_id = self.make()
        acc, dec, ten = [o.id for o in self.q(store.list_options, event_id)]
        self.assertEqual(self.q(store.set_rsvp, occ_id, 10, acc, 1000), (None, acc))
        self.assertEqual(self.q(store.set_rsvp, occ_id, 11, ten, 1001), (None, ten))
        self.assertEqual(self.q(store.set_rsvp, occ_id, 12, dec, 1002), (None, dec))
        self.assertEqual(self.q(store.thread_member_ids, occ_id), [10, 11])
        # switching accept -> decline drops them from the thread set
        self.assertEqual(self.q(store.set_rsvp, occ_id, 10, dec, 1003), (acc, dec))
        self.assertEqual(self.q(store.thread_member_ids, occ_id), [11])
        # clicking the same option again clears it
        self.assertEqual(self.q(store.set_rsvp, occ_id, 11, ten, 1004), (ten, None))
        self.assertEqual(self.q(store.thread_member_ids, occ_id), [])
        self.assertEqual(self.q(store.get_rsvps, occ_id), {dec: [12, 10]})

    def test_custom_options(self):
        event_id, _ = self.make(options=[("Playing", None, "success", True), ("Spectating", "👀", "secondary", False)])
        opts = self.q(store.list_options, event_id)
        self.assertEqual([(o.label, o.adds_to_thread) for o in opts], [("Playing", True), ("Spectating", False)])

    def test_lifecycle_recurring_queues_next(self):
        event_id, occ_id = self.make()
        self.q(store.mark_posted, occ_id, 2, 555)
        self.assertEqual(self.q(store.due_to_post, ANCHOR_TS), [])
        self.assertEqual(self.q(store.due_to_finish, ANCHOR_TS), [])
        end = ANCHOR_TS + 300 * 60
        self.assertEqual([o.id for o in self.q(store.due_to_finish, end)], [occ_id])
        new_id = self.q(store.finish_occurrence, occ_id, end)
        nxt = self.q(store.get_occurrence, new_id)
        self.assertEqual((nxt.idx, nxt.start_ts, nxt.status), (1, ANCHOR_TS + 7 * 86400, "pending"))
        self.assertEqual(self.q(store.get_occurrence, occ_id).status, "finished")
        self.assertEqual(self.q(store.current_occurrence, event_id).id, new_id)

    def test_lifecycle_one_off_deactivates(self):
        event_id, occ_id = self.make(unit="none")
        self.q(store.mark_posted, occ_id, 2, 555)
        self.assertIsNone(self.q(store.finish_occurrence, occ_id, ANCHOR_TS + 99999))
        self.assertFalse(self.q(store.get_event, event_id).active)
        self.assertEqual(self.q(store.list_active_events, 1), [])

    def test_reminders_fire_once_inside_window(self):
        event_id, occ_id = self.make()
        self.q(store.mark_posted, occ_id, 2, 555)
        self.q(store.set_reminder, event_id, 60, ANCHOR_TS - 7200)
        self.assertEqual(self.q(store.due_reminders, ANCHOR_TS - 3601), [])
        due = self.q(store.due_reminders, ANCHOR_TS - 3600)
        self.assertEqual([(o.id, mb) for o, mb in due], [(occ_id, 60)])
        self.q(store.mark_reminder_sent, occ_id, 60)
        self.assertEqual(self.q(store.due_reminders, ANCHOR_TS - 60), [])
        self.assertEqual(self.q(store.due_reminders, ANCHOR_TS + 1), [])

    def test_reschedule_moves_posted_one_off_and_resets_reminders(self):
        event_id, occ_id = self.make(unit="none")
        self.q(store.mark_posted, occ_id, 2, 555)
        self.q(store.mark_reminder_sent, occ_id, 60)
        new_anchor = datetime(2026, 12, 10, 19, 0)
        self.q(store.reschedule_series, event_id, duration_minutes=180, anchor_local=new_anchor,
               repeat_unit="none", repeat_interval=1)
        occ = self.q(store.get_occurrence, occ_id)
        self.assertEqual(occ.start_ts, ANCHOR_TS + 23 * 3600)
        self.assertEqual(occ.end_ts - occ.start_ts, 180 * 60)
        self.assertEqual(len(self.q(store.due_reminders, occ.start_ts - 900)), 1)

    def test_delete_cascades(self):
        event_id, occ_id = self.make()
        opt = self.q(store.list_options, event_id)[0].id
        self.q(store.set_rsvp, occ_id, 10, opt)
        self.q(store.delete_event, event_id)
        self.assertIsNone(self.q(store.get_occurrence, occ_id))
        self.assertEqual(self.q(store.get_rsvps, occ_id), {})

    def test_update_event_rejects_schedule_fields(self):
        event_id, _ = self.make()
        with self.assertRaises(ValueError):
            self.q(store.update_event, event_id, timezone="UTC")
        self.q(store.update_event, event_id, title="New")
        self.assertEqual(self.q(store.get_event, event_id).title, "New")


if __name__ == "__main__":
    unittest.main()
