"""Owner-bound Telegram callbacks for selection, approval, and CSV insertion."""

from __future__ import annotations

import html
import logging
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from database.state import StateDatabase, WorkflowResult
from services.csv_repository import CSVRepository, CSVRepositoryError

logger = logging.getLogger(__name__)
_CALLBACK = re.compile(
    r"^(?P<action>sel|app|can):(?P<selection>[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12})$"
)


def _escape(value: str, limit: int = 200) -> str:
    value = " ".join((value or "").split())
    if len(value) > limit:
        value = value[: limit - 1] + "…"
    return html.escape(value, quote=True)


def _valid_youtube_url(video_id: str, url: str) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    if parsed.scheme != "https" or (parsed.hostname or "").casefold() not in {
        "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be",
    }:
        return False
    from services.csv_repository import _youtube_video_id

    return _youtube_video_id(url) == video_id


def _review_text(item: dict[str, Any], notice: str = "") -> str:
    title = _escape(item.get("title", ""))
    channel = _escape(item.get("channel", ""))
    video_id = _escape(item.get("video_id", ""), 32)
    url = str(item.get("youtube_url", ""))
    if _valid_youtube_url(str(item.get("video_id", "")), url):
        url_text = f'<a href="{_escape(url, 240)}">{_escape(url, 240)}</a>'
    else:
        url_text = _escape(url, 240)
    text = (
        "<b>Review this song before adding it</b>\n"
        f"Title: {title}\n"
        f"Channel: {channel}\n"
        f"Video ID: <code>{video_id}</code>\n"
        f"YouTube URL: {url_text}\n\n"
        "Approval adds this metadata row to the master CSV. It does not download audio."
    )
    if item.get("explicit_playlist_name"):
        text += f"\nRequested playlist: {_escape(item['explicit_playlist_name'], 64)}"
    return text + (f"\n\n{_escape(notice)}" if notice else "")


def _approval_keyboard(selection_id: str, retry: bool = False) -> Any:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    approve_text = "Retry approved addition" if retry else "Approve addition"
    buttons = [InlineKeyboardButton(approve_text, callback_data=f"app:{selection_id}")]
    if not retry:
        buttons.append(InlineKeyboardButton("Cancel", callback_data=f"can:{selection_id}"))
    return InlineKeyboardMarkup([buttons])


def _database(context: Any) -> StateDatabase:
    return context.application.bot_data["state_database"]


def _recover_duplicate(item: dict[str, Any], user_id: int, context: Any) -> str:
    """Bind an approved duplicate to its existing row and ensure its download job."""
    repository: CSVRepository = context.application.bot_data["csv_repository"]
    db = _database(context)
    row = repository.find_youtube_record(str(item["video_id"]))
    if row is None:
        return "missing"
    record_id = (row.get("Record ID") or "").strip()
    if not record_id:
        return "missing"
    status = (row.get("Download Status") or "").strip().casefold()
    audio_value = (row.get("Audio File") or "").strip()
    audio_exists = bool(audio_value and Path(audio_value).is_file())
    # A completed catalogue row is immutable. It can still be handed to the
    # router when its file exists, but a missing completed file is left alone.
    if status == "completed" and not audio_exists:
        return "completed_missing_file"
    if status == "completed" or audio_exists:
        output_path = audio_value if audio_exists else None
    else:
        output_path = None
    job_id = db.recover_duplicate_download_job(
        str(item["selection_id"]), user_id, record_id, str(item["video_id"]),
        str(item["youtube_url"]), output_path,
    )
    job = db.get_download_job(job_id)
    return "already_uploaded" if _job_already_uploaded(db, job_id) else (
        "complete" if job and job["status"] == "completed" else "queued"
    )


def _job_already_uploaded(db: StateDatabase, job_id: str) -> bool:
    with db._connection() as connection:
        row = connection.execute(
            "SELECT upload_status FROM telegram_uploads WHERE job_id=?", (job_id,)
        ).fetchone()
    return bool(row and row["upload_status"] == "uploaded")


async def _authorized_callback(update: Any, context: Any) -> tuple[Any, int] | None:
    query = getattr(update, "callback_query", None)
    if query is None:
        return None
    user = getattr(query, "from_user", None)
    user_id = getattr(user, "id", None)
    from services.telegram_bot import role_for_user

    settings = context.application.bot_data["telegram_settings"]
    role = role_for_user(user_id, settings)
    if role is None:
        await query.answer("Access denied.", show_alert=True)
        return None
    try:
        _database(context).ensure_authorized_user(
            user_id, "admin" if role.value == "administrator" else "family"
        )
    except Exception as exc:
        logger.error("Telegram callback initialization failed (%s)", type(exc).__name__)
        await query.answer("The request is temporarily unavailable.", show_alert=True)
        return None
    return query, int(user_id)


async def _edit(query: Any, text: str, reply_markup: Any = None) -> None:
    message = getattr(query, "message", None)
    if message is not None:
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=reply_markup)


async def _handle_select(query: Any, user_id: int, selection_id: str, db: StateDatabase) -> None:
    result = db.select_youtube_result(selection_id, user_id)
    if result.status == "unauthorized":
        await query.answer("This result belongs to another user.", show_alert=True)
        return
    if result.status == "not_found":
        await query.answer("This result is invalid or expired.", show_alert=True)
        return
    if result.status == "expired":
        await query.answer("This result has expired.", show_alert=True)
        if result.item:
            await _edit(query, "This result has expired. Run the search or charts command again.")
        return
    if result.status == "pending" and result.item is not None:
        await query.answer("Review the selected result, then approve or cancel.")
        await _edit(query, _review_text(result.item), _approval_keyboard(selection_id))
        return
    if result.status == "added":
        await query.answer("This song was already added.", show_alert=True)
    elif result.status == "duplicate":
        await query.answer("A matching video is already in the collection.", show_alert=True)
    elif result.status == "cancelled":
        await query.answer("This selection was cancelled.", show_alert=True)
    else:
        await query.answer("This selection is no longer available.", show_alert=True)


async def _handle_cancel(query: Any, user_id: int, selection_id: str, db: StateDatabase) -> None:
    result = db.cancel_youtube_selection(selection_id, user_id)
    if result.status == "unauthorized":
        await query.answer("This approval belongs to another user.", show_alert=True)
    elif result.status == "not_found":
        await query.answer("This approval is invalid or expired.", show_alert=True)
    elif result.status == "cancelled":
        await query.answer("Approval cancelled.")
        await _edit(query, "The selected song was not added. Approval cancelled.")
    elif result.status == "expired":
        await query.answer("This approval has expired.", show_alert=True)
        await _edit(query, "This approval has expired. Select the video again to review it.")
    elif result.status == "already_processed":
        await query.answer("This approval has already been processed.", show_alert=True)
    else:
        await query.answer("This approval is no longer available.", show_alert=True)


async def _handle_approve(query: Any, user_id: int, selection_id: str, context: Any) -> None:
    db = _database(context)
    result: WorkflowResult = db.approve_youtube_selection(selection_id, user_id)
    if result.status == "unauthorized":
        await query.answer("Only the initiating user can approve this song.", show_alert=True)
        return
    if result.status == "not_found":
        await query.answer("This approval is invalid or expired.", show_alert=True)
        return
    if result.status == "expired":
        await query.answer("This approval has expired.", show_alert=True)
        await _edit(query, "This approval has expired. Select the video again to review it.")
        return
    if result.status == "cancelled":
        await query.answer("This approval was cancelled.", show_alert=True)
        return
    if result.status == "added":
        await query.answer("This song was already added.", show_alert=True)
        return
    if result.status == "duplicate":
        if result.item is None:
            await query.answer("A matching video is already in the collection.", show_alert=True)
            return
        recovery = _recover_duplicate(result.item, user_id, context)
        messages = {
            "queued": "This video is already in the collection. Download recovery was queued.",
            "complete": "This video is already in the collection. Telegram delivery recovery is queued.",
            "already_uploaded": "This video is already in the collection and was already uploaded.",
            "completed_missing_file": "This completed song has no available audio file; its record was left unchanged.",
            "missing": "This video is already in the collection, but its CSV record could not be matched.",
        }
        await query.answer(messages[recovery])
        await _edit(query, messages[recovery])
        return
    if result.status == "not_selected" or result.status == "selectable":
        await query.answer("Select and review the result before approving it.", show_alert=True)
        return
    if result.status != "processing" or result.item is None:
        await query.answer("This approval is no longer available.", show_alert=True)
        return

    item = result.item
    repository: CSVRepository = context.application.bot_data["csv_repository"]
    try:
        inserted = repository.add_youtube_record(
            item["music_record_id"],
            item["video_id"],
            item["title"],
            item["channel"],
            item["youtube_url"],
        )
    except (OSError, CSVRepositoryError) as exc:
        try:
            db.mark_youtube_csv_failure(selection_id, user_id, type(exc).__name__)
        except Exception as db_exc:
            logger.error("Could not persist CSV retry state (%s)", type(db_exc).__name__)
        logger.error("Approved CSV insertion failed (%s)", type(exc).__name__)
        await query.answer("CSV write failed. Retry the approved addition.", show_alert=True)
        await _edit(
            query,
            _review_text(item, "CSV write failed. Your approval is saved; retry the addition."),
            _approval_keyboard(selection_id, retry=True),
        )
        return

    outcome = "duplicate" if inserted.status == "duplicate" else "added"
    try:
        db.complete_youtube_csv_insertion(
            selection_id, user_id, outcome, inserted.record_id
        )
    except Exception as exc:
        logger.error("CSV insertion confirmation failed (%s)", type(exc).__name__)
        await query.answer("The CSV update succeeded; press approve again to safely confirm it.", show_alert=True)
        await _edit(
            query,
            _review_text(item, "The CSV update succeeded. Press approve again to confirm safely."),
            _approval_keyboard(selection_id, retry=True),
        )
        return

    if outcome == "duplicate":
        recovery = _recover_duplicate(item, user_id, context)
        messages = {
            "queued": "This video was already in the collection. No duplicate row was added; download recovery was queued.",
            "complete": "This video was already in the collection. No duplicate row was added; Telegram recovery is queued.",
            "already_uploaded": "This video was already in the collection and already uploaded. No duplicate row was added.",
            "completed_missing_file": "This completed song has no available audio file. Its record was left unchanged.",
            "missing": "This video is already in the collection, but its CSV record could not be matched.",
        }
        await query.answer(messages[recovery])
        await _edit(query, messages[recovery])
    else:
        await query.answer("Song added and queued for download.")
        await _edit(query, "Song added to the master CSV and queued for download.")


async def approval_callback_handler(update: Any, context: Any) -> None:
    """Validate opaque callback data, then enforce configured access and ownership."""
    query = getattr(update, "callback_query", None)
    if query is None:
        return
    match = _CALLBACK.fullmatch(getattr(query, "data", "") or "")
    if match is None:
        await query.answer("Invalid or expired selection.", show_alert=True)
        return

    authorized = await _authorized_callback(update, context)
    if authorized is None:
        return
    query, user_id = authorized
    selection_id = match.group("selection")
    action = match.group("action")
    db = _database(context)
    try:
        if action == "sel":
            await _handle_select(query, user_id, selection_id, db)
        elif action == "app":
            await _handle_approve(query, user_id, selection_id, context)
        else:
            await _handle_cancel(query, user_id, selection_id, db)
    except Exception as exc:
        logger.error("Telegram approval callback failed (%s)", type(exc).__name__)
        await query.answer("The request is temporarily unavailable. Try again.", show_alert=True)
