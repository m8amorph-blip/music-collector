"""Read-only queries over the master CSV and its referenced audio files."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, time, timezone
from math import ceil
from pathlib import Path
from typing import Iterable

from services.configuration import Settings
from services.csv_repository import CSVRepository


DATE_ADDED_HEADERS = (
    "Date Added",
    "Added Date",
    "Added At",
    "Date Added (UTC)",
    "Added On",
    "Created At",
    "Created Date",
)


@dataclass(frozen=True)
class Track:
    """A CSV track with a verified audio file and a stable display index."""

    number: int
    record_id: str
    title: str
    artist: str
    category: str
    audio_path: Path
    added_at: datetime | None = None


@dataclass(frozen=True)
class LibraryPage:
    tracks: tuple[Track, ...]
    page: int
    page_size: int
    total: int
    total_pages: int


@dataclass(frozen=True)
class LibraryCount:
    total_tracks: int
    available_tracks: int
    categories: dict[str, int]


class MusicLibrary:
    """Query CSV metadata without changing the CSV or audio files."""

    def __init__(self, settings: Settings, repository: CSVRepository | None = None):
        self.settings = settings
        self.repository = repository or CSVRepository(settings.master_csv_path)

    def _audio_path(self, value: str) -> Path | None:
        value = value.strip()
        if not value:
            return None
        path = Path(value).expanduser()
        candidates = (
            (path,)
            if path.is_absolute()
            else (
                self.settings.music_storage_path / path,
                self.settings.project_root / path,
            )
        )
        for candidate in candidates:
            try:
                if candidate.is_file():
                    return candidate
            except OSError:
                continue
        return None

    @staticmethod
    def _parse_added_date(value: str) -> datetime | None:
        value = value.strip()
        if not value:
            return None
        normalized = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
        parsed: datetime | None = None
        try:
            parsed = datetime.fromisoformat(normalized)
        except ValueError:
            for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%Y/%m/%d"):
                try:
                    parsed_date = datetime.strptime(value, fmt).date()
                    parsed = datetime.combine(parsed_date, time.min)
                    break
                except ValueError:
                    continue
        if parsed is None:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    def _available_tracks(self) -> tuple[list[Track], int, bool]:
        rows, headers = self.repository.read()
        normalized_headers = {header.casefold(): header for header in headers}
        date_header = next(
            (normalized_headers[name.casefold()] for name in DATE_ADDED_HEADERS
             if name.casefold() in normalized_headers),
            None,
        )
        tracks: list[Track] = []
        for row in rows:
            audio_path = self._audio_path(row.get("Audio File", ""))
            if audio_path is None:
                continue
            added_at = self._parse_added_date(row.get(date_header, "")) if date_header else None
            tracks.append(
                Track(
                    number=len(tracks) + 1,
                    record_id=(row.get("Record ID") or "").strip(),
                    title=(row.get("Song / Performance") or "").strip(),
                    artist=(row.get("Artist") or "").strip(),
                    category=(row.get("Category") or "").strip(),
                    audio_path=audio_path,
                    added_at=added_at,
                )
            )
        return tracks, len(rows), date_header is not None

    @staticmethod
    def _page(items: Iterable[Track], page: int, page_size: int) -> LibraryPage:
        if page < 1:
            raise ValueError("Page numbers start at 1.")
        if page_size < 1:
            raise ValueError("Page size must be positive.")
        item_list = list(items)
        total = len(item_list)
        total_pages = max(1, ceil(total / page_size))
        start = (page - 1) * page_size
        return LibraryPage(
            tracks=tuple(item_list[start : start + page_size]),
            page=page,
            page_size=page_size,
            total=total,
            total_pages=total_pages,
        )

    def list_tracks(self, page: int = 1, page_size: int = 10) -> LibraryPage:
        tracks, _, _ = self._available_tracks()
        return self._page(tracks, page, page_size)

    def search(self, query: str, page: int = 1, page_size: int = 10) -> LibraryPage:
        query = query.strip().casefold()
        if not query:
            raise ValueError("Enter a song title or artist to search for.")
        tracks, _, _ = self._available_tracks()
        matches = (
            track for track in tracks
            if query in track.title.casefold() or query in track.artist.casefold()
        )
        return self._page(matches, page, page_size)

    def recent(self, page: int = 1, page_size: int = 10) -> LibraryPage:
        tracks, _, date_column_present = self._available_tracks()
        if not date_column_present:
            return self._page([], page, page_size)
        dated_tracks = [track for track in tracks if track.added_at is not None]
        dated_tracks.sort(key=lambda track: track.added_at, reverse=True)
        return self._page(dated_tracks, page, page_size)

    def count(self) -> LibraryCount:
        tracks, total_rows, _ = self._available_tracks()
        categories = Counter(track.category or "Uncategorized" for track in tracks)
        return LibraryCount(
            total_tracks=total_rows,
            available_tracks=len(tracks),
            categories=dict(sorted(categories.items(), key=lambda item: item[0].casefold())),
        )

    def info(self, track_number: int) -> Track | None:
        if track_number < 1:
            return None
        tracks, _, _ = self._available_tracks()
        if track_number > len(tracks):
            return None
        return tracks[track_number - 1]
