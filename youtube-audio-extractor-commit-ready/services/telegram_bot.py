"""Telegram polling entry point and access-controlled bot handlers."""

from __future__ import annotations

import logging
from enum import Enum
from typing import Any

from database.state import StateDatabase
from services.configuration import Settings, get_settings
from services.csv_repository import CSVRepository
from services.telegram_library_handlers import (
    count_command,
    info_command,
    library_command,
    recent_command,
    search_command,
)
from services.telegram_discovery_handlers import charts_command, ytsearch_command
from services.telegram_approval_handlers import approval_callback_handler
from services.telegram_download_handlers import downloads_command, downloadstatus_command
from services.download_worker import DownloadWorker
from services.telegram_playlist_handlers import (
    playlists_command, playlistuploads_command, removeplaylist_command,
    resolveupload_command, setplaylist_command,
)
from services.telegram_manual_playlist_handlers import (
    addtoplaylist_callback_handler, addtoplaylist_command,
)
from services.telegram_playlist_router import TelegramPlaylistRouter
from services.navidrome_client import NavidromeClient
from services.telegram_navidrome_handlers import (
    CallbackStore,
    album_command,
    albums_command,
    artists_command,
    navidrome_callback_handler,
    ndsearch_command,
)
import asyncio
from services.youtube_discovery import ChartDiscoveryService, YouTubeSearchService

logger = logging.getLogger(__name__)


class TelegramRole(str, Enum):
    ADMINISTRATOR = "administrator"
    FAMILY_MEMBER = "family member"


def role_for_user(user_id: int | None, settings: Settings) -> TelegramRole | None:
    """Return a configured role, giving administrator membership precedence."""
    if user_id is None:
        return None
    if user_id in settings.telegram_admin_ids:
        return TelegramRole.ADMINISTRATOR
    if user_id in settings.telegram_family_member_ids:
        return TelegramRole.FAMILY_MEMBER
    return None


def _settings_from_context(context: Any) -> Settings:
    return context.application.bot_data["telegram_settings"]


async def _start_download_worker(application: Any) -> None:
    await application.bot_data["download_worker"].start(application.bot)


async def _stop_download_worker(application: Any) -> None:
    await application.bot_data["download_worker"].stop()


async def _reply_for_command(update: Any, context: Any, command: str) -> None:
    message = getattr(update, "effective_message", None)
    user = getattr(update, "effective_user", None)
    if message is None:
        return

    role = role_for_user(
        getattr(user, "id", None) if user is not None else None,
        _settings_from_context(context),
    )
    if role is None:
        logger.warning("Rejected unauthorized Telegram command /%s", command)
        await message.reply_text("Access denied.")
        return

    logger.info("Handled Telegram command /%s for role %s", command, role.value)
    if command == "start":
        response = f"Welcome. Your access level is {role.value}. Use /help to see available commands."
    elif command == "help":
        response = (
            "Available commands: /start, /help, /status, /library [page], "
            "/search <title or artist> [page=N], /recent [page], /count, "
            "/info <track number>, /charts [country code], /ytsearch <query>, "
            "/downloads, /downloadstatus, /ndsearch <query>, /artists, "
            "/albums [page], /album <id>, /setplaylist <name>, /playlists, "
            "/removeplaylist <name>, /addtoplaylist <song name> <playlist name>, "
            "/playlistuploads, /resolveupload <upload_id> sent|retry. "
            "Playlist commands are administrator only. "
            "Use /ytsearch <query> [--playlist <name>] or /charts [country] [--playlist <name>]. "
            "Select a result, review it, then explicitly approve its addition."
        )
    else:
        response = f"Bot is running. Your access level is {role.value}."
    await message.reply_text(response)


async def start_command(update: Any, context: Any) -> None:
    await _reply_for_command(update, context, "start")


async def help_command(update: Any, context: Any) -> None:
    await _reply_for_command(update, context, "help")


async def status_command(update: Any, context: Any) -> None:
    await _reply_for_command(update, context, "status")


async def handle_other_message(update: Any, context: Any) -> None:
    """Reject unknown users for every other message handled by the bot."""
    message = getattr(update, "effective_message", None)
    user = getattr(update, "effective_user", None)
    if message is None:
        return
    role = role_for_user(
        getattr(user, "id", None) if user is not None else None,
        _settings_from_context(context),
    )
    if role is None:
        logger.warning("Rejected unauthorized Telegram message")
        await message.reply_text("Access denied.")
        return
    await message.reply_text("Use /help to see available commands.")


async def telegram_error_handler(update: Any, context: Any) -> None:
    """Log handler/API failures by type only, without IDs or exception text."""
    error = getattr(context, "error", None)
    error_type = type(error).__name__ if error is not None else "UnknownError"
    logger.error("Telegram update/API error (%s)", error_type)


def create_application(settings: Settings | None = None) -> Any:
    """Build, but do not start, the Telegram application."""
    settings = settings or get_settings()
    token = settings.telegram_bot_token
    if not token or not token.strip() or token != token.strip():
        raise ValueError("TELEGRAM_BOT_TOKEN is required to start the Telegram bot.")
    if not settings.telegram_admin_ids:
        raise ValueError("At least one Telegram administrator ID is required.")
    if any(user_id <= 0 for user_id in settings.telegram_admin_ids):
        raise ValueError("Telegram administrator IDs must be positive numeric user IDs.")
    if any(user_id <= 0 for user_id in settings.telegram_family_member_ids):
        raise ValueError("Telegram family member IDs must be positive numeric user IDs.")

    try:
        from telegram.ext import (
            Application,
            CallbackQueryHandler,
            CommandHandler,
            MessageHandler,
            filters,
        )
    except ImportError as exc:
        raise RuntimeError(
            "python-telegram-bot is required. Install the declared project requirements first."
        ) from exc

    state_database = StateDatabase(settings.database_path)
    state_database.initialize()
    csv_repository = CSVRepository(settings.master_csv_path)
    playlist_router = TelegramPlaylistRouter(
        state_database, csv_repository, admin_ids=settings.telegram_admin_ids
    )
    download_worker = DownloadWorker(
        settings, state_database, csv_repository, playlist_router=playlist_router
    )
    application = (
        Application.builder()
        .token(settings.telegram_bot_token)
        .post_init(_start_download_worker)
        .post_shutdown(_stop_download_worker)
        .build()
    )
    application.bot_data["telegram_settings"] = settings
    application.bot_data["state_database"] = state_database
    application.bot_data["csv_repository"] = csv_repository
    application.bot_data["playlist_router"] = playlist_router
    application.bot_data["download_worker"] = download_worker
    application.bot_data["navidrome_client"] = NavidromeClient(
        settings.navidrome_url, settings.navidrome_user, settings.navidrome_password
    )
    application.bot_data["navidrome_callbacks"] = CallbackStore()
    application.bot_data["navidrome_api_slots"] = asyncio.Semaphore(2)
    application.bot_data["chart_discovery"] = ChartDiscoveryService(settings.youtube_api_key)
    application.bot_data["youtube_search"] = YouTubeSearchService(settings.youtube_api_key)
    application.add_handler(CommandHandler("start", start_command))
    application.add_handler(CommandHandler("help", help_command))
    application.add_handler(CommandHandler("status", status_command))
    application.add_handler(CommandHandler("library", library_command))
    application.add_handler(CommandHandler("search", search_command))
    application.add_handler(CommandHandler("recent", recent_command))
    application.add_handler(CommandHandler("count", count_command))
    application.add_handler(CommandHandler("info", info_command))
    application.add_handler(CommandHandler("charts", charts_command))
    application.add_handler(CommandHandler("ytsearch", ytsearch_command))
    application.add_handler(CommandHandler("downloads", downloads_command))
    application.add_handler(CommandHandler("downloadstatus", downloadstatus_command))
    application.add_handler(CommandHandler("ndsearch", ndsearch_command))
    application.add_handler(CommandHandler("artists", artists_command))
    application.add_handler(CommandHandler("albums", albums_command))
    application.add_handler(CommandHandler("album", album_command))
    application.add_handler(CommandHandler("setplaylist", setplaylist_command))
    application.add_handler(CommandHandler("addtoplaylist", addtoplaylist_command))
    application.add_handler(CommandHandler("playlists", playlists_command))
    application.add_handler(CommandHandler("removeplaylist", removeplaylist_command))
    application.add_handler(CommandHandler("playlistuploads", playlistuploads_command))
    application.add_handler(CommandHandler("resolveupload", resolveupload_command))
    application.add_handler(CallbackQueryHandler(navidrome_callback_handler, pattern=r"^nd:"))
    application.add_handler(CallbackQueryHandler(addtoplaylist_callback_handler, pattern=r"^atp:"))
    application.add_handler(CallbackQueryHandler(approval_callback_handler))
    # This catches unknown commands and all other messages. Known commands are
    # handled first in this handler group by python-telegram-bot.
    application.add_handler(MessageHandler(filters.ALL, handle_other_message))
    application.add_error_handler(telegram_error_handler)
    return application


def main() -> int:
    """Start long polling. Never log exception text, which may contain URLs."""
    from utils.logger import get_logger

    app_logger = get_logger(__name__)
    # Telegram API request URLs contain the bot token. Keep transport logs out
    # of the app's console and log file.
    for name in ("telegram", "httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.CRITICAL)

    try:
        application = create_application()
    except Exception as exc:
        # Exception text can include third-party request details or credential
        # material, so log only the exception class.
        app_logger.error(
            "Telegram bot configuration/dependency error (%s)",
            type(exc).__name__,
        )
        return 2

    app_logger.info("Telegram bot starting with long polling")
    try:
        application.run_polling(bootstrap_retries=0)
    except Exception as exc:
        app_logger.error("Telegram bot stopped after an error (%s)", type(exc).__name__)
        return 1
    app_logger.info("Telegram bot stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
