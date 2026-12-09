"""
Audio extraction and MP3 conversion via FFmpeg.
"""

import os
import subprocess
from typing import Any
from uuid import uuid4
from pathlib import Path

from mutagen.id3 import APIC, ID3, ID3NoHeaderError, TALB, TCON, TDRC, TIT2, TPE1, TRCK

from config.settings import DEFAULT_BITRATE_KBPS, SUPPORTED_BITRATES
from utils.logger import get_logger

logger = get_logger(__name__)


def _remove_temp_output(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("Could not remove temporary conversion output %s: %s", path.name, exc)


class AudioConversionError(Exception):
    """Raised when FFmpeg fails to convert the source media to MP3."""


class AudioTaggingError(Exception):
    """Raised when ID3 metadata cannot be written to the converted MP3."""


def tag_mp3(
    audio_path: Path,
    metadata: dict[str, Any] | None = None,
    artwork: bytes | None = None,
    artwork_mime: str = "image/jpeg",
) -> Path:
    """Write available ID3 metadata and optional front-cover artwork."""
    metadata = metadata or {}
    frame_specs = (
        ("title", TIT2),
        ("artist", TPE1),
        ("album", TALB),
        ("genre", TCON),
        ("year", TDRC),
        ("track", TRCK),
    )
    frames = []
    for key, frame_type in frame_specs:
        value = metadata.get(key)
        if value is not None and str(value).strip():
            frames.append(frame_type(encoding=3, text=str(value).strip()))
    if artwork:
        frames.append(APIC(encoding=3, mime=artwork_mime, type=3,
                           desc="Cover", data=artwork))

    try:
        try:
            tags = ID3(audio_path)
        except ID3NoHeaderError:
            tags = ID3()
        for frame in frames:
            tags.add(frame)
        if frames:
            tags.save(audio_path, v2_version=4)
        logger.info("MP3 tagging completed for %s (%d metadata/artwork frame(s))",
                    audio_path, len(frames))
    except Exception as exc:
        logger.exception("MP3 tagging failed for %s", audio_path)
        raise AudioTaggingError(f"Could not write MP3 metadata: {exc}") from exc
    return audio_path


def convert_to_mp3(
    source_path: Path,
    output_path: Path,
    bitrate_kbps: int = DEFAULT_BITRATE_KBPS,
) -> Path:
    """Convert a downloaded media file to an MP3 using FFmpeg.

    Args:
        source_path: Path to the downloaded source media (video or audio).
        output_path: Destination path for the resulting `.mp3` file.
        bitrate_kbps: Target constant audio bitrate in kbps (e.g. 320).

    Returns:
        The path to the generated MP3 file (same as `output_path`).

    Raises:
        ValueError: If `bitrate_kbps` is not a supported value.
        FileNotFoundError: If `source_path` does not exist.
        AudioConversionError: If FFmpeg exits with a non-zero status.
    """
    if bitrate_kbps not in SUPPORTED_BITRATES:
        raise ValueError(
            f"Unsupported bitrate {bitrate_kbps}kbps. "
            f"Choose one of {SUPPORTED_BITRATES}."
        )
    if not source_path.exists():
        raise FileNotFoundError(f"Source media file not found: {source_path}")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    if output_path.exists():
        raise AudioConversionError(f"Refusing to overwrite existing audio file: {output_path}")
    temp_output = output_path.with_name(f".{output_path.stem}.{uuid4().hex}.tmp.mp3")

    command = [
        "ffmpeg",
        "-n",  # this unique temporary path must never be overwritten
        "-i",
        str(source_path),
        "-vn",  # no video stream
        "-acodec",
        "libmp3lame",
        "-b:a",
        f"{bitrate_kbps}k",
        str(temp_output),
    ]

    logger.info(
        "Starting audio conversion: %s -> %s (%skbps)",
        source_path.name,
        output_path.name,
        bitrate_kbps,
    )

    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False)
    except FileNotFoundError as exc:
        raise AudioConversionError(
            "FFmpeg executable not found. Please install FFmpeg."
        ) from exc
    finally:
        # FFmpeg may leave a partial output even when it exits unsuccessfully.
        if 'result' not in locals() or result.returncode != 0:
            _remove_temp_output(temp_output)

    if result.returncode != 0:
        logger.error("FFmpeg failed (exit %s): %s", result.returncode, result.stderr[-2000:])
        raise AudioConversionError(
            f"FFmpeg conversion failed with exit code {result.returncode}. "
            f"See logs/app.log for details."
        )

    if not temp_output.exists() or temp_output.stat().st_size == 0:
        _remove_temp_output(temp_output)
        raise AudioConversionError(
            f"Conversion reported success but output file is missing/empty: {output_path}"
        )

    try:
        # Hard-link publication is atomic and fails if another process won the path.
        os.link(temp_output, output_path)
    except FileExistsError as exc:
        raise AudioConversionError(f"Refusing to overwrite existing audio file: {output_path}") from exc
    except OSError as exc:
        raise AudioConversionError(f"Could not safely publish converted audio: {exc}") from exc
    finally:
        _remove_temp_output(temp_output)

    logger.info("Audio conversion completed: %s", output_path)
    return output_path
