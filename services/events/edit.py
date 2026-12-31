"""The private panels for editing events. Changes are saved as they're made.

Scopes: "event" is one date in a repeating series, "series" is everything posted from now on,
and "oneoff" is an event that doesn't repeat."""
from datetime import datetime
from typing import Optional

import discord

from services.events import store
from services.events.cards import (PANEL_TIMEOUT_SECONDS, DetailsModal, MentionsModal, Notice, OptionsModal, PanelButton,
                                   PanelData, PostModal, ReminderModal, TimeModal, card, lead_label,
                                   mentions_text,
                                   reminder_text, signup_text)


def load_panel(conn, event_id: int, occ_id: Optional[int] = None) -> Optional[PanelData]:
    """occ_id picks one event; without it, the current one. None if it's gone or over."""
    if occ_id is None:
        live = store.current_occurrence(conn, event_id)
        occ_id = live.id if live else None
    state = store.load_state(conn, occ_id) if occ_id else None
    if not state or state.occ.status == "finished":
        return None
    return PanelData(state, store.get_event(conn, event_id), store.list_reminders(conn, event_id),
                     store.next_start(conn, event_id))


def panel_blocks(data: PanelData, scope: str) -> list:
    """The card's rows as (text, modal opened by its Edit button). None draws a divider."""
    state, series = data.state, data.series
    occ = state.occ
    when = f"<t:{occ.start_ts}:F> - <t:{occ.end_ts}:t>"
    if scope == "event":
        return [
            (f"## {state.event.title}\n{state.event.description}\n-# Changes here apply to this event only.",
             DetailsModal),
            None,
            (f"**Time**\n{when}\n-# Part of {series.title} · {series.repeat_text()}", TimeModal),
        ]
    if scope == "series":
        upcoming = f"Next <t:{data.next_start}:F>" if data.next_start else "No more events"
        head = [
            (f"## {series.title}\n-# Series · changes apply to events posted from now on.\n{series.description}",
             DetailsModal),
            None,
            (f"**When**\n{series.repeat_text()}\n{upcoming}", TimeModal),
            None,
            (f"**Event post**\nPosts to <#{series.channel_id}>\n"
             f"{lead_label(series.post_lead_minutes)}", PostModal),
        ]
    else:
        head = [
            (f"## {state.event.title}\n{state.event.description}", DetailsModal),
            None,
            (f"**Time**\n{when}\n-# {series.repeat_text()}", TimeModal),
        ]
    if scope == "series" or occ.status == "pending":  # a posted one-off has no ping left to change
        head += [None, (f"**Event mentions**\n{mentions_text(series)}", MentionsModal)]
    note = "\n-# Also applies to the event already posted." if scope == "series" else ""
    return head + [
        None,
        (f"**Reminders**\n{reminder_text(data.reminders, series.remind_tentative)}{note}", ReminderModal),
        None,
        (f"**Signup options**\n{signup_text(state.options, series.remind_tentative)}{note}", OptionsModal),
    ]


class ConfirmDelete(discord.ui.DesignerView):
    def __init__(self, panel: "EditPanel"):
        warning = ("This deletes the series, its current post and thread, and **all future events**."
                   if panel.scope == "series" else "This deletes the event, its post and its thread.")

        async def confirm(interaction):
            await interaction.response.defer()
            await panel.service.delete_event(panel.event_id)
            await interaction.edit_original_response(view=Notice("Event deleted."))

        async def keep(interaction):
            await interaction.response.edit_message(view=EditPanel(
                panel.service, panel.data, panel.scope, back_to=panel.back_to))

        super().__init__(
            discord.ui.TextDisplay(warning),
            discord.ui.ActionRow(PanelButton("Delete event", confirm, discord.ButtonStyle.danger),
                                 PanelButton("Cancel", keep)),
            timeout=60)


class EditPanel(discord.ui.DesignerView):
    def __init__(self, service, data: PanelData, scope: str, back_to: Optional[int] = None):
        super().__init__(timeout=PANEL_TIMEOUT_SECONDS)
        self.service, self.event_id = service, data.series.id
        self.data, self.scope = data, scope
        self.occ_id = data.state.occ.id if scope == "event" else None
        self.back_to = back_to  # the single event this series panel was opened from
        self._build()

    def _opens(self, modal):
        async def show(interaction):
            await interaction.response.send_modal(modal(self))
        return show

    def _build(self) -> None:
        self.clear_items()
        self.add_item(card(panel_blocks(self.data, self.scope), self._opens))

        buttons = []
        if self.scope == "event":
            buttons.append(PanelButton("Edit series", self._open_series))
        else:
            if self.back_to:
                buttons.append(PanelButton("Back", self._back))
            buttons.append(PanelButton("Delete", self._delete, discord.ButtonStyle.danger))
        self.add_item(discord.ui.ActionRow(*buttons))

    async def _show(self, interaction, scope: str, occ_id=None, back_to=None) -> None:
        data = await self.service.db.run(load_panel, self.event_id, occ_id)
        view = EditPanel(self.service, data, scope, back_to) if data else Notice("That event is gone.")
        await interaction.response.edit_message(view=view)

    async def _open_series(self, interaction: discord.Interaction) -> None:
        await self._show(interaction, "series", back_to=self.occ_id)

    async def _back(self, interaction: discord.Interaction) -> None:
        await self._show(interaction, "event", occ_id=self.back_to)

    async def _delete(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(view=ConfirmDelete(self))

    async def save_details(self, interaction, title: str, description: str) -> None:
        if self.scope == "event":
            await self.apply(interaction, lambda c: store.set_override(c, self.occ_id, title, description))
        else:
            await self.apply(interaction, lambda c: store.update_series_details(
                c, self.event_id, title, description))

    async def save_time(self, interaction, start: datetime, start_ts: int, minutes: int,
                        unit: str, interval: int) -> None:
        if self.scope == "event":
            await self.apply(interaction, lambda c: store.move_occurrence(
                c, self.occ_id, start_ts, start_ts + minutes * 60))
        else:
            await self.apply(interaction, lambda c: store.reschedule_series(
                c, self.event_id, anchor_local=start, repeat_unit=unit, repeat_interval=interval,
                duration_minutes=minutes))

    async def save_post(self, interaction, channel_id: int, lead: Optional[int]) -> None:
        await self.apply(interaction, lambda c: store.set_posting(c, self.event_id, channel_id, lead))

    async def save_mentions(self, interaction, mentions: str) -> None:
        await self.apply(interaction, lambda c: store.set_mentions(c, self.event_id, mentions))

    async def save_options(self, interaction, options) -> None:
        await self.apply(interaction, lambda c: store.replace_options(c, self.event_id, options),
                         buttons_changed=True)

    async def save_reminder(self, interaction, minutes: int, tentative: bool) -> None:
        def change(conn):
            store.set_reminder(conn, self.event_id, minutes)
            store.set_remind_tentative(conn, self.event_id, tentative)
        await self.apply(interaction, change)

    async def apply(self, interaction: discord.Interaction, change, *, buttons_changed: bool = False) -> None:
        """Save a change, update the event post, then redraw this panel."""
        await interaction.response.defer()
        current = await self.service.db.run(load_panel, self.event_id, self.occ_id)
        if not current:
            await interaction.edit_original_response(view=Notice("That event is over or was deleted."))
            return
        occ = current.state.occ
        before = await self.service.db.run(store.thread_member_ids, occ.id)
        await self.service.db.run(change)
        self.data = await self.service.db.run(load_panel, self.event_id, self.occ_id)
        await self.service.refresh_message(occ.id, buttons=buttons_changed)
        if buttons_changed:
            await self.service.sync_thread(occ, before)
        self._build()
        await interaction.edit_original_response(view=self)


class PickEventSelect(discord.ui.Select):
    def __init__(self, service, events):
        super().__init__(placeholder="Pick an event", options=[
            discord.SelectOption(label=e.title[:100], value=str(e.id), description=e.repeat_text()[:100])
            for e in events])
        self.service = service

    async def callback(self, interaction: discord.Interaction):
        data = await self.service.db.run(load_panel, int(self.values[0]))
        if not data:
            await interaction.response.edit_message(view=Notice("That event is gone."))
            return
        scope = "oneoff" if data.series.repeat_unit == "none" else "series"
        await interaction.response.edit_message(view=EditPanel(self.service, data, scope))


class PickEventView(discord.ui.DesignerView):
    def __init__(self, service, events):
        super().__init__(discord.ui.TextDisplay("Which one?"),
                         discord.ui.ActionRow(PickEventSelect(service, events)),
                         timeout=PANEL_TIMEOUT_SECONDS)
