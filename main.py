import os
import json
import sqlite3
import asyncio
import logging
import time
import unicodedata
from datetime import datetime, timezone

import discord
import psutil
from discord import app_commands
from discord.ext import commands, tasks
from flask import Flask, jsonify
from dotenv import load_dotenv

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN", "").strip()
DB_PATH = os.getenv("DATABASE_PATH", "rolebot.sqlite3")
PORT = int(os.getenv("PORT", "10000"))

if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN is missing. Add it in Render Environment Variables.")

db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.execute("""
CREATE TABLE IF NOT EXISTS guild_settings (
    guild_id INTEGER PRIMARY KEY,
    embed_json TEXT NOT NULL DEFAULT '{}',
    role_ids TEXT NOT NULL DEFAULT '[]',
    log_channel_id INTEGER,
    channel_id INTEGER,
    message_id INTEGER
)
""")
db.commit()


log = logging.getLogger("rolebot")


def load_json(raw, default):
    try:
        value = json.loads(raw or "")
    except (ValueError, TypeError):
        return default
    return value if isinstance(value, type(default)) else default


async def report_error(interaction: discord.Interaction, error: Exception):
    """บันทึก error ลง log และแจ้งผู้ใช้ ไม่ให้ปุ่ม/คำสั่งค้างเงียบ"""
    if isinstance(error, app_commands.CheckFailure):
        return
    log.error("Interaction error", exc_info=error)
    message = "❌ เกิดข้อผิดพลาด กรุณาลองใหม่อีกครั้ง"
    try:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except discord.HTTPException:
        pass


class SafeView(discord.ui.View):
    async def on_error(self, interaction, error, item):
        await report_error(interaction, error)


def get_settings(guild_id: int) -> dict:
    row = db.execute(
        "SELECT embed_json, role_ids, log_channel_id, channel_id, message_id "
        "FROM guild_settings WHERE guild_id = ?", (guild_id,)
    ).fetchone()
    if not row:
        return {
            "embed": {}, "role_ids": [], "log_channel_id": None,
            "channel_id": None, "message_id": None
        }
    return {
        "embed": load_json(row[0], {}),
        "role_ids": load_json(row[1], []),
        "log_channel_id": row[2],
        "channel_id": row[3],
        "message_id": row[4],
    }


def save_settings(guild_id: int, **changes):
    current = get_settings(guild_id)
    current.update(changes)
    db.execute("""
        INSERT INTO guild_settings
        (guild_id, embed_json, role_ids, log_channel_id, channel_id, message_id)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(guild_id) DO UPDATE SET
        embed_json=excluded.embed_json,
        role_ids=excluded.role_ids,
        log_channel_id=excluded.log_channel_id,
        channel_id=excluded.channel_id,
        message_id=excluded.message_id
    """, (
        guild_id,
        json.dumps(current["embed"], ensure_ascii=False),
        json.dumps(current["role_ids"]),
        current["log_channel_id"],
        current["channel_id"],
        current["message_id"],
    ))
    db.commit()


def build_embed(data: dict) -> discord.Embed:
    embed = discord.Embed(
        title=data.get("title") or None,
        description=data.get("description") or None,
        color=discord.Color.from_rgb(47, 49, 54),
    )
    if data.get("image"):
        embed.set_image(url=data["image"])
    if data.get("footer"):
        embed.set_footer(text=data["footer"])
    if not embed.title and not embed.description and not data.get("image"):
        embed.description = "กดปุ่มด้านล่างเพื่อยืนยันและรับยศ"
    return embed



def normalize_name(value: str) -> str:
    value = unicodedata.normalize("NFKC", value or "").casefold()
    return "".join(ch for ch in value if ch.isalnum())


NAME_CLAIM_KEYWORDS = (
    "administrator", "admin", "serverowner", "owner",
    "แอดมิน", "ผู้ดูแล", "เจ้าของ", "ทีมงาน",
)


def find_name_claims(names: list[str]) -> list[str]:
    found = []
    normalized_names = [normalize_name(name) for name in names if name]
    for keyword in NAME_CLAIM_KEYWORDS:
        normalized_keyword = normalize_name(keyword)
        if normalized_keyword and any(normalized_keyword in name for name in normalized_names):
            found.append(keyword)
    return found


async def inspect_member_profile(member: discord.Member) -> dict:
    """Collect the same account/profile checks shown in the reference clip."""
    created_at = member.created_at
    account_age_days = max(0, (datetime.now(timezone.utc) - created_at).days)

    banner_check_available = True
    try:
        user = await bot.fetch_user(member.id)
    except discord.HTTPException:
        user = member
        banner_check_available = False

    username = getattr(user, "name", None) or getattr(member, "name", "")
    global_name = getattr(user, "global_name", None)
    display_name = getattr(member, "display_name", None) or global_name or username
    profile_complete = bool(username and (global_name or getattr(member, "nick", None)))

    has_avatar = getattr(user, "avatar", None) is not None
    avatar_url = str(user.display_avatar.url) if has_avatar else None
    banner = getattr(user, "banner", None)
    banner_url = str(banner.url) if banner else None

    guild = member.guild
    protected_accounts = []

    owner = guild.get_member(guild.owner_id)
    if owner is None:
        try:
            owner = await guild.fetch_member(guild.owner_id)
        except (discord.HTTPException, discord.Forbidden):
            owner = None
    if owner is not None:
        protected_accounts.append(owner)

    protected_accounts.extend(
        other for other in guild.members
        if other.id != member.id and (
            other.guild_permissions.administrator
            or other.guild_permissions.manage_guild
        )
    )

    candidate_names = [username, display_name, global_name or ""]
    candidate_normalized = {normalize_name(name) for name in candidate_names if name}

    protected_name_matches = []
    seen_ids = set()
    for protected in protected_accounts:
        if protected.id == member.id or protected.id in seen_ids:
            continue
        seen_ids.add(protected.id)
        protected_names = {
            normalize_name(protected.name),
            normalize_name(protected.display_name),
        }
        protected_global = getattr(protected, "global_name", None)
        if protected_global:
            protected_names.add(normalize_name(protected_global))
        protected_names.discard("")
        if candidate_normalized.intersection(protected_names):
            label = "เจ้าของเซิร์ฟเวอร์" if protected.id == guild.owner_id else "แอดมิน/ผู้ดูแล"
            protected_name_matches.append(f"ชื่อซ้ำกับ{label}")

    keyword_matches = find_name_claims(candidate_names)
    impersonation_matches = list(protected_name_matches)
    if keyword_matches:
        impersonation_matches.append("พบคำที่อ้างสิทธิ์: " + ", ".join(keyword_matches))

    return {
        "created_at": created_at,
        "account_age_days": account_age_days,
        "is_bot": bool(member.bot),
        "username": username,
        "display_name": display_name,
        "profile_complete": profile_complete,
        "avatar_url": avatar_url,
        "has_avatar": has_avatar,
        "banner_check_available": banner_check_available,
        "banner_url": banner_url,
        "has_banner": bool(banner_url),
        "impersonation_matches": impersonation_matches,
        "keyword_matches": keyword_matches,
    }


def build_verification_embed(
    member: discord.Member,
    report: dict,
    stage: str,
    *,
    complete: bool = False,
    include_name_check: bool = True,
    role_names: list[str] | None = None,
    role_error: str | None = None,
    missing_roles: list[str] | None = None,
) -> discord.Embed:
    has_warning = bool(report["is_bot"] or report["impersonation_matches"])
    embed = discord.Embed(
        title="✅ ตรวจสอบตัวตนเสร็จสิ้น" if complete else "🔎 กำลังยืนยันตัวตน",
        description=stage,
        color=discord.Color.orange() if has_warning else discord.Color.blurple(),
        timestamp=datetime.now(timezone.utc),
    )

    account_status = "เป็นบอท ⚠️" if report["is_bot"] else "ไม่ใช่บอท ✅"
    lines = [
        f"{'⚠️' if report['is_bot'] else '✅'} บัญชี: อายุ **{report['account_age_days']:,} วัน** • {account_status}",
        f"{'✅' if report['profile_complete'] else '⚠️'} ข้อมูลโปรไฟล์ผู้ใช้{'ครบถ้วน' if report['profile_complete'] else 'ไม่ครบถ้วน'}",
        f"{'✅' if report['has_avatar'] else '⚠️'} {'พบรูปโปรไฟล์ที่ตั้งค่าเองแล้ว' if report['has_avatar'] else 'ไม่พบรูปโปรไฟล์ที่ตั้งค่าเอง'}",
    ]

    if not report["banner_check_available"]:
        lines.append("ℹ️ ไม่สามารถอ่านข้อมูล Banner ได้ (ไม่บังคับ)")
    elif report["has_banner"]:
        lines.append("✅ พบ Banner โปรไฟล์")
    else:
        lines.append("ℹ️ ไม่พบ Banner โปรไฟล์ (ไม่บังคับ)")

    if include_name_check:
        if report["impersonation_matches"]:
            detail = " • ".join(report["impersonation_matches"])
            lines.append(f"⚠️ ตรวจพบชื่อที่ควรตรวจสอบ: {detail}")
        else:
            lines.append("✅ ชื่อผู้ใช้ไม่พบคำที่อ้างสิทธิ์แอดมินหรือเจ้าของ")
    else:
        lines.append("⏳ กำลังตรวจสอบชื่อผู้ใช้กับแอดมินหรือเจ้าของ...")

    embed.add_field(name="ผลการตรวจสอบบัญชี Discord", value="\n".join(lines), inline=False)
    embed.add_field(
        name="ชื่อบัญชี",
        value=f"ชื่อผู้ใช้: `{report['username'] or 'ไม่พบ'}`\nชื่อที่แสดง: `{report['display_name'] or 'ไม่พบ'}`",
        inline=False,
    )

    if member.display_avatar:
        embed.set_thumbnail(url=member.display_avatar.url)
    if report["banner_url"]:
        embed.set_image(url=report["banner_url"])

    if complete:
        if role_error:
            embed.add_field(name="สถานะการให้ยศ", value=f"❌ {role_error}", inline=False)
        else:
            roles_text = ("\n".join(role_names) if role_names else
                          ("ไม่มียศที่สามารถเพิ่มได้ในตอนนี้" if missing_roles else "คุณมียศที่เปิดให้รับอยู่แล้ว"))
            embed.add_field(name="ยศที่ได้รับ", value=roles_text, inline=False)
        if missing_roles:
            embed.add_field(name="ยศที่ไม่พบในเซิร์ฟเวอร์", value=", ".join(missing_roles), inline=False)
    embed.set_footer(text=f"ตรวจสอบบัญชี {member}")
    return embed


class ClaimRoleView(SafeView):
    def __init__(self):
        super().__init__(timeout=None)
        self.busy = set()
        self.last_claim = {}

    @discord.ui.button(
        label="รับยศ", style=discord.ButtonStyle.success,
        emoji="✅", custom_id="rolebot:claim"
    )
    async def claim(self, interaction: discord.Interaction, button: discord.ui.Button):
        key = (interaction.guild_id, interaction.user.id)
        now = time.monotonic()
        if key in self.busy or now - self.last_claim.get(key, float("-inf")) < 10:
            return await interaction.response.send_message(
                "⏳ กรุณารอสักครู่ก่อนกดอีกครั้ง", ephemeral=True
            )
        self.busy.add(key)
        try:
            await self.process_claim(interaction)
        finally:
            self.busy.discard(key)
            self.last_claim[key] = time.monotonic()

    async def process_claim(self, interaction: discord.Interaction):
        if not interaction.guild or not isinstance(interaction.user, discord.Member):
            return await interaction.response.send_message(
                "คำสั่งนี้ใช้ได้ภายในเซิร์ฟเวอร์เท่านั้น", ephemeral=True
            )

        settings = get_settings(interaction.guild.id)
        role_ids = settings["role_ids"]
        if not role_ids:
            return await interaction.response.send_message(
                "ยังไม่มีรายการยศที่เปิดให้รับ กรุณาแจ้งหัวดิส", ephemeral=True
            )

        member = interaction.user
        waiting_embed = discord.Embed(
            title="🔎กำลังยืนยันตัวตน",
            description="⏳กำลังตรวจสอบบัญชี Discord...",
            color=discord.Color.blurple(),
        )
        await interaction.response.send_message(embed=waiting_embed, ephemeral=True)

        try:
            report = await inspect_member_profile(member)

            await interaction.edit_original_response(
                embed=build_verification_embed(
                    member, report,
                    "⏳กำลังตรวจสอบชื่อผู้ใช้กับแอดมินหรือเจ้าของ...",
                    include_name_check=False,
                )
            )
            await asyncio.sleep(0.45)
            await interaction.edit_original_response(
                embed=build_verification_embed(
                    member, report,
                    "⏳ผ่านการตรวจสอบแล้ว กำลังให้ยศ...",
                    include_name_check=True,
                )
            )
        except (discord.HTTPException, discord.Forbidden) as exc:
            return await interaction.edit_original_response(
                content=f"❌ ตรวจสอบข้อมูลบัญชีไม่สำเร็จ: {exc}", embed=None
            )

        roles_to_add = []
        missing = []
        for role_id in role_ids:
            role = interaction.guild.get_role(int(role_id))
            if role is None:
                missing.append(str(role_id))
            elif role not in member.roles:
                roles_to_add.append(role)

        role_names = [role.mention for role in roles_to_add]
        role_error = None
        try:
            if roles_to_add:
                await member.add_roles(*roles_to_add, reason="Member self-role claim")
        except discord.Forbidden:
            role_error = "บอทไม่มีสิทธิ์เพิ่มยศ กรุณาตรวจสอบ Manage Roles และลำดับ Role"
        except discord.HTTPException:
            role_error = "Discord ไม่สามารถเพิ่มยศได้ กรุณาลองใหม่อีกครั้ง"

        final_stage = (
            "⚠️ ตรวจสอบเสร็จสิ้น แต่สิทธิ์ให้ยศมีปัญหา"
            if role_error else "✅ผ่านการตรวจสอบแล้ว ประกาศผลการยืนยันตัวตนเรียบร้อย"
        )
        final_embed = build_verification_embed(
            member,
            report,
            final_stage,
            complete=True,
            include_name_check=True,
            role_names=role_names,
            role_error=role_error,
            missing_roles=missing,
        )
        await interaction.edit_original_response(content=None, embed=final_embed)

        log_id = settings["log_channel_id"]
        log_channel = interaction.guild.get_channel(log_id) if log_id else None
        if isinstance(log_channel, discord.TextChannel):
            log_embed = discord.Embed(
                title="✅สมาชิกดำเนินการยืนยันตัวตน",
                color=discord.Color.orange() if report["impersonation_matches"] else discord.Color.green(),
                timestamp=datetime.now(timezone.utc),
            )
            log_embed.add_field(name="สมาชิก", value=f"{member.mention} (`{member.id}`)", inline=False)
            log_embed.add_field(
                name="บัญชี", value=f"อายุ {report['account_age_days']:,} วัน • "
                f"{'เป็นบอท' if report['is_bot'] else 'ไม่ใช่บอท'}", inline=True
            )
            log_embed.add_field(
                name="โปรไฟล์", value=(
                    f"{'ครบถ้วน' if report['profile_complete'] else 'ไม่ครบถ้วน'} • "
                    f"{'มีรูปโปรไฟล์' if report['has_avatar'] else 'ไม่มีรูปโปรไฟล์'} • "
                    f"{'ตรวจไม่ได้ (ไม่บังคับ)' if not report['banner_check_available'] else ('มี Banner' if report['has_banner'] else 'ไม่มี Banner (ไม่บังคับ)')}"
                ), inline=False
            )
            log_embed.add_field(
                name="ชื่อแอบอ้าง", value="พบข้อควรตรวจสอบ: " + "; ".join(report["impersonation_matches"])
                if report["impersonation_matches"] else "ไม่พบคำอ้างสิทธิ์แอดมินหรือเจ้าของ", inline=False
            )
            log_embed.add_field(
                name="ยศที่เพิ่ม", value="ไม่มี" if role_error else (", ".join(role_names) if role_names else "ไม่มี (มีอยู่แล้ว)"),
                inline=False
            )
            log_embed.add_field(name="สถานะ", value=role_error or "ดำเนินการเสร็จสิ้น", inline=False)
            try:
                await log_channel.send(embed=log_embed)
            except discord.HTTPException:
                pass


class EmbedModal(discord.ui.Modal, title="ตั้งค่า Embed รับยศ"):
    title_input = discord.ui.TextInput(
        label="Title", required=False, max_length=256,
        placeholder="หัวข้อ Embed"
    )
    description_input = discord.ui.TextInput(
        label="Description", required=False, style=discord.TextStyle.paragraph,
        max_length=4000, placeholder="รายละเอียดที่ต้องการแสดง"
    )
    image_input = discord.ui.TextInput(
        label="Image", required=False, max_length=500,
        placeholder="https://example.com/image.png"
    )
    footer_input = discord.ui.TextInput(
        label="Footer", required=False, max_length=2048,
        placeholder="ข้อความท้าย Embed"
    )

    def __init__(self, draft=None):
        super().__init__()
        draft = draft or {}
        self.title_input.default = draft.get("title", "")
        self.description_input.default = draft.get("description", "")
        self.image_input.default = draft.get("image", "")
        self.footer_input.default = draft.get("footer", "")

    async def on_error(self, interaction: discord.Interaction, error: Exception):
        await report_error(interaction, error)

    async def on_submit(self, interaction: discord.Interaction):
        data = {
            "title": str(self.title_input.value).strip(),
            "description": str(self.description_input.value).strip(),
            "image": str(self.image_input.value).strip(),
            "footer": str(self.footer_input.value).strip(),
        }
        if data["image"] and not data["image"].startswith(("https://", "http://")):
            return await interaction.response.send_message(
                "Image URL ต้องขึ้นต้นด้วย http:// หรือ https://", ephemeral=True
            )
        if len(build_embed(data)) > 6000:
            return await interaction.response.send_message(
                "ข้อความ Embed รวมกันต้องไม่เกิน 6000 ตัวอักษร", ephemeral=True
            )
        await interaction.response.send_message(
            "ตัวอย่าง Embed ของคุณ:", embed=build_embed(data),
            view=PreviewView(data), ephemeral=True
        )


class PreviewView(SafeView):
    def __init__(self, draft):
        super().__init__(timeout=600)
        self.draft = draft

    @discord.ui.button(label="ยืนยัน", style=discord.ButtonStyle.success, emoji="✅")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(
            content="เลือกห้องที่ต้องการส่ง Embed:", view=PublishChannelView(self.draft)
        )

    @discord.ui.button(label="ยกเลิก", style=discord.ButtonStyle.danger, emoji="✖️")
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(
            content="ยกเลิกการตั้งค่าแล้ว", embed=None, view=None
        )

    @discord.ui.button(label="แก้ไข", style=discord.ButtonStyle.primary, emoji="✏️")
    async def edit(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(EmbedModal(self.draft))


class PublishChannelView(SafeView):
    def __init__(self, draft):
        super().__init__(timeout=300)
        self.draft = draft
        self.add_item(ChannelPicker(draft))


class ChannelPicker(discord.ui.ChannelSelect):
    def __init__(self, draft):
        super().__init__(
            placeholder="เลือกห้องที่จะส่ง Embed",
            channel_types=[discord.ChannelType.text],
            min_values=1, max_values=1
        )
        self.draft = draft

    async def callback(self, interaction: discord.Interaction):
        channel = interaction.guild.get_channel(self.values[0].id)
        if not isinstance(channel, discord.TextChannel):
            return await interaction.response.send_message("กรุณาเลือก Text Channel", ephemeral=True)

        settings = get_settings(interaction.guild.id)
        if not settings["role_ids"]:
            return await interaction.response.send_message(
                "ยังไม่ได้ตั้งค่ายศ ใช้ `/setup role` เพื่อเลือกรายการยศก่อน", ephemeral=True
            )

        try:
            message = await channel.send(
                embed=build_embed(self.draft), view=ClaimRoleView()
            )
        except discord.Forbidden:
            return await interaction.response.send_message(
                "บอทไม่มีสิทธิ์ส่งข้อความหรือ Embed ในห้องนี้", ephemeral=True
            )
        except discord.HTTPException as exc:
            return await interaction.response.send_message(
                f"ส่ง Embed ไม่สำเร็จ: {exc}", ephemeral=True
            )

        save_settings(
            interaction.guild.id, embed=self.draft,
            channel_id=channel.id, message_id=message.id
        )
        await interaction.response.edit_message(
            content=f"✅ ส่ง Embed รับยศไปที่ {channel.mention} เรียบร้อยแล้ว",
            embed=None, view=None
        )


class RolePickerView(SafeView):
    def __init__(self):
        super().__init__(timeout=300)
        self.add_item(RolePicker())


class RolePicker(discord.ui.RoleSelect):
    def __init__(self):
        super().__init__(
            placeholder="เลือกยศที่สมาชิกสามารถรับได้",
            min_values=1, max_values=25
        )

    async def callback(self, interaction: discord.Interaction):
        if any(role.is_default() or role.managed for role in self.values):
            return await interaction.response.send_message(
                "เลือก @everyone หรือยศของบอท/ระบบไม่ได้", ephemeral=True
            )
        chosen = [role for role in self.values if role < interaction.guild.me.top_role]
        if len(chosen) != len(self.values):
            return await interaction.response.send_message(
                "มีบางยศที่อยู่สูงกว่าหรือเท่ากับยศสูงสุดของบอท กรุณาปรับลำดับ Role ก่อน",
                ephemeral=True
            )
        save_settings(interaction.guild.id, role_ids=[role.id for role in chosen])
        await interaction.response.edit_message(
            content="✅ บันทึกรายการยศแล้ว\n" +
                    "\n".join(f"• {role.mention}" for role in chosen),
            view=None
        )


class LogChannelView(SafeView):
    def __init__(self):
        super().__init__(timeout=300)
        self.add_item(LogChannelPicker())


class LogChannelPicker(discord.ui.ChannelSelect):
    def __init__(self):
        super().__init__(
            placeholder="เลือกห้องสำหรับบันทึก Log",
            channel_types=[discord.ChannelType.text],
            min_values=1, max_values=1
        )

    async def callback(self, interaction: discord.Interaction):
        channel = self.values[0]
        save_settings(interaction.guild.id, log_channel_id=channel.id)
        await interaction.response.edit_message(
            content=f"✅ ตั้งค่าห้อง Log เป็น {channel.mention} แล้ว", view=None
        )


class SetupGroup(app_commands.Group):
    def __init__(self):
        super().__init__(name="setup", description="ตั้งค่าระบบรับยศ")

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not interaction.guild:
            await interaction.response.send_message("ใช้คำสั่งนี้ในเซิร์ฟเวอร์เท่านั้น", ephemeral=True)
            return False
        if not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message("ต้องมีสิทธิ์ Manage Server", ephemeral=True)
            return False
        return True

    @app_commands.command(name="verify", description="ตั้งค่า Embed รับยศ")
    async def verify(self, interaction: discord.Interaction):
        await interaction.response.send_modal(EmbedModal())

    @app_commands.command(name="role", description="เลือกรายการยศที่เปิดให้สมาชิกกดรับ")
    async def role(self, interaction: discord.Interaction):
        await interaction.response.send_message(
            "เลือกรายการยศที่ต้องการเปิดให้รับ:",
            view=RolePickerView(), ephemeral=True
        )

    @app_commands.command(name="log", description="ตั้งค่าห้องบันทึกการยืนยันรับยศ")
    async def log(self, interaction: discord.Interaction):
        await interaction.response.send_message(
            "เลือกห้องสำหรับบันทึก Log:", view=LogChannelView(), ephemeral=True
        )


class UsageMeter:
    """อ่านค่า RAM/CPU ตามลิมิตของคอนเทนเนอร์ ถ้าไม่มีใช้ค่าของเครื่อง"""

    def __init__(self):
        self.last = None
        psutil.cpu_percent()

    @staticmethod
    def read(path):
        with open(path) as file:
            return file.read()

    def ram(self):
        try:
            limit = int(self.read("/sys/fs/cgroup/memory.max"))
            used = int(self.read("/sys/fs/cgroup/memory.current"))
            stats = dict(line.split() for line in self.read("/sys/fs/cgroup/memory.stat").splitlines())
            used -= int(stats.get("inactive_file", 0))
            return used / limit * 100
        except (OSError, ValueError):
            return psutil.virtual_memory().percent

    def cpu(self):
        try:
            quota, period = self.read("/sys/fs/cgroup/cpu.max").split()
            cores = int(quota) / int(period)
            stats = dict(line.split() for line in self.read("/sys/fs/cgroup/cpu.stat").splitlines())
            current = (int(stats["usage_usec"]) / 1_000_000, time.monotonic())
        except (OSError, ValueError, KeyError):
            return psutil.cpu_percent()
        previous, self.last = self.last, current
        if previous is None:
            return 0.0
        return (current[0] - previous[0]) / (current[1] - previous[1]) / cores * 100


meter = UsageMeter()


@tasks.loop(seconds=30)
async def update_status():
    if not bot.is_ready():
        return
    try:
        text = f"RAM {meter.ram():.0f}% | CPU {meter.cpu():.0f}%"
        await bot.change_presence(activity=discord.CustomActivity(name=text))
    except Exception:
        log.exception("Status update failed")


@update_status.before_loop
async def before_update_status():
    await bot.wait_until_ready()


intents = discord.Intents.default()
intents.guilds = True
intents.members = True

class RoleBot(commands.Bot):
    async def setup_hook(self):
        self.add_view(ClaimRoleView())
        self.tree.on_error = report_error
        try:
            await self.tree.sync()
        except discord.HTTPException:
            log.exception("Command sync failed")
        update_status.start()

bot = RoleBot(
    command_prefix="!", intents=intents,
    allowed_mentions=discord.AllowedMentions.none(),
)
bot.tree.add_command(SetupGroup())


app = Flask(__name__)

@app.get("/")
def home():
    return jsonify({
        "name": "Discord Role Bot",
        "status": "online" if bot.is_ready() else "starting",
        "service": "rolebot"
    })

@app.get("/health")
def health():
    return jsonify({"ok": True, "discord_ready": bot.is_ready()}), 200


def run_web():
    app.run(host="0.0.0.0", port=PORT, debug=False, use_reloader=False)


if __name__ == "__main__":
    import threading
    threading.Thread(target=run_web, daemon=True).start()
    try:
        bot.run(TOKEN, root_logger=True)
    except discord.HTTPException as exc:
        if exc.status == 429:
            log.error("Discord rate limit (429): waiting 15 minutes before exit")
            time.sleep(900)
        raise
