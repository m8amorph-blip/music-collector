"""
Filesystem helper utilities.

Covers directory bootstrap, FFmpeg availability checks, disk space
verification, and safe/unique file naming.
"""

import re
import shutil
from pathlib import Path

from config.settings import DOWNLOADS_DIR, LOGS_DIR, MIN_FREE_DISK_SPACE_BYTES, TEMP_DIR
from utils.logger import get_logger

logger = get_logger(__name__)

# Characters that are unsafe across common filesystems.
_INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def ensure_app_directories() -> None:
    """Create the application's required directories if they don't exist.

    Ensures `downloads/`, `downloads/.tmp/`, and `logs/` are present.
    """
    for directory in (DOWNLOADS_DIR, TEMP_DIR, LOGS_DIR):
        directory.mkdir(parents=True, exist_ok=True)
        logger.debug("Ensured directory exists: %s", directory)


def is_ffmpeg_available() -> bool:
    """Check whether FFmpeg is installed and available on the system PATH.

    Returns:
        True if the `ffmpeg` executable can be located, False otherwise.
    """
    available = shutil.which("ffmpeg") is not None
    if available:
        logger.debug("FFmpeg detected on PATH.")
    else:
        logger.error("FFmpeg was not found on the system PATH.")
    return available


def has_sufficient_disk_space(
    directory: Path, required_bytes: int = MIN_FREE_DISK_SPACE_BYTES
) -> bool:
    """Check whether a directory's filesystem has enough free space.

    Args:
        directory: Directory whose filesystem should be checked.
        required_bytes: Minimum number of free bytes required.

    Returns:
        True if enough free space is available, False otherwise.
    """
    directory.mkdir(parents=True, exist_ok=True)
    usage = shutil.disk_usage(directory)
    sufficient = usage.free >= required_bytes
    if not sufficient:
        logger.error(
            "Insufficient disk space in %s: %.2f MB free, %.2f MB required.",
            directory,
            usage.free / (1024 * 1024),
            required_bytes / (1024 * 1024),
        )
    return sufficient


def sanitize_filename(name: str, max_length: int = 150) -> str:
    """Strip characters that are unsafe for filenames and trim length.

    Args:
        name: The raw, untrusted filename (e.g. a video title).
        max_length: Maximum number of characters to keep.

    Returns:
        A filesystem-safe filename fragment.
    """
    cleaned = _INVALID_FILENAME_CHARS.sub("", name).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    cleaned = cleaned.rstrip(". ")
    if not cleaned:
        cleaned = "audio_download"
    return cleaned[:max_length]


def get_unique_path(directory: Path, filename: str) -> Path:
    """Return a path that doesn't collide with an existing file.

    If `directory/filename` already exists, appends " (1)", " (2)", etc.
    before the file extension until a free path is found.

    Args:
        directory: Target directory.
        filename: Desired filename, including extension.

    Returns:
        A `Path` guaranteed not to already exist at call time.
    """
    candidate = directory / filename
    if not candidate.exists():
        return candidate

    stem = candidate.stem
    suffix = candidate.suffix
    counter = 1
    while True:
        candidate = directory / f"{stem} ({counter}){suffix}"
        if not candidate.exists():
            logger.debug("Resolved unique filename: %s", candidate.name)
            return candidate
        counter += 1


def remove_file_if_exists(path: Path) -> None:
    """Delete a file if it exists, logging failures without raising.

    Used for best-effort temporary file cleanup after success or failure.

    Args:
        path: File path to remove.
    """
    try:
        if path.exists():
            path.unlink()
            logger.debug("Removed temporary file: %s", path)
    except OSError as exc:
        logger.warning("Failed to remove temporary file %s: %s", path, exc)
