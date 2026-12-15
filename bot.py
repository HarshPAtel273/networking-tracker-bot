"""Record networking conversations through a three-question Telegram flow."""

from __future__ import annotations

import logging
import json
import os
import csv
from io import BytesIO, StringIO
from pathlib import Path
from uuid import uuid4
from urllib.parse import urlencode

from dotenv import load_dotenv
from telegram import (
    BotCommand,
    BotCommandScopeAllGroupChats,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    ForceReply,
    Update,
    KeyboardButton,
    KeyboardButtonRequestChat,
    KeyboardButtonRequestUsers,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    WebAppInfo,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.error import Forbidden, TelegramError
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from storage import EntryStore, STORAGE_ERRORS

LOGGER = logging.getLogger(__name__)
NAME, GROUP, DISCUSSION = range(3)
GROUP_OPTIONS = ("Shisu Mandal", "Group 1", "Group 2", "Group 3")
GROUP_ORDER = {name: index for index, name in enumerate(GROUP_OPTIONS)}

MEMBER_COMMANDS = [
    BotCommand("start", "Start the bot"),
    BotCommand("new", "Add a networking entry"),
    BotCommand("entries", "Review networking notes"),
    BotCommand("cancel", "Cancel an unfinished entry"),
    BotCommand("help", "Show help"),
    BotCommand("id", "Show user and chat IDs"),
]
COORDINATOR_COMMANDS = MEMBER_COMMANDS + [
    BotCommand("export", "Download this group’s spreadsheet"),
]
ADMIN_COMMANDS = MEMBER_COMMANDS + [
    BotCommand("export", "Download this chat’s spreadsheet"),
    BotCommand("exportall", "Download all bot entries"),
    BotCommand("adminlogout", "Remove your admin access"),
]
MASTER_COMMANDS = MEMBER_COMMANDS + [
    BotCommand("export", "Download this chat’s spreadsheet"),
    BotCommand("exportall", "Download all bot entries"),
    BotCommand("status", "Global bot activity report"),
    BotCommand("roles", "See all roles given out"),
    BotCommand("grantadmin", "Pick a person to make admin"),
    BotCommand("revokeadmin", "Pick a person to revoke admin"),
    BotCommand("grantcoordinator", "Pick person and group for coordinator"),
    BotCommand("revokecoordinator", "Pick a person to revoke coordinator"),
    BotCommand("sanitize", "Delete all networking entries"),
]

# Reply-keyboard labels shown under the typing field (same idea as “Add entry”).
BTN_NEW = "New entry"
BTN_ENTRIES = "Entries"
BTN_EXPORT = "Export"
BTN_EXPORT_ALL = "Export all"
BTN_STATUS = "Status"
BTN_ROLES = "Roles"
BTN_HELP = "Help"
BTN_ID = "My IDs"
BTN_CANCEL = "Cancel"
BTN_ADMIN_LOGOUT = "Admin logout"
BTN_GRANT_ADMIN = "Grant admin"
BTN_GRANT_COORD = "Grant coordinator"
BTN_REVOKE_COORD = "Revoke coordinator"
BTN_REVOKE_ADMIN = "Revoke admin"
BTN_SANITIZE = "Sanitize database"
BTN_REPORTS = "Reports"
BTN_MANAGE_ACCESS = "Manage access"
BTN_DATABASE = "Database"
BTN_BACK = "Back"
BTN_CHOOSE_PERSON = "Choose person"
BTN_CHOOSE_GROUP = "Choose group"
BTN_CANCEL_PICK = "Cancel pick"
SANITIZE_CONFIRM_TEXT = "DELETE ALL ENTRIES"
REQUEST_USER_ID = 1
REQUEST_CHAT_ID = 2


def chunk_buttons(labels, width=2):
    buttons = [KeyboardButton(label) for label in labels]
    return [buttons[index:index + width] for index in range(0, len(buttons), width)]


def role_keyboard(store, user_id, *, chat_type="private", master_menu="home"):
    """Persistent keyboard under the typing space, scoped to the user’s role."""
    labels = [BTN_NEW, BTN_ENTRIES]
    if chat_type == "private":
        if is_master(user_id):
            if master_menu == "reports":
                labels.extend([BTN_EXPORT, BTN_EXPORT_ALL, BTN_STATUS, BTN_ROLES, BTN_BACK])
            elif master_menu == "access":
                labels.extend([
                    BTN_GRANT_ADMIN, BTN_REVOKE_ADMIN,
                    BTN_GRANT_COORD, BTN_REVOKE_COORD, BTN_BACK,
                ])
            elif master_menu == "database":
                labels.extend([BTN_SANITIZE, BTN_BACK])
            else:
                labels.extend([BTN_REPORTS, BTN_MANAGE_ACCESS, BTN_DATABASE, BTN_HELP, BTN_ID, BTN_CANCEL])
        elif store.is_admin(user_id):
            labels.extend([BTN_EXPORT, BTN_EXPORT_ALL, BTN_ADMIN_LOGOUT, BTN_HELP, BTN_ID, BTN_CANCEL])
        elif store.coordinator_chat_ids(user_id):
            labels.extend([BTN_EXPORT, BTN_HELP, BTN_ID, BTN_CANCEL])
        else:
            labels.extend([BTN_HELP, BTN_ID, BTN_CANCEL])
    else:
        if can_view_all_bot(store, user_id) or (store.coordinator_chat_ids(user_id)):
            labels.append(BTN_EXPORT)
        labels.extend([BTN_HELP, BTN_ID, BTN_CANCEL])
    return ReplyKeyboardMarkup(
        chunk_buttons(labels, 2),
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="Choose a button or type a message",
    )


async def reply_menu(update, context, text, **kwargs):
    """Send a reply and keep the role keyboard in private chats only."""
    store = context.bot_data["store"]
    user_id = update.effective_user.id
    chat_type = getattr(update.effective_chat, "type", None) or "private"
    if chat_type != "private":
        # Group replies should not create notifications or a keyboard for every member.
        kwargs.setdefault("disable_notification", True)
        await update.effective_message.reply_text(text, **kwargs)
        return
    await update.effective_message.reply_text(
        text,
        reply_markup=role_keyboard(
            store, user_id, chat_type=chat_type,
            master_menu=getattr(context, "user_data", {}).get("master_menu", "home"),
        ),
        **kwargs,
    )


async def remove_group_request(update: Update) -> None:
    """Remove a command/button message when the bot has Delete Messages access."""
    if not update.effective_chat or update.effective_chat.type == "private" or not update.effective_message:
        return
    try:
        await update.effective_message.delete()
    except TelegramError:
        # Deleting messages is optional: it requires the bot to be a group admin.
        pass

def get_token() -> str:
    """Load and validate the Telegram bot token."""
    load_dotenv(Path(__file__).with_name(".env"))
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN is missing. Copy .env.example to .env and add "
            "the token from @BotFather."
        )
    return token


def master_user_id() -> int:
    raw = os.getenv("MASTER_USER_ID", "").strip()
    if not raw:
        return 0
    try:
        return int(raw)
    except ValueError:
        LOGGER.warning("MASTER_USER_ID must be a numeric Telegram user ID")
        return 0


def is_master(user_id) -> bool:
    return user_id == master_user_id()


def can_view_all_bot(store, user_id) -> bool:
    return is_master(user_id) or store.is_admin(user_id)


def can_view_chat(store, user_id, chat_id) -> bool:
    if can_view_all_bot(store, user_id):
        return True
    return store.is_coordinator_for(user_id, chat_id)


def help_text_for(store, user_id) -> str:
    lines = [
        "/new — add a networking entry",
        "/entries — view saved entries you can access",
        "/cancel — cancel an unfinished entry",
        "/help — show help",
        "/id — show your Telegram IDs",
    ]
    if is_master(user_id):
        lines[2:2] = [
            "/export — download this chat’s spreadsheet",
            "/exportall — download every entry in the bot",
            "/status — global activity report",
            "/roles — see all roles given out",
            "Manage access — Grant/Revoke admin or coordinator by picking in Telegram (no typing IDs)",
            "/sanitize — delete all networking entries (confirmation required)",
        ]
    elif store.is_admin(user_id):
        lines[2:2] = [
            "/export — download this chat’s spreadsheet",
            "/exportall — download every entry in the bot",
            "/adminlogout — remove your admin access",
        ]
    elif store.coordinator_chat_ids(user_id):
        lines.insert(2, "/export — download your group’s spreadsheet")
    lines.append("")
    lines.append(
        "Use /new to record the balak’s name, his group, and what you talked about. "
        "Entries added in a group chat are shared with that chat."
    )
    return "\n".join(lines)


def display_name(update: Update) -> str:
    """Return a friendly name even when Telegram omits user information."""
    user = update.effective_user
    return user.first_name if user and user.first_name else "there"


def spreadsheet_cell(value: object) -> str:
    """Prevent user-entered text from becoming a spreadsheet formula."""
    text = str(value if value is not None else "")
    if text.startswith(("=", "+", "-", "@", "\t", "\r", "\n")):
        return "'" + text
    return text


async def deny_access(update: Update) -> None:
    if update.effective_message:
        await update.effective_message.reply_text("You don’t have access to that command.")


async def refresh_user_commands(bot, store, user_id: int) -> None:
    """Update the private-chat command menu for one elevated (or demoted) user."""
    scope = BotCommandScopeChat(chat_id=user_id)
    if is_master(user_id):
        await bot.set_my_commands(MASTER_COMMANDS, scope=scope)
        return
    if store.is_admin(user_id):
        await bot.set_my_commands(ADMIN_COMMANDS, scope=scope)
        return
    if store.coordinator_chat_ids(user_id):
        await bot.set_my_commands(COORDINATOR_COMMANDS, scope=scope)
        return
    try:
        await bot.delete_my_commands(scope=scope)
    except Exception:
        await bot.set_my_commands(MEMBER_COMMANDS, scope=scope)


async def set_commands(application: Application) -> None:
    """Populate Telegram's command suggestion menus by role."""
    bot = application.bot
    store = application.bot_data["store"]
    await bot.set_my_commands(MEMBER_COMMANDS, scope=BotCommandScopeDefault())
    await bot.set_my_commands(MEMBER_COMMANDS, scope=BotCommandScopeAllGroupChats())
    await refresh_user_commands(bot, store, master_user_id())
    for user_id in store.elevated_user_ids():
        if user_id != master_user_id():
            await refresh_user_commands(bot, store, user_id)


def user_picker_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton(
                BTN_CHOOSE_PERSON,
                request_users=KeyboardButtonRequestUsers(
                    request_id=REQUEST_USER_ID,
                    user_is_bot=False,
                    max_quantity=1,
                    request_name=True,
                ),
            )],
            [KeyboardButton(BTN_CANCEL_PICK)],
        ],
        resize_keyboard=True,
        one_time_keyboard=True,
    )


def group_picker_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton(
                BTN_CHOOSE_GROUP,
                request_chat=KeyboardButtonRequestChat(
                    request_id=REQUEST_CHAT_ID,
                    chat_is_channel=False,
                    bot_is_member=True,
                    request_title=True,
                ),
            )],
            [KeyboardButton(BTN_CANCEL_PICK)],
        ],
        resize_keyboard=True,
        one_time_keyboard=True,
    )


async def start_role_pick(update: Update, context: ContextTypes.DEFAULT_TYPE, action: str) -> None:
    """Begin a master role change using Telegram’s native user/group pickers."""
    if not update.effective_user or not update.effective_message:
        return
    if not is_master(update.effective_user.id) or update.effective_chat.type != "private":
        await deny_access(update)
        return
    context.user_data["master_menu"] = "access"
    context.user_data["role_pick"] = {"action": action}
    prompts = {
        "grant_admin": "Tap Choose person, then pick who should become an admin.",
        "revoke_admin": "Tap Choose person, then pick which admin to revoke.",
        "grant_coordinator": "Tap Choose person, then pick the coordinator. Next you’ll pick their group.",
        "revoke_coordinator": "Tap Choose person, then pick whose coordinator access to remove.",
    }
    await update.effective_message.reply_text(
        prompts[action],
        reply_markup=user_picker_keyboard(),
    )


async def cancel_role_pick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.pop("role_pick", None)
    context.user_data["master_menu"] = "access"
    await reply_menu(update, context, "Role change cancelled.")


async def apply_role_user(update: Update, context: ContextTypes.DEFAULT_TYPE, user_id: int, label: str) -> None:
    pick = context.user_data.get("role_pick") or {}
    action = pick.get("action")
    store = context.bot_data["store"]
    if action == "grant_admin":
        if user_id == master_user_id():
            context.user_data.pop("role_pick", None)
            await reply_menu(update, context, "That account is already master.")
            return
        store.grant_admin(user_id)
        await refresh_user_commands(context.bot, store, user_id)
        context.user_data.pop("role_pick", None)
        await reply_menu(update, context, f"Admin access granted for {label} ({user_id}).")
        return
    if action == "revoke_admin":
        if user_id == master_user_id():
            context.user_data.pop("role_pick", None)
            await reply_menu(update, context, "You cannot revoke the master account.")
            return
        store.revoke_admin(user_id)
        await refresh_user_commands(context.bot, store, user_id)
        context.user_data.pop("role_pick", None)
        await reply_menu(update, context, f"Admin access removed for {label} ({user_id}).")
        return
    if action == "revoke_coordinator":
        store.revoke_coordinator(user_id)
        await refresh_user_commands(context.bot, store, user_id)
        context.user_data.pop("role_pick", None)
        await reply_menu(update, context, f"Coordinator access removed for {label} ({user_id}).")
        return
    if action == "grant_coordinator":
        pick["user_id"] = user_id
        pick["label"] = label
        context.user_data["role_pick"] = pick
        await update.effective_message.reply_text(
            f"Person selected: {label} ({user_id}).\n"
            "Tap Choose group and pick the Telegram group they coordinate.",
            reply_markup=group_picker_keyboard(),
        )
        return
    context.user_data.pop("role_pick", None)
    await reply_menu(update, context, "That role request expired. Use Manage access again.")


async def on_users_shared(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.effective_message or not update.effective_message.users_shared:
        return
    if not is_master(update.effective_user.id) or update.effective_chat.type != "private":
        return
    if not context.user_data.get("role_pick"):
        return
    shared = update.effective_message.users_shared.users
    if not shared:
        await reply_menu(update, context, "No person was selected.")
        return
    person = shared[0]
    label = " ".join(part for part in (person.first_name, person.last_name) if part) or "Selected user"
    await apply_role_user(update, context, person.user_id, label)


async def on_chat_shared(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.effective_message or not update.effective_message.chat_shared:
        return
    if not is_master(update.effective_user.id) or update.effective_chat.type != "private":
        return
    pick = context.user_data.get("role_pick") or {}
    if pick.get("action") != "grant_coordinator" or "user_id" not in pick:
        context.user_data.pop("role_pick", None)
        await reply_menu(update, context, "That role request expired. Use Manage access again.")
        return
    chat_id = update.effective_message.chat_shared.chat_id
    title = update.effective_message.chat_shared.title or f"chat {chat_id}"
    if chat_id >= 0:
        context.user_data.pop("role_pick", None)
        await reply_menu(update, context, "Please choose a group chat, not a private chat.")
        return
    user_id = pick["user_id"]
    label = pick.get("label") or str(user_id)
    store = context.bot_data["store"]
    store.grant_coordinator(user_id, chat_id)
    await refresh_user_commands(context.bot, store, user_id)
    context.user_data.pop("role_pick", None)
    await reply_menu(
        update, context,
        f"Coordinator access granted for {label} ({user_id}) on {title} ({chat_id}).",
    )


async def admin_command_retired(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Legacy /admin password self-promotion is removed; master grants via picker."""
    if not update.effective_message:
        return
    await update.effective_message.reply_text(
        "Password admin login is no longer available.\n"
        "Ask the master to tap Manage access → Grant admin and pick you in Telegram."
    )


async def admin_logout(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.effective_message:
        return
    if is_master(update.effective_user.id):
        await reply_menu(update, context, "The master account cannot log out of admin access.")
        return
    store = context.bot_data["store"]
    if not store.is_admin(update.effective_user.id):
        await deny_access(update)
        return
    store.revoke_admin(update.effective_user.id)
    await refresh_user_commands(context.bot, store, update.effective_user.id)
    await reply_menu(update, context, "Admin access removed.")


async def begin_prompt(update, context, prompt_key: str, message: str) -> None:
    context.user_data["awaiting_menu_prompt"] = prompt_key
    await update.effective_message.reply_text(message, reply_markup=ReplyKeyboardRemove())


async def finish_menu_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    prompt = context.user_data.pop("awaiting_menu_prompt", None)
    if not prompt:
        return False
    text = (update.effective_message.text or "").strip()
    if prompt == "sanitize":
        await confirm_sanitize(update, context, text)
    else:
        await reply_menu(update, context, "That request expired. Use the buttons below.")
    return True


async def menu_button_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Map keyboard button taps to the same actions as slash commands."""
    text = (update.effective_message.text or "").strip()
    context.args = []
    if text == BTN_CANCEL_PICK:
        await cancel_role_pick(update, context)
    elif is_master(update.effective_user.id) and text in (BTN_REPORTS, BTN_MANAGE_ACCESS, BTN_DATABASE, BTN_BACK):
        context.user_data.pop("role_pick", None)
        context.user_data["master_menu"] = {
            BTN_REPORTS: "reports",
            BTN_MANAGE_ACCESS: "access",
            BTN_DATABASE: "database",
            BTN_BACK: "home",
        }[text]
        headings = {
            "reports": "Reports: choose an option below.",
            "access": "Manage access: tap Grant/Revoke, then pick in Telegram (no typing).",
            "database": "Database: choose an option below.",
            "home": "Master menu.",
        }
        await reply_menu(update, context, headings[context.user_data["master_menu"]])
    elif text == BTN_NEW:
        await request_entry(update, context)
    elif text == BTN_ENTRIES:
        await list_entries(update, context)
    elif text == BTN_EXPORT:
        await export_entries(update, context)
    elif text == BTN_EXPORT_ALL:
        await export_all_entries(update, context)
    elif text == BTN_STATUS:
        await status_command(update, context)
    elif text == BTN_ROLES:
        await roles_command(update, context)
    elif text == BTN_HELP:
        await help_command(update, context)
    elif text == BTN_ID:
        await show_id(update, context)
    elif text == BTN_CANCEL:
        await cancel(update, context)
    elif text == BTN_ADMIN_LOGOUT:
        await admin_logout(update, context)
    elif text == BTN_SANITIZE:
        await sanitize_command(update, context)
    elif text == BTN_GRANT_ADMIN:
        await start_role_pick(update, context, "grant_admin")
    elif text == BTN_REVOKE_ADMIN:
        await start_role_pick(update, context, "revoke_admin")
    elif text == BTN_GRANT_COORD:
        await start_role_pick(update, context, "grant_coordinator")
    elif text == BTN_REVOKE_COORD:
        await start_role_pick(update, context, "revoke_coordinator")
    else:
        return False
    return True


async def private_text_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Role buttons, sanitize confirm, then idle tip — one private-text pipeline."""
    if await finish_menu_prompt(update, context):
        return
    if await menu_button_message(update, context):
        return
    await idle_message(update, context)


async def group_menu_button_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await menu_button_message(update, context):
        return


async def grant_admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await start_role_pick(update, context, "grant_admin")


async def revoke_admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await start_role_pick(update, context, "revoke_admin")


async def grant_coordinator_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await start_role_pick(update, context, "grant_coordinator")


async def revoke_coordinator_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await start_role_pick(update, context, "revoke_coordinator")


async def roles_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.effective_message:
        return
    if not is_master(update.effective_user.id) or update.effective_chat.type != "private":
        await deny_access(update)
        return
    store = context.bot_data["store"]
    try:
        roster = store.list_roles()
    except STORAGE_ERRORS:
        if context.bot_data.get("webhook_mode"):
            raise
        await update.effective_message.reply_text("I couldn’t load the role roster. Please try again.")
        return

    lines = [
        "Roles given out",
        f"Master: you ({master_user_id()})",
        "",
        f"Admins ({len(roster['admins'])})",
    ]
    if not roster["admins"]:
        lines.append("None yet.")
    else:
        for row in roster["admins"]:
            name = row.get("author_name") or "(no name on file)"
            lines.append(f"• {row['user_id']} — {name}")

    lines.append("")
    lines.append(f"Coordinators ({len(roster['coordinators'])})")
    if not roster["coordinators"]:
        lines.append("None yet.")
    else:
        for row in roster["coordinators"]:
            name = row.get("author_name") or "(no name on file)"
            title = f"chat {row['chat_id']}"
            try:
                chat = await context.bot.get_chat(row["chat_id"])
                if chat.title:
                    title = f"{chat.title} ({row['chat_id']})"
            except Exception:
                pass
            lines.append(f"• {row['user_id']} — {name} → {title}")

    await reply_menu(update, context, "\n".join(lines))


async def status_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.effective_message:
        return
    if not is_master(update.effective_user.id) or update.effective_chat.type != "private":
        await deny_access(update)
        return
    store = context.bot_data["store"]
    try:
        report = store.activity_report()
    except STORAGE_ERRORS:
        if context.bot_data.get("webhook_mode"):
            raise
        await update.effective_message.reply_text("I couldn’t load the status report. Please try again.")
        return

    lines = [
        "Networking Tracker — status",
        f"Entries: {report['total']} total · {report['today']} today · {report['week']} this week",
        f"Contributors: {report['contributors']} · Chats: {report['chats']}",
        f"Open forms: {report['open_forms']}",
        f"Roles: {report['admins']} admins · {report['coordinators']} coordinators",
        "",
        "By group:",
    ]
    if report["by_group"]:
        for row in report["by_group"]:
            lines.append(f"• {row['group_name']} — {row['n']}")
    else:
        lines.append("None yet.")

    lines.append("")
    lines.append("Top chats:")
    if report["top_chats"]:
        for row in report["top_chats"]:
            chat_id = row["chat_id"]
            label = f"Private log ({chat_id})" if chat_id > 0 else f"Group {chat_id}"
            try:
                chat = await context.bot.get_chat(chat_id)
                if chat.title:
                    label = chat.title
                elif chat_id > 0 and chat.first_name:
                    label = f"Private · {chat.first_name}"
            except Exception:
                pass
            lines.append(f"• {label} — {row['n']}")
    else:
        lines.append("None yet.")

    lines.append("")
    lines.append(
        f"Latest entry: {report['latest']} UTC" if report["latest"] else "Latest entry: none yet"
    )
    await reply_menu(update, context, "\n".join(lines))


async def sanitize_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Ask master to confirm wiping every networking entry."""
    if not update.effective_user or not update.effective_message:
        return
    if not is_master(update.effective_user.id) or update.effective_chat.type != "private":
        await deny_access(update)
        return
    store = context.bot_data["store"]
    try:
        total = store.activity_report()["total"]
    except STORAGE_ERRORS:
        if context.bot_data.get("webhook_mode"):
            raise
        await reply_menu(update, context, "I couldn’t check the database. Please try again.")
        return
    await begin_prompt(
        update, context, "sanitize",
        "This will permanently delete ALL networking entries"
        f" ({total} currently saved), open forms, and sheet delivery records.\n\n"
        "Roles (admins/coordinators) are kept.\n\n"
        f"Type exactly:\n{SANITIZE_CONFIRM_TEXT}\n\nto confirm, or anything else to cancel.",
    )


async def confirm_sanitize(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str) -> None:
    if text != SANITIZE_CONFIRM_TEXT:
        await reply_menu(update, context, "Sanitize cancelled. No entries were deleted.")
        return
    store = context.bot_data["store"]
    try:
        deleted = store.sanitize_entries()
    except STORAGE_ERRORS:
        if context.bot_data.get("webhook_mode"):
            raise
        await reply_menu(update, context, "I couldn’t sanitize the database. Please try again.")
        return
    await reply_menu(
        update, context,
        f"Database sanitized. Deleted {deleted} networking entr"
        f"{'y' if deleted == 1 else 'ies'}. Roles were left unchanged.",
    )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Introduce the bot and show the available commands."""
    if getattr(context, "args", None) and context.args[0].startswith("entry_"):
        session_id = context.args[0][6:]
        session = context.bot_data["store"].get_form(session_id, update.effective_user.id)
        if not session or update.effective_chat.type != "private":
            await update.effective_message.reply_text(
                "This form link has expired or belongs to someone else. Use /new to start again."
            )
            return
        await show_form(
            update, context, session_id,
            shared=session["chat_id"] != update.effective_chat.id,
        )
        return
    if update.effective_message and update.effective_user:
        await reply_menu(
            update, context,
            f"Hi {display_name(update)}! 👋\n\n"
            "Let’s keep track of your networking.\n\n"
            "Use the buttons under the typing space, or type a command.\n\n"
            + help_text_for(context.bot_data["store"], update.effective_user.id),
        )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Explain how to use the bot."""
    if update.effective_message and update.effective_user:
        await reply_menu(
            update, context,
            help_text_for(context.bot_data["store"], update.effective_user.id),
        )


async def show_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Show identifiers that are useful for access controls and notifications."""
    if not update.effective_message:
        return

    user_id = update.effective_user.id if update.effective_user else "unavailable"
    chat_id = update.effective_chat.id if update.effective_chat else "unavailable"
    text = f"Your user ID: {user_id}\nThis chat ID: {chat_id}"
    bot_data = getattr(context, "bot_data", None) or {}
    if (update.effective_chat and update.effective_chat.type != "private"
            and update.effective_user and getattr(context, "bot", None)):
        try:
            await context.bot.send_message(chat_id=update.effective_user.id, text=text)
            await remove_group_request(update)
        except Forbidden:
            await update.effective_message.reply_text(
                "Open my private chat and tap Start once. Then use My IDs here again.",
                disable_notification=True,
            )
        return
    if update.effective_user and bot_data.get("store"):
        await reply_menu(update, context, text)
    else:
        await update.effective_message.reply_text(text)


async def _send_csv(update, context, rows, *, export_all: bool) -> None:
    output = StringIO(newline="")
    writer = csv.writer(output)
    chat_names = {}
    if export_all:
        for chat_id in {row["chat_id"] for row in rows}:
            try:
                chat = await context.bot.get_chat(chat_id)
                chat_names[chat_id] = chat.title or (
                    f"Private · {chat.first_name}" if getattr(chat, "first_name", None) else f"Chat {chat_id}"
                )
            except Exception:
                chat_names[chat_id] = (
                    f"Private log {chat_id}" if chat_id > 0 else f"Telegram Group {chat_id}"
                )
        rows = sorted(rows, key=lambda row: (
            chat_names[row["chat_id"]].casefold(), GROUP_ORDER.get(row["group_name"], 99),
            row["created_at"], row["id"],
        ))
        writer.writerow(
            ["Telegram Chat", "Entry ID", "Date (UTC)", "Balak Name", "Group", "Discussion", "Added By"]
        )
    else:
        rows = list(reversed(rows))
        writer.writerow(["Entry ID", "Date (UTC)", "Balak Name", "Group", "Discussion", "Added By"])
    for row in rows:
        if export_all:
            writer.writerow([
                spreadsheet_cell(chat_names[row["chat_id"]]), row["id"], row["created_at"],
                spreadsheet_cell(row["balak_name"]), spreadsheet_cell(row["group_name"]),
                spreadsheet_cell(row["discussion"]), spreadsheet_cell(row["author_name"]),
            ])
            continue
        writer.writerow([
            row["id"], row["created_at"], spreadsheet_cell(row["balak_name"]),
            spreadsheet_cell(row["group_name"]), spreadsheet_cell(row["discussion"]),
            spreadsheet_cell(row["author_name"]),
        ])
    data = BytesIO(output.getvalue().encode("utf-8-sig"))
    data.name = "all-networking-entries.csv" if export_all else "networking-entries.csv"
    caption = "Your networking spreadsheet is ready. Open it in Excel or Google Sheets."
    if update.effective_chat.type == "private":
        await update.effective_message.reply_document(document=data, caption=caption)
        return
    try:
        await context.bot.send_document(
            chat_id=update.effective_user.id,
            document=data,
            caption=f"Export from {update.effective_chat.title or 'your group'}\n\n{caption}",
        )
        await remove_group_request(update)
    except Forbidden:
        await update.effective_message.reply_text(
            f"{update.effective_user.first_name}, please open my private chat and tap Start, "
            "then request Export here again.",
            disable_notification=True,
        )


async def export_entries(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Send a CSV for the current chat according to the requester’s role."""
    if not update.effective_message or not update.effective_chat or not update.effective_user:
        return
    store = context.bot_data["store"]
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id

    # Legacy "/export all" still works for master/admin in private chat.
    if context.args and context.args[0].lower() == "all":
        return await export_all_entries(update, context)

    if not can_view_chat(store, user_id, chat_id) and update.effective_chat.type != "private":
        # Members and coordinators outside their group still export own rows in that chat.
        pass

    try:
        if can_view_chat(store, user_id, chat_id):
            rows = store.list_entries(chat_id, offset=0, limit=10000, author_id=None)
        else:
            rows = store.list_entries(chat_id, offset=0, limit=10000, author_id=user_id)
    except STORAGE_ERRORS:
        if context.bot_data.get("webhook_mode"):
            raise
        await update.effective_message.reply_text("I couldn’t prepare the spreadsheet. Please try again.")
        return
    if not rows:
        await update.effective_message.reply_text("There are no entries in this chat to export yet.")
        return
    if not can_view_chat(store, user_id, chat_id) and not store.coordinator_chat_ids(user_id) and not can_view_all_bot(store, user_id):
        # Members may export their own entries; coordinators without rights in this chat too.
        pass
    # Restrict bare /export for elevated-only menus: members don't have it in menu but if typed, allow own rows.
    await _send_csv(update, context, rows, export_all=False)


async def export_all_entries(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_message or not update.effective_chat or not update.effective_user:
        return
    store = context.bot_data["store"]
    user_id = update.effective_user.id
    if not can_view_all_bot(store, user_id) or update.effective_chat.type != "private":
        await update.effective_message.reply_text(
            "Only an admin or master can use /exportall, and it must be requested in my private chat."
        )
        return
    try:
        rows = store.list_all_bot_entries()
    except STORAGE_ERRORS:
        if context.bot_data.get("webhook_mode"):
            raise
        await update.effective_message.reply_text("I couldn’t prepare the spreadsheet. Please try again.")
        return
    if not rows:
        await update.effective_message.reply_text("There are no entries in the bot to export yet.")
        return
    await _send_csv(update, context, rows, export_all=True)


async def idle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Point private-chat users to the entry flow without echoing group chatter."""
    if update.effective_message:
        await reply_menu(
            update, context,
            "Use the buttons under the typing space — start with New entry.",
        )


async def ask(update, text):
    await update.effective_message.reply_text(
        text, reply_markup=ForceReply(selective=True), do_quote=True
    )


def drafts(context):
    # Each user gets a separate draft in each chat, including shared group chats.
    return context.chat_data.setdefault("drafts", {})


async def show_form(update, context, session_id, shared=False):
    base_url = context.bot_data.get("form_url")
    if not base_url:
        await update.effective_message.reply_text(
            "The entry form is being updated. Please try /new shortly."
        )
        return
    url = base_url.rstrip("/") + "/?" + urlencode({"session": session_id})
    await update.effective_message.reply_text(
        "Tap Add entry to fill in all three fields and save."
        + (" This entry will be saved to the group where you requested it." if shared else ""),
        reply_markup=ReplyKeyboardMarkup(
            [[KeyboardButton("Add entry", web_app=WebAppInfo(url))]],
            resize_keyboard=True, one_time_keyboard=True,
        ),
    )
    context.chat_data["active_form"] = session_id


async def request_entry(update, context):
    if not context.bot_data.get("form_url"):
        return await new_entry(update, context)
    if not update.effective_user or update.effective_user.is_bot:
        await update.effective_message.reply_text(
            "Please request an entry using your personal Telegram identity."
        )
        return ConversationHandler.END
    session_id = context.bot_data["store"].create_form(
        update.effective_chat.id, update.effective_user.id
    )
    if update.effective_chat.type == "private":
        await show_form(update, context, session_id)
    else:
        form_link = f"https://t.me/{context.bot.username}?start=entry_{session_id}"
        try:
            await context.bot.send_message(
                chat_id=update.effective_user.id,
                text="Your networking entry form is ready. It will save to the group where you requested it.",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Add entry", url=form_link)]]),
            )
            await remove_group_request(update)
        except Forbidden:
            # Telegram only allows a bot to message people who have started it.
            await update.effective_message.reply_text(
                "Open my private chat and tap Start once. Then use New entry here again.",
                disable_notification=True,
            )
    drafts(context).pop(update.effective_user.id, None)
    return ConversationHandler.END


async def save_form(update, context):
    # Telegram identifies the sender; never trust user or chat IDs from the page.
    if update.effective_chat.type != "private" or not update.effective_user:
        return
    try:
        raw = update.effective_message.web_app_data.data
        if len(raw.encode("utf-8")) > 4096:
            raise ValueError
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError
        session_id = payload.get("session")
        if not isinstance(session_id, str) or len(session_id) != 32:
            raise ValueError
        draft = {"id": session_id}
        for key, limit in (("name", 150), ("group", 150), ("discussion", 2500)):
            value = payload.get(key)
            if not isinstance(value, str) or not 1 <= len(value.strip()) <= limit:
                raise ValueError
            draft[key] = value.strip()
        if draft["group"] not in GROUP_OPTIONS:
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        await update.effective_message.reply_text(
            "I couldn’t read that form. Use /new to open a fresh one."
        )
        return
    store = context.bot_data["store"]
    try:
        session = store.get_form(session_id, update.effective_user.id)
        if not session:
            await update.effective_message.reply_text(
                "This form has expired or was cancelled. Use /new to start again."
            )
            return
        entry_id = store.save(
            session["chat_id"], update.effective_user.id, display_name(update), draft
        )
    except STORAGE_ERRORS:
        if context.bot_data.get("webhook_mode"):
            raise
        await update.effective_message.reply_text(
            "I couldn’t save the entry. Please open /new and try again."
        )
        return
    sheet_note = ""
    if context.bot_data.get("sheet_sync"):
        result = await context.bot_data["sheet_sync"].deliver(entry_id, session["chat_id"])
        if result == "sent":
            sheet_note = "\n\nAlso saved to the connected Excel sheet."
        elif result == "needs_review":
            sheet_note = (
                "\n\nYour entry is saved here, but Excel delivery needs checking. "
                "Please don’t submit it again."
            )
    await reply_menu(
        update, context,
        f"Saved entry #{entry_id} ✅\n\nBalak: {draft['name']}\n"
        f"Group: {draft['group']}\nTalked about: {draft['discussion']}\n\n"
        + (
            "Saved to your group’s log. Use Entries there to see it."
            if session["chat_id"] != update.effective_chat.id
            else "Use Entries to see your notes."
        )
        + sheet_note,
    )


async def new_entry(update, context):
    if not update.effective_user or not update.effective_chat:
        await update.effective_message.reply_text(
            "Start /new using your personal Telegram identity."
        )
        return ConversationHandler.END
    user_id = update.effective_user.id
    if user_id in drafts(context):
        await ask(
            update,
            "You already have an entry in progress. Answer the last question, "
            "or use /cancel before starting again.",
        )
        return None
    await ask(update, "What’s the balak’s name?\n\nUse /cancel anytime to stop.")
    drafts(context)[user_id] = {"id": str(uuid4())}
    return NAME


async def answer_text(update, limit):
    text = (update.effective_message.text or "").strip()
    if not text or len(text) > limit:
        await ask(update, f"Please send a text answer between 1 and {limit} characters.")
        return None
    return text


async def receive_name(update, context):
    text = await answer_text(update, 150)
    if text is None:
        return NAME
    await ask(update, "Which group is he in?")
    drafts(context)[update.effective_user.id]["name"] = text
    return GROUP


async def receive_group(update, context):
    text = await answer_text(update, 150)
    if text is None:
        return GROUP
    await ask(update, "What did you talk about?")
    drafts(context)[update.effective_user.id]["group"] = text
    return DISCUSSION


async def receive_discussion(update, context):
    text = await answer_text(update, 2500)
    if text is None:
        return DISCUSSION
    draft = drafts(context)[update.effective_user.id]
    draft["discussion"] = text
    try:
        entry_id = context.bot_data["store"].save(
            update.effective_chat.id, update.effective_user.id,
            display_name(update), draft,
        )
    except STORAGE_ERRORS:
        LOGGER.error("Unable to save networking entry")
        await ask(
            update,
            "I couldn’t save your entry. Your answers are still here. "
            "Send your discussion answer again to retry, or use /cancel.",
        )
        return DISCUSSION
    await update.effective_message.reply_text(
        f"Saved entry #{entry_id} ✅\n\n"
        f"Balak: {draft['name']}\nGroup: {draft['group']}\n"
        f"Talked about: {draft['discussion']}\n\n"
        "Use /new for another entry or /entries to review notes."
    )
    drafts(context).pop(update.effective_user.id, None)
    return ConversationHandler.END


async def cancel(update, context):
    if context.bot_data.get("form_url"):
        if context.bot_data.get("webhook_mode") and update.effective_chat.type == "private":
            context.bot_data["store"].cancel_user_forms(update.effective_user.id)
            await reply_menu(
                update, context,
                "Your open forms have been cancelled. Use New entry to start again.",
            )
            return ConversationHandler.END
        active_form = context.chat_data.pop("active_form", None)
        if active_form:
            context.bot_data["store"].cancel_form(active_form, update.effective_user.id)
        context.bot_data["store"].cancel_forms(
            update.effective_chat.id, update.effective_user.id
        )
        await reply_menu(
            update, context,
            "Entry cancelled. Use New entry to start again.",
        )
        return ConversationHandler.END
    removed = drafts(context).pop(update.effective_user.id, None)
    await reply_menu(
        update, context,
        "Entry cancelled. Use New entry whenever you’re ready."
        if removed
        else "No entry in progress. Use New entry to start one.",
    )
    return ConversationHandler.END


async def list_entries(update, context):
    try:
        page = int(context.args[0]) if context.args else 1
        if page < 1 or page > 1_000_000 or len(context.args) > 1:
            raise ValueError
    except ValueError:
        await update.effective_message.reply_text("Use /entries or /entries 2 for page 2.")
        return
    store = context.bot_data["store"]
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id
    try:
        if can_view_all_bot(store, user_id) and update.effective_chat.type == "private":
            rows = store.list_all_entries(offset=(page - 1) * 5, limit=6)
        elif can_view_chat(store, user_id, chat_id):
            rows = store.list_entries(
                chat_id, offset=(page - 1) * 5, limit=6, author_id=None
            )
        else:
            rows = store.list_entries(
                chat_id, offset=(page - 1) * 5, limit=6, author_id=user_id
            )
    except STORAGE_ERRORS:
        if context.bot_data.get("webhook_mode"):
            raise
        await update.effective_message.reply_text(
            "I couldn’t load your entries. Please try again."
        )
        return
    if not rows:
        message = (
            "No entries yet in this chat. Use New entry to add one."
            if page == 1
            else "No entries on this page. Use Entries to return to page 1."
        )
        await reply_menu(update, context, message)
        return

    entry_messages = []
    for row in rows[:5]:
        chat_note = ""
        if can_view_all_bot(store, user_id) and update.effective_chat.type == "private":
            chat_note = f"\nChat: {row['chat_id']}"
        entry_messages.append(
            f"Entry #{row['id']} · {row['created_at']} UTC{chat_note}\n"
            f"Balak: {row['balak_name']}\nGroup: {row['group_name']}\n"
            f"Talked about: {row['discussion']}\nAdded by: {row['author_name']}"
        )
    if len(rows) > 5:
        entry_messages.append(f"More entries: /entries {page + 1}")

    if update.effective_chat.type != "private":
        try:
            for message in entry_messages:
                await context.bot.send_message(chat_id=user_id, text=message)
            await remove_group_request(update)
        except Forbidden:
            await update.effective_message.reply_text(
                "Open my private chat and tap Start once. Then use Entries here again.",
                disable_notification=True,
            )
        return

    for message in entry_messages:
        await reply_menu(update, context, message)


async def unknown_command(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Give a helpful response for unsupported slash commands."""
    del context
    if update.effective_message:
        await update.effective_message.reply_text(
            "I don’t know that command yet. Try /help."
        )


async def error_handler(
    update: object, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Log errors without leaking implementation details into the chat."""
    LOGGER.error("Update failed (%s)", type(context.error).__name__)
    if context.bot_data.get("webhook_mode"):
        context.bot_data["processing_errors"].append(context.error)


def build_application(token: str, database_path=None, form_url=None, store=None) -> Application:
    """Create the Telegram application and register handlers."""
    application = (
        ApplicationBuilder().token(token).post_init(set_commands)
        .concurrent_updates(False).build()
    )
    application.bot_data["store"] = store if store is not None else EntryStore(
        database_path or Path(__file__).parent / "data" / "networking.sqlite3"
    )
    application.bot_data["form_url"] = form_url or os.getenv("MINI_APP_URL", "").strip()
    application.add_handler(MessageHandler(filters.StatusUpdate.WEB_APP_DATA, save_form))
    answer_filter = filters.UpdateType.MESSAGE & ~filters.COMMAND
    menu_new = filters.TEXT & ~filters.COMMAND & filters.Regex(f"^{BTN_NEW}$")
    menu_cancel = filters.TEXT & ~filters.COMMAND & filters.Regex(f"^{BTN_CANCEL}$")
    application.add_handler(ConversationHandler(
        entry_points=[
            CommandHandler(["new", "newentry"], request_entry),
            MessageHandler(menu_new, request_entry),
        ],
        states={
            NAME: [MessageHandler(answer_filter, receive_name)],
            GROUP: [MessageHandler(answer_filter, receive_group)],
            DISCUSSION: [MessageHandler(answer_filter, receive_discussion)],
        },
        fallbacks=[
            CommandHandler("cancel", cancel),
            MessageHandler(menu_cancel, cancel),
        ],
        per_chat=True,
        per_user=True,
        allow_reentry=True,
    ))
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("id", show_id))
    application.add_handler(CommandHandler("entries", list_entries))
    application.add_handler(CommandHandler("export", export_entries))
    application.add_handler(CommandHandler("exportall", export_all_entries))
    application.add_handler(CommandHandler("status", status_command))
    application.add_handler(CommandHandler("roles", roles_command))
    application.add_handler(CommandHandler("grantadmin", grant_admin_command))
    application.add_handler(CommandHandler("revokeadmin", revoke_admin_command))
    application.add_handler(CommandHandler("grantcoordinator", grant_coordinator_command))
    application.add_handler(CommandHandler("revokecoordinator", revoke_coordinator_command))
    application.add_handler(CommandHandler("sanitize", sanitize_command))
    application.add_handler(CommandHandler("admin", admin_command_retired))
    application.add_handler(CommandHandler("adminlogout", admin_logout))
    application.add_handler(CommandHandler("cancel", cancel))
    application.add_handler(MessageHandler(
        filters.ChatType.PRIVATE & filters.StatusUpdate.USERS_SHARED,
        on_users_shared,
    ))
    application.add_handler(MessageHandler(
        filters.ChatType.PRIVATE & filters.StatusUpdate.CHAT_SHARED,
        on_chat_shared,
    ))
    application.add_handler(MessageHandler(
        filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND,
        private_text_router,
    ))
    application.add_handler(MessageHandler(
        filters.ChatType.GROUPS & filters.TEXT & ~filters.COMMAND,
        group_menu_button_message,
    ))
    application.add_handler(MessageHandler(filters.COMMAND, unknown_command))
    application.add_error_handler(error_handler)
    return application


def main() -> None:
    """Start receiving updates using long polling."""
    logging.basicConfig(
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        level=logging.INFO,
    )
    # HTTP request URLs contain the bot token.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    LOGGER.info("Starting Telegram bot")
    build_application(get_token()).run_polling()


if __name__ == "__main__":
    main()
