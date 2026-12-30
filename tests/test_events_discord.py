import os
import tempfile
import unittest
from datetime import datetime
from unittest import mock

from services.events import embed, parse, setup, store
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


class NaturalLanguageTests(unittest.TestCase):
    NOW = datetime(2026, 12, 10, 15, 0)  # Thursday 3pm

    def when(self, text):
        return parse.parse_when(text, TZ, self.NOW)

    def test_when_natural_language(self):
        self.assertEqual(self.when("Friday 8pm"), datetime(2026, 12, 11, 20, 0))
        self.assertEqual(self.when("tomorrow 7:30pm"), datetime(2026, 12, 11, 19, 30))
        self.assertEqual(self.when("Dec 15 8pm"), datetime(2026, 12, 15, 20, 0))
        self.assertEqual(self.when("12/16 8pm"), datetime(2026, 12, 16, 20, 0))

    def test_when_exact_formats_still_win(self):
        self.assertEqual(self.when("2026-12-16 20:00"), datetime(2026, 12, 16, 20, 0))

    def test_when_rejects_garbage(self):
        for bad in ["", "   ", "gibberish"]:
            with self.assertRaises(ValueError, msg=bad):
                self.when(bad)

    def test_end_forms(self):
        start = datetime(2026, 12, 11, 20, 0)
        self.assertEqual(parse.parse_end("", start), 60)            # blank = default 1h
        self.assertEqual(parse.parse_end(None, start), 60)
        self.assertEqual(parse.parse_end("10pm", start), 120)
        self.assertEqual(parse.parse_end("1am", start), 300)        # rolls to next day
        self.assertEqual(parse.parse_end("2 hours", start), 120)
        self.assertEqual(parse.parse_end("90m", start), 90)
        self.assertEqual(parse.parse_end("Dec 12 11pm", start), 27 * 60)

    def test_end_rejects_bad_or_too_early(self):
        start = datetime(2026, 12, 11, 20, 0)
        for bad in ["nonsense", "8:02pm", "Dec 11 7pm"]:
            with self.assertRaises(ValueError, msg=bad):
                parse.parse_end(bad, start)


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


def make_pending(**kw):
    base = dict(guild_id=1, channel_id=2, creator_id=99, title="Game Night", description="gaming",
                start_local=ANCHOR, minutes=300, timezone=TZ)
    base.update(kw)
    return setup.PendingEvent(**base)


class SetupPanelTests(unittest.IsolatedAsyncioTestCase):
    def test_repeat_choices_use_start_weekday(self):
        labels = [c[0] for c in setup.repeat_choices(ANCHOR)]
        self.assertIn("Weekly on Wednesday", labels)
        self.assertIn("Every 2 weeks on Wednesday", labels)
        self.assertIn("Monthly on day 9", labels)

    def test_summary_reflects_choices(self):
        p = make_pending(repeat_unit="weekly", reminder_minutes=0,
                         options=parse.parse_options("Playing, ~No"))
        text = setup.summary(p)
        self.assertIn("Weekly on Wednesday", text)
        self.assertIn("No reminder", text)
        self.assertIn("Playing · ~No", text)
        self.assertIn(f"<t:{ANCHOR_TS}:F>", text)
        self.assertIn("runs 5h", text)

    def test_create_pending_event_persists_choices(self):
        with tempfile.TemporaryDirectory() as d:
            db = Database(os.path.join(d, "t.db"))
            store.migrate(db)
            p = make_pending(repeat_unit="weekly", repeat_interval=2, reminder_minutes=1440,
                             options=parse.parse_options("Playing, ~No"))
            occ_id = db.run_sync(setup.create_pending_event, p)
            state = db.run_sync(store.load_state, occ_id)
            self.assertEqual((state.event.repeat_unit, state.event.repeat_interval), ("weekly", 2))
            self.assertEqual([(o.label, o.adds_to_thread) for o in state.options],
                             [("Playing", True), ("No", False)])
            self.assertEqual(db.run_sync(store.list_reminders, state.event.id), [1440])
            self.assertEqual(state.occ.start_ts, ANCHOR_TS)

    async def test_panel_state_changes_and_dropdown_defaults(self):
        panel = setup.SetupPanel(service=None, pending=make_pending())
        panel.set_repeat("weekly:2")
        panel.set_reminder("15")
        panel._sync_defaults()
        self.assertEqual((panel.pending.repeat_unit, panel.pending.repeat_interval), ("weekly", 2))
        self.assertEqual([o.value for o in panel.repeat_select.options if o.default], ["weekly:2"])
        self.assertEqual([o.value for o in panel.reminder_select.options if o.default], ["15"])

    async def test_post_only_creates_once(self):
        service = mock.Mock()
        service.db.run = mock.AsyncMock(return_value=7)
        service.post_occurrence = mock.AsyncMock()
        pending = make_pending(start_local=datetime(2099, 1, 1, 20, 0))
        panel = setup.SetupPanel(service, pending)
        interaction = mock.Mock()
        interaction.response.defer = mock.AsyncMock()
        interaction.response.send_message = mock.AsyncMock()
        interaction.edit_original_response = mock.AsyncMock()
        await panel.post.callback(interaction)
        await panel.post.callback(interaction)  # double click
        service.post_occurrence.assert_awaited_once_with(7)
        interaction.response.send_message.assert_awaited_once()  # the "Already posted." reply

    async def test_post_refuses_event_that_is_already_over(self):
        service = mock.Mock()
        service.db.run = mock.AsyncMock()
        panel = setup.SetupPanel(service, make_pending(start_local=datetime(2020, 1, 1, 20, 0)))
        interaction = mock.Mock()
        interaction.response.send_message = mock.AsyncMock()
        await panel.post.callback(interaction)
        service.db.run.assert_not_awaited()
        self.assertFalse(panel.pending.posted)


if __name__ == "__main__":
    unittest.main()
