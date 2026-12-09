"""Sequential background worker for explicitly approved YouTube records."""

from __future__ import annotations

import asyncio
import html
import logging
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app import AppError, run as run_download
from config.settings import DEFAULT_BITRATE_KBPS
from database.state import StateDatabase
from downloader.audio import AudioConversionError, AudioTaggingError, tag_mp3
from downloader.youtube import DownloadFailedError, VideoUnavailableError, get_video_info
from services.configuration import Settings
from services.csv_repository import CSVRepository, CSVRepositoryError
from utils.filesystem import sanitize_filename
from utils.validator import is_valid_youtube_url
from services.csv_repository import _youtube_video_id
from services.telegram_playlist_router import TelegramPlaylistRouter

logger = logging.getLogger(__name__)


class DownloadWorker:
    """Poll SQLite one job at a time and run the existing synchronous pipeline."""

    def __init__(
        self,
        settings: Settings,
        database: StateDatabase,
        repository: CSVRepository,
        *,
        poll_interval: float = 5.0,
        retry_base_seconds: int = 30,
        max_attempts: int = 3,
        worker_id: str | None = None,
        playlist_router: TelegramPlaylistRouter | None = None,
    ) -> None:
        self.settings = settings
        self.database = database
        self.repository = repository
        self.poll_interval = poll_interval
        self.retry_base_seconds = retry_base_seconds
        self.max_attempts = max_attempts
        self.worker_id = worker_id or str(uuid.uuid4())
        self.playlist_router = playlist_router or TelegramPlaylistRouter(database, repository)
        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._bot: Any = None
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="approved-download")

    async def start(self, bot: Any) -> None:
        if self._task is not None and not self._task.done():
            return
        self._bot = bot
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self.run(), name="approved-download-worker")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            await self._task
            self._task = None
        self._executor.shutdown(wait=False, cancel_futures=True)

    async def run(self) -> None:
        while not self._stop_event.is_set():
            try:
                processed = await self.process_one()
                if self._bot is not None:
                    await self.playlist_router.process_pending(self._bot)
                await self._deliver_notifications()
            except Exception as exc:
                logger.error("Download worker iteration failed (%s)", type(exc).__name__)
                processed = False
            if not processed:
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=self.poll_interval)
                except asyncio.TimeoutError:
                    pass

    async def process_one(self) -> bool:
        job = self.database.claim_download_job(
            self.worker_id, lease_seconds=180, max_attempts=self.max_attempts
        )
        if job is None:
            return False
        # Poll a single bounded executor future instead of awaiting executor
        # callbacks; this keeps Telegram's loop responsive throughout downloads.
        future: Future[None] = self._executor.submit(self._process_claimed, job)
        last_renewal = time.monotonic()
        while not future.done():
            await asyncio.sleep(1)
            if time.monotonic() - last_renewal >= 45:
                if not self.database.renew_download_lease(job["job_id"], self.worker_id, 180):
                    logger.error("Download worker lost its job lease")
                    last_renewal = time.monotonic()
                    continue
                last_renewal = time.monotonic()
        if future.done():
            future.result()
        if self._bot is not None:
            try:
                await self.playlist_router.process_pending(self._bot)
            except Exception as exc:
                logger.error("Playlist router handoff failed (%s)", type(exc).__name__)
        await self._deliver_notifications()
        return True

    def _find_csv_record(self, record_id: str) -> dict[str, str] | None:
        rows, _ = self.repository.read()
        return next((row for row in rows if row.get("Record ID", "").strip() == record_id), None)

    @staticmethod
    def _exception_category(error: BaseException) -> tuple[str, bool]:
        current: BaseException | None = error
        seen: set[int] = set()
        while current is not None and id(current) not in seen:
            seen.add(id(current))
            if isinstance(current, VideoUnavailableError):
                return "VIDEO_UNAVAILABLE", False
            if isinstance(current, DownloadFailedError):
                message = str(current).casefold()
                permanent_access_markers = (
                    "http error 403", "403 forbidden", "forbidden", "not authorized",
                    "members-only", "sign in to confirm", "age-restricted", "unsupported url",
                )
                if any(marker in message for marker in permanent_access_markers):
                    return "VIDEO_ACCESS_DENIED", False
                return "NETWORK_OR_DOWNLOAD", True
            if isinstance(current, (AudioConversionError, AudioTaggingError)):
                return "AUDIO_PROCESSING", False
            if isinstance(current, (PermissionError, FileNotFoundError)):
                return "FILESYSTEM_CONFIGURATION", False
            current = current.__cause__
        if isinstance(error, CSVRepositoryError):
            return "CSV_UPDATE", True
        if isinstance(error, OSError):
            return "FILESYSTEM", True
        if isinstance(error, (ValueError, TypeError)):
            return "INVALID_APPROVED_RECORD", False
        return "WORKER_ERROR", True

    def _job_error(self, job: dict[str, Any], category: str, retryable: bool) -> None:
        attempt = int(job["attempt_count"])
        if retryable and attempt < self.max_attempts:
            delay = self.retry_base_seconds * (2 ** max(0, attempt - 1))
            next_retry = (datetime.now(timezone.utc) + timedelta(seconds=delay)).isoformat(timespec="seconds")
            self.database.transition_download_job(
                job["job_id"], self.worker_id, "queued",
                error_category=category, next_retry_at=next_retry,
            )
            logger.warning("Approved download attempt failed (%s); retry scheduled", category)
            return

        try:
            record_id = job["music_record_id"]
            self.repository.update_download_result(record_id, "Failed")
        except Exception as csv_error:
            logger.error("Could not update failed download record (%s)", type(csv_error).__name__)
            category = "CSV_UPDATE"
        self.database.transition_download_job(
            job["job_id"], self.worker_id, "failed", error_category=category
        )
        logger.error("Approved download permanently failed (%s)", category)

    def _recover_published_file(self, job: dict[str, Any], row: dict[str, str], output: Path) -> None:
        if not output.is_file() or output.stat().st_size <= 0:
            raise FileNotFoundError("Persisted output file is missing or empty.")
        metadata = {
            "title": row.get("Song / Performance") or row.get("YouTube Result Title") or "",
            "artist": row.get("YouTube Channel") or row.get("Artist") or "",
        }
        tag_mp3(output, metadata)
        result = self.repository.update_download_result(
            job["music_record_id"], "Completed", str(output)
        )
        if result not in {"updated", "completed"}:
            raise CSVRepositoryError("Could not safely update the approved CSV record.")
        if not self.database.transition_download_job(job["job_id"], self.worker_id, "completed"):
            raise RuntimeError("Download job lease was lost before completion.")
        logger.info("Approved download completed after publication recovery")

    def _process_claimed(self, job: dict[str, Any]) -> None:
        try:
            if int(job.get("attempt_count") or 0) > self.max_attempts:
                self._job_error(job, "INTERRUPTED_MAX_ATTEMPTS", False)
                return
            video_url = str(job.get("video_url") or "")
            video_id = str(job.get("video_id") or "")
            if not is_valid_youtube_url(video_url) or _youtube_video_id(video_url) != video_id:
                raise ValueError("Approved YouTube URL does not match the queued video.")
            row = self._find_csv_record(str(job["music_record_id"]))
            if (row is None
                    or row.get("Video URL", "").strip() != video_url
                    or _youtube_video_id(row.get("Video URL", "")) != video_id):
                raise ValueError("Approved CSV record does not match the queued video.")

            current_status = (row.get("Download Status") or "").strip().casefold()
            current_audio = (row.get("Audio File") or "").strip()
            if current_status == "completed":
                if current_audio and Path(current_audio).is_file():
                    if not self.database.transition_download_job(job["job_id"], self.worker_id, "completed"):
                        raise RuntimeError("Download job lease was lost before completion.")
                    return
                raise CSVRepositoryError("Completed CSV row points to an unavailable audio file.")
            if current_audio and current_audio != job.get("output_path"):
                raise CSVRepositoryError("CSV record already references a different audio file.")

            output_value = job.get("output_path")
            info = None
            if output_value:
                output = Path(output_value)
                if output.parent.resolve() != self.settings.music_storage_path.resolve():
                    raise ValueError("Queued output location is outside configured music storage.")
                if output.exists():
                    self._recover_published_file(job, row, output)
                    return
            info = get_video_info(video_url)
            if info.video_id != video_id:
                raise ValueError("Downloaded video metadata does not match the approved result.")
            if not output_value:
                self.settings.music_storage_path.mkdir(parents=True, exist_ok=True)
                proposed = self.settings.music_storage_path / f"{sanitize_filename(info.title)}.mp3"
                output_value = self.database.assign_download_output_path(
                    job["job_id"], self.worker_id, str(proposed)
                )
                if not output_value:
                    raise RuntimeError("Could not reserve a download output path.")
                output = Path(output_value)

            metadata = {
                "title": row.get("Song / Performance") or row.get("YouTube Result Title") or "",
                "artist": row.get("YouTube Channel") or row.get("Artist") or "",
            }
            published = run_download(
                video_url,
                bitrate_kbps=DEFAULT_BITRATE_KBPS,
                output_dir=self.settings.music_storage_path,
                metadata=metadata,
                output_path=output,
                video_info=info,
            )
            if published != output or not published.is_file() or published.stat().st_size <= 0:
                raise OSError("Downloader did not safely publish the expected MP3 file.")
            result = self.repository.update_download_result(
                job["music_record_id"], "Completed", str(published)
            )
            if result not in {"updated", "completed"}:
                raise CSVRepositoryError("Could not safely update the approved CSV record.")
            if not self.database.transition_download_job(job["job_id"], self.worker_id, "completed"):
                raise RuntimeError("Download job lease was lost before completion.")
            logger.info("Approved download completed")
        except Exception as exc:
            category, retryable = self._exception_category(exc)
            logger.error("Approved download attempt stopped (%s)", category)
            try:
                self._job_error(job, category, retryable)
            except Exception as state_error:
                logger.error("Could not save download failure state (%s)", type(state_error).__name__)

    async def _deliver_notifications(self) -> None:
        if self._bot is None:
            return
        for job in self.database.pending_download_notifications():
            try:
                record = self._find_csv_record(job["music_record_id"])
            except Exception as exc:
                logger.warning("Could not read song title for notification (%s)", type(exc).__name__)
                record = None
            title = (record or {}).get("Song / Performance") or (record or {}).get("YouTube Result Title") or "Song"
            safe_title = html.escape(" ".join(title.split())[:120], quote=True)
            if job["status"] == "completed":
                text = f'<b>{safe_title}</b> finished downloading and was added to your library.'
            else:
                category = str(job.get("last_error_category") or "WORKER_ERROR")
                explanation = {
                    "VIDEO_UNAVAILABLE": "The video is unavailable. Choose another result.",
                    "VIDEO_ACCESS_DENIED": "The video cannot be accessed. Choose another result or verify that you are authorized to use it.",
                    "AUDIO_PROCESSING": "Audio conversion or metadata processing failed. Check the worker setup and retry later.",
                    "FILESYSTEM_CONFIGURATION": "The music storage folder is not writable or configured correctly.",
                    "CSV_UPDATE": "The collection could not be updated safely. Check the CSV and try again.",
                    "CSV_CONFLICT": "The collection record already has a different audio reference.",
                    "INVALID_APPROVED_RECORD": "The approved record failed validation. Please contact the administrator.",
                    "INTERRUPTED_MAX_ATTEMPTS": "The worker stopped repeatedly before finishing. Check the worker and retry later.",
                }.get(category, "The download failed after several attempts. Check your connection and try again later.")
                text = f'<b>{safe_title}</b> could not be downloaded. {html.escape(explanation)}'
            try:
                await self._bot.send_message(chat_id=int(job["requesting_user_id"]), text=text, parse_mode="HTML")
            except Exception as exc:
                logger.warning("Download notification could not be delivered (%s)", type(exc).__name__)
                try:
                    self.database.mark_download_notification(job["job_id"], False)
                except Exception as state_error:
                    logger.error("Could not save notification state (%s)", type(state_error).__name__)
            else:
                try:
                    self.database.mark_download_notification(job["job_id"], True)
                except Exception as exc:
                    logger.error("Could not save notification state (%s)", type(exc).__name__)
