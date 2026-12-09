"""
YouTube video metadata retrieval and downloading via yt-dlp.
"""

from dataclasses import dataclass
from pathlib import Path
import shutil
from typing import Any, Callable
from uuid import uuid4

import yt_dlp

from config.settings import DOWNLOAD_TIMEOUT_SECONDS, TEMP_DIR, YT_DLP_AUDIO_FORMAT
from utils.logger import get_logger

logger = get_logger(__name__)

ProgressCallback = Callable[[dict[str, Any]], None]


def _remove_failed_attempt(attempt_dir: Path) -> None:
    try:
        shutil.rmtree(attempt_dir)
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.warning("Could not clean failed download attempt %s: %s", attempt_dir.name, exc)


class VideoUnavailableError(Exception):
    """Raised when a video is private, deleted, region-locked, or otherwise
    unavailable."""


class DownloadFailedError(Exception):
    """Raised when a download fails for network or unexpected reasons."""


@dataclass(frozen=True)
class VideoInfo:
    """Lightweight container for the metadata we care about.

    Attributes:
        title: The video's title.
        duration_seconds: Length of the video in seconds.
        uploader: The channel/uploader name.
        video_id: The YouTube video ID.
    """

    title: str
    duration_seconds: int
    uploader: str
    video_id: str
    thumbnail_url: str = ""


def _base_ydl_opts() -> dict[str, Any]:
    """Return the yt-dlp options shared by info-fetching and downloading."""
    return {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": DOWNLOAD_TIMEOUT_SECONDS,
    }


def _translate_download_error(exc: yt_dlp.utils.DownloadError) -> Exception:
    """Map a yt-dlp DownloadError to a domain-specific exception.

    Args:
        exc: The original exception raised by yt-dlp.

    Returns:
        A `VideoUnavailableError` for known unavailability reasons, or a
        `DownloadFailedError` for anything else (e.g. network issues).
    """
    message = str(exc).lower()
    unavailable_markers = (
        "private video",
        "video unavailable",
        "has been removed",
        "account associated",
        "not available in your country",
        "sign in to confirm your age",
        "members-only",
        "this live event",
    )
    if any(marker in message for marker in unavailable_markers):
        return VideoUnavailableError(
            "This video is unavailable (private, deleted, age-restricted, "
            "or region-locked)."
        )
    return DownloadFailedError(f"Download failed: {exc}")


def get_video_info(url: str) -> VideoInfo:
    """Fetch video metadata without downloading any media.

    Args:
        url: A validated YouTube video URL.

    Returns:
        A `VideoInfo` with title, duration, uploader, and video ID.

    Raises:
        VideoUnavailableError: If the video is private, deleted, or
            otherwise inaccessible.
        DownloadFailedError: If metadata could not be retrieved for any
            other reason (e.g. network failure).
    """
    opts = _base_ydl_opts()
    logger.info("Fetching video metadata for: %s", url)
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except yt_dlp.utils.DownloadError as exc:
        raise _translate_download_error(exc) from exc
    except Exception as exc:  # noqa: BLE001 - surface as a domain error
        raise DownloadFailedError(f"Could not retrieve video info: {exc}") from exc

    if info is None:
        raise VideoUnavailableError("No metadata was returned for this video.")

    video_info = VideoInfo(
        title=info.get("title", "Unknown title"),
        duration_seconds=int(info.get("duration") or 0),
        uploader=info.get("uploader", "Unknown uploader"),
        video_id=info.get("id", ""),
        thumbnail_url=info.get("thumbnail", "") or "",
    )
    logger.info(
        "Metadata retrieved: title=%r uploader=%r duration=%ss",
        video_info.title,
        video_info.uploader,
        video_info.duration_seconds,
    )
    return video_info


def download_audio_source(
    url: str,
    progress_callback: ProgressCallback | None = None,
) -> Path:
    """Download the best available audio stream for a YouTube video.

    The raw stream is saved to the temporary directory; a separate
    conversion step (see `downloader.audio`) turns it into an MP3.

    Args:
        url: A validated YouTube video URL.
        progress_callback: Optional callable invoked with yt-dlp's
            progress-hook dictionaries (keys like `status`, `_percent_str`).

    Returns:
        Path to the downloaded temporary media file.

    Raises:
        VideoUnavailableError: If the video is private, deleted, or
            otherwise inaccessible.
        DownloadFailedError: If the download fails for network or other
            unexpected reasons.
    """
    TEMP_DIR.mkdir(parents=True, exist_ok=True)
    # Isolate this attempt so a failed yt-dlp run can only clean its own files.
    attempt_dir = TEMP_DIR / f"download-{uuid4().hex}"
    attempt_dir.mkdir()
    output_template = str(attempt_dir / "%(id)s.%(ext)s")

    hooks = [progress_callback] if progress_callback else []

    opts = {
        **_base_ydl_opts(),
        "format": YT_DLP_AUDIO_FORMAT,
        "outtmpl": output_template,
        "progress_hooks": hooks,
    }

    logger.info("Starting download for: %s", url)
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
            downloaded_path = Path(ydl.prepare_filename(info))
    except yt_dlp.utils.DownloadError as exc:
        _remove_failed_attempt(attempt_dir)
        raise _translate_download_error(exc) from exc
    except Exception as exc:  # noqa: BLE001 - surface as a domain error
        _remove_failed_attempt(attempt_dir)
        raise DownloadFailedError(f"Unexpected download failure: {exc}") from exc

    if not downloaded_path.exists():
        _remove_failed_attempt(attempt_dir)
        raise DownloadFailedError(
            f"Download reported success but file not found: {downloaded_path}"
        )

    logger.info("Download completed: %s", downloaded_path)
    return downloaded_path


def cleanup_download_source(path: Path) -> None:
    """Remove one returned source file and its empty per-attempt directory."""
    try:
        path.unlink(missing_ok=True)
        if path.parent.parent == TEMP_DIR and path.parent.name.startswith("download-"):
            path.parent.rmdir()
    except OSError as exc:
        logger.warning("Failed to remove temporary download %s: %s", path, exc)
