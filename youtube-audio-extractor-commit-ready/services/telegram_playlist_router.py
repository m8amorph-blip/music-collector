"""Route completed local MP3 files into configured Telegram forum topics."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from database.state import StateDatabase

logger = logging.getLogger(__name__)


def classify_playlist(row: dict[str, str], mappings: list[dict[str, Any]],
                      explicit_playlist: str | None = None) -> str:
    """Use explicit routing, then catalogue metadata, then conservative cues."""
    known = {item["normalized_playlist_name"] for item in mappings}
    explicit = StateDatabase.normalize_playlist_name(explicit_playlist or "")
    if explicit and explicit in known:
        return explicit
    category = StateDatabase.normalize_playlist_name(row.get("Category", ""))
    if category and category in known:
        return category

    # Structured metadata, where available, is more useful than title guesses.
    for key in ("Genre", "Style", "Music Genre"):
        metadata = StateDatabase.normalize_playlist_name(row.get(key, ""))
        if metadata and metadata in known:
            return metadata

    title_album = " ".join((row.get(key, "") or "") for key in
                           ("Song / Performance", "YouTube Result Title", "Album")).casefold()
    artist = (row.get("Artist", "") or "").casefold()
    cues = {
        "anime": r"\b(anime|anisong)\b",
        "classical": r"\b(classical|symphony|symphonic|concerto|sonata|orchestra|nocturne|etude)\b",
        "electronic": r"\b(electronic|edm|techno|trance|house)\b",
        "rock": r"\b(rock|metal|punk|grunge|hard rock|alternative rock)\b",
        "pop": r"\b(pop|k-pop|j-pop|pop music)\b",
        "jazz": r"\b(jazz|bebop|swing)\b",
        "folk": r"\b(folk|bluegrass|traditional)\b",
        "country": r"\b(country|bluegrass)\b",
        "hip hop": r"\b(hip[- ]hop|rap)\b",
        "blues": r"\b(blues)\b",
        "reggae": r"\b(reggae|ska|dancehall)\b",
    }
    title_matches = {name for name, pattern in cues.items()
                     if name in known and re.search(pattern, title_album)}
    artist_matches = {name for name, pattern in cues.items()
                      if name in known and re.search(pattern, artist)}
    # Artist tags corroborate a title/album cue, but never establish a genre
    # alone. A conflicting artist cue makes an otherwise weak guess uncertain.
    if len(title_matches) == 1:
        selected = next(iter(title_matches))
        if artist_matches and artist_matches != {selected}:
            return "inbox"
        return selected
    return "inbox"


class TelegramPlaylistRouter:
    def __init__(self, database: StateDatabase, repository: Any,
                 admin_ids: tuple[int, ...] = ()) -> None:
        self.database = database
        self.repository = repository
        self.admin_ids = admin_ids

    async def process_pending(self, bot: Any) -> None:
        for job in self.database.completed_jobs_without_upload():
            rows, _ = self.repository.read()
            row = next((item for item in rows if item.get("Record ID", "").strip()
                        == job["music_record_id"]), {})
            explicit = self.database.explicit_playlist_for_record(job["music_record_id"])
            playlist = classify_playlist(row, self.database.list_playlist_mappings(), explicit)
            self.database.prepare_telegram_upload(job["job_id"], playlist)
        for job in self.database.unnotified_uncertain_uploads():
            await self._notify_admins(
                bot,
                f"Telegram upload outcome is uncertain for job {job['job_id']}. Use /playlistuploads, "
                "then resolve it as sent or retry.",
            )
            self.database.mark_upload_admin_notified(job["job_id"], "uncertain")
        for job in self.database.pending_telegram_uploads():
            try:
                await self.upload_job(bot, job)
            except Exception as exc:
                # Upload service failures never change the completed download.
                logger.error("Playlist upload processing failed (%s)", type(exc).__name__)

    async def upload_job(self, bot: Any, job: dict[str, Any]) -> str:
        rows, _ = self.repository.read()
        row = next((item for item in rows if item.get("Record ID", "").strip()
                    == job["music_record_id"]), None)
        if row is None:
            return "missing_record"
        mappings = self.database.list_playlist_mappings()
        explicit = self.database.explicit_playlist_for_record(job["music_record_id"])
        playlist = classify_playlist(row, mappings, explicit)
        mapping = self.database.get_playlist_mapping(playlist)
        if mapping is None and playlist != "inbox":
            playlist = "inbox"
            mapping = self.database.get_playlist_mapping(playlist)
        upload = self.database.prepare_telegram_upload(job["job_id"], playlist)
        if upload is None:
            return "not_completed"
        if upload["upload_status"] == "uploaded":
            return "uploaded"
        if upload["upload_status"] in {"uncertain", "uploading"}:
            return "uncertain"
        if mapping is None:
            self.database.update_telegram_upload(job["job_id"], "no_mapping", playlist_name=playlist,
                                                error="No destination playlist mapping is configured.")
            if not upload.get("admin_no_mapping_notified"):
                self.database.mark_upload_admin_notified(job["job_id"], "no_mapping")
                await self._notify_admins(
                    bot, "A completed song has no configured destination. Configure its playlist or /setplaylist inbox in a Forum Topic."
                )
            return "no_mapping"
        path = Path(job.get("output_path") or row.get("Audio File", ""))
        if path.suffix.casefold() != ".mp3" or not path.is_file() or not path.stat().st_size:
            return self._fail(job, playlist, mapping, "The completed MP3 file is unavailable.")
        try:
            self.database.update_telegram_upload(job["job_id"], "uploading", playlist_name=playlist,
                chat_id=mapping["chat_id"], thread_id=mapping["message_thread_id"])
            with path.open("rb") as audio:
                result = await bot.send_audio(
                    chat_id=mapping["chat_id"], message_thread_id=mapping["message_thread_id"],
                    audio=audio, title=(row.get("Song / Performance") or row.get("YouTube Result Title") or "")[:64],
                    performer=(row.get("Artist") or row.get("YouTube Channel") or "")[:64],
                    filename=path.name,
                )
            self.database.update_telegram_upload(job["job_id"], "uploaded", playlist_name=playlist,
                chat_id=mapping["chat_id"], thread_id=mapping["message_thread_id"],
                message_id=getattr(result, "message_id", None))
            return "uploaded"
        except Exception as exc:
            retry_after = getattr(exc, "retry_after", None)
            result_status = self._fail(job, playlist, mapping, self._safe_error(exc), retry_after)
            current = self.database.prepare_telegram_upload(job["job_id"], playlist) or {}
            if int(current.get("attempt_count", 0)) >= 3 and not current.get("admin_failure_notified"):
                self.database.mark_upload_admin_notified(job["job_id"], "failure")
                await self._notify_admins(
                    bot, f"Telegram audio upload has failed repeatedly for job {job['job_id']}. "
                    "Use /playlistuploads to inspect it."
                )
            return result_status

    async def upload_existing_record(
        self, bot: Any, row: dict[str, str], playlist_name: str
    ) -> str:
        """Upload an existing MP3 to one explicit mapped destination, without a job."""
        mapping = self.database.get_playlist_mapping(playlist_name)
        if mapping is None:
            return "no_mapping"
        path = Path((row.get("Audio File") or "").strip()).expanduser()
        if (path.suffix.casefold() != ".mp3" or not path.is_file()
                or path.stat().st_size <= 0):
            return "missing_file"
        record_id = (row.get("Record ID") or "").strip()
        if not record_id:
            return "missing_record_id"

        outcome, upload = self.database.claim_manual_telegram_upload(record_id, mapping["playlist_name"], mapping)
        if outcome != "claimed":
            return outcome
        try:
            with path.open("rb") as audio:
                result = await bot.send_audio(
                    chat_id=mapping["chat_id"],
                    message_thread_id=mapping["message_thread_id"],
                    audio=audio,
                    title=(row.get("Song / Performance") or row.get("YouTube Result Title") or "")[:64],
                    performer=(row.get("Artist") or row.get("YouTube Channel") or "")[:64],
                    filename=path.name,
                )
            self.database.update_manual_telegram_upload(
                upload["upload_id"], "uploaded", message_id=getattr(result, "message_id", None)
            )
            return "uploaded"
        except Exception as exc:
            delay = getattr(exc, "retry_after", None)
            seconds = max(1, int(delay)) if delay is not None else 30
            retry_at = (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(timespec="seconds")
            safe_error = self._safe_error(exc)
            self.database.update_manual_telegram_upload(
                upload["upload_id"], "failed", error=safe_error[:120], retry_at=retry_at
            )
            logger.warning("Manual playlist upload failed (%s); retry is available", safe_error[:60])
            return "failed"

    @staticmethod
    def _safe_error(exc: Exception) -> str:
        """Persist a short classified error without storing API URLs or paths."""
        message = str(exc).casefold()
        markers = (
            (("forbidden", "not enough rights", "permission"), "access_denied"),
            (("chat not found",), "chat_not_found"),
            (("thread", "topic"), "topic_error"),
            (("too many requests", "retry after", "rate limit"), "rate_limited"),
            (("timed out", "timeout", "network", "connection"), "network_error"),
            (("file is too big", "file too large"), "file_too_large"),
        )
        for needles, code in markers:
            if any(needle in message for needle in needles):
                return f"{type(exc).__name__}:{code}"
        return type(exc).__name__[:80]

    def _fail(self, job: dict[str, Any], playlist: str, mapping: dict[str, Any] | None,
              error: str, retry_after: Any = None) -> str:
        prior = self.database.prepare_telegram_upload(job["job_id"], playlist) or {}
        attempts = max(1, int(prior.get("attempt_count", 0)))
        delay = max(1, int(retry_after)) if retry_after is not None else min(3600, 30 * (2 ** min(attempts, 7)))
        retry_at = (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat(timespec="seconds")
        self.database.update_telegram_upload(job["job_id"], "failed", playlist_name=playlist,
            chat_id=mapping["chat_id"] if mapping else None,
            thread_id=mapping["message_thread_id"] if mapping else None, error=error[:120], retry_at=retry_at)
        logger.warning("Playlist upload failed (%s); retry scheduled", error[:60])
        return "failed"

    async def _notify_admins(self, bot: Any, text: str) -> None:
        for admin_id in self.admin_ids:
            try:
                await bot.send_message(chat_id=admin_id, text=text)
            except Exception as exc:
                logger.warning("Playlist routing notification failed (%s)", type(exc).__name__)
