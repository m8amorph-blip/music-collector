"""Administrator command for routing an already-downloaded song to a playlist."""

from __future__ import annotations

import html
import logging
import re
from typing import Any

from services.csv_repository import CSVRepository

logger = logging.getLogger(__name__)
_CALLBACK = re.compile(r"^atp:([0-9a-f-]{36})$")


def _admin_id(update: Any, context: Any) -> int | None:
    user = getattr(update, "effective_user", None)
    user_id = getattr(user, "id", None)
    admins = context.application.bot_data["telegram_settings"].telegram_admin_ids
    return int(user_id) if user_id in admins else None


def _available_playlists(database: Any, *, escape_html: bool = False) -> str:
    names = [item["playlist_name"] for item in database.list_playlist_mappings()]
    if escape_html:
        names = [html.escape(name) for name in names]
    return ", ".join(names) if names else "none configured"


def _parse_song_and_playlist(args: list[str], mappings: list[dict[str, Any]]) -> tuple[str, str] | None:
    if len(args) < 2:
        return None
    source = " ".join(args).strip()
    folded = source.casefold()
    candidates = sorted(mappings, key=lambda item: len(item["normalized_playlist_name"]), reverse=True)
    for mapping in candidates:
        name = " ".join(mapping["playlist_name"].split())
        suffix = name.casefold()
        if folded.endswith(" " + suffix):
            query = source[:-(len(name))].strip()
            if query:
                return query, name
    return None


def _candidate_label(row: dict[str, str]) -> str:
    title = " ".join((row.get("Song / Performance") or row.get("YouTube Result Title") or "Untitled").split())
    artist = " ".join((row.get("Artist") or row.get("YouTube Channel") or "Unknown artist").split())
    record_id = row.get("Record ID", "")
    suffix = f" [{record_id[:8]}]" if record_id else ""
    return f"{title[:48]} — {artist[:28]}{suffix}"[:64]


def _candidate_text(row: dict[str, str]) -> str:
    title = html.escape((row.get("Song / Performance") or row.get("YouTube Result Title") or "Untitled")[:120])
    artist = html.escape((row.get("Artist") or row.get("YouTube Channel") or "Unknown artist")[:100])
    category = html.escape((row.get("Category") or "Uncategorized")[:60])
    record_id = html.escape(row.get("Record ID", ""))
    return f"<b>{title}</b> — {artist} ({category}; record {record_id})"


async def _upload_result_message(router: Any, bot: Any, row: dict[str, str], playlist: str) -> str:
    result = await router.upload_existing_record(bot, row, playlist)
    title = html.escape((row.get("Song / Performance") or row.get("YouTube Result Title") or "Song")[:100])
    target = html.escape(playlist)
    messages = {
        "uploaded": f"Added <b>{title}</b> to playlist <b>{target}</b>.",
        "already_uploaded": f"<b>{title}</b> is already uploaded to playlist <b>{target}</b>.",
        "uncertain": (f"Upload status for <b>{title}</b> in <b>{target}</b> is uncertain. "
                     "Check /playlistuploads and resolve it before retrying."),
        "in_progress": f"An upload of <b>{title}</b> to <b>{target}</b> is already in progress.",
        "failed": (f"Upload of <b>{title}</b> to <b>{target}</b> failed. "
                   "You can retry /addtoplaylist; no download will be started."),
        "missing_file": f"<b>{title}</b> has not been downloaded or its MP3 cannot be located.",
        "missing_record_id": "This CSV record has no stable Record ID and cannot be tracked safely.",
        "no_mapping": f"Playlist <b>{target}</b> is not configured. Available playlists: {_available_playlists(router.database, escape_html=True)}.",
    }
    return messages.get(result, "The upload could not be completed. Try again later.")


async def addtoplaylist_command(update: Any, context: Any) -> None:
    message = getattr(update, "effective_message", None)
    if message is None:
        return
    user_id = _admin_id(update, context)
    if user_id is None:
        await message.reply_text("Access denied.")
        return
    database = context.application.bot_data["state_database"]
    mappings = database.list_playlist_mappings()
    parsed = _parse_song_and_playlist(list(getattr(context, "args", []) or []), mappings)
    if parsed is None:
        if not mappings:
            await message.reply_text("No playlist topics are configured. Use /playlists to inspect mappings.")
        elif len(getattr(context, "args", []) or []) >= 2:
            args = list(context.args)
            requested = " ".join(args[-2:]) if len(args) > 2 else args[-1]
            await message.reply_text(
                f"Playlist '{requested}' is not configured. Available playlists: {_available_playlists(database)}."
            )
        else:
            await message.reply_text(
                "Usage: /addtoplaylist <song name> <playlist name>. "
                f"Available playlists: {_available_playlists(database)}."
            )
        return
    query, playlist = parsed
    repository: CSVRepository = context.application.bot_data["csv_repository"]
    rows = repository.find_downloaded_songs(query)
    if not rows:
        await message.reply_text("No matching downloaded song with an available MP3 was found.")
        return
    router = context.application.bot_data["playlist_router"]
    if len(rows) == 1:
        await message.reply_text(
            await _upload_result_message(router, context.bot, rows[0], playlist), parse_mode="HTML"
        )
        return

    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    request_ids = database.create_playlist_upload_selections(
        user_id, playlist, [row.get("Record ID", "") for row in rows]
    )
    buttons = [
        [InlineKeyboardButton(_candidate_label(row), callback_data=f"atp:{request_id}")]
        for row, request_id in zip(rows, request_ids)
    ]
    choices = "\n".join(_candidate_text(row) for row in rows)
    await message.reply_text(
        f"Multiple downloaded songs match. Choose one for <b>{html.escape(playlist)}</b>:\n{choices}",
        parse_mode="HTML", reply_markup=InlineKeyboardMarkup(buttons),
    )


async def addtoplaylist_callback_handler(update: Any, context: Any) -> None:
    query = getattr(update, "callback_query", None)
    if query is None:
        return
    match = _CALLBACK.fullmatch(getattr(query, "data", "") or "")
    if match is None:
        await query.answer("Invalid or expired song selection.", show_alert=True)
        return
    user = getattr(query, "from_user", None)
    user_id = getattr(user, "id", None)
    admins = context.application.bot_data["telegram_settings"].telegram_admin_ids
    if user_id not in admins:
        await query.answer("Access denied.", show_alert=True)
        return
    database = context.application.bot_data["state_database"]
    selection = database.consume_playlist_upload_selection(match.group(1), int(user_id))
    if selection is None:
        await query.answer("This song selection is invalid or expired.", show_alert=True)
        return
    repository: CSVRepository = context.application.bot_data["csv_repository"]
    matches = repository.find_downloaded_songs(selection["music_record_id"])
    row = next((item for item in matches
                if item.get("Record ID", "").strip() == selection["music_record_id"]), None)
    if row is None:
        response = "This song no longer has an available downloaded MP3."
    elif database.get_playlist_mapping(selection["playlist_name"]) is None:
        response = (f"Playlist {html.escape(selection['playlist_name'])} is no longer configured. "
                    f"Available playlists: {_available_playlists(database, escape_html=True)}.")
    else:
        router = context.application.bot_data["playlist_router"]
        response = await _upload_result_message(
            router, context.bot, row, selection["playlist_name"]
        )
    await query.answer("Upload request processed.")
    if getattr(query, "message", None) is not None:
        await query.edit_message_text(response, parse_mode="HTML")
