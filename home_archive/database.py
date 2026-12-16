from __future__ import annotations

import sqlite3
from pathlib import Path


class ArchiveDB:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""CREATE TABLE IF NOT EXISTS videos (
                video_id TEXT PRIMARY KEY, title TEXT NOT NULL, channel TEXT NOT NULL,
                status TEXT NOT NULL, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                error TEXT
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY, value TEXT NOT NULL
            )""")
            db.execute("UPDATE videos SET status='queued' WHERE status='downloading'")

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        return db

    def seen(self, video_id: str) -> bool:
        with self.connect() as db:
            return db.execute("SELECT 1 FROM videos WHERE video_id=?", (video_id,)).fetchone() is not None

    def record(self, video_id: str, title: str, channel: str, status: str, error: str | None = None) -> None:
        with self.connect() as db:
            db.execute("""INSERT INTO videos(video_id,title,channel,status,error)
                VALUES(?,?,?,?,?) ON CONFLICT(video_id) DO UPDATE SET title=excluded.title,
                channel=excluded.channel,status=excluded.status,error=excluded.error,
                updated_at=CURRENT_TIMESTAMP""", (video_id, title, channel, status, error))

    def get_setting(self, key: str, default: str = "") -> str:
        with self.connect() as db:
            row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            return str(row["value"]) if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self.connect() as db:
            db.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    def active(self) -> int:
        with self.connect() as db:
            return int(db.execute("SELECT count(*) AS n FROM videos WHERE status='downloading'").fetchone()["n"])

    def recent(self, limit: int = 5) -> list[sqlite3.Row]:
        with self.connect() as db:
            return list(db.execute("SELECT * FROM videos ORDER BY updated_at DESC LIMIT ?", (limit,)))
