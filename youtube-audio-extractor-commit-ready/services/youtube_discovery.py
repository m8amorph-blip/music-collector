"""Read-only YouTube Data API discovery services with bounded caching."""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from abc import ABC, abstractmethod
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Callable, Hashable, TypeVar


API_BASE = "https://www.googleapis.com/youtube/v3"
MUSIC_VIDEO_CATEGORY_ID = "10"
DEFAULT_COUNTRY_CODE = "IN"
DEFAULT_CHART_LIMIT = 5
MAX_SEARCH_RESULTS = 5
MAX_QUERY_LENGTH = 200
CACHE_TTL_SECONDS = 300
CACHE_MAX_ENTRIES = 128


@dataclass(frozen=True)
class Country:
    code: str
    name: str


SUPPORTED_COUNTRIES = {
    country.code: country
    for country in (
        Country("IN", "India"),
        Country("US", "United States"),
        Country("GB", "United Kingdom"),
        Country("CA", "Canada"),
        Country("AU", "Australia"),
        Country("JP", "Japan"),
        Country("KR", "South Korea"),
        Country("BR", "Brazil"),
    )
}


class DiscoveryError(Exception):
    """Base class for safe-to-handle discovery errors."""


class MissingAPIKeyError(DiscoveryError):
    pass


class UnsupportedCountryError(DiscoveryError):
    pass


class InvalidSearchQueryError(DiscoveryError):
    pass


class YouTubeAPIError(DiscoveryError):
    pass


class YouTubeQuotaExceededError(YouTubeAPIError):
    pass


class YouTubeNetworkError(DiscoveryError):
    pass


@dataclass(frozen=True)
class VideoResult:
    title: str
    channel: str
    video_id: str
    url: str
    thumbnail_url: str | None = None


@dataclass(frozen=True)
class ChartResult:
    country: Country
    videos: tuple[VideoResult, ...]
    provider_name: str


T = TypeVar("T")


class BoundedTTLCache:
    """Small thread-safe TTL cache; failed loaders are never cached."""

    def __init__(
        self,
        ttl_seconds: float = CACHE_TTL_SECONDS,
        max_entries: int = CACHE_MAX_ENTRIES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if ttl_seconds < 0 or max_entries < 1:
            raise ValueError("Cache TTL must be nonnegative and capacity must be positive.")
        self.ttl_seconds = ttl_seconds
        self.max_entries = max_entries
        self._clock = clock
        self._entries: OrderedDict[Hashable, tuple[float, Any]] = OrderedDict()
        self._lock = threading.Lock()

    def get_or_load(self, key: Hashable, loader: Callable[[], T]) -> T:
        with self._lock:
            now = self._clock()
            entry = self._entries.get(key)
            if entry is not None:
                expires_at, value = entry
                if now < expires_at:
                    self._entries.move_to_end(key)
                    return value
                del self._entries[key]

            value = loader()
            self._entries[key] = (self._clock() + self.ttl_seconds, value)
            self._entries.move_to_end(key)
            while len(self._entries) > self.max_entries:
                self._entries.popitem(last=False)
            return value


class YouTubeDataAPIClient:
    """Minimal standard-library client that never logs request URLs or keys."""

    def __init__(self, api_key: str | None, timeout_seconds: float = 10.0) -> None:
        self._api_key = api_key.strip() if api_key else ""
        self._timeout_seconds = timeout_seconds

    @staticmethod
    def _error_from_payload(payload: Any) -> YouTubeAPIError:
        error = payload.get("error", {}) if isinstance(payload, dict) else {}
        reasons: set[str] = set()
        if isinstance(error, dict):
            errors = error.get("errors", [])
            if isinstance(errors, list):
                for item in errors:
                    if isinstance(item, dict) and isinstance(item.get("reason"), str):
                        reasons.add(item["reason"])
        quota_reasons = {
            "quotaExceeded",
            "dailyLimitExceeded",
            "rateLimitExceeded",
            "userRateLimitExceeded",
        }
        if reasons & quota_reasons:
            return YouTubeQuotaExceededError("YouTube API quota is exhausted.")
        return YouTubeAPIError("YouTube API request failed.")

    def get(self, endpoint: str, params: dict[str, str | int]) -> dict[str, Any]:
        if not self._api_key:
            raise MissingAPIKeyError("YOUTUBE_API_KEY is not configured.")
        safe_endpoint = endpoint.strip("/")
        if safe_endpoint not in {"videos", "search"}:
            raise YouTubeAPIError("Unsupported YouTube API endpoint.")

        request_params = dict(params)
        request_params["key"] = self._api_key
        url = f"{API_BASE}/{safe_endpoint}?{urllib.parse.urlencode(request_params)}"
        request = urllib.request.Request(
            url,
            headers={"User-Agent": "youtube-audio-extractor/phase-4"},
        )
        try:
            with urllib.request.urlopen(request, timeout=self._timeout_seconds) as response:
                body = response.read(2_000_001)
        except urllib.error.HTTPError as exc:
            try:
                payload = json.loads(exc.read(1_000_001).decode("utf-8", errors="replace"))
            except (OSError, UnicodeError, json.JSONDecodeError):
                payload = {}
            finally:
                exc.close()
            raise self._error_from_payload(payload) from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise YouTubeNetworkError("Could not reach the YouTube API.") from None

        if len(body) > 2_000_000:
            raise YouTubeAPIError("YouTube API response was too large.")
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError):
            raise YouTubeAPIError("YouTube API returned an invalid response.") from None
        if not isinstance(payload, dict):
            raise YouTubeAPIError("YouTube API returned an invalid response.")
        if "error" in payload:
            raise self._error_from_payload(payload)
        return payload


def _thumbnail(snippet: dict[str, Any]) -> str | None:
    thumbnails = snippet.get("thumbnails", {})
    if not isinstance(thumbnails, dict):
        return None
    for quality in ("high", "medium", "default"):
        item = thumbnails.get(quality)
        if isinstance(item, dict) and isinstance(item.get("url"), str):
            return item["url"]
    return None


def _video_result(video_id: Any, snippet: Any) -> VideoResult | None:
    if not isinstance(video_id, str) or not video_id.strip() or not isinstance(snippet, dict):
        return None
    video_id = video_id.strip()
    return VideoResult(
        title=snippet.get("title") if isinstance(snippet.get("title"), str) else "Untitled",
        channel=(
            snippet.get("channelTitle")
            if isinstance(snippet.get("channelTitle"), str)
            else "Unknown channel"
        ),
        video_id=video_id,
        url=f"https://www.youtube.com/watch?v={urllib.parse.quote(video_id, safe='')}",
        thumbnail_url=_thumbnail(snippet),
    )


class ChartProvider(ABC):
    """Provider interface for adding future regional chart sources."""

    name: str

    @abstractmethod
    def discover(self, country: Country, limit: int) -> tuple[VideoResult, ...]:
        """Return chart entries for a configured country."""


class YouTubePopularMusicProvider(ChartProvider):
    name = "youtube_popular_music"

    def __init__(self, client: YouTubeDataAPIClient, cache: BoundedTTLCache | None = None):
        self._client = client
        self._cache = cache or BoundedTTLCache()

    def discover(self, country: Country, limit: int) -> tuple[VideoResult, ...]:
        if not 1 <= limit <= 50:
            raise ValueError("Chart result limit must be between 1 and 50.")
        key = (self.name, country.code, limit)

        def load() -> tuple[VideoResult, ...]:
            payload = self._client.get(
                "videos",
                {
                    "part": "snippet",
                    "chart": "mostPopular",
                    "videoCategoryId": MUSIC_VIDEO_CATEGORY_ID,
                    "regionCode": country.code,
                    "maxResults": limit,
                },
            )
            items = payload.get("items", [])
            if not isinstance(items, list):
                raise YouTubeAPIError("YouTube API returned an invalid chart response.")
            results: list[VideoResult] = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                video = _video_result(item.get("id"), item.get("snippet", {}))
                if video is not None:
                    results.append(video)
            return tuple(results)

        return self._cache.get_or_load(key, load)


class ChartDiscoveryService:
    """Select a configured country and chart provider."""

    def __init__(
        self,
        api_key: str | None,
        providers: tuple[ChartProvider, ...] | None = None,
        cache: BoundedTTLCache | None = None,
    ) -> None:
        self._cache = cache or BoundedTTLCache()
        self._providers: dict[str, ChartProvider] = {
            provider.name: provider
            for provider in (
                providers
                if providers is not None
                else (YouTubePopularMusicProvider(YouTubeDataAPIClient(api_key), self._cache),)
            )
        }

    @property
    def supported_countries(self) -> tuple[Country, ...]:
        return tuple(SUPPORTED_COUNTRIES.values())

    def popular_music(
        self,
        country_code: str = DEFAULT_COUNTRY_CODE,
        limit: int = DEFAULT_CHART_LIMIT,
        provider_name: str = "youtube_popular_music",
    ) -> ChartResult:
        code = country_code.strip().upper() if isinstance(country_code, str) else ""
        country = SUPPORTED_COUNTRIES.get(code)
        if country is None:
            raise UnsupportedCountryError("That country is not supported.")
        provider = self._providers.get(provider_name)
        if provider is None:
            raise DiscoveryError("That chart provider is not available.")
        return ChartResult(country, provider.discover(country, limit), provider.name)


class YouTubeSearchService:
    """Search YouTube videos only; never downloads or processes media."""

    def __init__(
        self,
        api_key: str | None,
        cache: BoundedTTLCache | None = None,
        result_limit: int = MAX_SEARCH_RESULTS,
    ) -> None:
        if not 1 <= result_limit <= MAX_SEARCH_RESULTS:
            raise ValueError(f"Search result limit must be between 1 and {MAX_SEARCH_RESULTS}.")
        self._client = YouTubeDataAPIClient(api_key)
        self._cache = cache or BoundedTTLCache()
        self._result_limit = result_limit

    @staticmethod
    def validate_query(query: str) -> str:
        if not isinstance(query, str):
            raise InvalidSearchQueryError("Enter a valid song title, artist, or keyword.")
        normalized = query.strip()
        if not normalized:
            raise InvalidSearchQueryError("Enter a song title, artist, or keyword to search.")
        if len(normalized) > MAX_QUERY_LENGTH:
            raise InvalidSearchQueryError(
                f"Search queries must be {MAX_QUERY_LENGTH} characters or fewer."
            )
        if any(ord(char) < 32 or ord(char) == 127 for char in normalized):
            raise InvalidSearchQueryError("Search queries cannot contain control characters.")
        return normalized

    def search(self, query: str) -> tuple[VideoResult, ...]:
        normalized = self.validate_query(query)
        key = ("youtube_search", normalized.casefold(), self._result_limit)

        def load() -> tuple[VideoResult, ...]:
            payload = self._client.get(
                "search",
                {
                    "part": "snippet",
                    "q": normalized,
                    "type": "video",
                    "maxResults": self._result_limit,
                },
            )
            items = payload.get("items", [])
            if not isinstance(items, list):
                raise YouTubeAPIError("YouTube API returned an invalid search response.")
            results: list[VideoResult] = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                video_id = item.get("id", {})
                if isinstance(video_id, dict):
                    video_id = video_id.get("videoId")
                video = _video_result(video_id, item.get("snippet", {}))
                if video is not None:
                    results.append(video)
            return tuple(results)

        return self._cache.get_or_load(key, load)
