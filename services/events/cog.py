"""The /event slash commands and the background scheduler."""
import logging
import os

import discord
from discord import option
from discord.ext import tasks

from services.events import parse, store
from services.events.modals import CreateEventModal
from services.events.service import EventService

log = logging.getLogger(__name__)

DEFAULT_TIMEZONE = os.getenv("EVENT_DEFAULT_TZ", "America/Chicago")


class EventsCog(discord.Cog):
    event = discord.SlashCommandGroup("event", "Schedule events with RSVPs")

    def __init__(self, bot: discord.Bot, db):
        self.bot = bot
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
    @option("channel", discord.TextChannel, description="Where to post it (default: this channel)",
            required=False, channel_types=[discord.ChannelType.text])
    @option("repeat", str, description="How often it repeats", choices=["none", "daily", "weekly", "monthly"],
            default="none")
    @option("every", int, description="Repeat every N days/weeks/months", default=1, min_value=1, max_value=52)
    @option("timezone", str, description=f"IANA timezone for the start time (default {DEFAULT_TIMEZONE})",
            default=DEFAULT_TIMEZONE)
    @option("reminder", int, description="Minutes before start to remind the thread (0 = none)",
            default=60, min_value=0, max_value=10080)
    async def create(self, ctx: discord.ApplicationContext, channel, repeat: str, every: int,
                     timezone: str, reminder: int):
        try:
            timezone = parse.parse_timezone(timezone)
        except ValueError as err:
            await ctx.respond(f"❌ {err}", ephemeral=True)
            return
        target = channel or ctx.channel
        if not isinstance(target, discord.TextChannel):
            await ctx.respond("❌ Pick a regular text channel to post in.", ephemeral=True)
            return
        await ctx.send_modal(CreateEventModal(
            self.service, channel_id=target.id, repeat_unit=repeat, repeat_interval=every,
            timezone=timezone, reminder_minutes=reminder))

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
