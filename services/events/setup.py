"""Step two of event creation: after the Apollo-style form, a private panel for the settings that
don't fit in a 5-field modal (repeat, reminder, custom RSVP buttons), then Post."""
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import List, Optional, Tuple
from zoneinfo import ZoneInfo

import discord

from services.events import parse, store

REMINDER_CHOICES = [  # (label, minutes before start)
    ("No reminder", 0),
    ("15 minutes before", 15),
    ("1 hour before", 60),
    ("1 day before", 1440),
]
DEFAULT_REMINDER = 60
PANEL_TIMEOUT_SECONDS = 900


@dataclass
class PendingEvent:
    guild_id: int
    channel_id: int
    creator_id: int
    title: str
    description: str
    start_local: datetime
    minutes: int
    timezone: str
    repeat_unit: str = "none"
    repeat_interval: int = 1
    reminder_minutes: int = DEFAULT_REMINDER
    options: list = field(default_factory=lambda: list(store.DEFAULT_OPTIONS))
    posted: bool = False

    @property
    def start_ts(self) -> int:
        return int(self.start_local.replace(tzinfo=ZoneInfo(self.timezone)).timestamp())

    @property
    def end_ts(self) -> int:
        return self.start_ts + self.minutes * 60


def repeat_choices(start_local: datetime) -> List[Tuple[str, str, int]]:
    """(label, unit, interval) for the Repeat dropdown, worded for this event's start day."""
    weekday = start_local.strftime("%A")
    return [
        ("Doesn't repeat", "none", 1),
        ("Daily", "daily", 1),
        (f"Weekly on {weekday}", "weekly", 1),
        (f"Every 2 weeks on {weekday}", "weekly", 2),
        (f"Monthly on day {start_local.day}", "monthly", 1),
    ]


def _fmt_duration(minutes: int) -> str:
    hours, rest = divmod(minutes, 60)
    if minutes < 60:
        return f"{minutes} min"
    return f"{hours}h" if not rest else f"{hours}h {rest}m"


def summary(p: PendingEvent) -> str:
    repeat = next(label for label, unit, interval in repeat_choices(p.start_local)
                  if (unit, interval) == (p.repeat_unit, p.repeat_interval))
    reminder = next((label for label, m in REMINDER_CHOICES if m == p.reminder_minutes),
                    f"{p.reminder_minutes} minutes before")
    buttons = " · ".join(("" if joins else "~") + label for label, _e, _s, joins in p.options)
    return (
        f"**{p.title}**\n"
        f"🗓️ <t:{p.start_ts}:F> (<t:{p.start_ts}:R>) · runs {_fmt_duration(p.minutes)}\n"
        f"📍 <#{p.channel_id}>\n"
        f"🔁 {repeat}\n"
        f"⏰ {reminder}\n"
        f"🔘 {buttons}  *(~ = doesn't join the thread)*\n\n"
        "Adjust anything below, then press **Post event**."
    )


def create_pending_event(conn, p: PendingEvent) -> int:
    """Persist a pending event; returns its first occurrence id."""
    _, occ_id = store.create_event(
        conn, guild_id=p.guild_id, channel_id=p.channel_id, title=p.title, description=p.description,
        anchor_local=p.start_local, timezone=p.timezone, duration_minutes=p.minutes,
        repeat_unit=p.repeat_unit, repeat_interval=p.repeat_interval, created_by=p.creator_id,
        options=p.options, reminders=[p.reminder_minutes] if p.reminder_minutes else [])
    return occ_id


class RsvpOptionsModal(discord.ui.Modal):
    def __init__(self, panel: "SetupPanel"):
        super().__init__(title="Custom RSVP buttons")
        self.panel = panel
        self.add_item(discord.ui.InputText(
            label="Buttons, separated by commas", style=discord.InputTextStyle.long, required=False,
            placeholder="Playing, Spectating, ~Can't make it", max_length=300,
            value=", ".join(("" if joins else "~") + label for label, _e, _s, joins in panel.pending.options)
            if not panel.uses_default_options() else None))

    async def callback(self, interaction: discord.Interaction):
        try:
            self.panel.pending.options = parse.parse_options(self.children[0].value)
        except ValueError as err:
            await interaction.response.send_message(f"❌ {err}", ephemeral=True)
            return
        await self.panel.refresh(interaction)


class RepeatSelect(discord.ui.Select):
    def __init__(self, panel: "SetupPanel"):
        super().__init__(placeholder="Repeat", row=0, options=[
            discord.SelectOption(label=label, value=f"{unit}:{interval}")
            for label, unit, interval in repeat_choices(panel.pending.start_local)])
        self.panel = panel

    async def callback(self, interaction: discord.Interaction):
        self.panel.set_repeat(self.values[0])
        await self.panel.refresh(interaction)


class ReminderSelect(discord.ui.Select):
    def __init__(self, panel: "SetupPanel"):
        super().__init__(placeholder="Reminder", row=1, options=[
            discord.SelectOption(label=label, value=str(minutes)) for label, minutes in REMINDER_CHOICES])
        self.panel = panel

    async def callback(self, interaction: discord.Interaction):
        self.panel.set_reminder(self.values[0])
        await self.panel.refresh(interaction)


class SetupPanel(discord.ui.View):
    def __init__(self, service, pending: PendingEvent):
        super().__init__(timeout=PANEL_TIMEOUT_SECONDS)
        self.service, self.pending = service, pending
        self.repeat_select, self.reminder_select = RepeatSelect(self), ReminderSelect(self)
        self.add_item(self.repeat_select)
        self.add_item(self.reminder_select)
        self._sync_defaults()

    def set_repeat(self, value: str) -> None:
        unit, interval = value.split(":")
        self.pending.repeat_unit, self.pending.repeat_interval = unit, int(interval)

    def set_reminder(self, value: str) -> None:
        self.pending.reminder_minutes = int(value)

    def uses_default_options(self) -> bool:
        return self.pending.options == list(store.DEFAULT_OPTIONS)

    def _sync_defaults(self) -> None:
        """Mark the current choice as selected so the dropdowns show it after each edit."""
        current_repeat = f"{self.pending.repeat_unit}:{self.pending.repeat_interval}"
        for opt in self.repeat_select.options:
            opt.default = opt.value == current_repeat
        for opt in self.reminder_select.options:
            opt.default = opt.value == str(self.pending.reminder_minutes)

    async def refresh(self, interaction: discord.Interaction) -> None:
        self._sync_defaults()
        await interaction.response.edit_message(content=summary(self.pending), view=self)

    @discord.ui.button(label="Custom RSVP buttons", style=discord.ButtonStyle.secondary, row=2)
    async def rsvp_buttons(self, button: discord.ui.Button, interaction: discord.Interaction):
        await interaction.response.send_modal(RsvpOptionsModal(self))

    @discord.ui.button(label="Post event", style=discord.ButtonStyle.success, row=2)
    async def post(self, button: discord.ui.Button, interaction: discord.Interaction):
        p = self.pending
        if p.posted:
            await interaction.response.send_message("Already posted.", ephemeral=True)
            return
        if p.end_ts <= time.time():
            await interaction.response.send_message(
                "❌ That event would already be over. Cancel and start again with a future time.", ephemeral=True)
            return
        p.posted = True  # set before any await so a double-click can't create it twice
        await interaction.response.defer()
        occ_id = await self.service.db.run(create_pending_event, p)
        self.stop()
        try:
            await self.service.post_occurrence(occ_id)
        except discord.HTTPException as err:
            await interaction.edit_original_response(
                content=f"Event saved, but I couldn't post it in <#{p.channel_id}> ({err.text}). "
                        "I'll keep retrying; check my permissions there.", view=None)
            return
        await interaction.edit_original_response(
            content=f"✅ Posted in <#{p.channel_id}>. Starts <t:{p.start_ts}:F> (<t:{p.start_ts}:R>).", view=None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary, row=2)
    async def cancel(self, button: discord.ui.Button, interaction: discord.Interaction):
        self.stop()
        await interaction.response.edit_message(content="Cancelled. Nothing was posted.", view=None)
