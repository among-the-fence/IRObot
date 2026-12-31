"""Step two of event creation: after the Apollo-style form, a private card showing what will be
posted, with an Edit button per setting, then Post."""
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

import discord

from services.events import store
from services.events.cards import (PANEL_TIMEOUT_SECONDS, DetailsModal, MentionsModal, Notice, OptionsModal, PanelButton,
                                   PanelData, PostModal, ReminderModal, TimeModal, card, lead_label,
                                   mentions_text,
                                   reminder_text, repeat_choices, signup_text)

DEFAULT_REMINDER = 15
DEFAULT_POST_LEAD = 34 * 60  # repeating events post 1 day 10 hours ahead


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
    post_lead_minutes: Optional[int] = DEFAULT_POST_LEAD  # only used by repeating events
    posted: bool = False
    mentions: str = ""
    remind_tentative: bool = False

    @property
    def start_ts(self) -> int:
        return int(self.start_local.replace(tzinfo=ZoneInfo(self.timezone)).timestamp())

    @property
    def end_ts(self) -> int:
        return self.start_ts + self.minutes * 60


def create_pending_event(conn, p: PendingEvent) -> int:
    """Persist a pending event; returns its first occurrence id."""
    _, occ_id = store.create_event(
        conn, guild_id=p.guild_id, channel_id=p.channel_id, title=p.title, description=p.description,
        anchor_local=p.start_local, timezone=p.timezone, duration_minutes=p.minutes,
        repeat_unit=p.repeat_unit, repeat_interval=p.repeat_interval, created_by=p.creator_id,
        post_lead_minutes=None if p.repeat_unit == "none" else p.post_lead_minutes,
        mentions=p.mentions, options=p.options, reminders=[p.reminder_minutes] if p.reminder_minutes else [])
    if p.remind_tentative:
        store.set_remind_tentative(conn, store.get_occurrence(conn, occ_id).event_id, True)
    return occ_id


def pending_data(p: PendingEvent) -> PanelData:
    """A pending event in the shape the shared forms read."""
    event = store.Event(
        id=0, guild_id=p.guild_id, channel_id=p.channel_id, title=p.title, description=p.description,
        anchor_local=p.start_local, timezone=p.timezone, duration_minutes=p.minutes,
        repeat_unit=p.repeat_unit, repeat_interval=p.repeat_interval, created_by=p.creator_id,
        active=True, post_lead_minutes=p.post_lead_minutes, mentions=p.mentions,
        remind_tentative=p.remind_tentative)
    occ = store.Occurrence(
        id=0, event_id=0, idx=0, start_ts=p.start_ts, end_ts=p.end_ts, post_at=0, status="pending",
        channel_id=None, message_id=None, thread_id=None, title=None, description=None,
        scheduled_ts=p.start_ts)
    options = [store.Option(0, *option) for option in p.options]
    reminders = [p.reminder_minutes] if p.reminder_minutes else []
    return PanelData(store.EventState(event, occ, options, {}), event, reminders, None)


def setup_blocks(p: PendingEvent) -> list:
    data = pending_data(p)
    repeat = data.series.repeat_text()
    post = f"Posts to <#{p.channel_id}> when you press **Post event**"
    if p.repeat_unit != "none":
        post += f"\nLater ones: {lead_label(p.post_lead_minutes)}"
    return [
        (f"## {p.title}\n{p.description}\n-# Not posted yet.", DetailsModal),
        None,
        (f"**When**\n<t:{p.start_ts}:F> - <t:{p.end_ts}:t> (<t:{p.start_ts}:R>)\n{repeat}", TimeModal),
        None,
        (f"**Event post**\n{post}", PostModal),
        None,
        (f"**Event mentions**\n{mentions_text(data.series)}", MentionsModal),
        None,
        (f"**Reminders**\n{reminder_text(data.reminders, p.remind_tentative)}", ReminderModal),
        None,
        (f"**Signup options**\n{signup_text(data.state.options, p.remind_tentative)}", OptionsModal),
    ]


class SetupPanel(discord.ui.DesignerView):
    scope = "oneoff"  # so the time form offers Repeats

    def __init__(self, service, pending: PendingEvent):
        super().__init__(timeout=PANEL_TIMEOUT_SECONDS)
        self.service, self.pending = service, pending
        self.post_button = PanelButton("Post event", self.post, discord.ButtonStyle.success)
        self._build()

    @property
    def data(self) -> PanelData:
        return pending_data(self.pending)

    def _opens(self, modal):
        async def show(interaction):
            await interaction.response.send_modal(modal(self))
        return show

    def _build(self) -> None:
        self.clear_items()
        self.add_item(card(setup_blocks(self.pending), self._opens))
        self.add_item(discord.ui.ActionRow(self.post_button, PanelButton("Cancel", self.cancel)))

    async def _redraw(self, interaction, **changes) -> None:
        if self.pending.posted:
            await interaction.response.send_message("Already posted.", ephemeral=True)
            return
        for name, value in changes.items():
            setattr(self.pending, name, value)
        self._build()
        await interaction.response.edit_message(view=self)

    async def save_details(self, interaction, title: str, description: str) -> None:
        await self._redraw(interaction, title=title, description=description)

    async def save_time(self, interaction, start: datetime, start_ts: int, minutes: int,
                        unit: str, interval: int) -> None:
        await self._redraw(interaction, start_local=start, minutes=minutes,
                           repeat_unit=unit, repeat_interval=interval)

    async def save_post(self, interaction, channel_id: int, lead: Optional[int]) -> None:
        await self._redraw(interaction, channel_id=channel_id, post_lead_minutes=lead)

    async def save_mentions(self, interaction, mentions: str) -> None:
        await self._redraw(interaction, mentions=mentions)

    async def save_options(self, interaction, options) -> None:
        # the form only carries labels, so give known ones their emoji back
        known = {label.lower(): emoji for label, emoji, _s, _j in [*store.DEFAULT_OPTIONS, *self.pending.options]}
        await self._redraw(interaction, options=[
            (label, emoji or known.get(label.lower()), style, joins) for label, emoji, style, joins in options])

    async def save_reminder(self, interaction, minutes: int, tentative: bool) -> None:
        await self._redraw(interaction, reminder_minutes=minutes, remind_tentative=tentative)

    async def post(self, interaction: discord.Interaction) -> None:
        p = self.pending
        if p.posted:
            await interaction.response.send_message("Already posted.", ephemeral=True)
            return
        if p.end_ts <= time.time():
            await interaction.response.send_message(
                "❌ That event would already be over. Edit the time first.", ephemeral=True)
            return
        p.posted = True  # set before any await so a double-click can't create it twice
        await interaction.response.defer()
        occ_id = await self.service.db.run(create_pending_event, p)
        self.stop()
        try:
            await self.service.post_occurrence(occ_id)
        except discord.HTTPException as err:
            await interaction.edit_original_response(view=Notice(
                f"Event saved, but I couldn't post it in <#{p.channel_id}> ({err.text}). "
                "I'll keep retrying; check my permissions there."))
            return
        await interaction.edit_original_response(view=Notice(
            f"✅ Posted in <#{p.channel_id}>. Starts <t:{p.start_ts}:F> (<t:{p.start_ts}:R>)."))

    async def cancel(self, interaction: discord.Interaction) -> None:
        self.stop()
        await interaction.response.edit_message(view=Notice("Cancelled. Nothing was posted."))
