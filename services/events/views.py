"""Persistent button views. Every item has a stable custom_id (evt:<occurrence>:<action>) and the
view has no timeout, so the buttons keep working after a restart once the view is re-registered."""
from typing import List

import discord

from services.events.store import Option

_STYLES = {
    "success": discord.ButtonStyle.success,
    "danger": discord.ButtonStyle.danger,
    "primary": discord.ButtonStyle.primary,
    "secondary": discord.ButtonStyle.secondary,
}


class RsvpButton(discord.ui.Button):
    def __init__(self, service, occ_id: int, option: Option):
        # Emoji-only and grey, like Apollo (a ❌ on a red button disappears). Custom options have
        # no emoji, so they keep their text and colour.
        super().__init__(
            label=None if option.emoji else option.label, emoji=option.emoji or None,
            style=discord.ButtonStyle.secondary if option.emoji
            else _STYLES.get(option.style, discord.ButtonStyle.secondary),
            custom_id=f"evt:{occ_id}:o{option.id}", row=0,
        )
        self.service, self.occ_id, self.option_id = service, occ_id, option.id

    async def callback(self, interaction: discord.Interaction):
        await self.service.handle_rsvp(interaction, self.occ_id, self.option_id)


class EditButton(discord.ui.Button):
    def __init__(self, service, occ_id: int):
        super().__init__(label="Edit", style=discord.ButtonStyle.primary,
                         custom_id=f"evt:{occ_id}:edit", row=1)
        self.service, self.occ_id = service, occ_id

    async def callback(self, interaction: discord.Interaction):
        await self.service.handle_edit(interaction, self.occ_id)


class DeleteButton(discord.ui.Button):
    def __init__(self, service, occ_id: int):
        super().__init__(label="Delete", style=discord.ButtonStyle.danger,
                         custom_id=f"evt:{occ_id}:delete", row=1)
        self.service, self.occ_id = service, occ_id

    async def callback(self, interaction: discord.Interaction):
        await self.service.handle_delete(interaction, self.occ_id)


class RsvpView(discord.ui.View):
    def __init__(self, service, occ_id: int, options: List[Option]):
        super().__init__(timeout=None)
        for option in options:
            self.add_item(RsvpButton(service, occ_id, option))
        self.add_item(EditButton(service, occ_id))
        self.add_item(DeleteButton(service, occ_id))


class ConfirmDeleteView(discord.ui.View):
    """Ephemeral confirmation so a stray click can't wipe a whole series."""

    def __init__(self, service, event_id: int):
        super().__init__(timeout=60)
        self.service, self.event_id = service, event_id

    @discord.ui.button(label="Delete event", style=discord.ButtonStyle.danger)
    async def confirm(self, button: discord.ui.Button, interaction: discord.Interaction):
        await self.service.delete_event(self.event_id)
        await interaction.response.edit_message(content="Event deleted.", view=None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, button: discord.ui.Button, interaction: discord.Interaction):
        await interaction.response.edit_message(content="Kept it.", view=None)
