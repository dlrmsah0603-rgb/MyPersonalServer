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
    seed_existing_on_first_scan: bool = True
    enable_live_recording: bool = False
    live_poll_interval_minutes: int = 30
    live_upcoming_poll_seconds: int = 30
    live_upcoming_lead_seconds: int = 0
    live_upcoming_max_wait_minutes: int = 120
    live_max_concurrent: int = 2
    db_backup_dir: Path | None = None
    db_backup_interval_hours: int = 24
    gemini_api_key: str = ""
    gemini_summary_model: str = "gemini-2.5-flash-lite"
    mail_relay_enabled: bool = False
    mail_relay_config_path: Path | None = None
    mail_poll_interval_minutes: int = 5
    enable_x_spaces: bool = False
    x_space_urls: tuple[str, ...] = ()
    x_space_accounts: tuple[str, ...] = ()
    x_cookies_file: Path | None = None
    x_space_poll_min_seconds: int = 30
    x_space_poll_max_seconds: int = 120
    x_space_max_concurrent: int = 2
    x_space_live_retries: int = 5
    x_space_live_retry_delay_seconds: int = 10
    x_space_replay_check_minutes: int = 5
    x_space_replay_check_max: int = 5
    x_space_backoff_seconds: int = 600
    x_graphql_user_query_id: str = ""
    x_graphql_space_query_id: str = ""

    @classmethod
    def from_env(cls) -> "Config":
        user_ids = frozenset(int(value) for value in _csv("DISCORD_ALLOWED_USER_IDS"))
        work_dir = Path(os.getenv("WORK_DIR", "./data/work")).expanduser()
        archive_dir = Path(os.getenv("ARCHIVE_DIR", "./data/archive")).expanduser()
        db_raw = os.getenv("DATABASE_PATH", "").strip()
        database_path = Path(db_raw).expanduser() if db_raw else default_database_path()
        cookie_value = os.getenv("COOKIES_FILE", "").strip()
        x_cookies_raw = os.getenv("X_COOKIES_FILE", "").strip()
        x_poll_min = _int_env("X_SPACE_POLL_MIN_SECONDS", 30, minimum=10)
        x_poll_max = max(x_poll_min, _int_env("X_SPACE_POLL_MAX_SECONDS", 120, minimum=10))
        x_accounts = tuple(
            item.lstrip("@").strip() for item in _csv("X_SPACE_ACCOUNTS") if item.lstrip("@").strip()
        )
        db_backup_raw = os.getenv("DB_BACKUP_DIR", "").strip()
        mail_cfg_raw = os.getenv("MAIL_RELAY_CONFIG", "").strip()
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
            seed_existing_on_first_scan=_bool_env("SEED_EXISTING_ON_FIRST_SCAN", True),
            enable_live_recording=_bool_env("ENABLE_LIVE_RECORDING", False),
            live_poll_interval_minutes=_int_env("LIVE_POLL_INTERVAL_MINUTES", 30, minimum=2),
            live_upcoming_poll_seconds=_int_env("LIVE_UPCOMING_POLL_SECONDS", 30, minimum=10),
            live_upcoming_lead_seconds=_int_env("LIVE_UPCOMING_LEAD_SECONDS", 0, minimum=0),
            live_upcoming_max_wait_minutes=_int_env("LIVE_UPCOMING_MAX_WAIT_MINUTES", 120, minimum=10),
            live_max_concurrent=min(4, _int_env("LIVE_MAX_CONCURRENT", 2, minimum=1)),
            db_backup_dir=Path(db_backup_raw).expanduser() if db_backup_raw else None,
            db_backup_interval_hours=_int_env("DB_BACKUP_INTERVAL_HOURS", 24, minimum=1),
            gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
            gemini_summary_model=os.getenv("GEMINI_SUMMARY_MODEL", "gemini-2.5-flash-lite").strip() or "gemini-2.5-flash-lite",
            mail_relay_enabled=_bool_env("MAIL_RELAY_ENABLED", False),
            mail_relay_config_path=Path(mail_cfg_raw).expanduser() if mail_cfg_raw else None,
            mail_poll_interval_minutes=_int_env("MAIL_POLL_INTERVAL_MINUTES", 5, minimum=1),
            enable_x_spaces=_bool_env("ENABLE_X_SPACES", False),
            x_space_urls=_csv("X_SPACE_URLS"),
            x_space_accounts=x_accounts,
            x_cookies_file=Path(x_cookies_raw).expanduser() if x_cookies_raw else None,
            x_space_poll_min_seconds=x_poll_min,
            x_space_poll_max_seconds=x_poll_max,
            x_space_max_concurrent=min(4, _int_env("X_SPACE_MAX_CONCURRENT", 2, minimum=1)),
            x_space_live_retries=_int_env("X_SPACE_LIVE_RETRIES", 5, minimum=0),
            x_space_live_retry_delay_seconds=_int_env("X_SPACE_LIVE_RETRY_DELAY_SECONDS", 10, minimum=1),
            x_space_replay_check_minutes=_int_env("X_SPACE_REPLAY_CHECK_MINUTES", 5, minimum=1),
            x_space_replay_check_max=_int_env("X_SPACE_REPLAY_CHECK_MAX", 5, minimum=1),
            x_space_backoff_seconds=_int_env("X_SPACE_BACKOFF_SECONDS", 600, minimum=60),
            x_graphql_user_query_id=os.getenv("X_GRAPHQL_USER_QUERY_ID", "").strip(),
            x_graphql_space_query_id=os.getenv("X_GRAPHQL_SPACE_QUERY_ID", "").strip(),
        )
