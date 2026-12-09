"""Minimal Subsonic-compatible, read-only Navidrome API client."""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
from dataclasses import dataclass
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

logger = logging.getLogger(__name__)
API_VERSION = "1.16.1"
CLIENT_ID = "youtube-audio-extractor"
RESPONSE_LIMIT = 5 * 1024 * 1024


class NavidromeError(Exception):
    """Base class for safe-to-display Navidrome errors."""


class NavidromeConfigurationError(NavidromeError):
    pass


class NavidromeAuthenticationError(NavidromeError):
    pass


class NavidromeUnavailableError(NavidromeError):
    pass


class NavidromeResponseError(NavidromeError):
    pass


class NavidromeNotFoundError(NavidromeError):
    pass


@dataclass(frozen=True)
class Song:
    song_id: str
    title: str
    artist: str = ""
    album: str = ""
    duration_seconds: int | None = None


@dataclass(frozen=True)
class Artist:
    artist_id: str
    name: str
    album_count: int | None = None


@dataclass(frozen=True)
class Album:
    album_id: str
    name: str
    artist: str = ""
    song_count: int | None = None


@dataclass(frozen=True)
class SearchResults:
    songs: tuple[Song, ...] = ()
    artists: tuple[Artist, ...] = ()
    albums: tuple[Album, ...] = ()


@dataclass(frozen=True)
class AlbumDetails:
    album: Album
    songs: tuple[Song, ...]


def _as_items(value: Any, key: str) -> list[dict[str, Any]]:
    if value is None:
        return []
    if isinstance(value, dict):
        value = value.get(key) if key in value else [value]
    if value is None:
        return []
    if isinstance(value, dict):
        return [value]
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise NavidromeResponseError("Navidrome returned an invalid response.")
    return value


def _identifier(value: Any, label: str) -> str:
    item_id = str(value or "").strip()
    if not item_id or len(item_id) > 256 or any(ord(char) < 32 for char in item_id):
        raise NavidromeResponseError(f"Navidrome returned an invalid {label} identifier.")
    return item_id


def _song(raw: dict[str, Any]) -> Song:
    song_id = _identifier(raw.get("id"), "song")
    title = str(raw.get("title") or "").strip()
    if not title:
        raise NavidromeResponseError("Navidrome returned a song without a title.")
    duration = raw.get("duration")
    try:
        duration_value = int(duration) if duration is not None else None
    except (TypeError, ValueError):
        duration_value = None
    if duration_value is not None and duration_value < 0:
        duration_value = None
    return Song(
        song_id=song_id,
        title=title,
        artist=str(raw.get("artist") or "").strip(),
        album=str(raw.get("album") or "").strip(),
        duration_seconds=duration_value,
    )


def _artist(raw: dict[str, Any]) -> Artist:
    artist_id = _identifier(raw.get("id"), "artist")
    name = str(raw.get("name") or "").strip()
    if not name:
        raise NavidromeResponseError("Navidrome returned an artist without a name.")
    count = raw.get("albumCount")
    try:
        album_count = int(count) if count is not None else None
    except (TypeError, ValueError):
        album_count = None
    return Artist(artist_id, name, album_count)


def _album(raw: dict[str, Any]) -> Album:
    album_id = _identifier(raw.get("id"), "album")
    name = str(raw.get("name") or raw.get("title") or "").strip()
    if not name:
        raise NavidromeResponseError("Navidrome returned an album without a name.")
    count = raw.get("songCount")
    try:
        song_count = int(count) if count is not None else None
    except (TypeError, ValueError):
        song_count = None
    return Album(album_id, name, str(raw.get("artist") or "").strip(), song_count)


class NavidromeClient:
    """Read-only Subsonic API client using token authentication over HTTP(S)."""

    def __init__(
        self,
        base_url: str | None,
        username: str | None,
        password: str | None,
        *,
        timeout_seconds: float = 5.0,
        opener: Callable[..., Any] | None = None,
    ) -> None:
        self.base_url = (base_url or "").rstrip("/")
        self.username = (username or "").strip()
        self._password = password or ""
        self.timeout_seconds = max(0.1, min(float(timeout_seconds), 30.0))
        self._opener = opener or urlopen

    def _auth_params(self) -> dict[str, str]:
        if not self.base_url or not self.username or not self._password:
            raise NavidromeConfigurationError("Navidrome is not configured.")
        try:
            parsed = urlsplit(self.base_url)
            _ = parsed.port
        except ValueError:
            raise NavidromeConfigurationError("Navidrome URL configuration is invalid.") from None
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.query or parsed.fragment):
            raise NavidromeConfigurationError("Navidrome URL configuration is invalid.")
        salt = secrets.token_hex(16)
        token = hashlib.md5((self._password + salt).encode("utf-8"), usedforsecurity=False).hexdigest()
        return {"u": self.username, "t": token, "s": salt, "v": API_VERSION,
                "c": CLIENT_ID, "f": "json"}

    def _request(self, endpoint: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        auth = self._auth_params()
        query = urlencode({**auth, **(params or {})})
        url = f"{self.base_url}/rest/{endpoint}.view?{query}"
        request = Request(url, headers={"Accept": "application/json", "User-Agent": CLIENT_ID})
        try:
            with self._opener(request, timeout=self.timeout_seconds) as response:
                payload = response.read(RESPONSE_LIMIT + 1)
            if len(payload) > RESPONSE_LIMIT:
                raise NavidromeResponseError("Navidrome response was too large.")
        except HTTPError as exc:
            exc.close()
            if exc.code in {401, 403}:
                raise NavidromeAuthenticationError("Navidrome authentication failed.") from None
            raise NavidromeUnavailableError("Navidrome is unavailable.") from None
        except (TimeoutError, URLError, OSError) as exc:
            logger.warning("Navidrome request failed (%s)", type(exc).__name__)
            raise NavidromeUnavailableError("Navidrome is unavailable.") from None

        try:
            data = json.loads(payload.decode("utf-8"))
            envelope = data["subsonic-response"]
        except (UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError) as exc:
            logger.warning("Navidrome returned an invalid response (%s)", type(exc).__name__)
            raise NavidromeResponseError("Navidrome returned an invalid response.") from None
        if not isinstance(envelope, dict):
            raise NavidromeResponseError("Navidrome returned an invalid response.")
        status = envelope.get("status")
        if status == "failed":
            error = envelope.get("error")
            code = error.get("code") if isinstance(error, dict) else None
            if code in {40, 41, 50}:
                raise NavidromeAuthenticationError("Navidrome authentication failed.")
            if code == 70:
                raise NavidromeNotFoundError("The requested Navidrome item was not found.")
            if code in {0, 10, 20, 30, 50, 60}:
                raise NavidromeResponseError("Navidrome could not complete the request.")
            raise NavidromeResponseError("Navidrome returned an invalid response.")
        if status != "ok":
            raise NavidromeResponseError("Navidrome returned an invalid response.")
        return envelope

    def ping(self) -> bool:
        self._request("ping")
        return True

    def verify_authentication(self) -> bool:
        return self.ping()

    def search(
        self, query: str, *, song_count: int = 5, artist_count: int = 5,
        album_count: int = 5, song_offset: int = 0, artist_offset: int = 0,
        album_offset: int = 0,
    ) -> SearchResults:
        query = query.strip()
        if not query or len(query) > 200 or any(ord(char) < 32 for char in query):
            raise ValueError("Enter a valid search query (1–200 characters).")
        for name, value in (("songCount", song_count), ("artistCount", artist_count), ("albumCount", album_count)):
            if not 0 <= value <= 20:
                raise ValueError(f"{name} must be between 0 and 20.")
        for name, value in (("songOffset", song_offset), ("artistOffset", artist_offset), ("albumOffset", album_offset)):
            if not 0 <= value <= 100000:
                raise ValueError(f"{name} must be a nonnegative offset.")
        envelope = self._request("search3", {
            "query": query, "songCount": song_count, "artistCount": artist_count,
            "albumCount": album_count, "songOffset": song_offset,
            "artistOffset": artist_offset, "albumOffset": album_offset,
        })
        result = envelope.get("searchResult3", {})
        if not isinstance(result, dict):
            raise NavidromeResponseError("Navidrome returned an invalid search response.")
        return SearchResults(
            songs=tuple(_song(item) for item in _as_items(result.get("song"), "song")),
            artists=tuple(_artist(item) for item in _as_items(result.get("artist"), "artist")),
            albums=tuple(_album(item) for item in _as_items(result.get("album"), "album")),
        )

    def search_songs(self, query: str, offset: int = 0, size: int = 10) -> tuple[Song, ...]:
        return self.search(query, song_count=size, artist_count=0, album_count=0, song_offset=offset).songs

    def search_artists(self, query: str, offset: int = 0, size: int = 10) -> tuple[Artist, ...]:
        return self.search(query, song_count=0, artist_count=size, album_count=0, artist_offset=offset).artists

    def search_albums(self, query: str, offset: int = 0, size: int = 10) -> tuple[Album, ...]:
        return self.search(query, song_count=0, artist_count=0, album_count=size, album_offset=offset).albums

    def get_artists(self) -> tuple[Artist, ...]:
        envelope = self._request("getArtists")
        artists_root = envelope.get("artists", {})
        if not isinstance(artists_root, dict):
            raise NavidromeResponseError("Navidrome returned an invalid artist list.")
        values: list[dict[str, Any]] = []
        for index in _as_items(artists_root.get("index"), "index"):
            values.extend(_as_items(index.get("artist"), "artist"))
        if not artists_root.get("index") and artists_root.get("artist") is not None:
            values.extend(_as_items(artists_root.get("artist"), "artist"))
        return tuple(_artist(item) for item in values)

    def get_albums(self, offset: int = 0, size: int = 20) -> tuple[Album, ...]:
        if not 0 <= offset <= 100000 or not 1 <= size <= 50:
            raise ValueError("Album pagination is invalid.")
        envelope = self._request("getAlbumList2", {
            "type": "alphabeticalByName", "size": size, "offset": offset,
        })
        root = envelope.get("albumList2", {})
        if not isinstance(root, dict):
            raise NavidromeResponseError("Navidrome returned an invalid album list.")
        return tuple(_album(item) for item in _as_items(root.get("album"), "album"))

    def get_album(self, album_id: str) -> AlbumDetails:
        album_id = _identifier(album_id, "album")
        envelope = self._request("getAlbum", {"id": album_id})
        raw = envelope.get("album")
        if not isinstance(raw, dict):
            raise NavidromeNotFoundError("The requested album was not found.")
        songs = tuple(_song(item) for item in _as_items(raw.get("song"), "song"))
        return AlbumDetails(_album(raw), songs)

    def get_song(self, song_id: str) -> Song:
        song_id = _identifier(song_id, "song")
        envelope = self._request("getSong", {"id": song_id})
        raw = envelope.get("song")
        if not isinstance(raw, dict):
            raise NavidromeNotFoundError("The requested song was not found.")
        return _song(raw)
