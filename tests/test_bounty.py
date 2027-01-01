import asyncio
import os
import tempfile
import unittest
from unittest import mock

import discord

from services.bounty import cards, store
from services.bounty.cog import BountyCog, CloseModal, TextModal
from util.db import Database

REQUESTER, CLAIMER, OTHER = 1, 2, 3


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.db = Database(os.path.join(self.dir.name, "t.db"))
        store.migrate(self.db)

    def tearDown(self):
        self.dir.cleanup()

    def bounty(self, priority="med", title="Sunshades", posted=True):
        item = self.db.run_sync(store.create_bounty, guild_id=9, channel_id=8, priority=priority, title=title,
                                details="", requester_id=REQUESTER)
        if posted:
            self.db.run_sync(store.set_message, "bounty", item, 100 + item)
        return item

    def act(self, item, action, user, manager=False):
        return self.db.run_sync(store.act, item, action, user, manager)


class StoreTests(Base):
    def test_only_first_claim_wins(self):
        item = self.bounty()
        self.assertIsNone(self.act(item, "claim", CLAIMER)[1])
        row, refusal = self.act(item, "claim", OTHER)
        self.assertTrue(refusal)
        self.assertEqual(row["claimer_id"], CLAIMER)

    def test_permissions(self):
        item = self.bounty()
        self.act(item, "claim", CLAIMER)
        for action in ("release", "complete", "cancel"):
            self.assertTrue(self.act(item, action, OTHER)[1], action)
        self.assertTrue(self.act(item, "cancel", CLAIMER)[1])
        self.assertEqual(self.act(item, "release", CLAIMER)[0]["status"], "open")

    def test_complete_then_closed(self):
        item = self.bounty()
        self.act(item, "claim", CLAIMER)
        row, refusal = self.act(item, "complete", CLAIMER)
        self.assertIsNone(refusal)
        self.assertEqual((row["status"], row["closer_id"]), ("done", CLAIMER))
        self.assertTrue(self.act(item, "claim", OTHER)[1])
        self.assertTrue(self.act(item, "cancel", REQUESTER)[1])

    def test_manager_can_cancel(self):
        self.assertEqual(self.act(self.bounty(), "cancel", OTHER, True)[0]["status"], "cancelled")

    def test_list_order_and_unposted_hidden(self):
        low, high, med = self.bounty("low"), self.bounty("high"), self.bounty("med")
        self.bounty("high", posted=False)
        self.assertEqual([r["id"] for r in self.db.run_sync(store.open_bounties, 9)], [high, med, low])

    def test_long_list_fits_an_embed(self):
        for _ in range(80):
            self.bounty(title="x" * 100)
        embed = cards.list_embed(self.db.run_sync(store.open_bounties, 9))
        self.assertLessEqual(len(embed.description), 4096)
        self.assertIn("more", embed.description)

    def test_note_retires_once(self):
        note = self.db.run_sync(store.create_note, guild_id=9, channel_id=8, headline="Water", body="Use bottles",
                                author_id=1, author_name="Bill")
        self.db.run_sync(store.retire_note, note, "Ben")
        row = self.db.run_sync(store.retire_note, note, "Someone")
        self.assertEqual(row["retired_by"], "Ben")
        self.assertIn("marked by Ben", cards.note_embed(row).footer.text)

    def test_channel_setting_replaces(self):
        self.db.run_sync(store.set_channel, 9, "note", 1)
        self.db.run_sync(store.set_channel, 9, "note", 2)
        self.assertEqual(self.db.run_sync(store.get_channel, 9, "note"), 2)
        self.assertIsNone(self.db.run_sync(store.get_channel, 9, "bounty"))


class DiscordTests(Base):
    def interaction(self, user=REQUESTER):
        i = mock.MagicMock()
        i.guild_id, i.channel_id = 9, 8
        i.user.id, i.user.display_name = user, "Bill"
        i.user.guild_permissions.manage_guild = False
        i.response.defer = mock.AsyncMock()
        i.response.edit_message = mock.AsyncMock()
        i.response.send_message = mock.AsyncMock()
        i.response.send_modal = mock.AsyncMock()
        i.followup.send = mock.AsyncMock()
        i.message.reply = mock.AsyncMock()
        i.message.create_thread = mock.AsyncMock()
        return i

    def cog(self, send):
        bot = mock.MagicMock()
        channel = bot.get_channel.return_value
        channel.id, channel.send = 8, send
        return BountyCog(bot, self.db), bot

    def test_publish_claim_complete_and_restart(self):
        async def run():
            send = mock.AsyncMock(return_value=mock.MagicMock(id=555, jump_url="u"))
            cog, bot = self.cog(send)
            await cog._publish(self.interaction(), "bounty", store.create_bounty,
                               dict(priority="high", title="T", details="", requester_id=REQUESTER, for_id=None), "T")
            view = send.call_args.kwargs["view"]
            self.assertTrue(view.is_persistent())
            await cog.on_ready()
            self.assertEqual(bot.add_view.call_args.kwargs["message_id"], 555)
            await cog.handle_bounty(self.interaction(CLAIMER), 1, "claim")
            press = self.interaction(CLAIMER)
            await cog.handle_bounty(press, 1, "complete")
            modal = press.response.send_modal.call_args.args[0]
            modal.to_dict()
            self.assertEqual(self.db.run_sync(store.get, "bounty", 1)["status"], "claimed")
            done = self.interaction(CLAIMER)
            await modal.submit(done, "Wired to the daylight sensor")
            embed = done.response.edit_message.call_args.kwargs["embed"]
            self.assertEqual(embed.fields[-1].value, "Wired to the daylight sensor")
            thread = done.message.create_thread.return_value
            self.assertIn("> Wired", thread.send.call_args.args[0])
            done.message.reply.assert_not_awaited()
            self.assertIsNone(done.response.edit_message.call_args.kwargs["view"])
        asyncio.run(run())

    def test_no_form_when_not_allowed_and_comment_returned_if_beaten(self):
        async def run():
            cog, _ = self.cog(mock.AsyncMock())
            item = self.bounty()
            stranger = self.interaction(OTHER)
            await cog.handle_bounty(stranger, item, "cancel")
            stranger.response.send_modal.assert_not_awaited()
            self.act(item, "cancel", REQUESTER)
            late = self.interaction(REQUESTER)
            await cog._apply(late, item, "complete", "my note")
            self.assertIn("my note", late.response.send_message.call_args.args[0])
            self.assertEqual(self.db.run_sync(store.get, "bounty", item)["resolution"], "")
        asyncio.run(run())

    def test_thread_fallbacks_and_silent_close(self):
        def error(code):
            return discord.HTTPException(mock.MagicMock(status=400, reason="x"), {"code": code, "message": "no"})

        async def run():
            cog, bot = self.cog(mock.AsyncMock())
            quiet = self.interaction(REQUESTER)
            await cog._apply(quiet, self.bounty(), "cancel")
            quiet.message.create_thread.assert_not_awaited()

            denied = self.interaction(REQUESTER)
            denied.message.create_thread.side_effect = error(50013)
            await cog._apply(denied, self.bounty(), "cancel", "not needed")
            denied.message.reply.assert_awaited_once()

            existing = self.interaction(REQUESTER)
            existing.message.create_thread.side_effect = error(160004)
            bot.fetch_channel = mock.AsyncMock()
            await cog._apply(existing, self.bounty(), "complete", "done")
            bot.fetch_channel.return_value.send.assert_awaited_once()
            existing.message.reply.assert_not_awaited()
        asyncio.run(run())

    def test_failed_post_leaves_nothing_behind(self):
        async def run():
            error = discord.HTTPException(mock.MagicMock(status=403, reason="x"), "Missing Access")
            cog, _ = self.cog(mock.AsyncMock(side_effect=error))
            i = self.interaction()
            await cog._publish(i, "note", store.create_note,
                               dict(headline="H", body="B", author_id=1, author_name="Bill"), "H\nB")
            self.assertIn("H\nB", i.followup.send.call_args.args[0])
            self.assertIsNone(self.db.run_sync(store.get, "note", 1))
        asyncio.run(run())

    def test_commands_and_modal_serialise(self):
        async def run():
            bot = discord.Bot()
            bot.add_cog(BountyCog(bot, self.db))
            commands = {c.name: c for c in bot.pending_application_commands}
            self.assertEqual(sorted(commands), ["board", "bounty", "note"])
            for command in commands.values():
                command.to_dict()
            new = next(c for c in commands["bounty"].subcommands if c.name == "new")
            self.assertEqual({o.name: o._parameter_name for o in new.options},
                             {"priority": "priority", "for": "for_user"})
            self.assertEqual([o.input_type for o in new.options],
                             [discord.SlashCommandOptionType.string, discord.SlashCommandOptionType.user])
            modal = TextModal(None, title="t", heading_label="a", heading_hint="b", body_label="c",
                              body_hint="d", body_required=True, body_max=10)
            modal.to_dict()
        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
