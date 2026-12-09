"""Small, dependency-free environment and .env configuration loader."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping


PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _parse_env_file(path: Path) -> dict[str, str]:
    """Parse simple KEY=VALUE lines without evaluating shell syntax."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key or not key.replace("_", "").isalnum():
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        else:
            value = value.split(" #", 1)[0].rstrip()
        values[key] = value
    return values


def load_environment(
    env_file: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Load .env defaults, then overlay process variables (which take priority)."""
    path = env_file if env_file is not None else PROJECT_ROOT / ".env"
    merged = _parse_env_file(path)
    merged.update(dict(os.environ if environ is None else environ))
    return merged


def _csv_ids(value: str | None) -> tuple[int, ...]:
    if not value or not value.strip():
        return ()
    try:
        return tuple(dict.fromkeys(int(part.strip()) for part in value.split(",") if part.strip()))
    except ValueError as exc:
        raise ValueError("Telegram ID lists must contain comma-separated integers.") from exc


def _path(value: str | None, default: Path, root: Path) -> Path:
    if not value:
        return default
    candidate = Path(value).expanduser()
    return candidate if candidate.is_absolute() else root / candidate


@dataclass(frozen=True)
class Settings:
    project_root: Path
    youtube_api_key: str | None
    telegram_bot_token: str | None
    telegram_admin_ids: tuple[int, ...]
    telegram_family_member_ids: tuple[int, ...]
    navidrome_url: str | None
    navidrome_username: str | None
    navidrome_password: str | None
    master_csv_path: Path
    music_storage_path: Path
    database_path: Path
    log_file: Path
    log_level: str
    log_format: str

    @property
    def navidrome_user(self) -> str | None:
        """Preferred configuration name with compatibility for older callers."""
        return self.navidrome_username


def get_settings(
    env_file: Path | None = None,
    environ: Mapping[str, str] | None = None,
    project_root: Path | None = None,
) -> Settings:
    """Build settings while keeping optional future-service credentials optional."""
    root = (project_root or PROJECT_ROOT).expanduser().resolve()
    env = load_environment(env_file=env_file, environ=environ)
    return Settings(
        project_root=root,
        youtube_api_key=env.get("YOUTUBE_API_KEY") or None,
        telegram_bot_token=env.get("TELEGRAM_BOT_TOKEN") or None,
        telegram_admin_ids=_csv_ids(env.get("TELEGRAM_ADMIN_IDS")),
        telegram_family_member_ids=_csv_ids(env.get("TELEGRAM_FAMILY_MEMBER_IDS")),
        navidrome_url=(env.get("NAVIDROME_URL") or "http://127.0.0.1:4533").rstrip("/"),
        navidrome_username=env.get("NAVIDROME_USER") or env.get("NAVIDROME_USERNAME") or None,
        navidrome_password=env.get("NAVIDROME_PASSWORD") or None,
        master_csv_path=_path(env.get("MASTER_CSV_PATH"), root / "youtube_music_collection_fixed.csv", root),
        music_storage_path=_path(env.get("MUSIC_STORAGE_PATH"), root / "downloads", root),
        database_path=_path(env.get("DATABASE_PATH"), root / "data" / "music_hub.sqlite3", root),
        log_file=_path(env.get("LOG_FILE"), root / "logs" / "app.log", root),
        log_level=(env.get("LOG_LEVEL") or "INFO").upper(),
        log_format=env.get("LOG_FORMAT") or "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    )
