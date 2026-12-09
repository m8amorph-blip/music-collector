"""Family/admin Telegram adapters for read-only Navidrome browsing."""

from __future__ import annotations

import asyncio
import html
import logging
import re
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

from services.navidrome_client import (
    Album,
    AlbumDetails,
    Artist,
    NavidromeAuthenticationError,
    NavidromeConfigurationError,
    NavidromeError,
    NavidromeNotFoundError,
    NavidromeResponseError,
    NavidromeUnavailableError,
    SearchResults,
    Song,
)

logger = logging.getLogger(__name__)
PAGE_SIZE = 5
CALLBACK_TTL = 900
CALLBACK_LIMIT = 2000
_CALLBACK_PATTERN = re.compile(
    r"^nd:(search_songs|search_artists|search_albums|artists|albums|album|album_tracks|song):"
    r"([0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12})$"
)
_API_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="navidrome-api")


def _escape(value: str, limit: int = 160) -> str:
    value = " ".join((value or "").split())
    return html.escape(value[:limit], quote=True)


def _duration(seconds: int | None) -> str:
    if seconds is None:
        return "duration unavailable"
    return f"{seconds // 60}:{seconds % 60:02d}"


def _client(context: Any) -> Any:
    return context.application.bot_data["navidrome_client"]


def _callback_store(context: Any) -> "CallbackStore":
    return context.application.bot_data["navidrome_callbacks"]


class CallbackStore:
    """Short-lived opaque actions bound to the requesting Telegram user."""

    def __init__(self, ttl_seconds: int = CALLBACK_TTL, limit: int = CALLBACK_LIMIT):
        self.ttl_seconds = ttl_seconds
        self.limit = limit
        self._actions: dict[str, tuple[int, float, str, dict[str, Any]]] = {}

    def create(self, user_id: int, action: str, data: dict[str, Any]) -> str:
        now = time.monotonic()
        self._purge(now)
        token = str(uuid.uuid4())
        self._actions[token] = (user_id, now + self.ttl_seconds, action, data)
        while len(self._actions) > self.limit:
            oldest = min(self._actions, key=lambda key: self._actions[key][1])
            self._actions.pop(oldest, None)
        return token

    def get(self, token: str, user_id: int) -> tuple[str, dict[str, Any]] | None:
        now = time.monotonic()
        self._purge(now)
        entry = self._actions.get(token)
        if entry is None or entry[0] != user_id:
            return None
        return entry[2], entry[3]

    def _purge(self, now: float) -> None:
        for token in [key for key, entry in self._actions.items() if entry[1] <= now]:
            self._actions.pop(token, None)


def _button(context: Any, user_id: int, action: str, data: dict[str, Any], label: str) -> Any:
    from telegram import InlineKeyboardButton

    token = _callback_store(context).create(user_id, action, data)
    return InlineKeyboardButton(label[:60], callback_data=f"nd:{action}:{token}")


def _keyboard(rows: list[list[Any]]) -> Any:
    if not rows:
        return None
    from telegram import InlineKeyboardMarkup

    return InlineKeyboardMarkup(rows)


def _authorized(update: Any, context: Any) -> tuple[Any, int] | None:
    message = getattr(update, "effective_message", None)
    user = getattr(update, "effective_user", None)
    if message is None or user is None:
        return None
    user_id = getattr(user, "id", None)
    settings = context.application.bot_data["telegram_settings"]
    if user_id not in settings.telegram_admin_ids and user_id not in settings.telegram_family_member_ids:
        return None
    return message, int(user_id)


async def _api_call(context: Any, method: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    slots: asyncio.Semaphore = context.application.bot_data["navidrome_api_slots"]
    if slots.locked():
        raise NavidromeUnavailableError("Navidrome is busy. Try again shortly.")
    async with slots:
        future = _API_EXECUTOR.submit(method, *args, **kwargs)
        while not future.done():
            await asyncio.sleep(0.025)
        return future.result()


def _error_message(error: Exception) -> str:
    if isinstance(error, NavidromeConfigurationError):
        return "Navidrome is not configured. Set NAVIDROME_URL, NAVIDROME_USER and NAVIDROME_PASSWORD."
    if isinstance(error, NavidromeAuthenticationError):
        return "Navidrome authentication failed. Check the configured account credentials."
    if isinstance(error, NavidromeNotFoundError):
        return "That Navidrome item was not found."
    if isinstance(error, NavidromeResponseError):
        return "Navidrome returned an invalid response. Try again later."
    if isinstance(error, NavidromeUnavailableError):
        return "Navidrome is unavailable or did not respond. Try again shortly."
    return "Navidrome could not complete the request."


def _parse_page(args: list[str], default: int = 1) -> int:
    if len(args) > 1:
        raise ValueError("Usage: provide one page number.")
    if not args:
        return default
    try:
        value = int(args[0])
    except ValueError as exc:
        raise ValueError("Page must be a positive number.") from exc
    if value < 1 or value > 20000:
        raise ValueError("Page must be between 1 and 20000.")
    return value


def _render_song(song: Song) -> str:
    return (
        f"<b>{_escape(song.title, 90)}</b> — {_escape(song.artist or 'Unknown artist', 60)}\n"
        f"Album: {_escape(song.album or 'Unknown album', 60)} · {_duration(song.duration_seconds)}"
    )


def _render_search(results: SearchResults, query: str, user_id: int, context: Any) -> tuple[str, Any]:
    sections: list[str] = [f"<b>Navidrome search:</b> {_escape(query, 100)}"]
    rows: list[list[Any]] = []
    if results.songs:
        sections.append("\n<b>Songs</b>\n" + "\n\n".join(_render_song(item) for item in results.songs))
        if len(results.songs) >= PAGE_SIZE:
            rows.append([_button(context, user_id, "search_songs", {"query": query, "offset": PAGE_SIZE}, "More songs")])
    if results.artists:
        sections.append("\n<b>Artists</b>\n" + "\n".join(
            f"• {_escape(item.name, 80)}" + (f" ({item.album_count} albums)" if item.album_count is not None else "")
            for item in results.artists
        ))
        if len(results.artists) >= PAGE_SIZE:
            rows.append([_button(context, user_id, "search_artists", {"query": query, "offset": PAGE_SIZE}, "More artists")])
    if results.albums:
        sections.append("\n<b>Albums</b>\n" + "\n".join(
            f"• {_escape(item.name, 80)} — {_escape(item.artist or 'Unknown artist', 60)}"
            for item in results.albums
        ))
        album_buttons = [
            _button(context, user_id, "album", {"album_id": item.album_id}, f"Open: {item.name}")
            for item in results.albums[:3]
        ]
        if album_buttons:
            rows.append(album_buttons)
        if len(results.albums) >= PAGE_SIZE:
            rows.append([_button(context, user_id, "search_albums", {"query": query, "offset": PAGE_SIZE}, "More albums")])
    if not results.songs and not results.artists and not results.albums:
        sections.append("No matching songs, artists or albums were found in Navidrome.")
    return "\n".join(sections), _keyboard(rows)


def _render_artists(artists: tuple[Artist, ...], page: int, user_id: int, context: Any) -> tuple[str, Any]:
    total_pages = max(1, (len(artists) + PAGE_SIZE - 1) // PAGE_SIZE)
    if page > total_pages:
        return f"No artists on that page. Choose a page from 1 to {total_pages}.", None
    start = (page - 1) * PAGE_SIZE
    items = artists[start:start + PAGE_SIZE]
    if not items:
        return "No artists are indexed in Navidrome.", None
    text = f"<b>Artists</b> (page {page}/{total_pages})\n" + "\n".join(
        f"• {_escape(item.name, 100)}" + (f" ({item.album_count} albums)" if item.album_count is not None else "")
        for item in items
    )
    buttons: list[Any] = []
    if page > 1:
        buttons.append(_button(context, user_id, "artists", {"page": page - 1, "artists": artists}, "Previous"))
    if page < total_pages:
        buttons.append(_button(context, user_id, "artists", {"page": page + 1, "artists": artists}, "Next"))
    return text, _keyboard([buttons] if buttons else [])


def _render_albums(albums: tuple[Album, ...], page: int, user_id: int, context: Any) -> tuple[str, Any]:
    if not albums:
        return "No albums were found in Navidrome.", None
    lines = [f"<b>Albums</b> (page {page})"]
    rows: list[list[Any]] = []
    for album in albums:
        lines.append(f"• {_escape(album.name, 90)} — {_escape(album.artist or 'Unknown artist', 60)}")
        rows.append([_button(context, user_id, "album", {"album_id": album.album_id}, f"Open: {album.name}")])
    buttons: list[Any] = []
    if page > 1:
        buttons.append(_button(context, user_id, "albums", {"page": page - 1}, "Previous"))
    if len(albums) >= PAGE_SIZE:
        buttons.append(_button(context, user_id, "albums", {"page": page + 1}, "Next"))
    if buttons:
        rows.append(buttons)
    return "\n".join(lines), _keyboard(rows)


def _render_album(details: AlbumDetails, page: int, user_id: int, context: Any) -> tuple[str, Any]:
    album = details.album
    total_pages = max(1, (len(details.songs) + PAGE_SIZE - 1) // PAGE_SIZE)
    if page > total_pages:
        return f"No tracks on that page. Choose a page from 1 to {total_pages}.", None
    start = (page - 1) * PAGE_SIZE
    songs = details.songs[start:start + PAGE_SIZE]
    heading = (
        f"<b>{_escape(album.name, 100)}</b>\n"
        f"Artist: {_escape(album.artist or 'Unknown artist', 80)}\n"
        f"Tracks (page {page}/{total_pages}):"
    )
    rows: list[list[Any]] = []
    for song in songs:
        rows.append([_button(context, user_id, "song", {"song_id": song.song_id}, f"Details: {song.title}")])
    buttons: list[Any] = []
    if page > 1:
        buttons.append(_button(context, user_id, "album_tracks", {"album_id": album.album_id, "page": page - 1}, "Previous tracks"))
    if page < total_pages:
        buttons.append(_button(context, user_id, "album_tracks", {"album_id": album.album_id, "page": page + 1}, "More tracks"))
    if buttons:
        rows.append(buttons)
    body = "\n\n".join(_render_song(song) for song in songs) if songs else "This album has no indexed tracks."
    return heading + "\n\n" + body, _keyboard(rows)


async def _command(update: Any, context: Any, command: str) -> None:
    authorized = _authorized(update, context)
    if authorized is None:
        message = getattr(update, "effective_message", None)
        if message is not None:
            logger.warning("Rejected unauthorized Telegram /%s request", command)
            await message.reply_text("Access denied.")
        return
    message, user_id = authorized
    args = list(getattr(context, "args", []) or [])
    client = _client(context)
    try:
        if command == "ndsearch":
            query = " ".join(args).strip()
            results = await _api_call(context, client.search, query, song_count=PAGE_SIZE,
                                      artist_count=PAGE_SIZE, album_count=PAGE_SIZE)
            text, markup = _render_search(results, query, user_id, context)
        elif command == "artists":
            page = _parse_page(args)
            artists = await _api_call(context, client.get_artists)
            artists = tuple(sorted(artists, key=lambda artist: artist.name.casefold()))
            text, markup = _render_artists(artists, page, user_id, context)
        elif command == "albums":
            page = _parse_page(args)
            albums = await _api_call(context, client.get_albums, (page - 1) * PAGE_SIZE, PAGE_SIZE)
            text, markup = _render_albums(albums, page, user_id, context)
        else:
            if len(args) != 1:
                raise ValueError("Usage: /album <Navidrome album id>")
            details = await _api_call(context, client.get_album, args[0])
            text, markup = _render_album(details, 1, user_id, context)
    except ValueError as exc:
        text, markup = _escape(str(exc)), None
    except NavidromeError as exc:
        logger.warning("Navidrome command failed (%s)", type(exc).__name__)
        text, markup = _error_message(exc), None
    except Exception as exc:
        logger.error("Navidrome command failed (%s)", type(exc).__name__)
        text, markup = "Navidrome could not complete the request. Try again later.", None
    await message.reply_text(text, parse_mode="HTML", reply_markup=markup)


async def ndsearch_command(update: Any, context: Any) -> None:
    await _command(update, context, "ndsearch")


async def artists_command(update: Any, context: Any) -> None:
    await _command(update, context, "artists")


async def albums_command(update: Any, context: Any) -> None:
    await _command(update, context, "albums")


async def album_command(update: Any, context: Any) -> None:
    await _command(update, context, "album")


async def _callback_action(query: Any, context: Any, action: str, data: dict[str, Any], user_id: int) -> None:
    client = _client(context)
    if action.startswith("search_"):
        category = action.removeprefix("search_")
        offset = int(data.get("offset", 0))
        count = PAGE_SIZE
        results = await _api_call(
            context, client.search, data["query"],
            song_count=count if category == "songs" else 0,
            artist_count=count if category == "artists" else 0,
            album_count=count if category == "albums" else 0,
            song_offset=offset if category == "songs" else 0,
            artist_offset=offset if category == "artists" else 0,
            album_offset=offset if category == "albums" else 0,
        )
        items = getattr(results, category)
        heading = {"songs": "Songs", "artists": "Artists", "albums": "Albums"}[category]
        if not items:
            text, markup = f"No more {heading.casefold()} were found.", None
        elif category == "songs":
            text = f"<b>More {heading}</b>\n\n" + "\n\n".join(_render_song(item) for item in items)
            markup = _keyboard([[_button(context, user_id, action,
                {"query": data["query"], "offset": offset + PAGE_SIZE}, "More results")]]) if len(items) >= PAGE_SIZE else None
        elif category == "artists":
            text = f"<b>More {heading}</b>\n" + "\n".join(f"• {_escape(item.name)}" for item in items)
            markup = _keyboard([[_button(context, user_id, action,
                {"query": data["query"], "offset": offset + PAGE_SIZE}, "More results")]]) if len(items) >= PAGE_SIZE else None
        else:
            text = f"<b>More {heading}</b>\n" + "\n".join(
                f"• {_escape(item.name)} — {_escape(item.artist or 'Unknown artist')}" for item in items
            )
            buttons = [_button(context, user_id, "album", {"album_id": item.album_id}, f"Open: {item.name}") for item in items[:3]]
            if len(items) >= PAGE_SIZE:
                buttons.append(_button(context, user_id, action,
                    {"query": data["query"], "offset": offset + PAGE_SIZE}, "More results"))
            markup = _keyboard([buttons]) if buttons else None
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
    elif action == "artists":
        text, markup = _render_artists(tuple(data["artists"]), int(data["page"]), user_id, context)
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
    elif action == "albums":
        page = int(data["page"])
        albums = await _api_call(context, client.get_albums, (page - 1) * PAGE_SIZE, PAGE_SIZE)
        text, markup = _render_albums(albums, page, user_id, context)
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
    elif action == "album":
        details = await _api_call(context, client.get_album, data["album_id"])
        text, markup = _render_album(details, 1, user_id, context)
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
    elif action == "album_tracks":
        details = await _api_call(context, client.get_album, data["album_id"])
        text, markup = _render_album(details, int(data["page"]), user_id, context)
        await query.edit_message_text(text, parse_mode="HTML", reply_markup=markup)
    elif action == "song":
        song = await _api_call(context, client.get_song, data["song_id"])
        await query.edit_message_text(f"<b>Song details</b>\n\n{_render_song(song)}", parse_mode="HTML")


async def navidrome_callback_handler(update: Any, context: Any) -> None:
    query = getattr(update, "callback_query", None)
    if query is None:
        return
    match = _CALLBACK_PATTERN.fullmatch(getattr(query, "data", "") or "")
    if match is None:
        await query.answer("Invalid or expired Navidrome action.", show_alert=True)
        return
    user = getattr(query, "from_user", None)
    user_id = getattr(user, "id", None)
    settings = context.application.bot_data["telegram_settings"]
    if user_id not in settings.telegram_admin_ids and user_id not in settings.telegram_family_member_ids:
        await query.answer("Access denied.", show_alert=True)
        return
    stored = _callback_store(context).get(match.group(2), int(user_id))
    if stored is None or stored[0] != match.group(1):
        await query.answer("This Navidrome action is invalid or expired.", show_alert=True)
        return
    try:
        await _callback_action(query, context, stored[0], stored[1], int(user_id))
        await query.answer()
    except NavidromeError as exc:
        logger.warning("Navidrome callback failed (%s)", type(exc).__name__)
        await query.answer(_error_message(exc), show_alert=True)
    except Exception as exc:
        logger.error("Navidrome callback failed (%s)", type(exc).__name__)
        await query.answer("Navidrome could not complete the request.", show_alert=True)
