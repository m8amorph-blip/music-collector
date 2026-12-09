"""Authorized Telegram adapters for read-only YouTube discovery."""

from __future__ import annotations

import html
import logging
from typing import Any

from services.youtube_discovery import (
    ChartDiscoveryService,
    DiscoveryError,
    InvalidSearchQueryError,
    MissingAPIKeyError,
    UnsupportedCountryError,
    YouTubeAPIError,
    YouTubeNetworkError,
    YouTubeQuotaExceededError,
)

logger = logging.getLogger(__name__)


def _escape(value: str, limit: int = 80) -> str:
    value = " ".join(value.split())
    if len(value) > limit:
        value = value[: limit - 1] + "…"
    return html.escape(value, quote=True)


async def _authorized_message(update: Any, context: Any, command: str) -> tuple[Any, int, Any] | None:
    from services.telegram_bot import role_for_user

    message = getattr(update, "effective_message", None)
    if message is None:
        return None
    user = getattr(update, "effective_user", None)
    settings = context.application.bot_data["telegram_settings"]
    role = role_for_user(getattr(user, "id", None) if user is not None else None, settings)
    if role is None:
        logger.warning("Rejected unauthorized Telegram /%s request", command)
        await message.reply_text("Access denied.")
        return None
    return message, int(user.id), role


def _selection_keyboard(items: list[dict[str, str]]) -> Any | None:
    if not items:
        return None
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    rows = []
    for number, item in enumerate(items, start=1):
        label = " ".join(item["title"].split())
        if len(label) > 42:
            label = label[:41] + "…"
        rows.append(
            [InlineKeyboardButton(f"Select #{number}: {label}", callback_data=f"sel:{item['selection_id']}")]
        )
    return InlineKeyboardMarkup(rows)


def _request_options(args: list[str], *, chart: bool) -> tuple[str, str | None, str | None]:
    """Parse an optional configured playlist while preserving the old syntax."""
    playlist = None
    remaining = list(args)
    if "--playlist" in remaining:
        index = remaining.index("--playlist")
        if remaining.count("--playlist") != 1 or index + 1 >= len(remaining):
            return "", None, "Use --playlist followed by a configured playlist name."
        playlist = " ".join(remaining[index + 1:]).strip()
        remaining = remaining[:index]
        if not playlist:
            return "", None, "Use --playlist followed by a configured playlist name."
    if chart:
        if len(remaining) > 1:
            return "", None, "Usage: /charts [country code] [--playlist <name>]"
        query = remaining[0] if remaining else "IN"
    else:
        query = " ".join(remaining)
    return query, playlist, None


def _validate_playlist(database: Any, playlist: str | None) -> str | None:
    if playlist is None:
        return None
    mapping = database.get_playlist_mapping(playlist)
    if mapping is None:
        configured = ", ".join(item["playlist_name"] for item in database.list_playlist_mappings())
        return "That playlist is not configured." + (f" Configured: {configured}." if configured else "")
    return None


def _match_selection_items(videos: tuple[Any, ...], items: list[dict[str, str]]) -> list[tuple[Any, dict[str, str]]]:
    by_video_id = {item["video_id"]: item for item in items}
    matches = []
    seen: set[str] = set()
    for video in videos:
        if video.video_id in by_video_id and video.video_id not in seen:
            matches.append((video, by_video_id[video.video_id]))
            seen.add(video.video_id)
    return matches


def _chart_text(result: Any, items: list[dict[str, str]]) -> str:
    intro = (
        f"<b>YouTube popular music videos — "
        f"{_escape(result.country.name)} ({_escape(result.country.code)})</b>\n"
        "<i>YouTube popularity data; not official industry chart rankings.</i>"
    )
    matches = _match_selection_items(result.videos, items)
    if not matches:
        return intro + "\n\nNo popular music videos were returned for this region."
    lines = [intro]
    for number, (video, _item) in enumerate(matches, start=1):
        lines.append(
            f"\n\n<b>#{number} {_escape(video.title, 48)}</b>\n"
            f"Channel: {_escape(video.channel, 36)}\n"
            f"Video ID: <code>{_escape(video.video_id, 32)}</code>\n"
            f"<a href=\"{_escape(video.url, 180)}\">YouTube video</a>"
        )
    return "".join(lines)


def _search_text(query: str, videos: tuple[Any, ...], items: list[dict[str, str]]) -> str:
    heading = f"<b>YouTube video search</b> — {_escape(query, 50)}"
    matches = _match_selection_items(videos, items)
    if not matches:
        return heading + "\n\nNo matching videos were found."
    lines = [heading]
    for number, (video, _item) in enumerate(matches, start=1):
        entry = (
            f"\n\n<b>#{number} {_escape(video.title, 42)}</b>\n"
            f"Channel: {_escape(video.channel, 32)}\n"
            f"Video ID: <code>{_escape(video.video_id, 32)}</code>\n"
            f"<a href=\"{_escape(video.url, 180)}\">YouTube video</a>"
        )
        if video.thumbnail_url:
            entry += f"\nThumbnail: {_escape(video.thumbnail_url, 120)}"
        lines.append(entry)
    return "".join(lines)


async def charts_command(update: Any, context: Any) -> None:
    authorization = await _authorized_message(update, context, "charts")
    if authorization is None:
        return
    message, user_id, role = authorization
    args = list(getattr(context, "args", []) or [])
    country_code, playlist, option_error = _request_options(args, chart=True)
    if option_error:
        await message.reply_text(option_error)
        return

    service: ChartDiscoveryService = context.application.bot_data["chart_discovery"]
    database = context.application.bot_data["state_database"]
    playlist_error = _validate_playlist(database, playlist)
    if playlist_error:
        await message.reply_text(playlist_error)
        return
    try:
        result = service.popular_music(country_code)
        database.ensure_authorized_user(user_id, "admin" if role.value == "administrator" else "family")
        selections = (database.create_youtube_selections(user_id, "charts", result.videos)
                      if playlist is None else database.create_youtube_selections(
                          user_id, "charts", result.videos, explicit_playlist_name=playlist
                      ))
        response = _chart_text(result, selections)
        keyboard = _selection_keyboard(selections)
    except UnsupportedCountryError:
        countries = ", ".join(
            f"{country.code} ({country.name})" for country in service.supported_countries
        )
        response = f"Unsupported region. Available regions: {_escape(countries, 500)}"
        keyboard = None
    except MissingAPIKeyError:
        response = "YouTube discovery is not configured. Set YOUTUBE_API_KEY to enable it."
        keyboard = None
    except YouTubeQuotaExceededError:
        response = "YouTube API quota is exhausted. Please try again later."
        keyboard = None
    except YouTubeNetworkError:
        response = "YouTube could not be reached. Please try again later."
        keyboard = None
    except (YouTubeAPIError, DiscoveryError) as exc:
        logger.warning("Chart discovery failed (%s)", type(exc).__name__)
        response = "Chart discovery is temporarily unavailable."
        keyboard = None
    except Exception as exc:
        logger.error("Chart selection preparation failed (%s)", type(exc).__name__)
        response = "Chart results are temporarily unavailable. Please try again."
        keyboard = None
    logger.info("Handled Telegram /charts request")
    await message.reply_text(response, parse_mode="HTML", reply_markup=keyboard)


async def ytsearch_command(update: Any, context: Any) -> None:
    authorization = await _authorized_message(update, context, "ytsearch")
    if authorization is None:
        return
    message, user_id, role = authorization
    args = list(getattr(context, "args", []) or [])
    query, playlist, option_error = _request_options(args, chart=False)
    if option_error:
        await message.reply_text(option_error)
        return
    service = context.application.bot_data["youtube_search"]
    database = context.application.bot_data["state_database"]
    playlist_error = _validate_playlist(database, playlist)
    if playlist_error:
        await message.reply_text(playlist_error)
        return
    try:
        videos = service.search(query)
        database.ensure_authorized_user(user_id, "admin" if role.value == "administrator" else "family")
        selections = (database.create_youtube_selections(user_id, "search", videos)
                      if playlist is None else database.create_youtube_selections(
                          user_id, "search", videos, explicit_playlist_name=playlist
                      ))
        response = _search_text(query.strip(), videos, selections)
        keyboard = _selection_keyboard(selections)
    except InvalidSearchQueryError as exc:
        response = _escape(str(exc), 250)
        keyboard = None
    except MissingAPIKeyError:
        response = "YouTube discovery is not configured. Set YOUTUBE_API_KEY to enable it."
        keyboard = None
    except YouTubeQuotaExceededError:
        response = "YouTube API quota is exhausted. Please try again later."
        keyboard = None
    except YouTubeNetworkError:
        response = "YouTube could not be reached. Please try again later."
        keyboard = None
    except (YouTubeAPIError, DiscoveryError) as exc:
        logger.warning("YouTube search failed (%s)", type(exc).__name__)
        response = "YouTube search is temporarily unavailable."
        keyboard = None
    except Exception as exc:
        logger.error("YouTube selection preparation failed (%s)", type(exc).__name__)
        response = "Search results are temporarily unavailable. Please try again."
        keyboard = None
    logger.info("Handled Telegram /ytsearch request")
    await message.reply_text(response, parse_mode="HTML", reply_markup=keyboard)
