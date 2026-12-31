"""The card layout and forms shared by the create and edit panels.

A panel has ``data`` (PanelData), ``scope``, and a ``save_*`` method for each form."""
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime
from typing import List, Optional, Tuple
from zoneinfo import ZoneInfo

import discord

from services.events import parse, store
from services.events.embed import COLOR

log = logging.getLogger(__name__)

PANEL_TIMEOUT_SECONDS = 900
REMINDER_CHOICES = [  # (label, minutes before start)
    ("No reminder", 0),
    ("15 minutes before", 15),
    ("1 hour before", 60),
    ("1 day before", 1440),
]


@dataclass
class PanelData:
    state: store.EventState    # the occurrence being shown, with its own title if it has one
    series: store.Event        # the series as stored
    reminders: list
    next_start: Optional[int]  # first event of the series that hasn't been posted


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


def _local(ts: int, tz: str) -> datetime:
    return datetime.fromtimestamp(ts, ZoneInfo(tz)).replace(tzinfo=None)


def _stamp(value: datetime) -> str:
    return value.strftime("%Y-%m-%d %I:%M %p")


def _options_text(options) -> str:
    return ", ".join(("" if o.adds_to_thread else "~") + o.label for o in options)


class DetailsModal(discord.ui.Modal):
    def __init__(self, panel: "Panel"):
        super().__init__(title="Edit details")
        self.panel = panel
        event = panel.data.state.event if panel.scope == "event" else panel.data.series
        self.title_in = discord.ui.InputText(label="Title", value=event.title, max_length=100)
        self.description_in = discord.ui.InputText(
            label="Description", style=discord.InputTextStyle.long, required=False,
            value=event.description or None, max_length=1000)
        self.add_item(self.title_in)
        self.add_item(self.description_in)

    async def callback(self, interaction: discord.Interaction):
        title = self.title_in.value.strip()
        if not title:
            await interaction.response.send_message("❌ The title can't be empty.", ephemeral=True)
            return
        description = (self.description_in.value or "").strip()
        await self.panel.save_details(interaction, title, description)


class TimeModal(discord.ui.DesignerModal):
    """Start and end, plus Repeats when editing a series or a one-off."""

    def __init__(self, panel: "Panel"):
        self.panel = panel
        data, series = panel.data, panel.data.series
        start_ts = data.state.occ.start_ts
        length = data.state.occ.end_ts - start_ts
        if panel.scope == "series":
            start_ts, length = data.next_start or start_ts, series.duration_minutes * 60
        self.timezone = series.timezone
        self.minutes = length // 60
        self.start_text = _stamp(_local(start_ts, self.timezone))
        self.end_text = _stamp(_local(start_ts + length, self.timezone))
        self.start_in = discord.ui.InputText(value=self.start_text, max_length=60)
        self.end_in = discord.ui.InputText(value=self.end_text, required=False, max_length=60)
        items = [
            discord.ui.Label("Start", self.start_in, description=f"{self.timezone}, e.g. Friday 8pm"),
            discord.ui.Label("End", self.end_in, description="e.g. 10pm, 2 hours, or a date and time"),
        ]
        self.repeat_in = None
        if panel.scope != "event":
            current = (series.repeat_unit, series.repeat_interval)
            choices = repeat_choices(_local(start_ts, self.timezone))
            if current[0] != "none" and current not in [(u, i) for _, u, i in choices]:
                choices.append((series.repeat_text(), *current))
            self.repeat_in = discord.ui.Select(options=[
                discord.SelectOption(label=label, value=f"{unit}:{interval}",
                                     default=(unit, interval if unit != "none" else 1)
                                     == (current[0], current[1] if current[0] != "none" else 1))
                for label, unit, interval in choices])
            items.append(discord.ui.Label("Repeats", self.repeat_in))
        super().__init__(*items, title="When")

    async def callback(self, interaction: discord.Interaction):
        start_text, end_text = self.start_in.value, self.end_in.value
        try:
            start = parse.parse_when(start_text, self.timezone)
            # an untouched End keeps the same length, so moving the start is enough
            minutes = self.minutes if end_text == self.end_text else parse.parse_end(end_text, start)
            start_ts = int(start.replace(tzinfo=ZoneInfo(self.timezone)).timestamp())
            if start_ts + minutes * 60 <= time.time():
                raise ValueError("That event would already be over. Pick a time in the future.")
        except ValueError as err:
            log.warning("Edit time rejected: start=%r end=%r: %s", start_text, end_text, err)
            await interaction.response.send_message(f"❌ {err}", ephemeral=True)
            return
        unit, interval = self.repeat_in.values[0].split(":") if self.repeat_in else ("none", 1)
        await self.panel.save_time(interaction, start, start_ts, minutes, unit, int(interval))


LEAD_CHOICES = [None, 60, 1440, 34 * 60, 2 * 1440, 3 * 1440, 7 * 1440]  # minutes before the start


def lead_label(minutes: Optional[int]) -> str:
    return f"{parse.format_lead(minutes)} before the event" if minutes else "As soon as the last one ends"


class PostModal(discord.ui.DesignerModal):
    def __init__(self, panel: "Panel"):
        self.panel = panel
        series = panel.data.series
        self.channel_in = discord.ui.Select(
            select_type=discord.ComponentType.channel_select, channel_types=[discord.ChannelType.text],
            default_values=[discord.SelectDefaultValue(id=series.channel_id,
                                                       type=discord.SelectDefaultValueType.channel)])
        current = series.post_lead_minutes
        choices = LEAD_CHOICES if current in LEAD_CHOICES else LEAD_CHOICES + [current]
        # select values are strings; 0 stands for "as soon as the last one ends"
        self.lead_in = discord.ui.Select(options=[
            discord.SelectOption(label=lead_label(m), value=str(m or 0), default=m == current)
            for m in choices])
        items = [discord.ui.Label("Post events in", self.channel_in)]
        if series.repeat_unit == "none":
            self.lead_in = None  # a one-off posts straight away
        else:
            items.append(discord.ui.Label("Post each event", self.lead_in))
        super().__init__(*items, title="Event post")

    async def callback(self, interaction: discord.Interaction):
        if not self.channel_in.values:
            await interaction.response.send_message("❌ Pick a channel to post in.", ephemeral=True)
            return
        channel_id = self.channel_in.values[0].id
        series = self.panel.data.series
        lead = int(self.lead_in.values[0]) or None if self.lead_in else series.post_lead_minutes
        await self.panel.save_post(interaction, channel_id, lead)


class OptionsModal(discord.ui.Modal):
    def __init__(self, panel: "Panel"):
        super().__init__(title="Signup options")
        self.panel = panel
        self.options_in = discord.ui.InputText(
            label="Buttons, comma separated (~ = no thread)", style=discord.InputTextStyle.long,
            required=False, value=_options_text(panel.data.state.options), max_length=300)
        self.add_item(self.options_in)

    async def callback(self, interaction: discord.Interaction):
        try:
            options = parse.parse_options(self.options_in.value)
        except ValueError as err:
            await interaction.response.send_message(f"❌ {err}", ephemeral=True)
            return
        await self.panel.save_options(interaction, options)


class ReminderModal(discord.ui.DesignerModal):
    def __init__(self, panel: "Panel"):
        self.panel = panel
        self.reminder_in = discord.ui.Select(options=[
            discord.SelectOption(label=label, value=str(minutes),
                                 default=panel.data.reminders == ([minutes] if minutes else []))
            for label, minutes in REMINDER_CHOICES])
        tentative = panel.data.series.remind_tentative
        self.who_in = discord.ui.Select(options=[
            discord.SelectOption(label="Attendees only", value="0", default=not tentative),
            discord.SelectOption(label="Attendees and tentative", value="1", default=tentative)])
        super().__init__(discord.ui.Label("Remind", self.reminder_in),
                         discord.ui.Label("Who gets pinged", self.who_in), title="Reminders")

    async def callback(self, interaction: discord.Interaction):
        minutes = int(self.reminder_in.values[0])
        await self.panel.save_reminder(interaction, minutes, self.who_in.values[0] == "1")


class MentionsModal(discord.ui.DesignerModal):
    def __init__(self, panel: "Panel"):
        self.panel = panel
        series = panel.data.series
        picked = [discord.SelectDefaultValue(
            id=int(digits), type=discord.SelectDefaultValueType.role if amp else discord.SelectDefaultValueType.user)
            for amp, digits in re.findall(r"<@(&?)(\d+)>", series.mentions)]
        self.mentions_in = discord.ui.Select(
            select_type=discord.ComponentType.mentionable_select, default_values=picked,
            min_values=0, max_values=10, required=False)
        super().__init__(discord.ui.Label("Ping when the event posts", self.mentions_in,
                                          description="Roles or people. Leave empty for no ping."),
                         title="Event mentions")

    async def callback(self, interaction: discord.Interaction):
        values = self.mentions_in.values or []
        allowed = interaction.user.guild_permissions.mention_everyone
        blocked = [v for v in values if isinstance(v, discord.Role)
                   and (v.id == interaction.guild_id or not v.mentionable)]
        if blocked and not allowed:  # otherwise anyone could ping @everyone through the bot
            await interaction.response.send_message(
                "❌ You don't have permission to mention " + ", ".join(f"**{r.name}**" for r in blocked) + ".",
                ephemeral=True)
            return
        mentions = " ".join(f"<@&{v.id}>" if isinstance(v, discord.Role) else f"<@{v.id}>" for v in values)
        await self.panel.save_mentions(interaction, mentions)


def mentions_text(event) -> str:
    return event.mention_text() or "No one will be pinged"


def reminder_text(reminders, tentative: bool = False) -> str:
    if not reminders:
        return "No reminder"
    labels = [next((label for label, m in REMINDER_CHOICES if m == minutes), f"{minutes} minutes before")
              for minutes in reminders]
    who = "attendees and tentative" if tentative else "attendees"
    return f"{', '.join(labels)} · {who}"


def signup_text(options, tentative: bool = False) -> str:
    """The options, with a bell on the ones that get reminded."""
    reminded = ("success", "primary") if tentative else ("success",)
    return "\n".join(f"{o.emoji or '▫️'} {o.label}" + (" 🔔" if o.style in reminded else "") for o in options)


class PanelButton(discord.ui.Button):
    def __init__(self, label: str, action, style=discord.ButtonStyle.secondary):
        super().__init__(label=label, style=style)
        self.action = action

    async def callback(self, interaction: discord.Interaction):
        await self.action(interaction)


class Notice(discord.ui.DesignerView):
    """A plain line of text. A message that has shown a card can't go back to ordinary content."""

    def __init__(self, text: str):
        super().__init__(discord.ui.TextDisplay(text), store=False)


def card(blocks: list, opens) -> discord.ui.Container:
    """The accent-bar card: (text, modal) rows with an Edit button each; None draws a divider."""
    box = discord.ui.Container(color=COLOR)
    for block in blocks:
        if block is None:
            box.add_item(discord.ui.Separator())
        else:
            text, modal = block
            box.add_item(discord.ui.Section(
                discord.ui.TextDisplay(text), accessory=PanelButton("Edit", opens(modal))))
    return box
