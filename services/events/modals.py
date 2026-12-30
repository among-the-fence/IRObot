"""Create and edit modals. Discord modals allow five inputs, which is exactly what we use."""
import time
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

import discord

from services.events import parse, setup, store

START_HELP = "e.g. Friday 8pm, tomorrow 7:30pm, or Dec 15 8pm"
END_HELP = "e.g. 10pm, 2 hours, or Dec 16 11pm for multi-day events"


def _end_ts(start_local: datetime, tz: str, minutes: int) -> int:
    return int(start_local.replace(tzinfo=ZoneInfo(tz)).timestamp()) + minutes * 60


class CreateEventModal(discord.ui.DesignerModal):
    """Apollo-style form: Title, Description, Start, End and a 'Post in' channel picker. A modal
    holds at most five fields, so repeat / reminder / RSVP buttons are set in the panel (setup.py)
    that appears on Submit."""

    def __init__(self, service, *, default_channel: Optional[discord.abc.GuildChannel], timezone: str):
        self.title_in = discord.ui.InputText(placeholder="Game night", max_length=100)
        self.description_in = discord.ui.InputText(
            style=discord.InputTextStyle.long, placeholder="What should people know?",
            required=False, max_length=1000)
        self.start_in = discord.ui.InputText(max_length=60)
        self.end_in = discord.ui.InputText(placeholder="No end time = 1 hour", required=False, max_length=60)
        self.channel_in = discord.ui.Select(
            select_type=discord.ComponentType.channel_select,
            channel_types=[discord.ChannelType.text],
            placeholder="Select a channel",
            default_values=[discord.SelectDefaultValue(id=default_channel.id, type=discord.SelectDefaultValueType.channel)]
            if isinstance(default_channel, discord.TextChannel) else None,
        )
        super().__init__(
            discord.ui.Label("Title", self.title_in),
            discord.ui.Label("Description", self.description_in),
            discord.ui.Label("Start", self.start_in, description=f"{timezone}, {START_HELP}"[:100]),
            discord.ui.Label("End", self.end_in, description=END_HELP),
            discord.ui.Label("Post in", self.channel_in),
            title="Create event",
        )
        self.service, self.timezone = service, timezone

    async def callback(self, interaction: discord.Interaction):
        try:
            start_local = parse.parse_when(self.start_in.value, self.timezone)
            minutes = parse.parse_end(self.end_in.value, start_local)
            if _end_ts(start_local, self.timezone, minutes) <= time.time():
                raise ValueError("That event would already be over. Pick a time in the future.")
            channels = self.channel_in.values or []
            if not channels:
                raise ValueError("Pick a channel to post in.")
        except ValueError as err:
            await interaction.response.send_message(f"❌ {err}", ephemeral=True)
            return
        pending = setup.PendingEvent(
            guild_id=interaction.guild_id, channel_id=channels[0].id, creator_id=interaction.user.id,
            title=self.title_in.value.strip(), description=(self.description_in.value or "").strip(),
            start_local=start_local, minutes=minutes, timezone=self.timezone)
        await interaction.response.send_message(
            setup.summary(pending), view=setup.SetupPanel(self.service, pending), ephemeral=True)


class EditEventModal(discord.ui.Modal):
    """Edits title/description/time/duration. Repeat rule, channel and RSVP options are fixed at
    creation: changing options would orphan existing RSVPs."""

    def __init__(self, service, state: store.EventState):
        super().__init__(title="Edit event")
        self.service, self.event_id, self.occ_id = service, state.event.id, state.occ.id
        self.timezone = state.event.timezone
        self.add_item(discord.ui.InputText(label="Title", value=state.event.title, max_length=100))
        self.add_item(discord.ui.InputText(label="Description", style=discord.InputTextStyle.long,
                                           required=False, value=state.event.description or None, max_length=1000))
        self.add_item(discord.ui.InputText(
            label=f"This occurrence starts ({self.timezone})"[:45],
            value=parse.local_input(state.occ.start_ts, self.timezone), max_length=60))
        self.add_item(discord.ui.InputText(label="End (time or length)", value=_fmt_minutes(state.event.duration_minutes),
                                           max_length=60))

    async def callback(self, interaction: discord.Interaction):
        title, description, start_text, duration_text = (c.value or "" for c in self.children)
        try:
            start_local = parse.parse_when(start_text, self.timezone)
            minutes = parse.parse_end(duration_text, start_local)
            if _end_ts(start_local, self.timezone, minutes) <= time.time():
                raise ValueError("That event would already be over. Pick a time in the future.")
        except ValueError as err:
            await interaction.response.send_message(f"❌ {err}", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)

        def apply(conn):
            event = store.get_event(conn, self.event_id)
            if not event:
                return False
            store.update_event(conn, self.event_id, title=title.strip(),
                               description=description.strip(), duration_minutes=minutes)
            # the edited occurrence becomes the series anchor, so later occurrences follow it
            store.reschedule_event(conn, self.event_id, anchor_local=start_local, timezone=event.timezone,
                                   repeat_unit=event.repeat_unit, repeat_interval=event.repeat_interval)
            return True

        if not await self.service.db.run(apply):
            await interaction.followup.send("This event no longer exists.", ephemeral=True)
            return
        await self.service.refresh_message(self.occ_id)
        await interaction.followup.send("✅ Event updated.", ephemeral=True)


def _fmt_minutes(minutes: int) -> str:
    return f"{minutes // 60}h" if minutes % 60 == 0 else f"{minutes}m"
