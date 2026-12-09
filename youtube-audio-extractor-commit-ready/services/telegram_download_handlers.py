"""Access-controlled download queue status commands."""

from __future__ import annotations

import html
import logging
from typing import Any

from database.state import StateDatabase

logger = logging.getLogger(__name__)


def _escape(value: str, limit: int = 120) -> str:
    value = " ".join((value or "").split())
    return html.escape(value[:limit], quote=True)


async def _authorized(update: Any, context: Any, command: str) -> tuple[Any, int] | None:
    message = getattr(update, "effective_message", None)
    user = getattr(update, "effective_user", None)
    if message is None or user is None:
        return None
    settings = context.application.bot_data["telegram_settings"]
    user_id = getattr(user, "id", None)
    if user_id not in settings.telegram_admin_ids and user_id not in settings.telegram_family_member_ids:
        logger.warning("Rejected unauthorized Telegram /%s request", command)
        await message.reply_text("Access denied.")
        return None
    return message, int(user_id)


async def downloads_command(update: Any, context: Any) -> None:
    authorized = await _authorized(update, context, "downloads")
    if authorized is None:
        return
    message, user_id = authorized
    database: StateDatabase = context.application.bot_data["state_database"]
    jobs = database.list_download_jobs(user_id, limit=10)
    if not jobs:
        await message.reply_text("You have no recent download jobs.")
        return
    labels = {
        "queued": "Queued", "running": "Downloading", "completed": "Completed",
        "failed": "Failed", "cancelled": "Cancelled",
    }
    lines = [f"<b>{_escape(job.get('title') or 'Song')}</b> — {labels.get(job['status'], 'Unknown')}"
             for job in jobs]
    await message.reply_text("<b>Your recent downloads</b>\n" + "\n".join(lines), parse_mode="HTML")


async def downloadstatus_command(update: Any, context: Any) -> None:
    authorized = await _authorized(update, context, "downloadstatus")
    if authorized is None:
        return
    message, _user_id = authorized
    database: StateDatabase = context.application.bot_data["state_database"]
    counts = database.download_job_summary()
    await message.reply_text(
        "<b>Download status</b>\n"
        f"Pending: {counts['queued']}\n"
        f"Processing: {counts['running']}\n"
        f"Completed: {counts['completed']}\n"
        f"Failed: {counts['failed']}",
        parse_mode="HTML",
    )
