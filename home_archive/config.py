from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _csv(name: str) -> tuple[str, ...]:
    return tuple(item.strip() for item in os.getenv(name, "").split(",") if item.strip())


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

    @classmethod
    def from_env(cls) -> "Config":
        user_ids = frozenset(int(value) for value in _csv("DISCORD_ALLOWED_USER_IDS"))
        work_dir = Path(os.getenv("WORK_DIR", "./data/work")).expanduser()
        archive_dir = Path(os.getenv("ARCHIVE_DIR", "./data/archive")).expanduser()
        database_path = Path(os.getenv("DATABASE_PATH", str(work_dir / "archive.sqlite3"))).expanduser()
        cookie_value = os.getenv("COOKIES_FILE", "").strip()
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
            poll_interval_minutes=max(5, int(os.getenv("POLL_INTERVAL_MINUTES", "30"))),
            update_interval_hours=max(24, int(os.getenv("YTDLP_UPDATE_INTERVAL_HOURS", "168"))),
            min_free_gb=max(1, int(os.getenv("MIN_FREE_GB", "20"))),
        )
