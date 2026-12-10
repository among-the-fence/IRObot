import os
import tempfile
import unittest
from datetime import datetime

from services.events import embed, parse, store
from util.db import Database

TZ = "America/Chicago"
ANCHOR = datetime(2026, 12, 9, 20, 0)
ANCHOR_TS = 1796868000


class ParseTests(unittest.TestCase):
    def test_start_formats(self):
        want = datetime(2026, 12, 9, 20, 0)
        for text in ["2026-12-09 20:00", "2026-12-09 8:00 PM", "2026-12-09 8:00pm", "2026-12-09  8 pm",
                     "12/9/2026 20:00", "12/09/2026 8:00 PM"]:
            self.assertEqual(parse.parse_start(text), want, text)

    def test_start_rejects_garbage(self):
        for text in ["", "tomorrow", "2026-13-01 10:00", "20:00"]:
            with self.assertRaises(ValueError):
                parse.parse_start(text)

    def test_duration(self):
        self.assertEqual(parse.parse_duration("3"), 180)
        self.assertEqual(parse.parse_duration("1.5"), 90)
        self.assertEqual(parse.parse_duration("90m"), 90)
        self.assertEqual(parse.parse_duration("2 hours"), 120)
        for bad in ["", "abc", "0", "2m", "400"]:
            with self.assertRaises(ValueError, msg=bad):
                parse.parse_duration(bad)

    def test_timezone(self):
        self.assertEqual(parse.parse_timezone(" America/Chicago "), "America/Chicago")
        with self.assertRaises(ValueError):
            parse.parse_timezone("Mars/Olympus")
        with self.assertRaises(ValueError):
            parse.parse_timezone("")

    def test_options_default_and_custom(self):
        self.assertEqual(parse.parse_options(""), store.DEFAULT_OPTIONS)
        self.assertEqual(parse.parse_options(None), store.DEFAULT_OPTIONS)
        got = parse.parse_options("Playing, Spectating, ~Can't make it")
        self.assertEqual([(g[0], g[2], g[3]) for g in got],
                         [("Playing", "success", True), ("Spectating", "primary", True),
                          ("Can't make it", "danger", False)])

    def test_options_validation(self):
        for bad in ["a,b,c,d,e,f", "A, a", "~", "x" * 81]:
            with self.assertRaises(ValueError, msg=bad):
                parse.parse_options(bad)


class EmbedAndStateTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.db = Database(os.path.join(self.dir.name, "t.db"))
        store.migrate(self.db)
        _, self.occ_id = self.db.run_sync(
            lambda c: store.create_event(
                c, guild_id=1, channel_id=2, title="=[AtF]= Game Night", description="Get in, losers",
                anchor_local=ANCHOR, timezone=TZ, duration_minutes=300, repeat_unit="weekly",
                repeat_interval=1, created_by=99, now_ts=ANCHOR_TS - 100))

    def tearDown(self):
        self.dir.cleanup()

    def test_embed_matches_apollo_layout(self):
        state = self.db.run_sync(store.load_state, self.occ_id)
        acc = state.options[0].id
        self.db.run_sync(store.rsvp_click, self.occ_id, 10, acc, 1)  # raises nothing: not posted yet
        self.db.run_sync(store.mark_posted, self.occ_id, 2, 555)
        self.db.run_sync(store.rsvp_click, self.occ_id, 10, acc, 1)
        self.db.run_sync(store.rsvp_click, self.occ_id, 11, acc, 2)
        state = self.db.run_sync(store.load_state, self.occ_id)
        e = embed.build_embed(state.event, state.occ, state.options, state.rsvps, "MattyG")
        self.assertEqual(e.title, "=[AtF]= Game Night")
        self.assertEqual(e.description, "Get in, losers")
        self.assertEqual([f.name for f in e.fields],
                         ["Time", "✅ Accepted (2)", "❌ Declined (0)", "❓ Tentative (0)"])
        self.assertIn(f"<t:{ANCHOR_TS}:F>", e.fields[0].value)
        self.assertEqual(e.fields[1].value, "<@10>\n<@11>")
        self.assertEqual(e.fields[2].value, "–")
        self.assertEqual(e.footer.text, "Created by MattyG • Repeats weekly on Wednesday")

    def test_embed_truncates_huge_lists_under_field_limit(self):
        ids = list(range(10**17, 10**17 + 200))
        value = embed._names(ids)
        self.assertLessEqual(len(value), 1024)
        self.assertRegex(value, r"\+\d+ more$")

    def test_rsvp_click_refuses_unposted_finished_and_foreign_options(self):
        state = self.db.run_sync(store.load_state, self.occ_id)
        opt = state.options[0].id
        self.assertIsNone(self.db.run_sync(store.rsvp_click, self.occ_id, 10, opt))  # still pending
        self.db.run_sync(store.mark_posted, self.occ_id, 2, 555)
        self.assertIsNone(self.db.run_sync(store.rsvp_click, self.occ_id, 10, 99999))  # bad option
        res = self.db.run_sync(store.rsvp_click, self.occ_id, 10, opt)
        self.assertEqual((res.was_in_thread, res.now_in_thread), (False, True))
        self.db.run_sync(store.finish_occurrence, self.occ_id, ANCHOR_TS + 99999)
        self.assertIsNone(self.db.run_sync(store.rsvp_click, self.occ_id, 10, opt))  # finished

    def test_rsvp_click_reports_thread_transitions(self):
        self.db.run_sync(store.mark_posted, self.occ_id, 2, 555)
        acc, dec, ten = [o.id for o in self.db.run_sync(store.load_state, self.occ_id).options]
        r = self.db.run_sync(store.rsvp_click, self.occ_id, 10, acc)
        self.assertEqual((r.was_in_thread, r.now_in_thread), (False, True))
        r = self.db.run_sync(store.rsvp_click, self.occ_id, 10, ten)   # accepted -> tentative: stays in
        self.assertEqual((r.was_in_thread, r.now_in_thread), (True, True))
        r = self.db.run_sync(store.rsvp_click, self.occ_id, 10, dec)   # -> declined: leaves
        self.assertEqual((r.was_in_thread, r.now_in_thread), (True, False))
        r = self.db.run_sync(store.rsvp_click, self.occ_id, 10, dec)   # toggle off
        self.assertEqual((r.was_in_thread, r.now_in_thread), (False, False))

    def test_list_posted(self):
        self.assertEqual(self.db.run_sync(store.list_posted), [])
        self.db.run_sync(store.mark_posted, self.occ_id, 2, 555)
        self.assertEqual([o.message_id for o in self.db.run_sync(store.list_posted)], [555])


if __name__ == "__main__":
    unittest.main()
