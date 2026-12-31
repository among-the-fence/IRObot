"""The event post: one embed showing time, description and who's RSVP'd to what."""
from typing import Dict, List

import discord

from services.events.store import Event, Occurrence, Option

COLOR = 0xF1C40F
FIELD_LIMIT = 1024


def _names(user_ids: List[int]) -> str:
    if not user_ids:
        return "–"
    shown, length = [], 0
    for i, uid in enumerate(user_ids):
        mention = f"<@{uid}>"
        remaining = len(user_ids) - i
        # keep room for a "+N more" tail
        if length + len(mention) + 1 > FIELD_LIMIT - 12 and remaining > 0:
            shown.append(f"+{remaining} more")
            break
        shown.append(mention)
        length += len(mention) + 1
    return "\n".join(shown)


def build_embed(event: Event, occ: Occurrence, options: List[Option],
                rsvps: Dict[int, List[int]], creator_name: str) -> discord.Embed:
    embed = discord.Embed(title=event.title, description=event.description or None, color=COLOR)
    embed.add_field(
        name="Time",
        value=f"<t:{occ.start_ts}:F> - <t:{occ.end_ts}:t>\n<t:{occ.start_ts}:R>",
        inline=False,
    )
    for opt in options:
        users = rsvps.get(opt.id, [])
        prefix = f"{opt.emoji} " if opt.emoji else ""
        embed.add_field(name=f"{prefix}{opt.label} ({len(users)})", value=_names(users), inline=True)
    embed.set_footer(text=f"Created by {creator_name} • {event.repeat_text()}")
    return embed
