"""Administrator commands for mapping Telegram Forum Topics to playlists."""

from __future__ import annotations

import logging
from typing import Any

from database.state import StateDatabase

logger = logging.getLogger(__name__)


def _db(context: Any) -> StateDatabase:
    return context.application.bot_data["state_database"]


async def _admin(update: Any, context: Any) -> bool:
    user = getattr(update, "effective_user", None)
    settings = context.application.bot_data["telegram_settings"]
    if user is None or user.id not in settings.telegram_admin_ids:
        await update.effective_message.reply_text("Access denied.")
        return False
    return True


async def setplaylist_command(update: Any, context: Any) -> None:
    if not await _admin(update, context):
        return
    message = update.effective_message
    chat = getattr(message, "chat", None)
    thread_id = getattr(message, "message_thread_id", None)
    chat_type = getattr(chat, "type", None) if chat is not None else None
    if chat_type != "supergroup":
        await message.reply_text("Playlist mappings can only be configured in a Forum Topic inside a supergroup.")
        return
    if thread_id is None or int(thread_id) <= 1:
        await message.reply_text("Run /setplaylist inside a named Forum Topic, not the general conversation.")
        return
    playlist = " ".join(getattr(context, "args", [])).strip()
    if not playlist or len(playlist) > 64:
        await message.reply_text("Usage: /setplaylist <playlist_name> (up to 64 characters).")
        return
    try:
        group = await context.bot.get_chat(chat.id)
        if getattr(group, "is_forum", None) is not True:
            await message.reply_text("This supergroup does not have Forum Topics enabled.")
            return
        member = await context.bot.get_chat_member(chat.id, context.bot.id)
        status = getattr(member, "status", "")
        if status in {"left", "kicked"}:
            await message.reply_text("The bot must be a member of this group.")
            return
        permissions = getattr(group, "permissions", None)
        restricted = status == "restricted"
        administrator = status in {"administrator", "creator"}
        if status not in {"administrator", "creator", "member", "restricted"}:
            await message.reply_text("The bot must be a member of this group.")
            return
        can_send_messages = getattr(member, "can_send_messages", None) if restricted else None
        can_send_audios = getattr(member, "can_send_audios", None) if restricted or administrator else None
        if can_send_messages is None:
            can_send_messages = True if administrator else getattr(permissions, "can_send_messages", True)
        if can_send_audios is None:
            can_send_audios = True if administrator else getattr(permissions, "can_send_audios", True)
        if not can_send_messages or not can_send_audios:
            await message.reply_text("The bot does not have permission to send audio in this group.")
            return
        _db(context).set_playlist_mapping(playlist, chat.id, thread_id)
        _db(context).retry_playlist_uploads(playlist)
    except Exception as exc:
        logger.warning("Playlist mapping could not be saved (%s)", type(exc).__name__)
        await message.reply_text("Could not save this playlist mapping. Check that this topic is available and try again.")
        return
    await message.reply_text(f"Playlist '{playlist}' successfully mapped to this topic.")


async def playlists_command(update: Any, context: Any) -> None:
    if not await _admin(update, context):
        return
    mappings = _db(context).list_playlist_mappings()
    if not mappings:
        await update.effective_message.reply_text("No playlist topics are configured yet.")
        return
    lines = [f"{item['playlist_name']} — chat {item['chat_id']}, topic {item['message_thread_id']}"
             for item in mappings]
    await update.effective_message.reply_text("Configured playlists:\n" + "\n".join(lines))


async def removeplaylist_command(update: Any, context: Any) -> None:
    if not await _admin(update, context):
        return
    playlist = " ".join(getattr(context, "args", [])).strip()
    if not playlist:
        await update.effective_message.reply_text("Usage: /removeplaylist <playlist_name>.")
    elif _db(context).remove_playlist_mapping(playlist):
        await update.effective_message.reply_text(f"Playlist '{playlist}' mapping removed.")
    else:
        await update.effective_message.reply_text("That playlist is not configured.")


async def playlistuploads_command(update: Any, context: Any) -> None:
    if not await _admin(update, context):
        return
    uncertain = _db(context).uncertain_telegram_uploads()
    if not uncertain:
        await update.effective_message.reply_text("There are no uncertain Telegram uploads.")
        return
    lines = [f"{item['job_id']} — {item['playlist_name']} (attempts: {item['attempt_count']})"
             for item in uncertain]
    await update.effective_message.reply_text(
        "Uncertain uploads (check the topic before resolving):\n" + "\n".join(lines) +
        "\nUse /resolveupload <upload_id> sent or /resolveupload <upload_id> retry."
    )


async def resolveupload_command(update: Any, context: Any) -> None:
    if not await _admin(update, context):
        return
    args = list(getattr(context, "args", []) or [])
    if len(args) != 2 or args[1].casefold() not in {"sent", "retry"}:
        await update.effective_message.reply_text(
            "Usage: /resolveupload <upload_id> sent|retry. Check the topic before choosing."
        )
        return
    if not _db(context).resolve_uncertain_upload(args[0], args[1].casefold()):
        await update.effective_message.reply_text("That upload is not currently uncertain.")
        return
    response = ("Upload marked as sent; it will not be uploaded again."
                if args[1].casefold() == "sent"
                else "Upload queued for retry; a duplicate is possible if Telegram already accepted it.")
    await update.effective_message.reply_text(response)
