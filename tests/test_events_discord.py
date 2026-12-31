import os
import tempfile
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo
from unittest import mock

import discord

from services.events import cards, edit, embed, parse, setup, store, views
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

    def test_when_casual_forms(self):
        friday_8pm = datetime(2026, 12, 11, 20, 0)
        for text in ["fri 8p", "friday at 8", "8pm friday", "Friday @ 8", "next friday 8pm"]:
            self.assertEqual(self.when(text), friday_8pm, msg=text)
        today_830pm = datetime(2026, 12, 10, 20, 30)
        for text in ["8:30", "830pm", "tonight at 8:30", "today 8:30 p.m."]:
            self.assertEqual(self.when(text), today_830pm, msg=text)
        self.assertEqual(self.when("tmrw 8"), datetime(2026, 12, 11, 20, 0))
        self.assertEqual(self.when("thursday 8pm"), datetime(2026, 12, 10, 20, 0))  # today, still ahead
        self.assertEqual(self.when("thursday 1pm"), datetime(2026, 12, 17, 13, 0))  # today, already past
        self.assertEqual(self.when("2pm"), datetime(2026, 12, 11, 14, 0))

    def test_when_asks_rather_than_guesses(self):
        for bad in ["friday", "tomorrow", "friday 8-11pm", "8pm est", "13pm"]:
            with self.assertRaises(ValueError, msg=bad):
                self.when(bad)

    def test_repeating_day_wording(self):
        friday_8pm = datetime(2026, 12, 11, 20, 0)
        cases = {"Fridays at 8pm": ("weekly", 1), "every friday 8pm": ("weekly", 1),
                 "every other Friday 8pm": ("weekly", 2), "Friday 8pm": ("none", 1)}
        for text, repeat in cases.items():
            self.assertEqual(self.when(text), friday_8pm, msg=text)
            self.assertEqual(parse.repeat_hint(text), repeat, msg=text)

    def test_end_until_clock_time(self):
        start = datetime(2026, 12, 11, 20, 0)
        for text in ["til 11", "until 11pm", "to 11", "-11pm"]:
            self.assertEqual(parse.parse_end(text, start), 180, msg=text)
        self.assertEqual(parse.parse_end("til 1", start), 300)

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


class RsvpButtonTests(unittest.IsolatedAsyncioTestCase):
    async def test_emoji_options_have_no_label(self):
        button = views.RsvpButton(None, 1, mock.Mock(id=2, label="Accepted", emoji="✅", style="success"))
        self.assertIsNone(button.label)

    async def test_custom_options_keep_their_label(self):
        button = views.RsvpButton(None, 1, mock.Mock(id=2, label="Playing", emoji=None, style="success"))
        self.assertEqual(button.label, "Playing")


class EditPanelTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.db = Database(os.path.join(self.dir.name, "t.db"))
        store.migrate(self.db)
        self.start = datetime(2099, 1, 7, 20, 0)
        self.event_id, self.occ_id = self.db.run_sync(
            store.create_event, guild_id=1, channel_id=2, title="Game Night", description="",
            anchor_local=self.start, timezone=TZ, duration_minutes=300, repeat_unit="weekly",
            repeat_interval=1, created_by=99)

    def options(self):
        return {o.label: o for o in self.db.run_sync(store.list_options, self.event_id)}

    def test_replacing_options_keeps_responses_to_kept_labels(self):
        accepted = self.options()["Accepted"]
        self.db.run_sync(store.set_rsvp, self.occ_id, 7, accepted.id)
        self.db.run_sync(store.replace_options, self.event_id, parse.parse_options("Accepted, Late"))
        self.assertEqual(list(self.options()), ["Accepted", "Late"])
        self.assertEqual(self.options()["Accepted"].emoji, "✅")
        self.assertEqual(self.db.run_sync(store.get_rsvps, self.occ_id), {accepted.id: [7]})

    def test_only_attendees_are_reminded(self):
        options = self.options()
        self.db.run_sync(store.set_rsvp, self.occ_id, 7, options["Accepted"].id)
        self.db.run_sync(store.set_rsvp, self.occ_id, 8, options["Tentative"].id)
        self.assertEqual(self.db.run_sync(store.reminder_member_ids, self.occ_id), [7])
        self.db.run_sync(store.set_remind_tentative, self.event_id, True)
        self.assertEqual(self.db.run_sync(store.reminder_member_ids, self.occ_id), [7, 8])

    def test_reminder_that_is_already_due_does_not_fire(self):
        self.db.run_sync(store.mark_posted, self.occ_id, 2, 3)
        start_ts = self.db.run_sync(store.get_occurrence, self.occ_id).start_ts
        self.db.run_sync(store.set_reminder, self.event_id, 60, start_ts - 600)
        self.assertEqual(self.db.run_sync(store.due_reminders, start_ts - 500), [])

    def second_week(self):
        """Run the first event to completion; returns the next occurrence, posted."""
        first = self.db.run_sync(store.get_occurrence, self.occ_id)
        self.db.run_sync(store.mark_posted, self.occ_id, 2, 3)
        next_id = self.db.run_sync(store.finish_occurrence, self.occ_id, first.end_ts)
        self.db.run_sync(store.mark_posted, next_id, 2, 4)
        return self.db.run_sync(store.get_occurrence, next_id)

    def following(self, occ):
        next_id = self.db.run_sync(store.finish_occurrence, occ.id, occ.end_ts)
        return self.db.run_sync(store.get_occurrence, next_id)

    def test_moving_one_event_leaves_the_series_alone(self):
        for days in (-1, 1):
            with self.subTest(days=days):
                self.setUp()
                occ = self.second_week()
                shift = days * 86400
                self.db.run_sync(store.move_occurrence, occ.id, occ.start_ts + shift, occ.end_ts + shift)
                moved = self.db.run_sync(store.get_occurrence, occ.id)
                self.assertEqual(self.following(moved).start_ts, occ.start_ts + 7 * 86400)

    def test_series_edit_leaves_the_posted_event_alone(self):
        occ = self.second_week()
        self.db.run_sync(store.update_series_details, self.event_id, "New name", "")
        self.db.run_sync(store.reschedule_series, self.event_id, anchor_local=datetime(2099, 1, 22, 19, 0),
                         repeat_unit="weekly", repeat_interval=1, duration_minutes=60)
        state = self.db.run_sync(store.load_state, occ.id)
        self.assertEqual((state.event.title, state.occ.start_ts), ("Game Night", occ.start_ts))
        following = self.following(occ)
        self.assertEqual(self.db.run_sync(store.load_state, following.id).event.title, "New name")
        self.assertEqual(following.end_ts - following.start_ts, 3600)
        self.assertEqual(datetime.fromtimestamp(following.start_ts, ZoneInfo(TZ)).day, 22)

    def test_one_event_can_have_its_own_title(self):
        self.db.run_sync(store.set_override, self.occ_id, "Special", "")
        self.assertEqual(self.db.run_sync(store.load_state, self.occ_id).event.title, "Special")
        self.assertEqual(self.db.run_sync(store.get_event, self.event_id).title, "Game Night")

    def test_next_event_posts_ahead_of_time(self):
        self.db.run_sync(store.set_posting, self.event_id, 2, 34 * 60)
        first = self.db.run_sync(store.get_occurrence, self.occ_id)
        following = self.following(first)
        self.assertEqual(following.start_ts - following.post_at, 34 * 3600)
        self.assertEqual(parse.format_lead(34 * 60), "1 day 10 hours")


class EditCardTests(unittest.IsolatedAsyncioTestCase):
    async def test_every_scope_renders_as_a_card(self):
        with tempfile.TemporaryDirectory() as d:
            db = Database(os.path.join(d, "t.db"))
            store.migrate(db)
            event_id, _ = db.run_sync(
                store.create_event, guild_id=1, channel_id=2, title="Game Night", description="",
                anchor_local=datetime(2099, 1, 7, 20, 0), timezone=TZ, duration_minutes=300,
                repeat_unit="weekly", repeat_interval=1, created_by=99)
            data = db.run_sync(edit.load_panel, event_id)
        for scope, edit_buttons in (("event", 2), ("series", 6), ("oneoff", 5)):
            view = edit.EditPanel(None, data, scope)
            self.assertTrue(view.is_components_v2())
            self.assertEqual(str(view.to_components()).count("'label': 'Edit'"), edit_buttons, scope)


class SetupPanelTests(unittest.IsolatedAsyncioTestCase):
    def test_repeat_choices_use_start_weekday(self):
        labels = [c[0] for c in setup.repeat_choices(ANCHOR)]
        self.assertIn("Weekly on Wednesday", labels)
        self.assertIn("Every 2 weeks on Wednesday", labels)
        self.assertIn("Monthly on day 9", labels)

    def test_card_reflects_choices(self):
        p = make_pending(repeat_unit="weekly", reminder_minutes=0,
                         options=parse.parse_options("Playing, ~No"))
        text = "\n".join(block[0] for block in setup.setup_blocks(p) if block)
        for expected in ("Game Night", "Repeats weekly on Wednesday", "No reminder", "Playing", "No",
                         f"<t:{ANCHOR_TS}:F>", "1 day 10 hours before"):
            self.assertIn(expected, text)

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

    async def test_panel_forms_change_the_pending_event(self):
        panel = setup.SetupPanel(service=None, pending=make_pending(start_local=datetime(2099, 1, 7, 20, 0)))
        self.assertTrue(panel.is_components_v2())
        self.assertEqual(str(panel.to_components()).count("'label': 'Edit'"), 6)
        interaction = mock.Mock()
        interaction.response.edit_message = mock.AsyncMock()
        interaction.response.send_modal = mock.AsyncMock()
        for block in setup.setup_blocks(panel.pending):
            if block:
                await panel._opens(block[1])(interaction)  # every Edit button builds its form
        await panel.save_time(interaction, datetime(2099, 1, 8, 19, 0), 0, 60, "weekly", 2)
        await panel.save_options(interaction, parse.parse_options("Accepted, ~Declined, Late"))
        p = panel.pending
        self.assertEqual((p.minutes, p.repeat_unit, p.repeat_interval), (60, "weekly", 2))
        self.assertEqual([emoji for _l, emoji, _s, _j in p.options], ["✅", "❌", None])

    async def test_mentions_need_permission_for_protected_roles(self):
        panel = setup.SetupPanel(service=None, pending=make_pending())
        modal = cards.MentionsModal(panel)
        everyone = mock.Mock(spec=discord.Role, id=1, mentionable=False)
        everyone.name = "@everyone"
        interaction = mock.Mock(guild_id=1)
        interaction.response.send_message = mock.AsyncMock()
        interaction.response.edit_message = mock.AsyncMock()
        with mock.patch.object(type(modal.mentions_in), "values", new_callable=mock.PropertyMock,
                               return_value=[everyone]):
            interaction.user.guild_permissions.mention_everyone = False
            await modal.callback(interaction)
            self.assertEqual(panel.pending.mentions, "")
            interaction.user.guild_permissions.mention_everyone = True
            await modal.callback(interaction)
        self.assertEqual(panel.data.series.mention_text(), "@everyone")

    def test_mentions_are_saved_with_the_event(self):
        with tempfile.TemporaryDirectory() as d:
            db = Database(os.path.join(d, "t.db"))
            store.migrate(db)
            occ_id = db.run_sync(setup.create_pending_event, make_pending(mentions="<@&5> <@6>"))
            self.assertEqual(db.run_sync(store.load_state, occ_id).event.mentions, "<@&5> <@6>")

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
        await panel.post_button.callback(interaction)
        await panel.post_button.callback(interaction)  # double click
        service.post_occurrence.assert_awaited_once_with(7)
        interaction.response.send_message.assert_awaited_once()  # the "Already posted." reply

    async def test_post_refuses_event_that_is_already_over(self):
        service = mock.Mock()
        service.db.run = mock.AsyncMock()
        panel = setup.SetupPanel(service, make_pending(start_local=datetime(2020, 1, 1, 20, 0)))
        interaction = mock.Mock()
        interaction.response.send_message = mock.AsyncMock()
        await panel.post_button.callback(interaction)
        service.db.run.assert_not_awaited()
        self.assertFalse(panel.pending.posted)


if __name__ == "__main__":
    unittest.main()
