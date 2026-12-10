"""Create and edit modals. Discord modals allow five inputs, which is exactly what we use."""
import time
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

import discord

from services.events import parse, store

OPTIONS_HELP = "Yes, Maybe, ~No   (blank = Accepted/Declined/Tentative; ~ = doesn't join thread)"


def _end_ts(start_local: datetime, tz: str, minutes: int) -> int:
    return int(start_local.replace(tzinfo=ZoneInfo(tz)).timestamp()) + minutes * 60


class CreateEventModal(discord.ui.Modal):
    def __init__(self, service, *, channel_id: int, repeat_unit: str, repeat_interval: int,
                 timezone: str, reminder_minutes: int):
        super().__init__(title="New event")
        self.service = service
        self.channel_id, self.repeat_unit, self.repeat_interval = channel_id, repeat_unit, repeat_interval
        self.timezone, self.reminder_minutes = timezone, reminder_minutes
        self.add_item(discord.ui.InputText(label="Title", max_length=100))
        self.add_item(discord.ui.InputText(label="Description", style=discord.InputTextStyle.long,
                                           required=False, max_length=1000))
        self.add_item(discord.ui.InputText(
            label=f"Start ({timezone})", placeholder="2026-12-09 20:00   or   2026-12-09 8:00 PM", max_length=25))
        self.add_item(discord.ui.InputText(label="Duration", value="3", placeholder="hours: 3, 1.5, or 90m",
                                           max_length=10))
        self.add_item(discord.ui.InputText(label="RSVP options (optional)", style=discord.InputTextStyle.long,
                                           required=False, placeholder=OPTIONS_HELP, max_length=300))

    async def callback(self, interaction: discord.Interaction):
        title, description, start_text, duration_text, options_text = (c.value or "" for c in self.children)
        try:
            start_local = parse.parse_start(start_text)
            minutes = parse.parse_duration(duration_text)
            options = parse.parse_options(options_text)
            if _end_ts(start_local, self.timezone, minutes) <= time.time():
                raise ValueError("That event would already be over. Pick a time in the future.")
        except ValueError as err:
            await interaction.response.send_message(f"❌ {err}", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        _, occ_id = await self.service.db.run(
            lambda c: store.create_event(
                c, guild_id=interaction.guild_id, channel_id=self.channel_id, title=title.strip(),
                description=description.strip(), anchor_local=start_local, timezone=self.timezone,
                duration_minutes=minutes, repeat_unit=self.repeat_unit,
                repeat_interval=self.repeat_interval, created_by=interaction.user.id, options=options,
                reminders=[self.reminder_minutes] if self.reminder_minutes else []))
        try:
            await self.service.post_occurrence(occ_id)
        except discord.HTTPException as err:
            await interaction.followup.send(
                f"Event saved, but I couldn't post it in <#{self.channel_id}> ({err.text}). "
                "I'll keep retrying; check my permissions there.", ephemeral=True)
            return
        await interaction.followup.send(f"✅ Event posted in <#{self.channel_id}>.", ephemeral=True)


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
            label=f"This occurrence starts ({self.timezone})",
            value=parse.local_input(state.occ.start_ts, self.timezone), max_length=25))
        self.add_item(discord.ui.InputText(label="Duration", value=_fmt_minutes(state.event.duration_minutes),
                                           max_length=10))

    async def callback(self, interaction: discord.Interaction):
        title, description, start_text, duration_text = (c.value or "" for c in self.children)
        try:
            start_local = parse.parse_start(start_text)
            minutes = parse.parse_duration(duration_text)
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
