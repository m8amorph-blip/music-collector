"""Locked, validated and recoverable access to the master music CSV."""

from __future__ import annotations

import csv
import os
import shutil
import tempfile
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator, Sequence
from urllib.parse import parse_qs, urlsplit, urlunsplit

class CSVRepositoryError(Exception):
    """Base error for master CSV operations."""


class CSVValidationError(CSVRepositoryError):
    """Raised when CSV headers or rows are invalid."""


class DuplicateRecordError(CSVRepositoryError):
    """Raised when an add operation duplicates an existing song."""


class ConcurrentCSVUpdateError(CSVRepositoryError):
    """Raised when a stale writer attempts to replace a newer cell value."""


EXPECTED_HEADERS = (
    "Category", "Search Keyword", "Song / Performance", "Artist",
    "YouTube Views", "Video URL", "Collection Status",
    "YouTube Result Title", "YouTube Channel", "Download Status", "Audio File",
)
RECORD_ID_HEADER = "Record ID"
_thread_locks: dict[str, threading.RLock] = {}
_thread_locks_guard = threading.Lock()


@dataclass(frozen=True)
class YouTubeInsertResult:
    status: str
    record_id: str | None = None


def _youtube_video_id(url: str) -> str | None:
    try:
        parsed = urlsplit(url.strip())
        host = (parsed.hostname or "").casefold().removeprefix("www.")
        parts = [part for part in parsed.path.split("/") if part]
        if host == "youtu.be" and parts:
            return parts[0]
        if host in {"youtube.com", "m.youtube.com", "music.youtube.com"}:
            if parsed.path.rstrip("/") == "/watch":
                return parse_qs(parsed.query).get("v", [None])[0]
            if len(parts) >= 2 and parts[0] in {"shorts", "embed", "live"}:
                return parts[1]
    except (TypeError, ValueError):
        return None
    return None


def _normalized_video_url(url: str) -> str:
    try:
        parsed = urlsplit(url.strip())
        host = (parsed.hostname or "").casefold().removeprefix("www.")
        if not host:
            return url.strip().casefold().rstrip("/")
        return urlunsplit((parsed.scheme.casefold() or "https", host, parsed.path.rstrip("/"), parsed.query, ""))
    except (TypeError, ValueError):
        return url.strip().casefold().rstrip("/")


def _canonical_song(row: dict[str, str]) -> tuple[str, str, str]:
    return tuple((row.get(key) or "").strip().casefold() for key in (
        "Song / Performance", "Artist", "Category"
    ))  # type: ignore[return-value]


class CSVRepository:
    """A single-file repository; every mutation is locked and atomic."""

    def __init__(self, path: Path, backup_dir: Path | None = None):
        self.path = Path(path).expanduser()
        self.backup_dir = backup_dir or self.path.parent / "csv_backups"
        self.lock_path = self.path.with_name(self.path.name + ".lock")

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        key = str(self.lock_path.resolve())
        with _thread_locks_guard:
            lock = _thread_locks.setdefault(key, threading.RLock())
        with lock:
            with self.lock_path.open("a+b") as handle:
                try:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                except ImportError:  # pragma: no cover - Windows fallback
                    import msvcrt
                    if os.fstat(handle.fileno()).st_size == 0:
                        handle.write(b"0")
                        handle.flush()
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
                try:
                    yield
                finally:
                    try:
                        import fcntl
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                    except ImportError:  # pragma: no cover - Windows fallback
                        import msvcrt
                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)

    def _read_unlocked(self) -> tuple[list[dict[str, str]], list[str]]:
        if not self.path.is_file():
            raise FileNotFoundError(self.path)
        try:
            with self.path.open("r", newline="", encoding="utf-8-sig") as handle:
                reader = csv.DictReader(handle, skipinitialspace=True)
                raw_headers = reader.fieldnames
                if not raw_headers:
                    raise CSVValidationError("CSV is empty or missing a header row.")
                headers = [header.strip() for header in raw_headers]
                if any(not header for header in headers):
                    raise CSVValidationError("CSV contains an empty header.")
                if len(headers) != len(set(headers)):
                    raise CSVValidationError("CSV has duplicate headers after whitespace normalization.")
                rows: list[dict[str, str]] = []
                for line_number, raw in enumerate(reader, start=2):
                    if None in raw:
                        raise CSVValidationError(f"CSV row {line_number} has more cells than headers.")
                    row = {header.strip(): (raw.get(original) or "") for original, header in zip(raw_headers, headers)}
                    if not all(isinstance(value, str) for value in row.values()):
                        raise CSVValidationError(f"CSV row {line_number} contains malformed cells.")
                    rows.append(row)
        except UnicodeDecodeError as exc:
            raise CSVValidationError("CSV must be UTF-8 encoded, optionally with a BOM.") from exc
        missing = [header for header in EXPECTED_HEADERS if header not in headers]
        if missing:
            raise CSVValidationError("CSV is missing required headers: " + ", ".join(missing))
        return rows, headers

    def read(self) -> tuple[list[dict[str, str]], list[str]]:
        with self._locked():
            return self._read_unlocked()

    def find_youtube_record(self, video_id: str) -> dict[str, str] | None:
        """Find the existing catalogue row by its parsed YouTube video ID."""
        target = (video_id or "").strip()
        if not target:
            return None
        rows, _ = self.read()
        matches = [row for row in rows if _youtube_video_id(row.get("Video URL", "")) == target]
        if len(matches) > 1:
            raise CSVValidationError("The master CSV contains multiple rows for this YouTube video ID.")
        return matches[0] if matches else None

    def find_record_by_id(self, record_id: str) -> dict[str, str] | None:
        target = (record_id or "").strip()
        if not target:
            return None
        rows, _ = self.read()
        return next((row for row in rows if row.get(RECORD_ID_HEADER, "").strip() == target), None)

    def find_downloaded_songs(self, query: str) -> list[dict[str, str]]:
        """Find completed catalogue rows matching a title or stable identifier.

        Rows are returned only when their referenced MP3 exists and is nonempty.
        This is a read-only lookup; it never repairs or edits the CSV.
        """
        term = " ".join((query or "").split()).casefold()
        if not term:
            return []
        rows, _ = self.read()
        matches: list[dict[str, str]] = []
        for row in rows:
            if (row.get("Download Status") or "").strip().casefold() != "completed":
                continue
            audio_value = (row.get("Audio File") or "").strip()
            if not audio_value:
                continue
            audio_path = Path(audio_value).expanduser()
            if audio_path.suffix.casefold() != ".mp3" or not audio_path.is_file() or audio_path.stat().st_size <= 0:
                continue
            record_id = (row.get(RECORD_ID_HEADER) or "").strip()
            video_id = _youtube_video_id(row.get("Video URL", "")) or ""
            title = (row.get("Song / Performance") or "").strip()
            result_title = (row.get("YouTube Result Title") or "").strip()
            if (term == record_id.casefold() or term == video_id.casefold()
                    or term in title.casefold() or term in result_title.casefold()):
                matches.append(row)
        return matches

    def duplicate_groups(self) -> list[list[int]]:
        """Return 1-based CSV line numbers grouped by normalized song identity."""
        rows, _ = self.read()
        groups: dict[tuple[str, str, str], list[int]] = {}
        for line_number, row in enumerate(rows, start=2):
            key = _canonical_song(row)
            if all(key):
                groups.setdefault(key, []).append(line_number)
        return [lines for lines in groups.values() if len(lines) > 1]

    def _backup_unlocked(self) -> Path:
        if not self.path.exists():
            raise FileNotFoundError(self.path)
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
        backup = self.backup_dir / f"{self.path.name}.{timestamp}.bak"
        shutil.copy2(self.path, backup)
        # Windows requires a writable descriptor for os.fsync/_commit.
        with backup.open("rb+") as handle:
            os.fsync(handle.fileno())
        return backup

    def mutate(self, operation: Callable[[list[dict[str, str]], list[str]], object]) -> object:
        """Run a read-modify-write transaction under one exclusive file lock."""
        with self._locked():
            rows, headers = self._read_unlocked()
            original_rows = [row.copy() for row in rows]
            original_headers = list(headers)
            result = operation(rows, headers)
            if rows != original_rows or headers != original_headers:
                self._save_unlocked(rows, headers)
            return result

    def add_record(self, record: dict[str, str]) -> str:
        """Add one row, rejecting duplicate song/artist/category identities."""
        def add(rows: list[dict[str, str]], headers: list[str]) -> str:
            candidate = {header: str(record.get(header, "")) for header in headers}
            if RECORD_ID_HEADER in headers and not candidate[RECORD_ID_HEADER]:
                candidate[RECORD_ID_HEADER] = str(uuid.uuid4())
            identity = _canonical_song(candidate)
            if not all(identity):
                raise CSVValidationError("New records require song title, artist, and category.")
            if any(_canonical_song(row) == identity for row in rows):
                raise DuplicateRecordError("A song with this title, artist, and category already exists.")
            rows.append(candidate)
            return candidate.get(RECORD_ID_HEADER, "")
        return str(self.mutate(add))

    def add_youtube_record(
        self,
        record_id: str,
        video_id: str,
        title: str,
        channel: str,
        video_url: str,
    ) -> YouTubeInsertResult:
        """Insert an explicitly approved YouTube result without inventing metadata.

        Only title, result title, channel, URL, and the stable Record ID are
        populated. Existing category, artist, and download metadata stay blank.
        The transaction uses this repository's lock, backup, and atomic writer.
        """
        values = (record_id.strip(), video_id.strip(), title.strip(), channel.strip(), video_url.strip())
        record_id, video_id, title, channel, video_url = values
        if not all(values):
            raise CSVValidationError("Approved YouTube records require a record ID, video ID, title, channel, and URL.")
        if _youtube_video_id(video_url) != video_id:
            raise CSVValidationError("Approved YouTube record URL does not match its video ID.")
        target_url = _normalized_video_url(video_url)

        def insert(rows: list[dict[str, str]], headers: list[str]) -> YouTubeInsertResult:
            if RECORD_ID_HEADER not in headers:
                raise CSVValidationError("The master CSV must have a Record ID column before approval insertion.")
            for row in rows:
                row_id = (row.get(RECORD_ID_HEADER) or "").strip()
                row_url = (row.get("Video URL") or "").strip()
                row_video_id = _youtube_video_id(row_url)
                same_video = row_video_id == video_id or (
                    row_url and _normalized_video_url(row_url) == target_url
                )
                if row_id == record_id:
                    if same_video:
                        return YouTubeInsertResult("already_inserted", record_id)
                    raise CSVValidationError("Generated Record ID already belongs to another CSV row.")
                if same_video:
                    return YouTubeInsertResult("duplicate", row_id or None)

            candidate = {header: "" for header in headers}
            candidate.update(
                {
                    "Song / Performance": title,
                    "YouTube Result Title": title,
                    "YouTube Channel": channel,
                    "Video URL": video_url,
                    RECORD_ID_HEADER: record_id,
                }
            )
            rows.append(candidate)
            return YouTubeInsertResult("inserted", record_id)

        return self.mutate(insert)  # type: ignore[return-value]

    def update_record(self, record_id: str, updates: dict[str, str]) -> bool:
        """Update an existing row; completed-download fields cannot be cleared."""
        def update(rows: list[dict[str, str]], _headers: list[str]) -> bool:
            for row in rows:
                if row.get(RECORD_ID_HEADER) != record_id:
                    continue
                completed = (row.get("Download Status") or "").strip().casefold() == "completed"
                for key, value in updates.items():
                    if key not in row:
                        raise CSVValidationError(f"Unknown CSV field: {key}")
                    if completed and key in {"Download Status", "Audio File"}:
                        continue
                    row[key] = value
                return True
            return False
        return bool(self.mutate(update))

    def update_download_result(self, record_id: str, status: str, audio_file: str | None = None) -> str:
        """Update only one record's download fields without replacing completed data."""
        if status not in {"Pending", "Completed", "Failed"}:
            raise CSVValidationError("Unsupported download status.")

        def update(rows: list[dict[str, str]], headers: list[str]) -> str:
            if "Download Status" not in headers or "Audio File" not in headers:
                raise CSVValidationError("The master CSV is missing download columns.")
            for row in rows:
                if (row.get(RECORD_ID_HEADER) or "").strip() != record_id:
                    continue
                existing_status = (row.get("Download Status") or "").strip().casefold()
                existing_audio = (row.get("Audio File") or "").strip()
                if existing_status == "completed":
                    return "completed" if (not audio_file or existing_audio == audio_file) else "conflict"
                if existing_audio and audio_file and existing_audio != audio_file:
                    return "conflict"
                row["Download Status"] = status
                if audio_file is not None:
                    row["Audio File"] = audio_file
                return "updated"
            return "not_found"

        return str(self.mutate(update))

    def merge_snapshot(
        self,
        original_rows: Sequence[dict[str, str]],
        desired_rows: Sequence[dict[str, str]],
        headers: Sequence[str],
    ) -> tuple[list[dict[str, str]], list[str]]:
        """Merge only changed cells, preserving concurrent edits from other clients."""
        with self._locked():
            current_rows, current_headers = self._read_unlocked()
            original_current = [row.copy() for row in current_rows]
            if RECORD_ID_HEADER not in current_headers:
                raise CSVValidationError("Stable Record ID migration is required before merging writes.")
            original_by_id = {row[RECORD_ID_HEADER]: row for row in original_rows}
            current_by_id = {row[RECORD_ID_HEADER]: row for row in current_rows}
            desired_ids: set[str] = set()

            for desired in desired_rows:
                record_id = (desired.get(RECORD_ID_HEADER) or "").strip()
                if not record_id:
                    record_id = str(uuid.uuid4())
                    desired[RECORD_ID_HEADER] = record_id
                desired_ids.add(record_id)
                original = original_by_id.get(record_id)
                current = current_by_id.get(record_id)
                if original is None:
                    if current is None:
                        current = {header: desired.get(header, "") for header in current_headers}
                        current_rows.append(current)
                        current_by_id[record_id] = current
                    continue
                if current is None:
                    raise ConcurrentCSVUpdateError(f"Record {record_id} was removed by another writer.")

                was_completed = (current.get("Download Status") or "").strip().casefold() == "completed"
                for header in headers:
                    if header not in current_headers:
                        raise CSVValidationError(f"Unknown CSV field: {header}")
                    before = original.get(header, "")
                    wanted = desired.get(header, "")
                    if wanted == before:
                        continue
                    if was_completed and header in {"Download Status", "Audio File"}:
                        continue
                    present = current.get(header, "")
                    if present != before and present != wanted:
                        raise ConcurrentCSVUpdateError(
                            f"Concurrent edit detected for record {record_id}, field {header}."
                        )
                    current[header] = wanted

            # Rows newly created after this client's snapshot are retained untouched.
            if current_rows != original_current:
                self._save_unlocked(current_rows, current_headers)
            return current_rows, current_headers

    def write_all(self, rows: Sequence[dict[str, str]], headers: Sequence[str]) -> None:
        """Safely write a complete CSV snapshot (used for explicit export paths)."""
        with self._locked():
            self._save_unlocked(rows, headers, backup_first=self.path.exists())

    def ensure_record_ids(self) -> tuple[int, Path | None]:
        """Add stable UUIDs, backing up first; existing IDs are retained."""
        with self._locked():
            rows, headers = self._read_unlocked()
            changed = False
            if RECORD_ID_HEADER not in headers:
                headers.append(RECORD_ID_HEADER)
                for row in rows:
                    row[RECORD_ID_HEADER] = ""
                changed = True
            seen: set[str] = set()
            generated = 0
            for row in rows:
                record_id = (row.get(RECORD_ID_HEADER) or "").strip()
                if record_id and record_id not in seen:
                    seen.add(record_id)
                    continue
                if record_id in seen:
                    raise CSVValidationError("CSV contains duplicate Record ID values.")
                row[RECORD_ID_HEADER] = str(uuid.uuid4())
                seen.add(row[RECORD_ID_HEADER])
                changed = True
                generated += 1
            if changed:
                backup = self._backup_unlocked()
                self._save_unlocked(rows, headers, backup_first=False)
                return generated, backup
            return 0, None

    def _save_unlocked(self, rows: Sequence[dict[str, str]], headers: Sequence[str], backup_first: bool = True) -> None:  # type: ignore[no-redef]
        if not headers or len(headers) != len(set(headers)):
            raise CSVValidationError("Cannot save CSV with empty or duplicate headers.")
        missing = [header for header in EXPECTED_HEADERS if header not in headers]
        if missing:
            raise CSVValidationError("CSV is missing required headers: " + ", ".join(missing))
        for index, row in enumerate(rows, start=2):
            if set(row) - set(headers):
                raise CSVValidationError(f"CSV row {index} contains fields absent from the header.")
            if not all(isinstance(value, str) for value in row.values()):
                raise CSVValidationError(f"CSV row {index} contains non-text values.")
        if backup_first:
            self._backup_unlocked()
        fd, temp_name = tempfile.mkstemp(prefix=f".{self.path.name}.", suffix=".tmp", dir=self.path.parent)
        temp_path = Path(temp_name)
        try:
            with os.fdopen(fd, "w", newline="", encoding="utf-8-sig") as handle:
                writer = csv.DictWriter(handle, fieldnames=list(headers), extrasaction="raise")
                writer.writeheader()
                writer.writerows(rows)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, self.path)
            # os.open(directory) is not supported by the Windows CRT. Keep
            # directory-entry fsync on POSIX, where Python exposes directory fds.
            if os.name != "nt":
                directory_fd = os.open(self.path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
        finally:
            temp_path.unlink(missing_ok=True)
