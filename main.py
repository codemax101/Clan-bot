
import os
import re
import time
import logging
import asyncio
import sqlite3
import webserver
import discord
from discord import app_commands
from dotenv import load_dotenv

# ================= CONFIGURATION =================

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))

TOKEN = (os.getenv("DISCORD_TOKEN") or "").strip()
GUILD_ID = os.getenv("GUILD_ID", "").strip()
DB_PATH = os.getenv("CLAN_DB", os.path.join(BASE_DIR, "clans.db"))

NAME_RE = re.compile(r"[A-Za-z0-9 _-]{3,24}")

# ================= DATABASE =================

db = sqlite3.connect(DB_PATH)
db.row_factory = sqlite3.Row
db.execute("PRAGMA foreign_keys = ON")

db.executescript("""
CREATE TABLE IF NOT EXISTS clans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id INTEGER NOT NULL,
    name TEXT NOT NULL COLLATE NOCASE,
    description TEXT NOT NULL,
    leader_id INTEGER NOT NULL,
    role_id INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    UNIQUE(guild_id, name)
);

CREATE TABLE IF NOT EXISTS members (
    guild_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    clan_id INTEGER NOT NULL REFERENCES clans(id) ON DELETE CASCADE,
    joined_at INTEGER NOT NULL,
    PRIMARY KEY(guild_id, user_id)
);
""")
db.commit()


def one(sql, *args):
    return db.execute(sql, args).fetchone()


def rows(sql, *args):
    return db.execute(sql, args).fetchall()


def run(sql, *args):
    with db:
        return db.execute(sql, args)


def clan_by_name(guild_id, name):
    return one(
        "SELECT * FROM clans WHERE guild_id=? AND name=?",
        guild_id, name
    )


def clan_of(guild_id, user_id):
    return one("""
        SELECT c.*
        FROM clans c
        JOIN members m ON m.clan_id = c.id
        WHERE m.guild_id=? AND m.user_id=?
    """, guild_id, user_id)


def member_ids(clan_id):
    return [
        r["user_id"] for r in rows(
            "SELECT user_id FROM members WHERE clan_id=? ORDER BY joined_at",
            clan_id
        )
    ]


def ranked_clans(guild_id):
    return rows("""
        SELECT c.*, COUNT(m.user_id) AS size
        FROM clans c
        LEFT JOIN members m ON m.clan_id=c.id
        WHERE c.guild_id=?
        GROUP BY c.id
        ORDER BY size DESC, c.created_at ASC
    """, guild_id)


def add_member(guild_id, user_id, clan_id):
    run(
        "INSERT INTO members VALUES (?, ?, ?, ?)",
        guild_id, user_id, clan_id, int(time.time())
    )


# ================= BOT SETUP =================

intents = discord.Intents.default()
intents.members = True


class ClanBot(discord.Client):

    def __init__(self):
        super().__init__(
            intents=intents,
            allowed_mentions=discord.AllowedMentions.none()
        )
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        self.tree.add_command(clan)

        if GUILD_ID:
            guild = discord.Object(id=int(GUILD_ID))

            # Copy global commands to this server
            self.tree.copy_global_to(guild=guild)

            synced = await self.tree.sync(guild=guild)

            print(
                f"SUCCESS: Synced {len(synced)} commands "
                f"to guild {GUILD_ID}"
            )

        else:
            synced = await self.tree.sync()

            print(
                f"SUCCESS: Synced {len(synced)} global commands"
            )


bot = ClanBot()

clan = app_commands.Group(
    name="clan",
    description="Create and manage clans",
    guild_only=True
)

lock = asyncio.Lock()


# ================= HELPERS =================

async def reply(interaction, message=None, **kwargs):
    await interaction.followup.send(message, **kwargs)


async def clan_autocomplete(interaction, current: str):
    found = [
        c["name"]
        for c in ranked_clans(interaction.guild_id)
        if current.lower() in c["name"].lower()
    ]

    return [
        app_commands.Choice(name=name, value=name)
        for name in found[:25]
    ]


async def take_role(guild, member, role_id):
    role = guild.get_role(role_id)

    if role and member:
        await member.remove_roles(
            role,
            reason="Left clan"
        )


async def delete_clan(guild, row):
    role = guild.get_role(row["role_id"])

    if role:
        await role.delete(reason="Clan disbanded")

    run(
        "DELETE FROM clans WHERE id=?",
        row["id"]
    )


def is_leader(guild_id, user_id):
    row = clan_of(guild_id, user_id)

    return row if row and row["leader_id"] == user_id else None


# ================= CREATE CLAN =================

@clan.command(
    name="create",
    description="Create a new clan and become its leader"
)
@app_commands.describe(
    name="Clan name (3-24 characters)",
    description="Clan description",
    color="Hex colour, for example #ff8800"
)
async def create(
    interaction: discord.Interaction,
    name: str,
    description: app_commands.Range[str, 1, 200] = "No description yet.",
    color: str = None
):
    await interaction.response.defer(ephemeral=True)

    guild = interaction.guild
    user = interaction.user

    name = " ".join(name.split())

    async with lock:

        if not NAME_RE.fullmatch(name):
            return await reply(
                interaction,
                "❌ Clan names must contain 3-24 letters, numbers, spaces, - or _."
            )

        if clan_of(guild.id, user.id):
            return await reply(
                interaction,
                "❌ You are already in a clan. Leave your current clan first."
            )

        if clan_by_name(guild.id, name):
            return await reply(
                interaction,
                "❌ A clan with this name already exists."
            )

        if any(r.name.lower() == name.lower() for r in guild.roles):
            return await reply(
                interaction,
                "❌ This name is already being used by a server role."
            )

        try:
            colour = (
                discord.Colour.from_str(color)
                if color else discord.Colour.random()
            )
        except (ValueError, TypeError):
            return await reply(
                interaction,
                "❌ Invalid colour. Example: `#ff8800`"
            )

        role = await guild.create_role(
            name=name,
            colour=colour,
            permissions=discord.Permissions.none(),
            reason=f"Clan founded by {user}"
        )

        try:
            await user.add_roles(role, reason="Founded clan")

            with db:
                cur = db.execute("""
                    INSERT INTO clans
                    (guild_id, name, description, leader_id, role_id, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                """, (
                    guild.id,
                    name,
                    description,
                    user.id,
                    role.id,
                    int(time.time())
                ))

                db.execute(
                    "INSERT INTO members VALUES (?, ?, ?, ?)",
                    (guild.id, user.id, cur.lastrowid, int(time.time()))
                )

        except Exception:
            await role.delete(reason="Clan creation failed")
            raise

    await reply(
        interaction,
        f"⚔️ {user.mention} founded **{name}**!\n"
        f"Clan role: {role.mention}"
    )


# ================= JOIN CLAN =================

@clan.command(description="Join an existing clan")
@app_commands.autocomplete(name=clan_autocomplete)
async def join(interaction: discord.Interaction, name: str):

    await interaction.response.defer(ephemeral=True)

    guild = interaction.guild
    user = interaction.user

    async with lock:

        row = clan_by_name(guild.id, name)

        if not row:
            return await reply(interaction, "❌ Clan not found.")

        if clan_of(guild.id, user.id):
            return await reply(
                interaction,
                "❌ You are already in a clan."
            )

        role = guild.get_role(row["role_id"])

        if not role:
            return await reply(
                interaction,
                "❌ Clan role is missing. Contact a server manager."
            )

        await user.add_roles(role, reason="Joined clan")
        add_member(guild.id, user.id, row["id"])

    await reply(
        interaction,
        f"⚔️ {user.mention} joined **{row['name']}**!"
    )


# ================= LEAVE CLAN =================

@clan.command(description="Leave your current clan")
async def leave(interaction: discord.Interaction):

    await interaction.response.defer(ephemeral=True)

    guild = interaction.guild
    user = interaction.user

    async with lock:

        row = clan_of(guild.id, user.id)

        if not row:
            return await reply(interaction, "❌ You are not in a clan.")

        if row["leader_id"] == user.id:
            return await reply(
                interaction,
                "❌ Leaders must transfer leadership or disband their clan first."
            )

        await take_role(guild, user, row["role_id"])

        run(
            "DELETE FROM members WHERE guild_id=? AND user_id=?",
            guild.id, user.id
        )

    await reply(
        interaction,
        f"✅ You left **{row['name']}**."
    )


# ================= KICK MEMBER =================

@clan.command(description="Remove a member from your clan")
async def kick(
    interaction: discord.Interaction,
    member: discord.Member
):

    await interaction.response.defer(ephemeral=True)

    guild = interaction.guild
    user = interaction.user

    async with lock:

        row = is_leader(guild.id, user.id)

        if not row:
            return await reply(
                interaction,
                "❌ Only clan leaders can kick members."
            )

        if member.id == user.id or member.id not in member_ids(row["id"]):
            return await reply(
                interaction,
                "❌ Select another member of your clan."
            )

        await take_role(guild, member, row["role_id"])

        run(
            "DELETE FROM members WHERE guild_id=? AND user_id=?",
            guild.id, member.id
        )

    await reply(
        interaction,
        f"👢 {member.mention} was kicked from **{row['name']}**."
    )


# ================= TRANSFER LEADERSHIP =================

@clan.command(description="Transfer your clan leadership")
async def transfer(
    interaction: discord.Interaction,
    member: discord.Member
):

    await interaction.response.defer(ephemeral=True)

    guild = interaction.guild
    user = interaction.user

    async with lock:

        row = is_leader(guild.id, user.id)

        if not row:
            return await reply(
                interaction,
                "❌ Only clan leaders can transfer leadership."
            )

        if member.id == user.id or member.id not in member_ids(row["id"]):
            return await reply(
                interaction,
                "❌ Select another member of your clan."
            )

        run(
            "UPDATE clans SET leader_id=? WHERE id=?",
            member.id, row["id"]
        )

    await reply(
        interaction,
        f"👑 {member.mention} is now the leader of **{row['name']}**!"
    )


# ================= DISBAND CLAN =================

@clan.command(description="Disband a clan")
@app_commands.autocomplete(name=clan_autocomplete)
async def disband(
    interaction: discord.Interaction,
    name: str
):

    await interaction.response.defer(ephemeral=True)

    guild = interaction.guild

    async with lock:

        row = clan_by_name(guild.id, name)

        if not row:
            return await reply(interaction, "❌ Clan not found.")

        if (
            row["leader_id"] != interaction.user.id
            and not interaction.user.guild_permissions.manage_guild
        ):
            return await reply(
                interaction,
                "❌ Only the clan leader or a server manager can disband it."
            )

        await delete_clan(guild, row)

    await reply(
        interaction,
        f"💥 **{row['name']}** has been disbanded!"
    )


# ================= CLAN LEADERBOARD =================

@clan.command(name="list", description="Show all clans ranked by members")
async def list_clans(
    interaction: discord.Interaction,
    page: app_commands.Range[int, 1] = 1
):

    await interaction.response.defer()

    clans = ranked_clans(interaction.guild_id)

    if not clans:
        return await reply(
            interaction,
            "🏰 No clans exist yet. Create one using `/clan create`."
        )

    pages = (len(clans) + 9) // 10
    page = min(page, pages)

    start = (page - 1) * 10

    lines = []

    for i, c in enumerate(clans[start:start + 10], start + 1):

        name = discord.utils.escape_markdown(c["name"])

        lines.append(
            f"**#{i} {name}**\n"
            f"👥 Members: **{c['size']}**\n"
            f"👑 Leader: <@{c['leader_id']}>"
        )

    embed = discord.Embed(
        title="🏰 Clan Leaderboard",
        description="\n\n".join(lines),
        colour=discord.Colour.gold()
    )

    embed.set_footer(
        text=f"Page {page}/{pages} • Total clans: {len(clans)}"
    )

    await reply(interaction, embed=embed)


# ================= CLAN INFORMATION =================

@clan.command(description="View clan information and statistics")
@app_commands.autocomplete(name=clan_autocomplete)
async def info(
    interaction: discord.Interaction,
    name: str = None
):

    await interaction.response.defer()

    guild = interaction.guild
    gid = guild.id

    row = (
        clan_by_name(gid, name)
        if name else clan_of(gid, interaction.user.id)
    )

    if not row:
        return await reply(
            interaction,
            "❌ Clan not found. Provide a clan name or join a clan first."
        )

    ids = member_ids(row["id"])
    clans = ranked_clans(gid)

    rank = next(
        i for i, c in enumerate(clans, 1)
        if c["id"] == row["id"]
    )

    total = sum(c["size"] for c in clans)

    week_ago = int(time.time()) - 7 * 86400

    new_members = one("""
        SELECT COUNT(*) AS n
        FROM members
        WHERE clan_id=? AND joined_at>=?
    """, row["id"], week_ago)["n"]

    role = guild.get_role(row["role_id"])

    embed = discord.Embed(
        title=f"⚔️ {row['name']}",
        description=discord.utils.escape_markdown(row["description"]),
        colour=role.colour if role else discord.Colour.default()
    )

    embed.add_field(
        name="👑 Leader",
        value=f"<@{row['leader_id']}>",
        inline=True
    )

    embed.add_field(
        name="👥 Members",
        value=str(len(ids)),
        inline=True
    )

    embed.add_field(
        name="🏆 Rank",
        value=f"#{rank}/{len(clans)}",
        inline=True
    )

    embed.add_field(
        name="📊 Share of members",
        value=f"{len(ids) / total:.0%}" if total else "0%",
        inline=True
    )

    embed.add_field(
        name="🆕 Joined this week",
        value=str(new_members),
        inline=True
    )

    embed.add_field(
        name="📅 Founded",
        value=f"<t:{row['created_at']}:D>",
        inline=True
    )

    embed.add_field(
        name="🎭 Clan role",
        value=role.mention if role else "Missing",
        inline=False
    )

    roster = " ".join(f"<@{uid}>" for uid in ids[:30])

    if len(ids) > 30:
        roster += f" ... and {len(ids) - 30} more"

    embed.add_field(
        name="📜 Member roster",
        value=roster or "Empty",
        inline=False
    )

    await reply(interaction, embed=embed)

# ================= EDIT CLAN =================

@clan.command(description="Edit your clan's settings (leader only)")
@app_commands.describe(
    name="New clan name",
    description="New clan description",
    color="New hex colour, e.g. #ff8800"
)
async def edit(
    interaction: discord.Interaction,
    name: str = None,
    description: app_commands.Range[str, 1, 200] = None,
    color: str = None
):
    await interaction.response.defer(ephemeral=True)

    guild = interaction.guild
    user = interaction.user

    async with lock:
        row = is_leader(guild.id, user.id)

        if not row:
            return await reply(
                interaction,
                "❌ Only your clan leader can edit clan settings."
            )

        if name is None and description is None and color is None:
            return await reply(
                interaction,
                "❌ Provide at least one setting to edit."
            )

        new_name = " ".join(name.split()) if name else row["name"]

        if name is not None:
            if not NAME_RE.fullmatch(new_name):
                return await reply(
                    interaction,
                    "❌ Name must contain 3-24 letters, numbers, spaces, - or _."
                )

            existing = clan_by_name(guild.id, new_name)

            if existing and existing["id"] != row["id"]:
                return await reply(
                    interaction,
                    "❌ Another clan already uses that name."
                )

            if any(
                r.name.lower() == new_name.lower()
                and r.id != row["role_id"]
                for r in guild.roles
            ):
                return await reply(
                    interaction,
                    "❌ That name is already used by another server role."
                )

        role = guild.get_role(row["role_id"])

        if not role:
            return await reply(
                interaction,
                "❌ Clan role is missing. Contact a server manager."
            )

        new_colour = None

        if color is not None:
            try:
                new_colour = discord.Colour.from_str(color)
            except (ValueError, TypeError):
                return await reply(
                    interaction,
                    "❌ Invalid colour. Example: `#ff8800`."
                )

        try:
            # Update Discord role first
            if name is not None or color is not None:
                await role.edit(
                    name=new_name,
                    colour=new_colour if new_colour is not None else role.colour,
                    reason=f"Clan settings edited by {user}"
                )

            # Update database
            if name is not None:
                run(
                    "UPDATE clans SET name=? WHERE id=?",
                    new_name, row["id"]
                )

            if description is not None:
                run(
                    "UPDATE clans SET description=? WHERE id=?",
                    description, row["id"]
                )

        except discord.Forbidden:
            return await reply(
                interaction,
                "❌ I cannot edit the clan role. Check my Manage Roles permission."
            )

        except discord.HTTPException:
            return await reply(
                interaction,
                "❌ Discord could not update the clan role. Try again."
            )

    changes = []

    if name is not None:
        changes.append(f"Name: **{new_name}**")

    if description is not None:
        changes.append("Description updated.")

    if color is not None:
        changes.append(f"Colour: **{color}**")

    await reply(
        interaction,
        "✅ **Clan updated successfully!**\n" + "\n".join(changes)
    )



# ================= CLAN INVITATION VIEW =================

class ClanInviteView(discord.ui.View):

    def __init__(self, guild_id, clan_id, inviter_id, recipient_id):
        super().__init__(timeout=86400)  # 24 hours

        self.guild_id = guild_id
        self.clan_id = clan_id
        self.inviter_id = inviter_id
        self.recipient_id = recipient_id
        self.message = None
        self.resolved = False

    async def interaction_check(self, interaction: discord.Interaction):
        if interaction.user.id != self.recipient_id:
            await interaction.response.send_message(
                "❌ This invitation was not sent to you.",
                ephemeral=True
            )
            return False

        if self.resolved:
            await interaction.response.send_message(
                "This invitation has already been answered.",
                ephemeral=True
            )
            return False

        return True

    async def on_timeout(self):
        self.resolved = True

        for item in self.children:
            item.disabled = True

        if self.message:
            try:
                await self.message.edit(
                    content="⌛ This clan invitation has expired.",
                    view=self
                )
            except discord.HTTPException:
                pass

    @discord.ui.button(
        label="Accept",
        style=discord.ButtonStyle.success,
        emoji="✅"
    )
    async def accept(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):
        await interaction.response.defer(ephemeral=True)

        async with lock:

            if self.resolved:
                return await interaction.followup.send(
                    "This invitation has already been answered.",
                    ephemeral=True
                )

            guild = bot.get_guild(self.guild_id)

            if not guild:
                self.resolved = True
                return await interaction.followup.send(
                    "❌ The server is no longer available.",
                    ephemeral=True
                )

            row = one(
                "SELECT * FROM clans WHERE id=? AND guild_id=?",
                self.clan_id,
                self.guild_id
            )

            if not row:
                self.resolved = True
                return await interaction.followup.send(
                    "❌ This clan no longer exists.",
                    ephemeral=True
                )

            # Check whether the recipient has joined another clan
            if clan_of(self.guild_id, self.recipient_id):
                self.resolved = True
                return await interaction.followup.send(
                    "❌ You are already in a clan. Leave it before accepting.",
                    ephemeral=True
                )

            role = guild.get_role(row["role_id"])

            if not role:
                self.resolved = True
                return await interaction.followup.send(
                    "❌ The clan role no longer exists.",
                    ephemeral=True
                )

            try:
                member = guild.get_member(self.recipient_id)

                if member is None:
                    member = await guild.fetch_member(self.recipient_id)

                await member.add_roles(
                    role,
                    reason=f"Accepted invitation to {row['name']}"
                )

                try:
                    add_member(
                        self.guild_id,
                        self.recipient_id,
                        self.clan_id
                    )
                except Exception:
                    await member.remove_roles(
                        role,
                        reason="Clan invitation database update failed"
                    )
                    raise

            except discord.NotFound:
                self.resolved = True
                return await interaction.followup.send(
                    "❌ You are no longer a member of that server.",
                    ephemeral=True
                )

            except discord.Forbidden:
                return await interaction.followup.send(
                    "❌ I cannot assign your clan role. Contact a server administrator.",
                    ephemeral=True
                )

            except discord.HTTPException:
                return await interaction.followup.send(
                    "❌ Discord could not assign your clan role. Try again later.",
                    ephemeral=True
                )

            except Exception:
                logging.exception("Failed to process clan invitation")
                return await interaction.followup.send(
                    "❌ Something went wrong while joining the clan.",
                    ephemeral=True
                )

            self.resolved = True

        for item in self.children:
            item.disabled = True

        await interaction.followup.send(
            f"🎉 You successfully joined **{row['name']}**!",
            ephemeral=True
        )

        try:
            await interaction.message.edit(
                content=f"✅ You accepted the invitation to **{row['name']}**!",
                view=self
            )
        except discord.HTTPException:
            pass

        # Notify the clan leader
        try:
            leader = await bot.fetch_user(self.inviter_id)

            await leader.send(
                f"🎉 {interaction.user.mention} accepted your invitation "
                f"to **{row['name']}**!"
            )
        except discord.HTTPException:
            pass

        self.stop()

    @discord.ui.button(
        label="Decline",
        style=discord.ButtonStyle.danger,
        emoji="❌"
    )
    async def decline(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):
        if self.resolved:
            return await interaction.response.send_message(
                "This invitation has already been answered.",
                ephemeral=True
            )

        self.resolved = True

        for item in self.children:
            item.disabled = True

        await interaction.response.edit_message(
            content="❌ You declined the clan invitation.",
            view=self
        )

        # Notify the clan leader
        try:
            leader = await bot.fetch_user(self.inviter_id)

            await leader.send(
                f"❌ {interaction.user.mention} declined your invitation."
            )
        except discord.HTTPException:
            pass

        self.stop()


# ================= INVITE MEMBER =================

@clan.command(
    description="Invite a member to your clan"
)
@app_commands.describe(
    member="Member you want to invite"
)
async def invite(
    interaction: discord.Interaction,
    member: discord.Member
):

    await interaction.response.defer(ephemeral=True)

    guild = interaction.guild
    user = interaction.user

    async with lock:

        row = is_leader(guild.id, user.id)

        if not row:
            return await reply(
                interaction,
                "❌ Only clan leaders can invite members."
            )

        if member.id == user.id:
            return await reply(
                interaction,
                "❌ You cannot invite yourself."
            )

        if member.bot:
            return await reply(
                interaction,
                "❌ Bots cannot join clans."
            )

        if clan_of(guild.id, member.id):
            return await reply(
                interaction,
                "❌ This member is already in a clan."
            )

        role = guild.get_role(row["role_id"])

        if not role:
            return await reply(
                interaction,
                "❌ Your clan role is missing."
            )

        # Send invitation privately
        view = ClanInviteView(
            guild_id=guild.id,
            clan_id=row["id"],
            inviter_id=user.id,
            recipient_id=member.id
        )

        embed = discord.Embed(
            title="⚔️ Clan Invitation",
            description=(
                f"You have been invited to join **{row['name']}**!\n\n"
                f"**Server:** {guild.name}\n"
                f"**Invited by:** {user.display_name}\n"
                f"**Clan members:** {len(member_ids(row['id']))}\n\n"
                "Would you like to join this clan?"
            ),
            colour=role.colour
        )

        embed.set_footer(
            text="This invitation expires in 24 hours."
        )

        try:
            invitation_message = await member.send(
                embed=embed,
                view=view
            )

            view.message = invitation_message

        except discord.Forbidden:
            return await reply(
                interaction,
                f"❌ I couldn't send a DM to {member.mention}. "
                "They may have private messages disabled."
            )

        except discord.HTTPException:
            return await reply(
                interaction,
                "❌ Failed to send the invitation. Try again."
            )

    await reply(
        interaction,
        f"📨 Invitation sent successfully to {member.mention}!\n"
        f"They must accept before joining **{row['name']}**."
    )

# ================= MEMBER LEAVE EVENT =================

@bot.event
async def on_raw_member_remove(payload):

    async with lock:

        row = clan_of(payload.guild_id, payload.user.id)

        if not row:
            return

        run(
            "DELETE FROM members WHERE guild_id=? AND user_id=?",
            payload.guild_id, payload.user.id
        )

        if row["leader_id"] != payload.user.id:
            return

        remaining = member_ids(row["id"])

        if remaining:

            # Oldest member becomes the new leader
            run(
                "UPDATE clans SET leader_id=? WHERE id=?",
                remaining[0], row["id"]
            )

            print(
                f"Leadership transferred in clan {row['name']}"
            )

        else:

            guild = bot.get_guild(payload.guild_id)

            if guild:
                await delete_clan(guild, row)


# ================= ERROR HANDLER =================

@bot.tree.error
async def on_error(
    interaction: discord.Interaction,
    error: app_commands.AppCommandError
):

    original = getattr(error, "original", error)

    if isinstance(original, discord.Forbidden):

        message = (
            "❌ I don't have permission to do that. "
            "Give me Manage Roles and move my bot role above clan roles."
        )

    elif isinstance(original, app_commands.CommandOnCooldown):

        message = "⏳ Please wait before using this command again."

    else:

        message = "❌ Something went wrong. Please try again."

        logging.error(
            "Command error: %r",
            original
        )

    if interaction.response.is_done():

        await interaction.followup.send(
            message,
            ephemeral=True
        )

    else:

        await interaction.response.send_message(
            message,
            ephemeral=True
        )

webserver.keep_alive()

if __name__ == "__main__":
    print("Starting Clan Bot...")
    bot.run(os.getenv("DISCORD_TOKEN"))
# ================= START BOT =================

if __name__ == "__main__":

    if not TOKEN:
        raise SystemExit(
            "DISCORD_TOKEN is missing from your .env file!"
        )

    if GUILD_ID and not GUILD_ID.isdigit():
        raise SystemExit("GUILD_ID must be a numeric server ID.")

    print("🚀 Starting Clan Bot...")

    try:
        bot.run(TOKEN, log_level=logging.INFO)

    except discord.LoginFailure:
        raise SystemExit(
            "Invalid Discord token. Check your Developer Portal."
        )

    except discord.PrivilegedIntentsRequired:
        raise SystemExit(
            "Enable Server Members Intent in the Discord Developer Portal."
        )
