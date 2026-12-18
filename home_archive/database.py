from __future__ import annotations

import logging
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

_MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("retry_count", "INTEGER NOT NULL DEFAULT 0"),
    ("next_retry_at", "TEXT"),
    ("file_path", "TEXT"),
)


def _utc_timestamp(dt: datetime | None = None) -> str:
    value = dt or datetime.now(timezone.utc)
    return value.strftime("%Y-%m-%d %H:%M:%S")


class ArchiveDB:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        with self.session() as db:
            try:
                db.execute("PRAGMA journal_mode=WAL")
            except sqlite3.OperationalError as exc:
                log.warning("SQLite WAL mode unavailable (%s); falling back to DELETE mode.", exc)
                db.execute("PRAGMA journal_mode=DELETE")
            db.execute(
                """CREATE TABLE IF NOT EXISTS videos (
                    video_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    channel TEXT NOT NULL,
                    status TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    error TEXT,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    next_retry_at TEXT,
                    file_path TEXT
                )"""
            )
            self._ensure_columns(db)
            db.execute(
                """CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )"""
            )
            db.execute("UPDATE videos SET status='queued' WHERE status='downloading'")

    @staticmethod
    def _ensure_columns(db: sqlite3.Connection) -> None:
        existing = {str(row["name"]) for row in db.execute("PRAGMA table_info(videos)").fetchall()}
        for name, definition in _MIGRATION_COLUMNS:
            if name not in existing:
                db.execute(f"ALTER TABLE videos ADD COLUMN {name} {definition}")

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        return db

    @contextmanager
    def session(self) -> Iterator[sqlite3.Connection]:
        db = self.connect()
        try:
            with db:
                yield db
        finally:
            db.close()

    def get_video(self, video_id: str) -> dict[str, Any] | None:
        with self.session() as db:
            row = db.execute("SELECT * FROM videos WHERE video_id=?", (video_id,)).fetchone()
            return dict(row) if row is not None else None

    def seen(self, video_id: str) -> bool:
        with self.session() as db:
            return db.execute("SELECT 1 FROM videos WHERE video_id=?", (video_id,)).fetchone() is not None

    def record(self, video_id: str, title: str, channel: str, status: str, error: str | None = None) -> None:
        with self.session() as db:
            db.execute(
                """INSERT INTO videos(video_id,title,channel,status,error)
                VALUES(?,?,?,?,?)
                ON CONFLICT(video_id) DO UPDATE SET
                    title=excluded.title,
                    channel=excluded.channel,
                    status=excluded.status,
                    error=excluded.error,
                    updated_at=CURRENT_TIMESTAMP""",
                (video_id, title, channel, status, error),
            )

    def mark_queued(self, video_id: str, title: str, channel: str, *, reset_retries: bool = False) -> None:
        with self.session() as db:
            if reset_retries:
                db.execute(
                    """INSERT INTO videos(video_id,title,channel,status,error,retry_count,next_retry_at)
                    VALUES(?,?,?,'queued',NULL,0,NULL)
                    ON CONFLICT(video_id) DO UPDATE SET
                        title=excluded.title,
                        channel=excluded.channel,
                        status='queued',
                        error=NULL,
                        retry_count=0,
                        next_retry_at=NULL,
                        updated_at=CURRENT_TIMESTAMP""",
                    (video_id, title, channel),
                )
            else:
                db.execute(
                    """INSERT INTO videos(video_id,title,channel,status,error,next_retry_at)
                    VALUES(?,?,?,'queued',NULL,NULL)
                    ON CONFLICT(video_id) DO UPDATE SET
                        title=excluded.title,
                        channel=excluded.channel,
                        status='queued',
                        error=NULL,
                        next_retry_at=NULL,
                        updated_at=CURRENT_TIMESTAMP""",
                    (video_id, title, channel),
                )

    def mark_downloading(self, video_id: str, title: str, channel: str) -> None:
        with self.session() as db:
            db.execute(
                """INSERT INTO videos(video_id,title,channel,status,error,next_retry_at)
                VALUES(?,?,?,'downloading',NULL,NULL)
                ON CONFLICT(video_id) DO UPDATE SET
                    title=excluded.title,
                    channel=excluded.channel,
                    status='downloading',
                    error=NULL,
                    next_retry_at=NULL,
                    updated_at=CURRENT_TIMESTAMP""",
                (video_id, title, channel),
            )

    def mark_completed(self, video_id: str, title: str, channel: str, file_path: str | None = None) -> None:
        with self.session() as db:
            db.execute(
                """INSERT INTO videos(video_id,title,channel,status,error,next_retry_at,file_path)
                VALUES(?,?,?,'completed',NULL,NULL,?)
                ON CONFLICT(video_id) DO UPDATE SET
                    title=excluded.title,
                    channel=excluded.channel,
                    status='completed',
                    error=NULL,
                    next_retry_at=NULL,
                    file_path=excluded.file_path,
                    updated_at=CURRENT_TIMESTAMP""",
                (video_id, title, channel, file_path),
            )

    def mark_skipped(self, video_id: str, title: str, channel: str) -> None:
        with self.session() as db:
            db.execute(
                """INSERT INTO videos(video_id,title,channel,status,error,next_retry_at)
                VALUES(?,?,?,'skipped',NULL,NULL)
                ON CONFLICT(video_id) DO UPDATE SET
                    title=excluded.title,
                    channel=excluded.channel,
                    status='skipped',
                    error=NULL,
                    next_retry_at=NULL,
                    updated_at=CURRENT_TIMESTAMP""",
                (video_id, title, channel),
            )

    def mark_failed(
        self,
        video_id: str,
        title: str,
        channel: str,
        error: str,
        *,
        max_retries: int,
        base_backoff_minutes: int,
    ) -> tuple[str, int, str | None]:
        with self.session() as db:
            row = db.execute("SELECT retry_count FROM videos WHERE video_id=?", (video_id,)).fetchone()
            current = int(row["retry_count"]) if row is not None else 0
            new_count = current + 1
            if new_count <= max_retries:
                delay_minutes = base_backoff_minutes * (2 ** (new_count - 1))
                next_retry_at: str | None = _utc_timestamp(
                    datetime.now(timezone.utc) + timedelta(minutes=delay_minutes)
                )
                status = "failed"
            else:
                next_retry_at = None
                status = "permanent_failed"
            db.execute(
                """INSERT INTO videos(video_id,title,channel,status,error,retry_count,next_retry_at)
                VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(video_id) DO UPDATE SET
                    title=excluded.title,
                    channel=excluded.channel,
                    status=excluded.status,
                    error=excluded.error,
                    retry_count=excluded.retry_count,
                    next_retry_at=excluded.next_retry_at,
                    updated_at=CURRENT_TIMESTAMP""",
                (video_id, title, channel, status, error, new_count, next_retry_at),
            )
            return status, new_count, next_retry_at

    def fetch_due_queue(self, limit: int = 3) -> list[dict[str, Any]]:
        with self.session() as db:
            rows = db.execute(
                """SELECT * FROM videos
                WHERE status='queued'
                   OR (status='failed' AND next_retry_at IS NOT NULL AND next_retry_at <= CURRENT_TIMESTAMP)
                ORDER BY CASE WHEN status='queued' THEN 0 ELSE 1 END, updated_at ASC
                LIMIT ?""",
                (limit,),
            ).fetchall()
            return [dict(row) for row in rows]

    def requeue_failed(self) -> int:
        with self.session() as db:
            cursor = db.execute(
                """UPDATE videos
                SET status='queued', retry_count=0, next_retry_at=NULL, error=NULL, updated_at=CURRENT_TIMESTAMP
                WHERE status IN ('failed', 'permanent_failed')"""
            )
            return int(cursor.rowcount)

    def list_skipped(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.session() as db:
            rows = db.execute(
                "SELECT * FROM videos WHERE status='skipped' ORDER BY updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(row) for row in rows]

    def active_and_queued_ids(self) -> set[str]:
        with self.session() as db:
            rows = db.execute(
                "SELECT video_id FROM videos WHERE status IN ('downloading', 'queued', 'failed')"
            ).fetchall()
            return {str(row["video_id"]) for row in rows}

    def counts_by_status(self) -> dict[str, int]:
        with self.session() as db:
            rows = db.execute("SELECT status, count(*) AS n FROM videos GROUP BY status").fetchall()
            return {str(row["status"]): int(row["n"]) for row in rows}

    def has_setting(self, key: str) -> bool:
        with self.session() as db:
            return db.execute("SELECT 1 FROM settings WHERE key=?", (key,)).fetchone() is not None

    def get_setting(self, key: str, default: str = "") -> str:
        with self.session() as db:
            row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            return str(row["value"]) if row is not None else default

    def set_setting(self, key: str, value: str) -> None:
        with self.session() as db:
            db.execute(
                "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    def active(self) -> int:
        with self.session() as db:
            return int(db.execute("SELECT count(*) AS n FROM videos WHERE status='downloading'").fetchone()["n"])

    def recent(self, limit: int = 5) -> list[dict[str, Any]]:
        with self.session() as db:
            rows = db.execute("SELECT * FROM videos ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
            return [dict(row) for row in rows]
