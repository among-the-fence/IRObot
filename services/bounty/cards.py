"""Embeds for bounty cards and station notes."""
from datetime import datetime, timezone

import discord

PRIORITIES = {  # key: (label, marker, colour)
    "high": ("High", "🔴", 0xE74C3C),
    "med": ("Med", "🟡", 0xF1C40F),
    "low": ("Low", "🟢", 0x2ECC71),
}
CLOSED_COLOUR = 0x747F8D
NOTE_COLOUR = 0x3B88C3
MASTHEAD = "📰 THE STATION GAZETTE"
LIST_LIMIT = 4000


def _when(ts: int) -> datetime:
    return datetime.fromtimestamp(ts, timezone.utc)


def bounty_embed(row) -> discord.Embed:
    label, marker, colour = PRIORITIES[row["priority"]]
    status = row["status"]
    closed = status in ("done", "cancelled")
    state = {
        "open": "Open",
        "claimed": f"Picked up by <@{row['claimer_id']}>",
        "done": f"✅ Completed by <@{row['closer_id']}>",
        "cancelled": f"Cancelled by <@{row['closer_id']}>",
    }[status]
    embed = discord.Embed(
        title=f"{marker} {row['title']}", description=row["details"] or None,
        colour=CLOSED_COLOUR if closed else colour, timestamp=_when(row["created_at"]))
    embed.add_field(name="Priority", value=label)
    embed.add_field(name="Requested by", value=f"<@{row['requester_id']}>")
    if row["for_id"]:
        embed.add_field(name="For", value=f"<@{row['for_id']}>")
    embed.add_field(name="Status", value=state, inline=False)
    if closed and row["resolution"]:
        embed.add_field(name="Resolution" if status == "done" else "Reason", value=row["resolution"], inline=False)
    embed.set_footer(text=f"Bounty #{row['id']}")
    return embed


def note_embed(row) -> discord.Embed:
    retired = row["retired_by"]
    title = f"~~{row['headline']}~~" if retired else row["headline"]
    embed = discord.Embed(
        title=title, description=row["body"],
        colour=CLOSED_COLOUR if retired else NOTE_COLOUR, timestamp=_when(row["created_at"]))
    embed.set_author(name=MASTHEAD)
    footer = f"Filed by {row['author_name']}"
    if retired:
        footer += f" • No longer applies (marked by {retired})"
    embed.set_footer(text=footer)
    return embed


def list_embed(rows) -> discord.Embed:
    lines, used = [], 0
    for i, row in enumerate(rows):
        link = f"https://discord.com/channels/{row['guild_id']}/{row['channel_id']}/{row['message_id']}"
        who = f"<@{row['claimer_id']}>" if row["claimer_id"] else "open"
        line = f"{PRIORITIES[row['priority']][1]} [#{row['id']}]({link}) {row['title']} · {who}"
        if used + len(line) + 1 > LIST_LIMIT:
            lines.append(f"…and {len(rows) - i} more")
            break
        lines.append(line)
        used += len(line) + 1
    return discord.Embed(title="Bounty board", description="\n".join(lines))
