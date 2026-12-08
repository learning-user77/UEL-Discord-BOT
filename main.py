import discord
from discord import app_commands
import datetime
import os
import asyncio  # added for timeout handling
from keep_alive import keep_alive
import db

# --- IMPORTS FOR IMAGE GENERATION ---
from PIL import Image, ImageDraw, ImageFont
import io
import aiohttp
import urllib.request  # To download font automatically

# --- CONFIGURATION ---
TOKEN = os.environ.get('TOKEN')
DEFAULT_BG_FILE = "proxima_default.jpg"
MAX_UPLOAD_BYTES = 8 * 1024 * 1024  # 8 MB upload cap for /decorate_transactions
MAX_FA_DESCRIPTION_LEN = 250        # Keeps 20-agent /free_agents embed under Discord's 6,000-char cap

# --- AUTO-DOWNLOAD FONT (No upload needed!) ---
def check_and_download_font():
    if not os.path.exists("font.ttf"):
        print("System: Font missing. Downloading Roboto-Bold...")
        try:
            url = "https://github.com/google/fonts/raw/main/apache/roboto/Roboto-Bold.ttf"
            urllib.request.urlretrieve(url, "font.ttf")
            print("System: Font downloaded successfully!")
        except Exception as e:
            print(f"System: Could not download font. Text will be small. Error: {e}")

# Call this immediately
check_and_download_font()

# --- HELPER FUNCTIONS ---

async def get_global_config(guild_id):
    return await db.get_global_config(guild_id)

async def get_team_data(role_id):
    return await db.get_team_data(role_id)

async def get_all_teams(guild_id):
    return await db.get_all_teams(guild_id)

async def get_player_stats(guild_id, user_id):
    return await db.get_player_stats(guild_id, user_id)

async def update_stat(guild_id, user_id, stat_type, amount=1):
    await db.update_stat(guild_id, user_id, stat_type, amount)

async def find_user_team(member):
    for role in member.roles:
        data = await get_team_data(role.id)
        if data:
            trans_img = data[3] if len(data) > 3 else None
            trans_img_data = data[4] if len(data) > 4 else None
            return (role, data[1], data[2], trans_img, trans_img_data)
    return None

def is_staff(interaction: discord.Interaction):
    return interaction.user.guild_permissions.administrator

async def is_window_open(guild_id):
    config = await get_global_config(guild_id)
    if not config:
        return True
    try:
        return config[5] == 1
    except IndexError:
        return True

async def get_managers_of_team(guild, team_role):
    config = await get_global_config(guild.id)
    if not config:
        return ([], [])
    mgr_id, asst_id = config[1], config[2]
    head_managers, assistants = [], []
    for member in team_role.members:
        r_ids = [r.id for r in member.roles]
        if mgr_id in r_ids:
            head_managers.append(member)
        elif asst_id in r_ids:
            assistants.append(member)
    return (head_managers, assistants)

async def strip_team_staff_roles(guild, member, g_config):
    """Remove manager and assistant manager roles if a departing/transferred member holds them."""
    if not g_config:
        return
    roles_to_remove = []
    for role_id in (g_config[1], g_config[2]):
        if role_id:
            role = guild.get_role(role_id)
            if role and role in member.roles:
                roles_to_remove.append(role)
    if roles_to_remove:
        try:
            await member.remove_roles(*roles_to_remove)
        except Exception:
            pass

async def cleanup_free_agent(guild, member):
    await db.delete_free_agent(guild.id, member.id)
    config = await get_global_config(guild.id)
    if config and config[4]:
        role = guild.get_role(config[4])
        if role and role in member.roles:
            try:
                await member.remove_roles(role)
            except:
                pass

def format_roster_list(members, mgr_id, asst_id):
    formatted_list = []
    for m in members:
        r_ids = [r.id for r in m.roles]
        name = m.mention
        if mgr_id in r_ids:
            name += " **(TM)**"
        elif asst_id in r_ids:
            name += " **(AM)**"
        formatted_list.append(name)
    return formatted_list

def _apply_bg_overlay(bg_img: Image.Image, width: int, height: int) -> Image.Image:
    img = bg_img.convert("RGB").resize((width, height))
    overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw_overlay = ImageDraw.Draw(overlay)
    draw_overlay.rectangle([(0, 240), (width, height)], fill=(0, 0, 0, 160))
    img.paste(overlay, (0, 0), mask=overlay)
    return img

def _process_uploaded_bg(raw_bytes: bytes) -> bytes:
    bg_img = Image.open(io.BytesIO(raw_bytes)).convert("RGB").resize((800, 400))
    buf = io.BytesIO()
    bg_img.save(buf, format="JPEG", quality=88)
    return buf.getvalue()

# --- MASTER CARD GENERATOR (with timeouts!) ---
async def generate_transaction_card_bytes(
    player,
    team_name,
    team_color,
    title_text="OFFICIAL SIGNING",
    custom_bg_url=None,
    custom_bg_data=None,
) -> bytes:
    W, H = 800, 400
    img = None

    # 1. Try Stored DB Image Bytes (never expires, from uploaded image_file)
    if custom_bg_data:
        try:
            bg_img = Image.open(io.BytesIO(custom_bg_data))
            img = _apply_bg_overlay(bg_img, W, H)
        except Exception:
            img = None

    # 2. Try Custom URL (from /decorate_transactions)
    if img is None and custom_bg_url:
        try:
            timeout = aiohttp.ClientTimeout(total=10)  # 10 second timeout
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(custom_bg_url) as resp:
                    if resp.status == 200:
                        data = await resp.read()
                        bg_img = Image.open(io.BytesIO(data))
                        img = _apply_bg_overlay(bg_img, W, H)
        except (asyncio.TimeoutError, aiohttp.ClientError, Exception):
            img = None  # fall through to next option

    # 3. Try Local File (If you ever upload one)
    if img is None and os.path.exists(DEFAULT_BG_FILE):
        try:
            bg_img = Image.open(DEFAULT_BG_FILE).convert("RGB")
            img = bg_img.resize((W, H))
        except:
            pass

    # 4. FALLBACK: Paint the background with the Team Color
    if img is None:
        bg_color = team_color.to_rgb()
        # If color is default (black/transparent), make it Dark Grey
        if bg_color == (0, 0, 0):
            bg_color = (44, 47, 51)
        img = Image.new("RGB", (W, H), color=bg_color)

    draw = ImageDraw.Draw(img)

    # 5. Avatar (with timeout)
    try:
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(player.display_avatar.url) as resp:
                if resp.status == 200:
                    data = await resp.read()
                    avatar = Image.open(io.BytesIO(data)).convert("RGBA")
                    avatar = avatar.resize((200, 200))
                    # Circular Mask
                    mask = Image.new("L", (200, 200), 0)
                    draw_mask = ImageDraw.Draw(mask)
                    draw_mask.ellipse((0, 0, 200, 200), fill=255)
                    img.paste(avatar, (300, 50), mask=mask)
                    # Border
                    draw.ellipse((300, 50, 500, 250), outline="white", width=3)
    except (asyncio.TimeoutError, aiohttp.ClientError, Exception):
        pass  # If avatar fails, just skip it

    # 6. Text (Auto-downloads font so it looks good)
    try:
        font_large = ImageFont.truetype("font.ttf", 60)
        font_small = ImageFont.truetype("font.ttf", 40)
    except:
        # Emergency backup if download failed
        font_large = ImageFont.load_default()
        font_small = ImageFont.load_default()

    # Draw Text
    draw.text((W / 2, 290), title_text, fill="white", font=font_small, anchor="mm")
    draw.text((W / 2, 350), player.name.upper(), fill="white", font=font_large, anchor="mm")

    # Save to Buffer
    buffer = io.BytesIO()
    img.save(buffer, format="PNG")
    return buffer.getvalue()

async def generate_transaction_card(
    player,
    team_name,
    team_color,
    title_text="OFFICIAL SIGNING",
    custom_bg_url=None,
    custom_bg_data=None,
) -> discord.File:
    card_bytes = await generate_transaction_card_bytes(
        player, team_name, team_color, title_text, custom_bg_url, custom_bg_data
    )
    return discord.File(io.BytesIO(card_bytes), filename="transaction.png")

# --- EMBED GENERATOR ---
def create_transaction_embed(guild, title, description, color, team_role, logo, coach, roster_count, limit):
    embed = discord.Embed(description=description, color=color, timestamp=datetime.datetime.now())
    embed.set_author(name=guild.name, icon_url=guild.icon.url if guild.icon else None)
    embed.title = title
    if logo and "http" in logo:
        embed.set_thumbnail(url=logo)
    if coach:
        embed.add_field(name="Coach:", value=f"👔 {coach.mention}", inline=False)
    roster_text = f"{roster_count}/{limit}" if limit > 0 else f"{roster_count} (No Limit)"
    embed.add_field(name="Roster:", value=f"👥 {roster_text}", inline=False)
    embed.set_footer(text="Official Transaction")
    return embed

async def send_to_channel(guild, embed, file=None):
    config = await get_global_config(guild.id)
    if config and config[3]:
        channel = guild.get_channel(config[3])
        if channel:
            await channel.send(embed=embed, file=file)
            return True
    return False

async def send_dm(user, content=None, embed=None, view=None, file=None):
    try:
        await user.send(content=content, embed=embed, view=view, file=file)
        return True
    except:
        return False

# --- VIEWS ---

def build_transfer_view(transfer_id: int, disabled: bool = False) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(
        discord.ui.Button(
            label="Accept Transfer",
            style=discord.ButtonStyle.green,
            emoji="✅",
            custom_id=f"transfer_accept:{transfer_id}",
            disabled=disabled,
        )
    )
    view.add_item(
        discord.ui.Button(
            label="Decline",
            style=discord.ButtonStyle.red,
            emoji="❌",
            custom_id=f"transfer_decline:{transfer_id}",
            disabled=disabled,
        )
    )
    return view


async def handle_transfer_button(interaction: discord.Interaction, custom_id: str) -> None:
    action, id_str = custom_id.split(":", 1)
    try:
        transfer_id = int(id_str)
    except ValueError:
        return await interaction.response.send_message("❌ Invalid transfer reference.", ephemeral=True)

    record = await db.get_pending_transfer(transfer_id)
    if not record:
        return await interaction.response.send_message(
            "⚠️ This transfer offer has already been processed or expired.",
            ephemeral=True,
        )

    _, guild_id, player_id, from_team_id, to_team_id, to_manager_id, logo, created_at = record

    # Enforce 24-hour expiration
    if created_at and (datetime.datetime.now(datetime.timezone.utc) - created_at).total_seconds() > 86400:
        await db.delete_pending_transfer(transfer_id)
        disabled_view = build_transfer_view(transfer_id, disabled=True)
        await interaction.response.edit_message(content="⌛ **Transfer Offer Expired (24h).**", view=disabled_view)
        return

    guild = client.get_guild(guild_id)
    if not guild:
        await db.delete_pending_transfer(transfer_id)
        return await interaction.response.send_message("❌ Server is no longer available.", ephemeral=True)

    from_team = guild.get_role(from_team_id)
    to_team = guild.get_role(to_team_id)
    g_config = await get_global_config(guild.id)

    # Verify the clicking user is still an active TM/AM of from_team (or server admin)
    clicking_member = guild.get_member(interaction.user.id)
    if not clicking_member:
        return await interaction.response.send_message("❌ You are no longer in this server.", ephemeral=True)
    clicking_roles = [r.id for r in clicking_member.roles]
    is_selling_manager = (
        from_team is not None
        and from_team in clicking_member.roles
        and g_config is not None
        and (g_config[1] in clicking_roles or g_config[2] in clicking_roles)
    )
    if not is_selling_manager and not clicking_member.guild_permissions.administrator:
        return await interaction.response.send_message(
            "❌ You are no longer an authorized manager for this team.",
            ephemeral=True,
        )

    to_manager = guild.get_member(to_manager_id) or client.get_user(to_manager_id)

    if action == "transfer_decline":
        await interaction.response.defer()
        claimed = await db.claim_pending_transfer(transfer_id)
        if not claimed:
            return await interaction.followup.send("⚠️ This transfer offer was already processed.", ephemeral=True)
        player_member = guild.get_member(player_id)
        player_name = player_member.name if player_member else f"Player ({player_id})"
        if to_manager:
            await send_dm(to_manager, f"❌ Transfer for **{player_name}** DECLINED.")
        disabled_view = build_transfer_view(transfer_id, disabled=True)
        await interaction.message.edit(content="❌ **Transfer Declined.**", view=disabled_view)
        return

    # action == "transfer_accept"
    if not await is_window_open(guild.id):
        return await interaction.response.send_message("❌ **Transfer Window is CLOSED.**", ephemeral=True)

    await interaction.response.defer()

    try:
        member = guild.get_member(player_id)
        if not member:
            await db.delete_pending_transfer(transfer_id)
            return await interaction.followup.send("❌ Player missing from server.", ephemeral=True)

        if not from_team or not to_team:
            await db.delete_pending_transfer(transfer_id)
            return await interaction.followup.send("❌ One of the team roles no longer exists.", ephemeral=True)

        # Verify player is still on from_team before executing transfer
        if from_team not in member.roles:
            await db.delete_pending_transfer(transfer_id)
            disabled_view = build_transfer_view(transfer_id, disabled=True)
            await interaction.message.edit(content="⚠️ **Transfer Cancelled (Player no longer on team).**", view=disabled_view)
            return await interaction.followup.send(
                f"❌ **{member.name}** is no longer on **{from_team.name}**.",
                ephemeral=True,
            )

        data = await get_team_data(to_team.id)
        limit = data[2] if data else 0
        custom_bg = data[3] if data and len(data) > 3 else None
        custom_bg_data = data[4] if data and len(data) > 4 else None

        # Enforce roster limit before claiming/completing transfer
        if limit > 0 and len(to_team.members) >= limit:
            return await interaction.followup.send(
                f"❌ **{to_team.name}** roster is full ({len(to_team.members)}/{limit})! Transfer cannot be completed.",
                ephemeral=True,
            )

        # Atomically claim the transfer row right before mutating roles/stats
        claimed = await db.claim_pending_transfer(transfer_id)
        if not claimed:
            return await interaction.followup.send(
                "⚠️ This transfer offer has already been processed.",
                ephemeral=True,
            )

        new_count = len(to_team.members) + (0 if member in to_team.members else 1)

        await member.remove_roles(from_team)
        await strip_team_staff_roles(guild, member, g_config)
        await member.add_roles(to_team)
        await cleanup_free_agent(guild, member)
        await update_stat(guild.id, member.id, "transfer")

        desc = (
            f"🚨 **TRANSFER NEWS** 🚨\n\n"
            f"{member.mention} has been transferred\n"
            f"From: {from_team.mention}\n"
            f"To: {to_team.mention}"
        )

        embed = create_transaction_embed(
            guild,
            "Official Transfer",
            desc,
            discord.Color.purple(),
            to_team,
            logo,
            to_manager,
            new_count,
            limit,
        )

        card_bytes = await generate_transaction_card_bytes(
            member,
            to_team.name,
            to_team.color,
            "OFFICIAL TRANSFER",
            custom_bg,
            custom_bg_data,
        )
        embed.set_image(url="attachment://transaction.png")

        await send_to_channel(guild, embed, discord.File(io.BytesIO(card_bytes), filename="transaction.png"))
        await send_dm(
            member,
            content=f"✅ You have been transferred to **{to_team.name}**!",
            embed=embed,
            file=discord.File(io.BytesIO(card_bytes), filename="transaction.png"),
        )
        if to_manager:
            await send_dm(to_manager, f"✅ Transfer for **{member.name}** ACCEPTED!")

        disabled_view = build_transfer_view(transfer_id, disabled=True)
        await interaction.message.edit(content="✅ **Transfer Approved.**", view=disabled_view)

    except Exception as e:
        await interaction.followup.send(f"❌ Error: {e}", ephemeral=True)

class HelpView(discord.ui.View):
    def __init__(self, embeds):
        super().__init__(timeout=60)
        self.embeds = embeds
        self.current_page = 0
        self.update_buttons()

    def update_buttons(self):
        self.previous.disabled = self.current_page == 0
        self.next.disabled = self.current_page == len(self.embeds) - 1

    @discord.ui.button(label="Previous", style=discord.ButtonStyle.primary)
    async def previous(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.current_page -= 1
        self.update_buttons()
        await interaction.response.edit_message(embed=self.embeds[self.current_page], view=self)

    @discord.ui.button(label="Next", style=discord.ButtonStyle.primary)
    async def next(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.current_page += 1
        self.update_buttons()
        await interaction.response.edit_message(embed=self.embeds[self.current_page], view=self)

class ResetView(discord.ui.View):
    def __init__(self, guild_id):
        super().__init__(timeout=30)
        self.guild_id = guild_id

    @discord.ui.button(label="⚠️ CONFIRM WIPE", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        await db.delete_global_config(self.guild_id)
        await interaction.response.edit_message(content="✅ **Configuration Wiped.** Please run `/setup_global` again.", view=None, embed=None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="❌ **Reset Cancelled.**", view=None, embed=None)

# --- BOT CLASS ---
class LeagueBot(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.all())
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        await db.init_db()
        print("✅ Connected to PostgreSQL database.")
        await self.tree.sync()

    async def on_interaction(self, interaction: discord.Interaction):
        if interaction.type == discord.InteractionType.component and interaction.data:
            custom_id = interaction.data.get("custom_id", "")
            if custom_id.startswith(("transfer_accept:", "transfer_decline:")):
                await handle_transfer_button(interaction, custom_id)

    async def close(self):
        await db.close_db()
        await super().close()

    async def on_ready(self):
        print(f"✅ LOGGED IN AS: {self.user}")

client = LeagueBot()

# --- COMMANDS ---
@client.tree.command(name="leave_other_servers", description="[OWNER ONLY] Makes the bot leave all other servers.")
async def leave_other_servers(interaction: discord.Interaction):
    OWNER_ID = int(os.environ.get("OWNER_ID", "0"))

    if OWNER_ID == 0 or interaction.user.id != OWNER_ID:
        await interaction.response.send_message("❌ **Access Denied:** You are not the bot owner.", ephemeral=True)
        return

    await interaction.response.send_message("🚨 **Initiating Server Cleansing...** Please wait.", ephemeral=True)

    left_count = 0
    error_count = 0

    for guild in client.guilds:
        if guild.id == interaction.guild_id:
            continue
        try:
            await guild.leave()
            left_count += 1
            print(f"System: Successfully left '{guild.name}'")
        except Exception as e:
            error_count += 1
            print(f"System: Failed to leave '{guild.name}'. Error: {e}")

    await interaction.followup.send(f"✅ **Done!** I have successfully left **{left_count}** servers. (Errors: {error_count})\nI am now only active in this server.", ephemeral=True)

@client.tree.command(name="help", description="Show bot commands")
async def help_command(interaction: discord.Interaction):
    embed1 = discord.Embed(title="Help - General Commands (Page 1/3)", color=discord.Color.blue())
    embed1.add_field(name="/looking_for_team", value="Post yourself as a Free Agent", inline=False)
    embed1.add_field(name="/demand", value="Leave your current team (Uses Demand Limit)", inline=False)
    embed1.add_field(name="/team_view [role]", value="View a team's roster", inline=False)
    embed1.add_field(name="/free_agents", value="View available players", inline=False)
    embed1.add_field(name="/test_card", value="Generate a sample transaction card", inline=False)

    embed2 = discord.Embed(title="Help - Manager Commands (Page 2/3)", color=discord.Color.green())
    embed2.add_field(name="/sign [player]", value="Sign a player to your team", inline=False)
    embed2.add_field(name="/release [player]", value="Release a player from your team", inline=False)
    embed2.add_field(name="/transfer [player]", value="Request to buy a player", inline=False)
    embed2.add_field(name="/promote [player]", value="Promote player to Assistant Manager", inline=False)
    embed2.add_field(name="/tm_transfer [player]", value="Transfer Team Ownership to a player", inline=False)
    embed2.add_field(name="/decorate_transactions", value="Set custom transaction card background", inline=False)

    embed3 = discord.Embed(title="Help - Admin & Owner Commands (Page 3/3)", color=discord.Color.red())
    embed3.add_field(name="/setup_global", value="Configure bot roles/channels", inline=False)
    embed3.add_field(name="/setup_team", value="Register a new team", inline=False)
    embed3.add_field(name="/team_delete", value="Delete a team", inline=False)
    embed3.add_field(name="/team_list", value="List all registered teams and rosters", inline=False)
    embed3.add_field(name="/window", value="Open/Close transfer window", inline=False)
    embed3.add_field(name="/reset_config", value="Wipe server configuration", inline=False)
    embed3.add_field(name="/transfer_list", value="View top transfers leaderboard", inline=False)
    embed3.add_field(name="/leave_other_servers", value="[Owner Only] Leave all other servers", inline=False)

    view = HelpView([embed1, embed2, embed3])
    await interaction.response.send_message(embed=embed1, view=view, ephemeral=True)

@client.tree.command(name="tm_transfer", description="Transfer Team Ownership to another player")
async def tm_transfer(interaction: discord.Interaction, player: discord.Member):
    g_config = await get_global_config(interaction.guild.id)
    if not g_config:
        return await interaction.response.send_message("❌ Config not set.", ephemeral=True)

    mgr_role_id = g_config[1]
    mgr_role = interaction.guild.get_role(mgr_role_id)

    if not mgr_role:
        return await interaction.response.send_message("❌ Manager role missing from config.", ephemeral=True)

    if mgr_role not in interaction.user.roles:
        return await interaction.response.send_message("❌ You are not a Team Manager.", ephemeral=True)

    team_info = await find_user_team(interaction.user)
    if not team_info:
        return await interaction.response.send_message("❌ You don't have a team.", ephemeral=True)
    team_role = team_info[0]

    if team_role not in player.roles:
        return await interaction.response.send_message("❌ That player is not on your team.", ephemeral=True)

    try:
        await interaction.user.remove_roles(mgr_role)
        await player.add_roles(mgr_role)
        await interaction.response.send_message(f"✅ **Ownership Transferred!**\n{interaction.user.mention} ➝ {player.mention}\n{player.mention} is now the Manager of **{team_role.name}**.")
    except Exception as e:
        await interaction.response.send_message(f"❌ Role Error: {e}", ephemeral=True)

@client.tree.command(name="reset_config", description="⚠️ WIPE SERVER DATA (Admin Only)")
async def reset_config(interaction: discord.Interaction):
    if not is_staff(interaction):
        return await interaction.response.send_message("❌ Admin Only", ephemeral=True)

    view = ResetView(interaction.guild.id)
    embed = discord.Embed(title="⚠️ DANGER ZONE", description="Are you sure you want to **RESET** the bot configuration for this server?\n\nThis will delete:\n- Global Config (Roles/Channels)\n- Demand Limits\n\n(It will NOT delete Teams or Player Stats)", color=discord.Color.dark_red())
    await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

@client.tree.command(name="setup_global", description="Set roles, channels, and limits.")
async def setup_global(interaction: discord.Interaction, manager_role: discord.Role, asst_role: discord.Role, free_agent_role: discord.Role, channel: discord.TextChannel, demand_limit: int = 3):
    if not is_staff(interaction):
        return await interaction.response.send_message("❌ Admin Only", ephemeral=True)
    current_config = await get_global_config(interaction.guild.id)
    window_state = 1
    if current_config and len(current_config) > 5:
        window_state = current_config[5]

    await db.upsert_global_config(
        interaction.guild.id,
        manager_role.id,
        asst_role.id,
        channel.id,
        free_agent_role.id,
        window_state,
        demand_limit,
    )
    await interaction.response.send_message(f"✅ **Config Saved!** (Demand Limit: {demand_limit})", ephemeral=True)

@client.tree.command(name="setup_team", description="Register a Team Role")
async def setup_team(interaction: discord.Interaction, team_role: discord.Role, logo: str, roster_limit: int = 20):
    if not is_staff(interaction):
        return await interaction.response.send_message("❌ Admin Only", ephemeral=True)
    existing = await get_team_data(team_role.id)
    trans_img = existing[3] if existing and len(existing) > 3 else None
    trans_img_data = existing[4] if existing and len(existing) > 4 else None
    await db.upsert_team(team_role.id, interaction.guild.id, logo, roster_limit, trans_img, trans_img_data)
    await interaction.response.send_message(f"✅ **{team_role.name}** registered!", ephemeral=True)

@client.tree.command(name="team_delete", description="Unregister a team")
async def team_delete(interaction: discord.Interaction, team_role: discord.Role):
    if not is_staff(interaction):
        return await interaction.response.send_message("❌ Admin Only", ephemeral=True)
    await db.delete_team(team_role.id)
    await interaction.response.send_message(f"🗑️ **{team_role.name}** removed.", ephemeral=True)

@client.tree.command(name="window", description="Open/Close Window")
@app_commands.choices(status=[app_commands.Choice(name="Open ✅", value=1), app_commands.Choice(name="Closed ❌", value=0)])
async def window(interaction: discord.Interaction, status: int):
    if not is_staff(interaction):
        return await interaction.response.send_message("❌ Admin Only", ephemeral=True)
    conf = await get_global_config(interaction.guild.id)
    if not conf:
        return await interaction.response.send_message("❌ Config not set. Run `/setup_global` first.", ephemeral=True)
    await db.set_window_open(interaction.guild.id, status)
    msg = "✅ **Transfer Window OPEN!**" if status == 1 else "❌ **Transfer Window CLOSED!**"
    await interaction.response.send_message(msg)
    if conf[3]:
        chan = interaction.guild.get_channel(conf[3])
        if chan:
            await chan.send(msg)

@client.tree.command(name="decorate_transactions", description="Set custom contract background (Upload Image OR Link)")
async def decorate_transactions(interaction: discord.Interaction, image_file: discord.Attachment = None, url: str = None):
    g_config = await get_global_config(interaction.guild.id)
    if not g_config:
        return await interaction.response.send_message("❌ Config not set. Run `/setup_global` first.", ephemeral=True)
    user_roles = [r.id for r in interaction.user.roles]
    if (g_config[1] not in user_roles) and (g_config[2] not in user_roles) and not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("❌ Managers or Admins only.", ephemeral=True)

    team_info = await find_user_team(interaction.user)
    if not team_info:
        return await interaction.response.send_message("❌ You aren't managing a team.", ephemeral=True)
    team_role = team_info[0]

    if url and url.lower() in ["reset", "none", "remove"]:
        await db.set_team_transaction_image(team_role.id, None, None)
        return await interaction.response.send_message(f"✅ **{team_role.name}** reverted to Proxima Default.")

    if image_file:
        if not image_file.content_type or not image_file.content_type.startswith("image/"):
            return await interaction.response.send_message("❌ File must be an image.", ephemeral=True)
        if image_file.size > MAX_UPLOAD_BYTES:
            return await interaction.response.send_message("❌ Image must be 8 MB or smaller.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        try:
            raw_bytes = await image_file.read()
            stored_bytes = await asyncio.to_thread(_process_uploaded_bg, raw_bytes)
        except Exception as e:
            return await interaction.followup.send(f"❌ Could not process image: {e}", ephemeral=True)

        await db.set_team_transaction_image(team_role.id, None, stored_bytes)
        preview_file = discord.File(io.BytesIO(stored_bytes), filename="preview.jpg")
        embed = discord.Embed(title="Background Updated", description="Your future signings will look like this (saved permanently):", color=discord.Color.green())
        embed.set_image(url="attachment://preview.jpg")
        return await interaction.followup.send(f"✅ **{team_role.name}** custom background set!", embed=embed, file=preview_file, ephemeral=True)

    elif url:
        if not url.startswith("http"):
            return await interaction.response.send_message("❌ Invalid Link.", ephemeral=True)
        await db.set_team_transaction_image(team_role.id, url, None)
        embed = discord.Embed(title="Background Updated", description="Your future signings will look like this:", color=discord.Color.green())
        embed.set_image(url=url)
        return await interaction.response.send_message(f"✅ **{team_role.name}** custom background set!", embed=embed, ephemeral=True)
    else:
        return await interaction.response.send_message("❌ Provide an **Image File** OR a **URL**.", ephemeral=True)

@client.tree.command(name="sign", description="Sign a player to YOUR team")
async def sign(interaction: discord.Interaction, player: discord.Member):
    await interaction.response.defer()

    if not await is_window_open(interaction.guild.id):
        return await interaction.followup.send("❌ **Window Closed.**")

    g_config = await get_global_config(interaction.guild.id)
    if not g_config:
        return await interaction.followup.send("❌ Config not set. Run `/setup_global` first.")
    user_roles = [r.id for r in interaction.user.roles]
    if (g_config[1] not in user_roles) and (g_config[2] not in user_roles):
        return await interaction.followup.send("❌ Not Authorized.")

    team_info = await find_user_team(interaction.user)
    if not team_info:
        return await interaction.followup.send("❌ No team role.")
    team_role, logo, limit, custom_bg, custom_bg_data = team_info

    if team_role in player.roles:
        return await interaction.followup.send("⚠️ Already on team.")
    if await find_user_team(player):
        return await interaction.followup.send("🚫 Player on another team. Use `/transfer`.")
    if limit > 0 and len(team_role.members) >= limit:
        return await interaction.followup.send("❌ Roster Full!")

    new_count = len(team_role.members) + (0 if player in team_role.members else 1)

    await player.add_roles(team_role)
    await cleanup_free_agent(interaction.guild, player)
    await update_stat(interaction.guild.id, player.id, "transfer")

    desc = f"The {team_role.mention} have **signed** {player.mention}"
    embed = create_transaction_embed(interaction.guild, f"{team_role.name} Transaction", desc, discord.Color.blue(), team_role, logo, interaction.user, new_count, limit)

    card_bytes = None
    try:
        card_bytes = await generate_transaction_card_bytes(player, team_role.name, team_role.color, "OFFICIAL SIGNING", custom_bg, custom_bg_data)
        embed.set_image(url="attachment://transaction.png")
        await send_to_channel(interaction.guild, embed, discord.File(io.BytesIO(card_bytes), filename="transaction.png"))
    except Exception as e:
        embed.set_image(url=None)
        await interaction.followup.send(f"⚠️ Signed, but image error: {e}")
        await send_to_channel(interaction.guild, embed)

    dm_file = discord.File(io.BytesIO(card_bytes), filename="transaction.png") if card_bytes else None
    await send_dm(player, content=f"✅ You have been signed to **{team_role.name}**!", embed=embed, file=dm_file)
    await interaction.followup.send("✅ Player Signed!")

@client.tree.command(name="release", description="Release a player")
async def release(interaction: discord.Interaction, player: discord.Member):
    await interaction.response.defer(ephemeral=True)

    if not await is_window_open(interaction.guild.id):
        return await interaction.followup.send("❌ Window Closed.", ephemeral=True)

    g_config = await get_global_config(interaction.guild.id)
    if not g_config:
        return await interaction.followup.send("❌ Config not set. Run `/setup_global` first.", ephemeral=True)
    user_roles = [r.id for r in interaction.user.roles]
    if (g_config[1] not in user_roles) and (g_config[2] not in user_roles):
        return await interaction.followup.send("❌ Not Authorized. Managers or Assistant Managers only.", ephemeral=True)

    if player.id == interaction.user.id:
        return await interaction.followup.send("❌ You cannot release yourself. Use `/demand` instead.", ephemeral=True)

    caller_is_tm = g_config[1] in user_roles
    target_is_tm = g_config[1] in [r.id for r in player.roles]
    if target_is_tm and not caller_is_tm and not is_staff(interaction):
        return await interaction.followup.send("❌ Assistant Managers cannot release a Head Manager.", ephemeral=True)

    team_info = await find_user_team(interaction.user)
    if not team_info:
        return await interaction.followup.send("❌ No team.", ephemeral=True)
    team_role, logo, limit, custom_bg, custom_bg_data = team_info

    if team_role not in player.roles:
        return await interaction.followup.send("⚠️ Player not on team.", ephemeral=True)

    new_count = max(0, len(team_role.members) - (1 if player in team_role.members else 0))

    await player.remove_roles(team_role)
    await strip_team_staff_roles(interaction.guild, player, g_config)

    desc = f"The **{team_role.name}** have **released** {player.mention}"
    embed = create_transaction_embed(interaction.guild, f"{team_role.name} Transaction", desc, discord.Color.red(), team_role, logo, interaction.user, new_count, limit)

    card_bytes = None
    try:
        card_bytes = await generate_transaction_card_bytes(player, team_role.name, team_role.color, "OFFICIAL RELEASE", custom_bg, custom_bg_data)
        embed.set_image(url="attachment://transaction.png")
        await send_to_channel(interaction.guild, embed, discord.File(io.BytesIO(card_bytes), filename="transaction.png"))
    except Exception:
        embed.set_image(url=None)
        await send_to_channel(interaction.guild, embed)

    dm_file = discord.File(io.BytesIO(card_bytes), filename="transaction.png") if card_bytes else None
    await send_dm(player, content=f"⚠️ Released from **{team_role.name}**.", embed=embed, file=dm_file)
    await interaction.followup.send("✅ Released!", ephemeral=True)

@client.tree.command(name="demand", description="Leave your current team (Uses Demand Limit)")
async def demand(interaction: discord.Interaction):
    if not await is_window_open(interaction.guild.id):
        return await interaction.response.send_message("❌ **Window Closed.** You cannot demand a release while the transfer window is closed.", ephemeral=True)

    team_info = await find_user_team(interaction.user)
    if not team_info:
        return await interaction.response.send_message("❌ Not in a team.", ephemeral=True)
    team_role, logo, limit, _, _ = team_info

    g_conf = await get_global_config(interaction.guild.id)
    demand_limit = g_conf[6] if g_conf and len(g_conf) > 6 else 3
    stats = await get_player_stats(interaction.guild.id, interaction.user.id)
    demands_used = stats[2]

    if demands_used >= demand_limit:
        return await interaction.response.send_message(f"🚫 **Demand Limit Reached!** ({demands_used}/{demand_limit})\nYou cannot leave your team.", ephemeral=True)

    new_count = max(0, len(team_role.members) - (1 if interaction.user in team_role.members else 0))

    await interaction.user.remove_roles(team_role)
    await strip_team_staff_roles(interaction.guild, interaction.user, g_conf)
    await update_stat(interaction.guild.id, interaction.user.id, "demand")
    demands_left = demand_limit - (demands_used + 1)

    if g_conf and g_conf[4]:
        fa_role = interaction.guild.get_role(g_conf[4])
        if fa_role:
            await interaction.user.add_roles(fa_role)

    desc = f"{interaction.user.mention} has **Demanded Release** from the team.\n\n⚠️ **Demands Left:** {demands_left}"
    embed = create_transaction_embed(interaction.guild, "Transfer Demand", desc, discord.Color.dark_grey(), team_role, logo, None, new_count, limit)
    await send_to_channel(interaction.guild, embed)

    heads, assts = await get_managers_of_team(interaction.guild, team_role)
    for mgr in heads + assts:
        if mgr.id != interaction.user.id:
            await send_dm(mgr, content=f"📢 {interaction.user.name} has left your team.")
    await interaction.response.send_message(f"👋 Left **{team_role.name}**.\nDemands remaining: {demands_left}", ephemeral=True)

@client.tree.command(name="promote", description="Promote a player to Assistant Manager")
async def promote(interaction: discord.Interaction, player: discord.Member):
    g_config = await get_global_config(interaction.guild.id)
    if not g_config:
        return await interaction.response.send_message("❌ Config not set. Run `/setup_global` first.", ephemeral=True)
    user_roles = [r.id for r in interaction.user.roles]
    if g_config[1] not in user_roles and not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("❌ Head Managers only.", ephemeral=True)

    team_info = await find_user_team(interaction.user)
    if not team_info:
        return await interaction.response.send_message("❌ You aren't managing a team.", ephemeral=True)
    team_role = team_info[0]

    if team_role not in player.roles:
        return await interaction.response.send_message("❌ Player is not on your team.", ephemeral=True)

    asst_role_id = g_config[2]
    asst_role = interaction.guild.get_role(asst_role_id)
    if not asst_role:
        return await interaction.response.send_message("❌ Assistant Role not configured.", ephemeral=True)

    await player.add_roles(asst_role)
    await interaction.response.send_message(f"✅ Promoted {player.mention} to **Assistant Manager** of {team_role.name}!")

@client.tree.command(name="transfer_list", description="Show top players by transfer count")
async def transfer_list(interaction: discord.Interaction):
    if not is_staff(interaction):
        return await interaction.response.send_message("❌ Admin Only", ephemeral=True)

    data = await db.get_top_transfers(interaction.guild.id, limit=15)

    if not data:
        return await interaction.response.send_message("No transfer history found.", ephemeral=True)

    embed = discord.Embed(title="📊 Most Transfers", color=discord.Color.gold())
    desc = ""
    for idx, (uid, count) in enumerate(data, 1):
        user = interaction.guild.get_member(uid)
        name = user.name if user else f"Unknown ({uid})"
        desc += f"**{idx}.** {name} — {count} Transfers\n"

    embed.description = desc
    await interaction.response.send_message(embed=embed)

@client.tree.command(name="looking_for_team", description="Post yourself as a Free Agent")
@app_commands.choices(region=[app_commands.Choice(name="Asia", value="ASIA"), app_commands.Choice(name="Europe", value="EU"), app_commands.Choice(name="NA", value="NA"), app_commands.Choice(name="SA", value="SA")],
                      position=[app_commands.Choice(name="ST", value="ST"), app_commands.Choice(name="MF", value="MF"), app_commands.Choice(name="DF", value="DF"), app_commands.Choice(name="GK", value="GK")])
async def looking_for_team(interaction: discord.Interaction, region: str, position: str, description: str):
    if await find_user_team(interaction.user):
        return await interaction.response.send_message("🚫 You are already on a team! Use `/demand` to leave your team first.", ephemeral=True)

    if len(description) > MAX_FA_DESCRIPTION_LEN:
        return await interaction.response.send_message(
            f"❌ Description is too long ({len(description)} chars). Keep it under {MAX_FA_DESCRIPTION_LEN} characters.",
            ephemeral=True,
        )

    await db.upsert_free_agent(
        interaction.guild.id,
        interaction.user.id,
        region,
        position,
        description,
        str(datetime.datetime.now()),
    )
    config = await get_global_config(interaction.guild.id)
    if config and config[4]:
        role = interaction.guild.get_role(config[4])
        if role:
            await interaction.user.add_roles(role)
    await interaction.response.send_message(f"✅ Listed as **Free Agent** ({region} - {position})!", ephemeral=True)

@client.tree.command(name="free_agents", description="View available players")
async def free_agents(interaction: discord.Interaction):
    await interaction.response.defer()
    agents = await db.get_free_agents(interaction.guild.id)
    if not agents:
        return await interaction.followup.send("🤷‍♂️ No Free Agents currently listed.")
    embed = discord.Embed(title="📄 Free Agency Market", color=discord.Color.teal())
    count = 0
    for agent in agents:
        uid, reg, pos, desc, _ = agent
        member = interaction.guild.get_member(uid)
        if member:
            embed.add_field(name=f"{pos} | {member.name} ({reg})", value=f"📝 {desc}", inline=False)
            count += 1
            if count >= 20:
                embed.set_footer(text="Showing first 20 agents...")
                break
    await interaction.followup.send(embed=embed)

@client.tree.command(name="team_list", description="List teams (Admin)")
async def team_list(interaction: discord.Interaction):
    if not is_staff(interaction):
        return await interaction.response.send_message("❌ Admin Only", ephemeral=True)
    await interaction.response.defer()

    g_conf = await get_global_config(interaction.guild.id)
    mgr_id = g_conf[1] if g_conf else 0
    asst_id = g_conf[2] if g_conf else 0

    all_teams = await get_all_teams(interaction.guild.id)
    if not all_teams:
        return await interaction.followup.send("❌ No teams.")

    embeds = []
    current_embed = discord.Embed(title="🏆 Registered Teams List", color=discord.Color.gold())
    current_chars = len(current_embed.title)
    field_count = 0

    for t_data in all_teams:
        role_id = t_data[0]
        logo = t_data[1]
        team_role = interaction.guild.get_role(role_id)
        if not team_role:
            continue
        header_emoji = logo if (logo and "http" not in logo) else "🛡️"
        members_formatted = format_roster_list(team_role.members, mgr_id, asst_id)
        player_str = "\n".join(members_formatted) if members_formatted else "*No players.*"
        if len(player_str) > 1000:
            player_str = player_str[:990] + "\n*...more*"

        field_name = f"{header_emoji} {team_role.name} ({len(team_role.members)})"
        field_len = len(field_name) + len(player_str)

        if field_count >= 15 or (current_chars + field_len) > 5200:
            embeds.append(current_embed)
            current_embed = discord.Embed(title="🏆 Registered Teams List", color=discord.Color.gold())
            current_chars = len(current_embed.title)
            field_count = 0

        current_embed.add_field(name=field_name, value=player_str, inline=False)
        current_chars += field_len
        field_count += 1

    if field_count > 0:
        embeds.append(current_embed)

    if not embeds:
        return await interaction.followup.send("❌ No active team roles found.")

    if len(embeds) == 1:
        await interaction.followup.send(embed=embeds[0])
    else:
        for i, emb in enumerate(embeds, 1):
            emb.set_footer(text=f"Page {i}/{len(embeds)}")
        view = HelpView(embeds)
        await interaction.followup.send(embed=embeds[0], view=view)

@client.tree.command(name="team_view", description="View a specific team's roster")
async def team_view(interaction: discord.Interaction, team: discord.Role):
    data = await get_team_data(team.id)
    if not data:
        return await interaction.response.send_message("❌ Not a registered team.", ephemeral=True)
    g_conf = await get_global_config(interaction.guild.id)
    mgr_id = g_conf[1] if g_conf else 0
    asst_id = g_conf[2] if g_conf else 0
    logo = data[1]
    header_emoji = logo if (logo and "http" not in logo) else "🛡️"
    members_formatted = format_roster_list(team.members, mgr_id, asst_id)
    player_str = "\n".join(members_formatted) if members_formatted else "*No players.*"
    if len(player_str) > 4000:
        player_str = player_str[:3990] + "\n*...list truncated*"
    embed = discord.Embed(title=f"{header_emoji} {team.name} Roster", color=team.color)
    if logo and "http" in logo:
        embed.set_thumbnail(url=logo)
    embed.description = player_str
    embed.set_footer(text=f"Total: {len(team.members)}")
    await interaction.response.send_message(embed=embed, ephemeral=True)

@client.tree.command(name="transfer", description="Request to sign a player")
async def transfer(interaction: discord.Interaction, player: discord.Member):
    if not await is_window_open(interaction.guild.id):
        return await interaction.response.send_message("❌ **Window CLOSED.**", ephemeral=True)

    g_config = await get_global_config(interaction.guild.id)
    if not g_config:
        return await interaction.response.send_message("❌ Config not set. Run `/setup_global` first.", ephemeral=True)
    user_roles = [r.id for r in interaction.user.roles]
    if (g_config[1] not in user_roles) and (g_config[2] not in user_roles):
        return await interaction.response.send_message("❌ Not Authorized. Managers or Assistant Managers only.", ephemeral=True)

    my_team_info = await find_user_team(interaction.user)
    if not my_team_info:
        return await interaction.response.send_message("❌ Not a manager.", ephemeral=True)
    my_team_role, my_logo, _, _, _ = my_team_info

    target_team_info = await find_user_team(player)
    if not target_team_info:
        return await interaction.response.send_message("⚠️ Player not on a team.", ephemeral=True)
    target_team_role, _, _, _, _ = target_team_info

    if my_team_role.id == target_team_role.id:
        return await interaction.response.send_message("⚠️ Already on your team!", ephemeral=True)

    heads, assts = await get_managers_of_team(interaction.guild, target_team_role)
    target_manager = heads[0] if heads else (assts[0] if assts else None)
    if not target_manager:
        return await interaction.response.send_message(f"❌ **{target_team_role.name}** has no active Manager.", ephemeral=True)

    transfer_id = await db.create_pending_transfer(
        interaction.guild.id,
        player.id,
        target_team_role.id,
        my_team_role.id,
        interaction.user.id,
        my_logo,
    )
    view = build_transfer_view(transfer_id)
    dm_embed = discord.Embed(title="Transfer Offer 📝", color=discord.Color.gold())
    dm_embed.description = f"**{interaction.user.mention}** wants to buy **{player.name}**.\nDo you accept?"

    if await send_dm(target_manager, embed=dm_embed, view=view):
        await interaction.response.send_message(f"✅ **Offer Sent!** Waiting for {target_manager.mention}.", ephemeral=True)
    else:
        await db.delete_pending_transfer(transfer_id)
        await interaction.response.send_message(f"❌ Could not DM manager.", ephemeral=True)

@client.tree.command(name="test_card", description="TEST: Generates a sample signing card")
async def test_card(interaction: discord.Interaction):
    await interaction.response.defer()
    try:
        color = interaction.user.top_role.color
        if color == discord.Color.default():
            color = discord.Color.dark_grey()
        file = await generate_transaction_card(interaction.user, "Test Team", color, "TEST CARD")
        await interaction.followup.send("🖼️ **Test Image Generation:**", file=file)
    except Exception as e:
        await interaction.followup.send(f"❌ Error: {e}")

# --- ERROR HANDLER ---
@client.tree.error
async def on_app_command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.CommandOnCooldown):
        await interaction.response.send_message(f"⏳ **Take a breather!** Try again in {int(error.retry_after)}s.", ephemeral=True)
    elif isinstance(error, app_commands.BotMissingPermissions):
        await interaction.response.send_message("❌ I don't have permission to do that here.", ephemeral=True)
    else:
        print(f"⚠️ ERROR: {error}")
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message("⚠️ **System Busy:** Please wait a moment and try again.", ephemeral=True)
        except:
            pass

# --- STARTUP ---
print("System: Loading Proxima V18.2 (Hardening Patch)...")
if TOKEN:
    try:
        keep_alive()
        client.run(TOKEN)
    except Exception as e:
        print(f"❌ Error: {e}")