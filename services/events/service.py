"""Event logic that touches Discord: posting, RSVP handling, thread membership, edits, deletes,
and the periodic tick that posts, finishes and reminds."""
import functools
import logging
import time
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

import discord

from services.events import store
from services.events.embed import build_embed
from services.events.views import ConfirmDeleteView, RsvpView

log = logging.getLogger(__name__)

THREAD_ARCHIVE_MINUTES = 10080  # 7 days, Discord's longest
MAX_POST_FAILURES = 5


SLOW_INTERACTION_SECONDS = 1.5  # Discord gives a handler 3s to respond


def _timed(fn):
    """Warn when a button handler is slow, and say whether the click reached us late (gateway or
    network) or we were slow to answer, so a '3 second' failure can be pinned on one side."""
    @functools.wraps(fn)
    async def wrapper(self, interaction, *args, **kwargs):
        started = time.perf_counter()
        arrival = (discord.utils.utcnow() - interaction.created_at).total_seconds()
        try:
            return await fn(self, interaction, *args, **kwargs)
        finally:
            handled = time.perf_counter() - started
            if arrival > SLOW_INTERACTION_SECONDS or handled > SLOW_INTERACTION_SECONDS:
                log.warning("Slow %s: reached bot %.2fs after click, handled in %.2fs",
                            fn.__name__, arrival, handled)
    return wrapper


class EventService:
    def __init__(self, bot: discord.Bot, db):
        self.bot = bot
        self.db = db
        self._post_failures = {}

    # ---- helpers ----------------------------------------------------------------------

    async def _channel(self, channel_id: int):
        return self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id)

    def _creator_name(self, guild: Optional[discord.Guild], user_id: int) -> str:
        member = guild.get_member(user_id) if guild else None
        if member:
            return member.display_name
        user = self.bot.get_user(user_id)
        return user.display_name if user else "Unknown"

    def _embed(self, state: store.EventState, guild: Optional[discord.Guild]) -> discord.Embed:
        return build_embed(state.event, state.occ, state.options, state.rsvps,
                           self._creator_name(guild, state.event.created_by))

    @staticmethod
    def can_manage(member, event: store.Event) -> bool:
        perms = getattr(member, "guild_permissions", None)
        return member.id == event.created_by or bool(perms and perms.manage_guild)

    async def register_persistent_views(self) -> None:
        """Re-attach button handlers to every live event post after a restart."""
        count = 0
        for occ in await self.db.run(store.list_posted):
            state = await self.db.run(store.load_state, occ.id)
            if state:
                self.bot.add_view(RsvpView(self, occ.id, state.options), message_id=occ.message_id)
                count += 1
        log.info("Re-registered %d event view(s)", count)

    # ---- posting ----------------------------------------------------------------------

    async def post_occurrence(self, occ_id: int) -> None:
        state = await self.db.run(store.load_state, occ_id)
        if not state or state.occ.status != "pending":
            return
        channel = await self._channel(state.event.channel_id)
        mentions = {}
        if state.event.mentions:  # who may be picked is checked in the mentions form
            mentions = {"content": state.event.mention_text(),
                        "allowed_mentions": discord.AllowedMentions(everyone=True, roles=True, users=True)}
        message = await channel.send(
            **mentions,
            embed=self._embed(state, getattr(channel, "guild", None)),
            view=RsvpView(self, occ_id, state.options),
        )
        await self.db.run(store.mark_posted, occ_id, channel.id, message.id)
        start = datetime.fromtimestamp(state.occ.start_ts, ZoneInfo(state.event.timezone))
        name = f"{state.event.title} - {start:%b} {start.day}"[:100]
        try:
            thread = await message.create_thread(name=name, auto_archive_duration=THREAD_ARCHIVE_MINUTES)
            await self.db.run(store.set_thread, occ_id, thread.id)
        except discord.HTTPException:
            log.exception("Could not create thread for occurrence %s", occ_id)

    async def refresh_message(self, occ_id: int, buttons: bool = False) -> None:
        state = await self.db.run(store.load_state, occ_id)
        if not state or not state.occ.message_id:
            return
        try:
            channel = await self._channel(state.occ.channel_id)
            message = channel.get_partial_message(state.occ.message_id)
            changes = {"view": RsvpView(self, occ_id, state.options)} if buttons else {}
            await message.edit(embed=self._embed(state, getattr(channel, "guild", None)), **changes)
        except discord.NotFound:
            pass

    async def sync_thread(self, occ: store.Occurrence, before: list) -> None:
        """Add or remove thread members after the signup options changed."""
        if not occ.thread_id:
            return
        after = await self.db.run(store.thread_member_ids, occ.id)
        channel = await self._channel(occ.channel_id)
        for user_id in set(before) ^ set(after):
            await self._sync_thread_member(channel.guild, occ.thread_id, user_id, add=user_id in after)

    # ---- button handlers --------------------------------------------------------------

    @_timed
    async def handle_rsvp(self, interaction: discord.Interaction, occ_id: int, option_id: int) -> None:
        result = await self.db.run(store.rsvp_click, occ_id, interaction.user.id, option_id)
        if result is None:
            await interaction.response.send_message("This event is over or no longer exists.", ephemeral=True)
            return
        await interaction.response.edit_message(embed=self._embed(result.state, interaction.guild))
        if result.was_in_thread != result.now_in_thread:
            await self._sync_thread_member(interaction.guild, result.state.occ.thread_id,
                                           interaction.user.id, add=result.now_in_thread)

    async def _sync_thread_member(self, guild, thread_id: Optional[int], user_id: int, add: bool) -> None:
        if not thread_id:
            return
        try:
            thread = guild.get_thread(thread_id) or await self.bot.fetch_channel(thread_id)
            member = discord.Object(id=user_id)
            if add:
                await thread.add_user(member)
            else:
                await thread.remove_user(member)
        except discord.HTTPException:
            log.exception("Could not %s user %s in thread %s", "add" if add else "remove", user_id, thread_id)

    @_timed
    async def handle_edit(self, interaction: discord.Interaction, occ_id: int) -> None:
        from services.events import edit  # local import: keeps the panel's UI out of module load
        state = await self.db.run(store.load_state, occ_id)
        if not state:
            await interaction.response.send_message("This event no longer exists.", ephemeral=True)
        elif not self.can_manage(interaction.user, state.event):
            await interaction.response.send_message(
                "Only the event's creator or someone with Manage Server can edit it.", ephemeral=True)
        else:
            scope = "oneoff" if state.event.repeat_unit == "none" else "event"
            data = await self.db.run(edit.load_panel, state.event.id, occ_id)
            await interaction.response.send_message(view=edit.EditPanel(self, data, scope), ephemeral=True)

    @_timed
    async def handle_delete(self, interaction: discord.Interaction, occ_id: int) -> None:
        state = await self.db.run(store.load_state, occ_id)
        if not state:
            await interaction.response.send_message("This event no longer exists.", ephemeral=True)
        elif not self.can_manage(interaction.user, state.event):
            await interaction.response.send_message(
                "Only the event's creator or someone with Manage Server can delete it.", ephemeral=True)
        else:
            warning = ("This deletes the event, its post, its thread and **all future occurrences**."
                       if state.event.repeat_unit != "none" else "This deletes the event, its post and its thread.")
            await interaction.response.send_message(
                warning, view=ConfirmDeleteView(self, state.event.id), ephemeral=True)

    async def delete_event(self, event_id: int) -> None:
        occ = await self.db.run(store.current_occurrence, event_id)
        if occ and occ.message_id:
            for channel_id in (occ.thread_id, occ.channel_id):  # thread first: it hangs off the message
                if not channel_id:
                    continue
                try:
                    channel = await self._channel(channel_id)
                    if channel_id == occ.channel_id:
                        await channel.get_partial_message(occ.message_id).delete()
                    else:
                        await channel.delete()
                except discord.HTTPException:
                    log.warning("Could not delete Discord object %s for event %s", channel_id, event_id)
        await self.db.run(store.delete_event, event_id)

    # ---- periodic work ----------------------------------------------------------------

    async def tick(self, now_ts: Optional[int] = None) -> None:
        now_ts = int(time.time()) if now_ts is None else now_ts
        for phase in (self._finish_due, self._post_due, self._remind_due):
            try:
                await phase(now_ts)
            except Exception:
                log.exception("Event scheduler phase %s failed", phase.__name__)

    async def _finish_due(self, now_ts: int) -> None:
        for occ in await self.db.run(store.due_to_finish, now_ts):
            try:
                if occ.channel_id and occ.message_id:
                    channel = await self._channel(occ.channel_id)
                    await channel.get_partial_message(occ.message_id).edit(view=None)
                if occ.thread_id:
                    thread = await self._channel(occ.thread_id)
                    await thread.edit(archived=True)
            except discord.HTTPException:
                log.warning("Could not tidy up Discord objects for occurrence %s", occ.id)
            await self.db.run(store.finish_occurrence, occ.id, now_ts)

    async def _post_due(self, now_ts: int) -> None:
        for occ in await self.db.run(store.due_to_post, now_ts):
            if self._post_failures.get(occ.id, 0) >= MAX_POST_FAILURES:
                continue
            try:
                await self.post_occurrence(occ.id)
                self._post_failures.pop(occ.id, None)
            except discord.HTTPException:
                self._post_failures[occ.id] = self._post_failures.get(occ.id, 0) + 1
                log.exception("Failed to post occurrence %s (attempt %d)", occ.id, self._post_failures[occ.id])

    async def _remind_due(self, now_ts: int) -> None:
        for occ, minutes in await self.db.run(store.due_reminders, now_ts):
            try:
                member_ids = await self.db.run(store.reminder_member_ids, occ.id)
                state = await self.db.run(store.load_state, occ.id)
                if occ.thread_id and member_ids and state:
                    thread = await self._channel(occ.thread_id)
                    mentions = " ".join(f"<@{uid}>" for uid in member_ids)
                    await thread.send(f"⏰ **{state.event.title}** starts <t:{occ.start_ts}:R>. {mentions}")
            except discord.HTTPException:
                log.exception("Failed to send reminder for occurrence %s", occ.id)
            finally:
                await self.db.run(store.mark_reminder_sent, occ.id, minutes)
