#!/usr/bin/env python3
"""
YouTube Audio Extractor
========================

Downloads a YouTube video's audio track and converts it to MP3.

Example:
    $ python app.py "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
    $ python app.py "https://youtu.be/dQw4w9WgXcQ" --bitrate 192
    $ python app.py  # prompts interactively for a URL
"""

import argparse
import mimetypes
import sys
import time
from urllib.request import Request, urlopen
from pathlib import Path

from config.settings import DEFAULT_BITRATE_KBPS, DOWNLOADS_DIR, SUPPORTED_BITRATES
from downloader.audio import AudioConversionError, AudioTaggingError, convert_to_mp3, tag_mp3
from downloader.youtube import (
    DownloadFailedError,
    VideoInfo,
    VideoUnavailableError,
    cleanup_download_source,
    download_audio_source,
    get_video_info,
)
from utils.filesystem import (
    ensure_app_directories,
    get_unique_path,
    has_sufficient_disk_space,
    is_ffmpeg_available,
    sanitize_filename,
)
from utils.logger import get_logger
from utils.validator import is_valid_youtube_url

logger = get_logger(__name__)


class AppError(Exception):
    """A user-facing application error with an already-friendly message."""


def parse_args() -> argparse.Namespace:
    """Parse command-line arguments.

    Returns:
        The parsed argument namespace.
    """
    parser = argparse.ArgumentParser(
        prog="youtube-audio-extractor",
        description="Download a YouTube video's audio and convert it to MP3.",
    )
    parser.add_argument(
        "url",
        nargs="?",
        default=None,
        help="YouTube video URL. If omitted, you will be prompted for one.",
    )
    parser.add_argument(
        "--bitrate",
        type=int,
        default=DEFAULT_BITRATE_KBPS,
        choices=SUPPORTED_BITRATES,
        help=f"MP3 bitrate in kbps (default: {DEFAULT_BITRATE_KBPS}).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DOWNLOADS_DIR,
        help="Directory to save the final MP3 in (default: downloads/).",
    )
    return parser.parse_args()


def prompt_for_url() -> str:
    """Interactively prompt the user for a YouTube URL.

    Returns:
        The raw string entered by the user.
    """
    try:
        return input("Enter a YouTube video URL: ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        raise AppError("No URL provided. Exiting.") from None


def _print_progress(progress: dict) -> None:
    """Render a yt-dlp progress-hook dictionary as a single status line.

    Args:
        progress: The dictionary passed by yt-dlp's progress hook.
    """
    status = progress.get("status")
    if status == "downloading":
        percent = progress.get("_percent_str", "").strip()
        speed = progress.get("_speed_str", "").strip()
        eta = progress.get("_eta_str", "").strip()
        print(f"\r  Downloading... {percent} at {speed}, ETA {eta}   ", end="", flush=True)
    elif status == "finished":
        print("\r  Download complete. Processing...                    ")


def _fetch_thumbnail(url: str) -> tuple[bytes | None, str]:
    if not url:
        return None, "image/jpeg"
    try:
        request = Request(url, headers={"User-Agent": "youtube-audio-extractor/1.0"})
        with urlopen(request, timeout=10) as response:
            data = response.read(10 * 1024 * 1024 + 1)
            if len(data) > 10 * 1024 * 1024:
                raise ValueError("thumbnail exceeds 10 MiB")
            mime = response.headers.get_content_type()
        return data, mime if mime.startswith("image/") else (mimetypes.guess_type(url)[0] or "image/jpeg")
    except Exception as exc:
        logger.warning("Could not fetch video thumbnail for artwork: %s", exc)
        return None, "image/jpeg"


def run(
    url: str,
    bitrate_kbps: int,
    output_dir: Path,
    metadata: dict[str, object] | None = None,
    output_path: Path | None = None,
    video_info: VideoInfo | None = None,
) -> Path:
    """Run the full download -> extract -> convert pipeline for one video.

    Args:
        url: A YouTube video URL (already validated by the caller).
        bitrate_kbps: Target MP3 bitrate.
        output_dir: Directory the final MP3 should be saved into.

    Returns:
        Path to the final MP3 file.

    Raises:
        AppError: For any failure, with a user-friendly message already
            attached. The original exception is logged and chained.
    """
    temp_path: Path | None = None
    final_path: Path | None = None
    start_time = time.monotonic()

    try:
        if not has_sufficient_disk_space(output_dir):
            raise AppError(
                "Not enough free disk space to safely download and convert this video."
            )

        logger.info("Fetching video metadata...")
        info = video_info or get_video_info(url)
        print(f"Title:    {info.title}")
        print(f"Uploader: {info.uploader}")
        print(f"Duration: {info.duration_seconds // 60}m {info.duration_seconds % 60}s")

        logger.info("Download starting for '%s'", info.title)
        temp_path = download_audio_source(url, progress_callback=_print_progress)
        logger.info("Download finished: %s", temp_path)

        output_dir.mkdir(parents=True, exist_ok=True)
        if output_path is None:
            safe_name = sanitize_filename(info.title)
            final_path = get_unique_path(output_dir, f"{safe_name}.mp3")
        else:
            final_path = Path(output_path)
            if final_path.parent.resolve() != output_dir.resolve() or final_path.suffix.casefold() != ".mp3":
                raise AppError("The requested output location is invalid.")
            if final_path.exists():
                raise AppError("Refusing to overwrite an existing audio file.")

        logger.info("Conversion starting: %s -> %s", temp_path.name, final_path.name)
        print("Converting to MP3...")
        convert_to_mp3(temp_path, final_path, bitrate_kbps=bitrate_kbps)
        logger.info("Conversion finished: %s", final_path)

        # CSV values take precedence. YouTube title/uploader provide sensible
        # defaults for direct CLI downloads; absent album/year/track stay unset.
        supplied = metadata or {}
        tags = {
            "title": supplied.get("title") or info.title,
            "artist": supplied.get("artist") or info.uploader,
            "album": supplied.get("album"),
            "genre": supplied.get("genre"),
            "year": supplied.get("year"),
            "track": supplied.get("track"),
        }
        artwork, artwork_mime = _fetch_thumbnail(info.thumbnail_url)
        tag_mp3(final_path, tags, artwork=artwork, artwork_mime=artwork_mime)

        elapsed = time.monotonic() - start_time
        logger.info("Total execution time: %.2f seconds", elapsed)
        return final_path

    except VideoUnavailableError as exc:
        logger.error("Video unavailable: %s", exc)
        raise AppError(str(exc)) from exc
    except DownloadFailedError as exc:
        logger.error("Download failed: %s", exc)
        raise AppError(
            "The download failed, possibly due to a network issue. "
            "Please check your connection and try again."
        ) from exc
    except AudioConversionError as exc:
        logger.error("Audio conversion failed: %s", exc)
        raise AppError(str(exc)) from exc
    except AudioTaggingError as exc:
        logger.error("MP3 tagging failed: %s", exc)
        if final_path.exists():
            try:
                final_path.unlink()
            except OSError as cleanup_exc:
                logger.warning("Could not remove untagged MP3 %s: %s", final_path, cleanup_exc)
        raise AppError(str(exc)) from exc
    except PermissionError as exc:
        logger.error("Permission error: %s", exc)
        raise AppError(
            f"Permission denied writing to '{output_dir}'. "
            "Check folder permissions and try again."
        ) from exc
    except OSError as exc:
        logger.error("OS error during pipeline: %s", exc)
        raise AppError(f"A filesystem error occurred: {exc}") from exc
    finally:
        if temp_path is not None:
            cleanup_download_source(temp_path)


def main() -> int:
    """CLI entry point.

    Returns:
        Process exit code (0 on success, 1 on failure).
    """
    logger.info("=" * 60)
    logger.info("YouTube Audio Extractor starting.")

    ensure_app_directories()

    if not is_ffmpeg_available():
        print(
            "Error: FFmpeg is not installed or not on your PATH.\n"
            "Install it from https://ffmpeg.org/download.html and try again.",
            file=sys.stderr,
        )
        return 1

    args = parse_args()
    url = args.url or prompt_for_url()

    if not is_valid_youtube_url(url):
        print(
            "Error: That doesn't look like a valid, supported YouTube video URL.",
            file=sys.stderr,
        )
        logger.error("Rejected invalid URL: %s", url)
        return 1

    try:
        final_path = run(url, bitrate_kbps=args.bitrate, output_dir=args.output_dir)
    except AppError as exc:
        print(f"\nError: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nCancelled by user.")
        return 1

    print(f"\nSuccess! MP3 saved to: {final_path}")
    logger.info("Application finished successfully.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
