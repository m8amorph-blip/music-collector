"""
Centralized application configuration.

All paths, defaults, and tunable constants live here so that business
logic modules never hardcode configuration values.
"""

from pathlib import Path

from services.configuration import get_settings

# --------------------------------------------------------------------------- #
# Base paths
# --------------------------------------------------------------------------- #
_SETTINGS = get_settings()
BASE_DIR: Path = _SETTINGS.project_root

DOWNLOADS_DIR: Path = _SETTINGS.music_storage_path
LOGS_DIR: Path = _SETTINGS.log_file.parent
TEMP_DIR: Path = DOWNLOADS_DIR / ".tmp"

LOG_FILE: Path = _SETTINGS.log_file
MASTER_CSV_PATH: Path = _SETTINGS.master_csv_path
DATABASE_PATH: Path = _SETTINGS.database_path

# --------------------------------------------------------------------------- #
# Audio / conversion defaults
# --------------------------------------------------------------------------- #
DEFAULT_BITRATE_KBPS: int = 320
SUPPORTED_BITRATES: tuple[int, ...] = (128, 192, 256, 320)

# Minimum free disk space required (in bytes) before attempting a download.
MIN_FREE_DISK_SPACE_BYTES: int = 200 * 1024 * 1024  # 200 MB

# --------------------------------------------------------------------------- #
# Networking / download defaults
# --------------------------------------------------------------------------- #
YT_DLP_AUDIO_FORMAT: str = "bestaudio/best"
DOWNLOAD_TIMEOUT_SECONDS: int = 300

# --------------------------------------------------------------------------- #
# Logging
# --------------------------------------------------------------------------- #
LOG_FORMAT: str = _SETTINGS.log_format
LOG_DATE_FORMAT: str = "%Y-%m-%d %H:%M:%S"
LOG_LEVEL: str = _SETTINGS.log_level
