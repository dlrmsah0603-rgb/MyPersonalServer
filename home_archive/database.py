from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

_MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("retry_count", "INTEGER NOT NULL DEFAULT 0"),
    ("next_retry_at", "TEXT"),
    ("file_path", "TEXT"),
    ("resolution", "TEXT"),
    ("fps", "REAL"),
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
                    file_path TEXT,
                    resolution TEXT,
                    fps REAL
                )"""
            )
            self._ensure_columns(db)
            db.execute(
                """CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS mail_baselines (
                    source_name TEXT PRIMARY KEY,
                    uidvalidity TEXT NOT NULL,
                    seeded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS mail_state (
                    source_name TEXT NOT NULL,
                    uidvalidity TEXT NOT NULL,
                    uid INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY(source_name, uidvalidity, uid)
                )"""
            )
            db.execute(
                """CREATE TABLE IF NOT EXISTS x_spaces (
                    space_id TEXT PRIMARY KEY,
                    url TEXT NOT NULL,
                    account TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    live_path TEXT,
                    final_path TEXT,
                    replay_attempts INTEGER NOT NULL DEFAULT 0,
                    next_replay_check_at TEXT,
                    error TEXT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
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

    def mark_completed(
        self,
        video_id: str,
        title: str,
        channel: str,
        file_path: str | None = None,
        *,
        resolution: str | None = None,
        fps: float | None = None,
    ) -> None:
        with self.session() as db:
            db.execute(
                """INSERT INTO videos(video_id,title,channel,status,error,next_retry_at,file_path,resolution,fps)
                VALUES(?,?,?,'completed',NULL,NULL,?,?,?)
                ON CONFLICT(video_id) DO UPDATE SET
                    title=excluded.title,
                    channel=excluded.channel,
                    status='completed',
                    error=NULL,
                    next_retry_at=NULL,
                    file_path=excluded.file_path,
                    resolution=excluded.resolution,
                    fps=excluded.fps,
                    updated_at=CURRENT_TIMESTAMP""",
                (video_id, title, channel, file_path, resolution, fps),
            )

    def set_video_media_info(self, video_id: str, resolution: str | None, fps: float | None) -> None:
        with self.session() as db:
            db.execute(
                "UPDATE videos SET resolution=?, fps=? WHERE video_id=?",
                (resolution, fps, video_id),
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

    def mark_seeded(self, video_id: str, title: str, channel: str) -> None:
        with self.session() as db:
            db.execute(
                """INSERT INTO videos(video_id,title,channel,status,error,next_retry_at)
                VALUES(?,?,?,'seeded',NULL,NULL)
                ON CONFLICT(video_id) DO UPDATE SET
                    title=excluded.title,
                    channel=excluded.channel,
                    status='seeded',
                    error=NULL,
                    next_retry_at=NULL,
                    updated_at=CURRENT_TIMESTAMP""",
                (video_id, title, channel),
            )

    def mark_cancelled(self, video_id: str, title: str | None = None, channel: str | None = None) -> bool:
        with self.session() as db:
            row = db.execute("SELECT 1 FROM videos WHERE video_id=?", (video_id,)).fetchone()
            if row is not None:
                if title is not None and channel is not None:
                    db.execute(
                        """UPDATE videos
                        SET title=?, channel=?, status='cancelled', error=NULL, next_retry_at=NULL,
                            updated_at=CURRENT_TIMESTAMP
                        WHERE video_id=?""",
                        (title, channel, video_id),
                    )
                elif title is not None:
                    db.execute(
                        """UPDATE videos
                        SET title=?, status='cancelled', error=NULL, next_retry_at=NULL,
                            updated_at=CURRENT_TIMESTAMP
                        WHERE video_id=?""",
                        (title, video_id),
                    )
                elif channel is not None:
                    db.execute(
                        """UPDATE videos
                        SET channel=?, status='cancelled', error=NULL, next_retry_at=NULL,
                            updated_at=CURRENT_TIMESTAMP
                        WHERE video_id=?""",
                        (channel, video_id),
                    )
                else:
                    db.execute(
                        """UPDATE videos
                        SET status='cancelled', error=NULL, next_retry_at=NULL,
                            updated_at=CURRENT_TIMESTAMP
                        WHERE video_id=?""",
                        (video_id,),
                    )
                return True
            if title is not None and channel is not None:
                db.execute(
                    """INSERT INTO videos(video_id,title,channel,status,error,next_retry_at)
                    VALUES(?,?,?,'cancelled',NULL,NULL)""",
                    (video_id, title, channel),
                )
                return True
            return False

    def cancel_queued(self, video_id: str | None = None) -> int:
        with self.session() as db:
            if video_id is not None:
                cursor = db.execute(
                    """UPDATE videos
                    SET status='cancelled', error=NULL, next_retry_at=NULL, updated_at=CURRENT_TIMESTAMP
                    WHERE video_id=? AND status IN ('queued', 'failed')""",
                    (video_id,),
                )
            else:
                cursor = db.execute(
                    """UPDATE videos
                    SET status='cancelled', error=NULL, next_retry_at=NULL, updated_at=CURRENT_TIMESTAMP
                    WHERE status IN ('queued', 'failed')"""
                )
            return int(cursor.rowcount)

    def list_queue(self, limit: int = 20) -> list[dict[str, Any]]:
        with self.session() as db:
            rows = db.execute(
                """SELECT * FROM videos
                WHERE status IN ('downloading', 'queued')
                   OR (status='failed' AND next_retry_at IS NOT NULL)
                ORDER BY CASE status
                    WHEN 'downloading' THEN 0
                    WHEN 'queued' THEN 1
                    ELSE 2
                END, updated_at ASC
                LIMIT ?""",
                (limit,),
            ).fetchall()
            return [dict(row) for row in rows]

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

    def _load_json_list(self, key: str) -> list[str]:
        raw = self.get_setting(key, "")
        if not raw:
            return []
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return []
        return [str(item) for item in data if str(item).strip()] if isinstance(data, list) else []

    def is_channel_seeded(self, channel_url: str) -> bool:
        normalized = channel_url.rstrip("/")
        return normalized in {item.rstrip("/") for item in self._load_json_list("seeded_channels")}

    def mark_channel_seeded(self, channel_url: str) -> None:
        normalized = channel_url.rstrip("/")
        existing = [item.rstrip("/") for item in self._load_json_list("seeded_channels")]
        if normalized not in existing:
            existing.append(normalized)
            self.set_setting("seeded_channels", json.dumps(existing, ensure_ascii=False))

    def has_saved_channels(self) -> bool:
        return self.has_setting("channels_json")

    def load_channels(self) -> tuple[tuple[str, ...], frozenset[str]]:
        channels = tuple(item.rstrip("/") for item in self._load_json_list("channels_json"))
        owners = frozenset(item.rstrip("/") for item in self._load_json_list("owner_channels_json"))
        return channels, owners

    def save_channels(self, channels: tuple[str, ...], owner_channels: frozenset[str]) -> None:
        clean_channels = [item.rstrip("/") for item in channels if item.strip()]
        clean_owners = sorted({item.rstrip("/") for item in owner_channels if item.strip()})
        self.set_setting("channels_json", json.dumps(clean_channels, ensure_ascii=False))
        self.set_setting("owner_channels_json", json.dumps(clean_owners, ensure_ascii=False))

    def backup_to(self, target_path: Path) -> Path:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = target_path.with_name(f".{target_path.name}.tmp")
        src = self.connect()
        dst: sqlite3.Connection | None = None
        try:
            dst = sqlite3.connect(tmp, timeout=30)
            src.backup(dst)
            dst.commit()
        except BaseException:
            if dst is not None:
                dst.close()
                dst = None
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    log.warning("Failed to remove temporary backup file: %s", tmp)
            raise
        finally:
            if dst is not None:
                dst.close()
            src.close()
        tmp.replace(target_path)
        return target_path

    def has_mail_baseline(self, source_name: str) -> bool:
        with self.session() as db:
            return db.execute("SELECT 1 FROM mail_baselines WHERE source_name=?", (source_name,)).fetchone() is not None

    def get_mail_baseline(self, source_name: str) -> str | None:
        with self.session() as db:
            row = db.execute("SELECT uidvalidity FROM mail_baselines WHERE source_name=?", (source_name,)).fetchone()
            return str(row["uidvalidity"]) if row is not None else None

    def set_mail_baseline(self, source_name: str, uidvalidity: str) -> None:
        with self.session() as db:
            db.execute(
                """INSERT INTO mail_baselines(source_name, uidvalidity)
                VALUES(?,?)
                ON CONFLICT(source_name) DO UPDATE SET
                    uidvalidity=excluded.uidvalidity,
                    seeded_at=CURRENT_TIMESTAMP""",
                (source_name, uidvalidity),
            )

    def is_mail_seen(self, source_name: str, uidvalidity: str, uid: int) -> bool:
        with self.session() as db:
            return (
                db.execute(
                    "SELECT 1 FROM mail_state WHERE source_name=? AND uidvalidity=? AND uid=?",
                    (source_name, uidvalidity, uid),
                ).fetchone()
                is not None
            )

    def get_max_mail_uid(self, source_name: str, uidvalidity: str) -> int | None:
        with self.session() as db:
            row = db.execute(
                "SELECT MAX(uid) AS max_uid FROM mail_state WHERE source_name=? AND uidvalidity=?",
                (source_name, uidvalidity),
            ).fetchone()
            if row is None or row["max_uid"] is None:
                return None
            return int(row["max_uid"])

    def record_mail_uids(self, source_name: str, uidvalidity: str, uids: Iterable[int], status: str) -> None:
        params = [(source_name, uidvalidity, int(uid), status) for uid in uids]
        if not params:
            return
        with self.session() as db:
            db.executemany(
                """INSERT INTO mail_state(source_name, uidvalidity, uid, status)
                VALUES(?,?,?,?)
                ON CONFLICT(source_name, uidvalidity, uid) DO UPDATE SET
                    status=excluded.status,
                    updated_at=CURRENT_TIMESTAMP""",
                params,
            )

    def mail_counts_by_source(self) -> dict[str, dict[str, int]]:
        result: dict[str, dict[str, int]] = {}
        with self.session() as db:
            rows = db.execute(
                "SELECT source_name, status, count(*) AS n FROM mail_state GROUP BY source_name, status"
            ).fetchall()
        for row in rows:
            src_name = str(row["source_name"])
            result.setdefault(src_name, {})[str(row["status"])] = int(row["n"])
        return result

    def get_x_space(self, space_id: str) -> dict[str, Any] | None:
        with self.session() as db:
            row = db.execute("SELECT * FROM x_spaces WHERE space_id=?", (space_id,)).fetchone()
            return dict(row) if row is not None else None

    def list_x_spaces(
        self,
        *,
        statuses: Iterable[str] | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        status_list = [str(s) for s in statuses] if statuses is not None else []
        with self.session() as db:
            if statuses is not None:
                if not status_list:
                    return []
                placeholders = ",".join("?" for _ in status_list)
                rows = db.execute(
                    f"SELECT * FROM x_spaces WHERE status IN ({placeholders}) "
                    "ORDER BY updated_at DESC LIMIT ?",
                    (*status_list, limit),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM x_spaces ORDER BY updated_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [dict(row) for row in rows]

    def upsert_x_space_waiting(
        self,
        space_id: str,
        url: str,
        *,
        account: str = "",
        title: str = "",
    ) -> None:
        with self.session() as db:
            db.execute(
                """INSERT INTO x_spaces(space_id, url, account, title, status)
                VALUES(?,?,?,?,'waiting')
                ON CONFLICT(space_id) DO UPDATE SET
                    url=excluded.url,
                    account=CASE WHEN excluded.account != '' THEN excluded.account ELSE x_spaces.account END,
                    title=CASE WHEN excluded.title != '' THEN excluded.title ELSE x_spaces.title END,
                    updated_at=CURRENT_TIMESTAMP""",
                (space_id, url, account, title),
            )

    def reset_x_space_waiting(self, space_id: str) -> None:
        with self.session() as db:
            db.execute(
                """UPDATE x_spaces
                SET status='waiting', live_path=NULL, next_replay_check_at=NULL, error=NULL,
                    updated_at=CURRENT_TIMESTAMP
                WHERE space_id=?""",
                (space_id,),
            )

    def mark_x_space_recording(
        self,
        space_id: str,
        url: str,
        *,
        account: str = "",
        title: str = "",
        live_path: str | None = None,
    ) -> None:
        with self.session() as db:
            db.execute(
                """INSERT INTO x_spaces(space_id, url, account, title, status, live_path, next_replay_check_at, error)
                VALUES(?,?,?,?,'recording',?,NULL,NULL)
                ON CONFLICT(space_id) DO UPDATE SET
                    url=excluded.url,
                    account=CASE WHEN excluded.account != '' THEN excluded.account ELSE x_spaces.account END,
                    title=CASE WHEN excluded.title != '' THEN excluded.title ELSE x_spaces.title END,
                    status='recording',
                    live_path=COALESCE(excluded.live_path, x_spaces.live_path),
                    next_replay_check_at=NULL,
                    error=NULL,
                    updated_at=CURRENT_TIMESTAMP""",
                (space_id, url, account, title, live_path),
            )

    def mark_x_space_checking_replay(
        self,
        space_id: str,
        *,
        url: str | None = None,
        account: str = "",
        title: str | None = None,
        live_path: str | None = None,
        replay_attempts: int = 0,
        next_replay_check_at: str | None = None,
        error: str | None = None,
    ) -> None:
        clean_title = title if title is not None else ""
        with self.session() as db:
            if url is not None:
                db.execute(
                    """INSERT INTO x_spaces(
                        space_id, url, account, title, status, live_path,
                        replay_attempts, next_replay_check_at, error
                    )
                    VALUES(?,?,?,?,'checking_replay',?,?,?,?)
                    ON CONFLICT(space_id) DO UPDATE SET
                        url=excluded.url,
                        account=CASE WHEN excluded.account != '' THEN excluded.account ELSE x_spaces.account END,
                        title=CASE WHEN excluded.title != '' THEN excluded.title ELSE x_spaces.title END,
                        status='checking_replay',
                        live_path=COALESCE(excluded.live_path, x_spaces.live_path),
                        replay_attempts=excluded.replay_attempts,
                        next_replay_check_at=excluded.next_replay_check_at,
                        error=excluded.error,
                        updated_at=CURRENT_TIMESTAMP""",
                    (
                        space_id,
                        url,
                        account,
                        clean_title,
                        live_path,
                        int(replay_attempts),
                        next_replay_check_at,
                        error,
                    ),
                )
            else:
                db.execute(
                    """UPDATE x_spaces
                    SET account=CASE WHEN ? != '' THEN ? ELSE account END,
                        title=CASE WHEN ? != '' THEN ? ELSE title END,
                        status='checking_replay',
                        live_path=COALESCE(?, live_path),
                        replay_attempts=?,
                        next_replay_check_at=?,
                        error=?,
                        updated_at=CURRENT_TIMESTAMP
                    WHERE space_id=?""",
                    (
                        account,
                        account,
                        clean_title,
                        clean_title,
                        live_path,
                        int(replay_attempts),
                        next_replay_check_at,
                        error,
                        space_id,
                    ),
                )

    def mark_x_space_replaced(
        self,
        space_id: str,
        final_path: str,
        *,
        title: str | None = None,
    ) -> None:
        clean_title = title if title is not None else ""
        with self.session() as db:
            db.execute(
                """UPDATE x_spaces
                SET status='replaced',
                    final_path=?,
                    live_path=NULL,
                    next_replay_check_at=NULL,
                    error=NULL,
                    title=CASE WHEN ? != '' THEN ? ELSE title END,
                    updated_at=CURRENT_TIMESTAMP
                WHERE space_id=?""",
                (final_path, clean_title, clean_title, space_id),
            )

    def mark_x_space_finalized_live(
        self,
        space_id: str,
        final_path: str,
        *,
        title: str | None = None,
    ) -> None:
        clean_title = title if title is not None else ""
        with self.session() as db:
            db.execute(
                """UPDATE x_spaces
                SET status='finalized_live',
                    final_path=?,
                    live_path=NULL,
                    next_replay_check_at=NULL,
                    error=NULL,
                    title=CASE WHEN ? != '' THEN ? ELSE title END,
                    updated_at=CURRENT_TIMESTAMP
                WHERE space_id=?""",
                (final_path, clean_title, clean_title, space_id),
            )

    def mark_x_space_failed(
        self,
        space_id: str,
        error: str,
        *,
        live_path: str | None = None,
        title: str | None = None,
    ) -> None:
        clean_title = title if title is not None else ""
        with self.session() as db:
            db.execute(
                """UPDATE x_spaces
                SET status='failed',
                    error=?,
                    next_replay_check_at=NULL,
                    live_path=COALESCE(?, live_path),
                    title=CASE WHEN ? != '' THEN ? ELSE title END,
                    updated_at=CURRENT_TIMESTAMP
                WHERE space_id=?""",
                (error, live_path, clean_title, clean_title, space_id),
            )

    def fetch_due_x_space_replays(
        self,
        *,
        now_utc: str | None = None,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        cutoff = now_utc or _utc_timestamp()
        with self.session() as db:
            rows = db.execute(
                """SELECT * FROM x_spaces
                WHERE status='checking_replay'
                  AND (next_replay_check_at IS NULL OR next_replay_check_at <= ?)
                ORDER BY next_replay_check_at ASC, updated_at ASC
                LIMIT ?""",
                (cutoff, limit),
            ).fetchall()
            return [dict(row) for row in rows]

    def x_space_counts_by_status(self) -> dict[str, int]:
        with self.session() as db:
            rows = db.execute("SELECT status, count(*) AS n FROM x_spaces GROUP BY status").fetchall()
            return {str(row["status"]): int(row["n"]) for row in rows}

    def has_saved_x_space_targets(self) -> bool:
        return self.has_setting("x_space_urls_json") or self.has_setting("x_space_accounts_json")

    def load_x_space_targets(self) -> tuple[tuple[str, ...], tuple[str, ...]]:
        urls = tuple(item.strip() for item in self._load_json_list("x_space_urls_json") if item.strip())
        accounts = tuple(
            item.lstrip("@").strip()
            for item in self._load_json_list("x_space_accounts_json")
            if item.lstrip("@").strip()
        )
        return urls, accounts

    def save_x_space_targets(self, urls: Iterable[str], accounts: Iterable[str]) -> None:
        clean_urls = list(dict.fromkeys(item.strip() for item in urls if item.strip()))
        clean_accounts = list(
            dict.fromkeys(item.lstrip("@").strip() for item in accounts if item.lstrip("@").strip())
        )
        self.set_setting("x_space_urls_json", json.dumps(clean_urls, ensure_ascii=False))
        self.set_setting("x_space_accounts_json", json.dumps(clean_accounts, ensure_ascii=False))
