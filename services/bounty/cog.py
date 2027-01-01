"""/bounty, /note and /board commands."""
import logging
from typing import Optional

import discord

from services.bounty import cards, store
from services.bounty.views import BountyView, NoteView

log = logging.getLogger(__name__)

THREAD_ARCHIVE_MINUTES = 10080  # 7 days, Discord's longest
THREAD_EXISTS = 160004  # Discord error code

PRIORITY_CHOICES = [discord.OptionChoice(name=label, value=key) for key, (label, _m, _c) in cards.PRIORITIES.items()]


class TextModal(discord.ui.DesignerModal):
    """A one-line heading plus a longer body, handed to `submit`."""

    def __init__(self, submit, *, title: str, heading_label: str, heading_hint: str,
                 body_label: str, body_hint: str, body_required: bool, body_max: int):
        self.heading_in = discord.ui.InputText(placeholder=heading_hint, max_length=100)
        self.body_in = discord.ui.InputText(
            style=discord.InputTextStyle.long, placeholder=body_hint,
            required=body_required, max_length=body_max)
        super().__init__(discord.ui.Label(heading_label, self.heading_in),
                         discord.ui.Label(body_label, self.body_in), title=title)
        self.submit = submit

    async def callback(self, interaction: discord.Interaction):
        await self.submit(interaction, (self.heading_in.value or "").strip(), (self.body_in.value or "").strip())


class CloseModal(discord.ui.DesignerModal):
    """Optional closing comment. Dismissing the form leaves the bounty as it was."""

    def __init__(self, submit, *, action: str):
        done = action == "complete"
        self.comment_in = discord.ui.InputText(
            style=discord.InputTextStyle.long, required=False, max_length=500,
            placeholder="What did you do? Anything to watch out for?" if done else "Why is it being cancelled?")
        super().__init__(discord.ui.Label("Resolution note" if done else "Reason", self.comment_in),
                         title="Complete bounty" if done else "Cancel bounty")
        self.submit = submit

    async def callback(self, interaction: discord.Interaction):
        await self.submit(interaction, (self.comment_in.value or "").strip())


class BountyCog(discord.Cog):
    bounty = discord.SlashCommandGroup("bounty", "Ask for jobs to be done, and pick them up")
    board = discord.SlashCommandGroup(
        "board", "Bounty board settings",
        default_member_permissions=discord.Permissions(manage_guild=True))

    def __init__(self, bot: discord.Bot, db):
        self.bot = bot
        self.db = db
        store.migrate(db)
        self._started = False

    @discord.Cog.listener()
    async def on_ready(self):
        if self._started:  # on_ready fires again after every reconnect
            return
        self._started = True
        for kind, row in await self.db.run(store.live_cards):
            self.bot.add_view(self._view(kind, row), message_id=row["message_id"])

    def _view(self, kind: str, row):
        if kind == "note":
            return None if row["retired_by"] else NoteView(self.handle_note, row["id"])
        if row["status"] in ("done", "cancelled"):
            return None
        return BountyView(self.handle_bounty, row["id"], row["status"])

    async def _target(self, guild_id: int, kind: str, fallback_id: int):
        """The configured channel for this kind of card, else the one the command was used in."""
        channel_id = await self.db.run(store.get_channel, guild_id, kind) or fallback_id
        return self.bot.get_channel(channel_id) or await self.bot.fetch_channel(channel_id)

    async def _publish(self, interaction, kind: str, create, fields: dict, typed: str, **send_args):
        """Save the item, post its card, and undo the save if Discord refuses the post."""
        await interaction.response.defer(ephemeral=True)
        item_id = None
        try:
            channel = await self._target(interaction.guild_id, kind, interaction.channel_id)
            item_id = await self.db.run(create, guild_id=interaction.guild_id, channel_id=channel.id, **fields)
            row = await self.db.run(store.get, kind, item_id)
            embed = cards.note_embed(row) if kind == "note" else cards.bounty_embed(row)
            message = await channel.send(embed=embed, view=self._view(kind, row), **send_args)
        except discord.HTTPException as err:
            log.warning("Could not post %s card: %s", kind, err)
            if item_id is not None:
                await self.db.run(store.delete, kind, item_id)
            await interaction.followup.send(
                f"❌ I couldn't post that ({err.text}). Check my permissions in the channel. "
                f"Your text:\n{typed}"[:2000], ephemeral=True)
            return
        await self.db.run(store.set_message, kind, item_id, message.id)
        await interaction.followup.send(f"✅ Posted: {message.jump_url}", ephemeral=True)

    @bounty.command(name="new", description="Post a job for someone to pick up")
    @discord.option("priority", str, description="How urgent is it?", choices=PRIORITY_CHOICES)
    @discord.option("for", discord.Member, parameter_name="for_user", description="Ping someone who usually handles this",
                    required=False)
    async def new(self, ctx: discord.ApplicationContext, priority: str, for_user: Optional[discord.Member] = None):
        for_id = for_user.id if for_user else None

        async def submit(interaction, title, details):
            send_args = {}
            if for_id:
                send_args = {"content": f"<@{for_id}>, a bounty for you:",
                             "allowed_mentions": discord.AllowedMentions(
                                 everyone=False, roles=False, users=[discord.Object(for_id)])}
            await self._publish(
                interaction, "bounty", store.create_bounty,
                dict(priority=priority, title=title, details=details,
                     requester_id=interaction.user.id, for_id=for_id),
                f"{title}\n{details}", **send_args)

        await ctx.send_modal(TextModal(
            submit, title="New bounty", heading_label="What needs doing?",
            heading_hint="Automate the greenhouse sunshades", body_label="Details",
            body_hint="Where it is, what it should do", body_required=False, body_max=1000))

    @bounty.command(name="list", description="Show unfinished bounties")
    async def list_bounties(self, ctx: discord.ApplicationContext):
        rows = await self.db.run(store.open_bounties, ctx.guild_id)
        if not rows:
            await ctx.respond("The board is empty. Add one with `/bounty new`.", ephemeral=True)
            return
        await ctx.respond(embed=cards.list_embed(rows), ephemeral=True)

    @discord.slash_command(name="note", description="Leave a station note for everyone")
    async def note(self, ctx: discord.ApplicationContext):
        async def submit(interaction, headline, body):
            await self._publish(
                interaction, "note", store.create_note,
                dict(headline=headline, body=body, author_id=interaction.user.id,
                     author_name=interaction.user.display_name),
                f"{headline}\n{body}")

        await ctx.send_modal(TextModal(
            submit, title="Station note", heading_label="Headline", heading_hint="Hab pressure is now 100 kPa",
            body_label="Note", body_hint="Set your suits accordingly", body_required=True, body_max=2000))

    @board.command(name="channels", description="Choose where bounties and notes are posted")
    @discord.option("bounties", discord.TextChannel, description="Channel for bounty cards", required=False)
    @discord.option("notes", discord.TextChannel, description="Channel for station notes", required=False)
    async def channels(self, ctx: discord.ApplicationContext, bounties: Optional[discord.TextChannel] = None,
                       notes: Optional[discord.TextChannel] = None):
        for kind, channel in (("bounty", bounties), ("note", notes)):
            if channel:
                await self.db.run(store.set_channel, ctx.guild_id, kind, channel.id)
        lines = []
        for kind, name in (("bounty", "Bounties"), ("note", "Notes")):
            channel_id = await self.db.run(store.get_channel, ctx.guild_id, kind)
            lines.append(f"{name}: " + (f"<#{channel_id}>" if channel_id else "wherever the command is used"))
        await ctx.respond("\n".join(lines), ephemeral=True)

    @staticmethod
    def _is_manager(user) -> bool:
        perms = getattr(user, "guild_permissions", None)
        return bool(perms and perms.manage_guild)

    async def handle_bounty(self, interaction: discord.Interaction, bounty_id: int, action: str):
        if action not in ("complete", "cancel"):
            await self._apply(interaction, bounty_id, action)
            return
        # Refuse before showing the form, so nobody types a comment that will be thrown away.
        row = await self.db.run(store.get, "bounty", bounty_id)
        refusal = store.refusal_for(row, action, interaction.user.id, self._is_manager(interaction.user))
        if refusal:
            await interaction.response.send_message(refusal, ephemeral=True)
            return

        async def submit(modal_interaction, comment):
            await self._apply(modal_interaction, bounty_id, action, comment)

        await interaction.response.send_modal(CloseModal(submit, action=action))

    async def _apply(self, interaction: discord.Interaction, bounty_id: int, action: str, comment: str = ""):
        row, refusal = await self.db.run(
            store.act, bounty_id, action, interaction.user.id, self._is_manager(interaction.user), comment)
        if refusal:
            # it may have changed while the form was open, so hand the comment back
            text = f"{refusal}\nYour comment:\n{comment}" if comment else refusal
            await interaction.response.send_message(text, ephemeral=True)
            return
        await interaction.response.edit_message(embed=cards.bounty_embed(row), view=self._view("bounty", row))
        if action in ("complete", "cancel"):
            await self._announce(interaction, row, comment)

    async def _announce(self, interaction: discord.Interaction, row, comment: str):
        """Post the closing comment, and tell the requester about a completion, in a thread under the card."""
        closer, requester = interaction.user.id, row["requester_id"]
        ping = row["status"] == "done" and closer != requester
        if not ping and not comment:
            return
        verb = "completed" if row["status"] == "done" else "cancelled"
        text = (f"✅ <@{requester}>, <@{closer}> completed your bounty #{row['id']}." if ping
                else f"<@{closer}> {verb} bounty #{row['id']}.")
        if comment:
            text += "\n" + "\n".join(f"> {line}" for line in comment.splitlines())
        send_args = dict(allowed_mentions=discord.AllowedMentions(
            everyone=False, roles=False, users=[discord.Object(requester)] if ping else []))
        try:
            await (await self._thread(interaction.message, row)).send(text[:2000], **send_args)
        except discord.DiscordException as err:
            # no thread permission, or the card is somewhere that can't have one
            log.warning("No thread for bounty %s, replying instead: %s", row["id"], err)
            try:
                await interaction.message.reply(text[:2000], **send_args)
            except discord.HTTPException as reply_err:
                log.warning("Could not announce bounty %s: %s", row["id"], reply_err)

    async def _thread(self, message: discord.Message, row):
        try:
            return await message.create_thread(
                name=f"#{row['id']} {row['title']}"[:100], auto_archive_duration=THREAD_ARCHIVE_MINUTES)
        except discord.HTTPException as err:
            if err.code != THREAD_EXISTS:
                raise
            # someone already started one; a message's thread shares its id
            return await self.bot.fetch_channel(message.id)

    async def handle_note(self, interaction: discord.Interaction, note_id: int, action: str):
        row = await self.db.run(store.retire_note, note_id, interaction.user.display_name)
        if row is None:
            await interaction.response.send_message("That note no longer exists.", ephemeral=True)
            return
        await interaction.response.edit_message(embed=cards.note_embed(row), view=None)
