"""Telegram command adapters for the read-only music library service."""

from __future__ import annotations

import html
import logging
from typing import Any

from services.csv_repository import CSVRepositoryError
from services.music_library import LibraryPage, MusicLibrary, Track

logger = logging.getLogger(__name__)
PAGE_SIZE = 4


def _escape(value: str, limit: int = 180) -> str:
    value = " ".join(value.split())
    if len(value) > limit:
        value = value[: limit - 1] + "…"
    return html.escape(value, quote=True)


def _track_line(track: Track) -> str:
    title = _escape(track.title or "Untitled", 60)
    artist = _escape(track.artist or "Unknown artist", 40)
    category = _escape(track.category or "Uncategorized", 25)
    return f"<b>#{track.number} {title}</b> — {artist}\nCategory: {category}"


def _render_page(page: LibraryPage, heading: str, empty_message: str) -> str:
    if not page.tracks:
        if page.total and page.page > page.total_pages:
            return f"No tracks on that page. Choose a page from 1 to {page.total_pages}."
        return empty_message
    tracks = "\n\n".join(_track_line(track) for track in page.tracks)
    return f"<b>{_escape(heading, 60)}</b> (page {page.page}/{page.total_pages})\n\n{tracks}"


def _page_arg(args: list[str], *, default: int = 1) -> int:
    if not args:
        return default
    raw = args[0]
    if raw.casefold().startswith("page="):
        raw = raw.split("=", 1)[1]
    try:
        page = int(raw)
    except ValueError as exc:
        raise ValueError("Page must be a positive number.") from exc
    if page < 1:
        raise ValueError("Page must be a positive number.")
    return page


def _search_args(args: list[str]) -> tuple[str, int]:
    if not args:
        raise ValueError("Usage: /search <song title or artist> [page=N]")
    query_args = args
    page = 1
    last = args[-1]
    if last.casefold().startswith("page="):
        page = _page_arg([last])
        query_args = args[:-1]
    if not query_args:
        raise ValueError("Usage: /search <song title or artist> [page=N]")
    return " ".join(query_args), page


async def _begin(update: Any, context: Any, command: str) -> tuple[Any, Any] | None:
    from services.telegram_bot import role_for_user

    message = getattr(update, "effective_message", None)
    user = getattr(update, "effective_user", None)
    if message is None:
        return None
    settings = context.application.bot_data["telegram_settings"]
    role = role_for_user(getattr(user, "id", None) if user is not None else None, settings)
    if role is None:
        logger.warning("Rejected unauthorized Telegram /%s request", command)
        await message.reply_text("Access denied.")
        return None
    return message, settings


async def _run_library_command(update: Any, context: Any, command: str) -> None:
    authorized = await _begin(update, context, command)
    if authorized is None:
        return
    message, settings = authorized
    args = list(getattr(context, "args", []) or [])
    try:
        library = MusicLibrary(settings)
        if command == "library":
            page_number = _page_arg(args)
            page = library.list_tracks(page=page_number, page_size=PAGE_SIZE)
            response = _render_page(page, "Music library", "No available tracks were found.")
        elif command == "search":
            query, page_number = _search_args(args)
            page = library.search(query, page=page_number, page_size=PAGE_SIZE)
            response = _render_page(page, f"Search: {query}", "No matching available tracks were found.")
        elif command == "recent":
            page_number = _page_arg(args)
            page = library.recent(page=page_number, page_size=PAGE_SIZE)
            response = _render_page(
                page,
                "Recently added tracks",
                "No reliable added-date information is available for available tracks.",
            )
        elif command == "count":
            counts = library.count()
            lines = [
                "<b>Music library count</b>",
                f"Tracks in master CSV: {counts.total_tracks}",
                f"Available audio files: {counts.available_tracks}",
                "Available tracks by category:",
            ]
            if counts.categories:
                lines.extend(
                    f"• {_escape(category, 50)}: {count}"
                    for category, count in list(counts.categories.items())[:10]
                )
                if len(counts.categories) > 10:
                    lines.append(f"…and {len(counts.categories) - 10} more categories")
            else:
                lines.append("No available categories.")
            response = "\n".join(lines)
        else:  # info
            if len(args) != 1:
                raise ValueError("Usage: /info <track number shown by /library>")
            try:
                number = int(args[0])
            except ValueError as exc:
                raise ValueError("Track number must be a positive number.") from exc
            track = library.info(number)
            if track is None:
                response = "No available track has that number. Use /library to see track numbers."
            else:
                date_line = (
                    f"\nAdded: {_escape(track.added_at.isoformat())}"
                    if track.added_at is not None
                    else "\nAdded: date unavailable"
                )
                response = (
                    f"<b>Track #{track.number}</b>\n"
                    f"Title: {_escape(track.title or 'Untitled', 100)}\n"
                    f"Artist: {_escape(track.artist or 'Unknown artist', 80)}\n"
                    f"Category: {_escape(track.category or 'Uncategorized', 50)}\n"
                    f"Audio file: {_escape(track.audio_path.name, 80)}"
                    f"{date_line}"
                )
    except ValueError as exc:
        response = _escape(str(exc))
    except (OSError, CSVRepositoryError) as exc:
        logger.error("Music library read failed (%s)", type(exc).__name__)
        response = "The music library is temporarily unavailable."
    logger.info("Handled Telegram library command /%s", command)
    await message.reply_text(response, parse_mode="HTML")


async def library_command(update: Any, context: Any) -> None:
    await _run_library_command(update, context, "library")


async def search_command(update: Any, context: Any) -> None:
    await _run_library_command(update, context, "search")


async def recent_command(update: Any, context: Any) -> None:
    await _run_library_command(update, context, "recent")


async def count_command(update: Any, context: Any) -> None:
    await _run_library_command(update, context, "count")


async def info_command(update: Any, context: Any) -> None:
    await _run_library_command(update, context, "info")
