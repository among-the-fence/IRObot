"""Persistent button views. Stable custom_ids and no timeout, so cards keep working after a restart
once their view is re-registered."""
import discord


class CardButton(discord.ui.Button):
    def __init__(self, handler, item_id: int, prefix: str, action: str, label: str, style, disabled=False):
        super().__init__(label=label, style=style, disabled=disabled, custom_id=f"{prefix}:{item_id}:{action}")
        self.handler, self.item_id, self.action = handler, item_id, action

    async def callback(self, interaction: discord.Interaction):
        await self.handler(interaction, self.item_id, self.action)


class BountyView(discord.ui.View):
    def __init__(self, handler, bounty_id: int, status: str):
        super().__init__(timeout=None)
        claimed = status == "claimed"
        for action, label, style, disabled in (
                ("claim", "Claim", discord.ButtonStyle.primary, claimed),
                ("release", "Release", discord.ButtonStyle.secondary, not claimed),
                ("complete", "Complete", discord.ButtonStyle.success, False),
                ("cancel", "Cancel", discord.ButtonStyle.danger, False)):
            self.add_item(CardButton(handler, bounty_id, "bty", action, label, style, disabled))


class NoteView(discord.ui.View):
    def __init__(self, handler, note_id: int):
        super().__init__(timeout=None)
        self.add_item(CardButton(handler, note_id, "note", "retire", "No longer applies",
                                 discord.ButtonStyle.secondary))
