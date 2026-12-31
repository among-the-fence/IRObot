"""The /event slash commands and the background scheduler."""
import logging
import os

import discord
from discord.ext import tasks

from services.events import parse, store
from services.events.edit import PickEventView
from services.events.modals import CreateEventModal
from services.events.service import EventService

log = logging.getLogger(__name__)

DEFAULT_TIMEZONE = os.getenv("EVENT_DEFAULT_TZ", "America/New_York")


class EventsCog(discord.Cog):
    event = discord.SlashCommandGroup("event", "Schedule events with RSVPs")

    def __init__(self, bot: discord.Bot, db):
        self.bot = bot
        parse.parse_timezone(DEFAULT_TIMEZONE)  # fail fast on a bad EVENT_DEFAULT_TZ
        self.service = EventService(bot, db)
        store.migrate(db)
        self._started = False

    def cog_unload(self):
        self.tick.cancel()

    @discord.Cog.listener()
    async def on_ready(self):
        if self._started:  # on_ready fires again after every reconnect
            return
        self._started = True
        await self.service.register_persistent_views()
        self.tick.start()

    @tasks.loop(seconds=30)
    async def tick(self):
        await self.service.tick()

    @event.command(name="create", description="Create an event people can RSVP to")
    async def create(self, ctx: discord.ApplicationContext):
        await ctx.send_modal(CreateEventModal(
            self.service, default_channel=ctx.channel, timezone=DEFAULT_TIMEZONE))

    @event.command(name="edit", description="Edit or delete an event or series")
    async def edit_event(self, ctx: discord.ApplicationContext):
        events = await self.service.db.run(store.list_active_events, ctx.guild_id)
        mine = [e for e in events if self.service.can_manage(ctx.author, e)]
        if not mine:
            await ctx.respond("There are no active events you can edit.", ephemeral=True)
            return
        await ctx.respond(view=PickEventView(self.service, mine[:25]), ephemeral=True)

    @event.command(name="list", description="List this server's active events")
    async def list_events(self, ctx: discord.ApplicationContext):
        def fetch(conn):
            rows = []
            for ev in store.list_active_events(conn, ctx.guild_id):
                rows.append((ev, store.current_occurrence(conn, ev.id)))
            return rows

        rows = await self.service.db.run(fetch)
        if not rows:
            await ctx.respond("No active events. Create one with `/event create`.", ephemeral=True)
            return
        lines = []
        for ev, occ in rows:
            when = f"next <t:{occ.start_ts}:R>" if occ else "no upcoming occurrence"
            link = (f" — [post](https://discord.com/channels/{ev.guild_id}/{occ.channel_id}/{occ.message_id})"
                    if occ and occ.message_id else "")
            lines.append(f"**{ev.title}** · {ev.repeat_text()} · {when} · <#{ev.channel_id}>{link}")
        await ctx.respond("\n".join(lines), ephemeral=True)
