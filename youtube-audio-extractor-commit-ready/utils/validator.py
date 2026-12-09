"""
YouTube URL validation utilities.

Validates that a given string is a well-formed, supported YouTube video
URL before it is ever passed to the downloader.
"""

import re
from urllib.parse import parse_qs, urlparse

from utils.logger import get_logger

logger = get_logger(__name__)

# Hosts that are recognized as YouTube.
_VALID_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
}

# A YouTube video ID is exactly 11 characters of [A-Za-z0-9_-].
_VIDEO_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{11}$")


def is_valid_youtube_url(url: str) -> bool:
    """Determine whether a string is a valid, supported YouTube video URL.

    Supports standard watch URLs, shortened `youtu.be` links, shorts,
    and embed URLs. Playlists-only URLs (no video id) are rejected.

    Args:
        url: The URL string to validate.

    Returns:
        True if the URL points to a single YouTube video, False otherwise.
    """
    if not url or not isinstance(url, str):
        return False

    url = url.strip()

    try:
        parsed = urlparse(url)
    except ValueError:
        logger.debug("URL failed to parse: %s", url)
        return False

    if parsed.scheme not in ("http", "https"):
        logger.debug("Rejected URL with unsupported scheme: %s", url)
        return False

    host = parsed.netloc.lower()
    if host not in _VALID_HOSTS:
        logger.debug("Rejected URL with unsupported host: %s", host)
        return False

    video_id = _extract_video_id(parsed)
    if video_id is None or not _VIDEO_ID_PATTERN.match(video_id):
        logger.debug("Rejected URL with missing/invalid video id: %s", url)
        return False

    return True


def _extract_video_id(parsed) -> str | None:
    """Extract the 11-character video ID from a parsed YouTube URL.

    Args:
        parsed: The result of `urlparse` on a candidate URL.

    Returns:
        The video ID string if one could be found, otherwise None.
    """
    host = parsed.netloc.lower()
    path = parsed.path

    if host == "youtu.be":
        # https://youtu.be/<id>
        segments = [seg for seg in path.split("/") if seg]
        return segments[0] if segments else None

    if path == "/watch":
        # https://www.youtube.com/watch?v=<id>
        query = parse_qs(parsed.query)
        values = query.get("v")
        return values[0] if values else None

    for prefix in ("/embed/", "/shorts/", "/live/", "/v/"):
        if path.startswith(prefix):
            remainder = path[len(prefix):].split("/")[0]
            return remainder or None

    return None
