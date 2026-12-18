from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _csv(name: str) -> tuple[str, ...]:
    return tuple(item.strip() for item in os.getenv(name, "").split(",") if item.strip())


def _bool_env(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().casefold() in {"1", "true", "yes", "on"}


def _optional_int(name: str) -> int | None:
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    return int(raw)


def _int_env(name: str, default: int, *, minimum: int) -> int:
    raw = os.getenv(name, "").strip()
    value = int(raw) if raw else default
    return max(minimum, value)


def default_database_path() -> Path:
    return Path.home() / ".local" / "share" / "home-archive" / "archive.sqlite3"


@dataclass(frozen=True)
class Config:
    token: str
    allowed_user_ids: frozenset[int]
    channels: tuple[str, ...]
    owner_channels: frozenset[str]
    keywords: tuple[str, ...]
    work_dir: Path
    archive_dir: Path
    database_path: Path
    cookies_file: Path | None
    poll_interval_minutes: int
    update_interval_hours: int
    min_free_gb: int
    guild_id: int | None = None
    alert_channel_id: int | None = None
    work_min_free_gb: int = 20
    archive_min_free_gb: int = 20
    scan_playlist_limit: int = 25
    max_retry_count: int = 3
    retry_base_minutes: int = 30
    orphan_max_age_hours: int = 72
    require_mount_check: bool = False
    work_mount_sentinel: str = ""
    archive_mount_sentinel: str = ""
    ytdlp_update_cmd: str = ""

    @classmethod
    def from_env(cls) -> "Config":
        user_ids = frozenset(int(value) for value in _csv("DISCORD_ALLOWED_USER_IDS"))
        work_dir = Path(os.getenv("WORK_DIR", "./data/work")).expanduser()
        archive_dir = Path(os.getenv("ARCHIVE_DIR", "./data/archive")).expanduser()
        db_raw = os.getenv("DATABASE_PATH", "").strip()
        database_path = Path(db_raw).expanduser() if db_raw else default_database_path()
        cookie_value = os.getenv("COOKIES_FILE", "").strip()
        min_free_gb = _int_env("MIN_FREE_GB", 20, minimum=1)
        work_min_free_gb = _int_env("WORK_MIN_FREE_GB", min_free_gb, minimum=1)
        archive_min_free_gb = _int_env("ARCHIVE_MIN_FREE_GB", min_free_gb, minimum=1)
        return cls(
            token=os.getenv("DISCORD_TOKEN", "").strip(),
            allowed_user_ids=user_ids,
            channels=_csv("YOUTUBE_CHANNELS"),
            owner_channels=frozenset(_csv("OWNER_CHANNELS")),
            keywords=_csv("TARGET_KEYWORDS"),
            work_dir=work_dir,
            archive_dir=archive_dir,
            database_path=database_path,
            cookies_file=Path(cookie_value).expanduser() if cookie_value else None,
            poll_interval_minutes=_int_env("POLL_INTERVAL_MINUTES", 30, minimum=5),
            update_interval_hours=_int_env("YTDLP_UPDATE_INTERVAL_HOURS", 168, minimum=24),
            min_free_gb=min_free_gb,
            guild_id=_optional_int("DISCORD_GUILD_ID"),
            alert_channel_id=_optional_int("DISCORD_ALERT_CHANNEL_ID"),
            work_min_free_gb=work_min_free_gb,
            archive_min_free_gb=archive_min_free_gb,
            scan_playlist_limit=_int_env("SCAN_PLAYLIST_LIMIT", 25, minimum=1),
            max_retry_count=_int_env("MAX_RETRY_COUNT", 3, minimum=0),
            retry_base_minutes=_int_env("RETRY_BASE_MINUTES", 30, minimum=1),
            orphan_max_age_hours=_int_env("ORPHAN_MAX_AGE_HOURS", 72, minimum=1),
            require_mount_check=_bool_env("REQUIRE_MOUNT_CHECK", False),
            work_mount_sentinel=os.getenv("WORK_MOUNT_SENTINEL", "").strip(),
            archive_mount_sentinel=os.getenv("ARCHIVE_MOUNT_SENTINEL", "").strip(),
            ytdlp_update_cmd=os.getenv("YTDLP_UPDATE_CMD", "").strip(),
        )
