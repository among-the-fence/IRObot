"""Create and edit modals. Discord modals allow five inputs, which is exactly what we use."""
import logging
import time
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

import discord

from services.events import parse, setup

log = logging.getLogger(__name__)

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
            log.warning("Create event rejected: start=%r end=%r: %s", self.start_in.value, self.end_in.value, err)
            await interaction.response.send_message(f"❌ {err}", ephemeral=True)
            return
        repeat_unit, repeat_interval = parse.repeat_hint(self.start_in.value)
        pending = setup.PendingEvent(
            repeat_unit=repeat_unit, repeat_interval=repeat_interval,
            guild_id=interaction.guild_id, channel_id=channels[0].id, creator_id=interaction.user.id,
            title=self.title_in.value.strip(), description=(self.description_in.value or "").strip(),
            start_local=start_local, minutes=minutes, timezone=self.timezone)
        await interaction.response.send_message(
            view=setup.SetupPanel(self.service, pending), ephemeral=True)
