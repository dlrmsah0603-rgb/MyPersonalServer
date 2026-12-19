from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from home_archive.database import ArchiveDB


class DatabaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "archive.sqlite3"

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_migrates_legacy_schema_and_recovers_downloading(self) -> None:
        conn = sqlite3.connect(self.db_path)
        try:
            with conn:
                conn.execute(
                    """CREATE TABLE videos (
                        video_id TEXT PRIMARY KEY,
                        title TEXT NOT NULL,
                        channel TEXT NOT NULL,
                        status TEXT NOT NULL,
                        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        error TEXT
                    )"""
                )
                conn.execute(
                    "INSERT INTO videos(video_id, title, channel, status) VALUES('vid00000001', 't', 'c', 'downloading')"
                )
        finally:
            conn.close()

        db = ArchiveDB(self.db_path)
        row = db.get_video("vid00000001")
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(row["status"], "queued")
        self.assertEqual(row["retry_count"], 0)
        self.assertIsNone(row["next_retry_at"])
        self.assertIsNone(row["file_path"])

    def test_retry_backoff_and_permanent_failed(self) -> None:
        db = ArchiveDB(self.db_path)
        db.mark_queued("vid00000002", "Video 2", "ch")

        s1, c1, n1 = db.mark_failed("vid00000002", "Video 2", "ch", "net err", max_retries=2, base_backoff_minutes=15)
        self.assertEqual((s1, c1), ("failed", 1))
        self.assertIsNotNone(n1)

        # Future retry should not be returned by fetch_due_queue.
        self.assertEqual(db.fetch_due_queue(limit=5), [])

        # Simulate elapsed retry window.
        with db.session() as conn:
            conn.execute(
                "UPDATE videos SET next_retry_at='2000-01-01 00:00:00' WHERE video_id='vid00000002'"
            )
        due = db.fetch_due_queue(limit=5)
        self.assertEqual([r["video_id"] for r in due], ["vid00000002"])

        s2, c2, n2 = db.mark_failed("vid00000002", "Video 2", "ch", "net err 2", max_retries=2, base_backoff_minutes=15)
        self.assertEqual((s2, c2), ("failed", 2))
        self.assertIsNotNone(n2)

        s3, c3, n3 = db.mark_failed("vid00000002", "Video 2", "ch", "net err 3", max_retries=2, base_backoff_minutes=15)
        self.assertEqual((s3, c3), ("permanent_failed", 3))
        self.assertIsNone(n3)

        self.assertEqual(db.counts_by_status(), {"permanent_failed": 1})
        self.assertEqual(db.requeue_failed(), 1)
        row = db.get_video("vid00000002")
        assert row is not None
        self.assertEqual(row["status"], "queued")
        self.assertEqual(row["retry_count"], 0)
        self.assertIsNone(row["next_retry_at"])

    def test_settings_has_setting_distinguishes_empty(self) -> None:
        db = ArchiveDB(self.db_path)
        self.assertFalse(db.has_setting("keywords"))
        db.set_setting("keywords", "")
        self.assertTrue(db.has_setting("keywords"))
        self.assertEqual(db.get_setting("keywords", "fallback"), "")

    def test_seeded_channels_persistence_and_backup(self) -> None:
        db = ArchiveDB(self.db_path)
        self.assertFalse(db.is_channel_seeded("https://www.youtube.com/@owner"))
        db.mark_channel_seeded("https://www.youtube.com/@owner/")
        self.assertTrue(db.is_channel_seeded("https://www.youtube.com/@owner"))

        db.mark_seeded("seed0000001", "Seeded Video", "https://www.youtube.com/@owner")
        self.assertEqual(db.get_video("seed0000001")["status"], "seeded")
        self.assertEqual(db.list_skipped(), [])

        self.assertFalse(db.has_saved_channels())
        db.save_channels(
            ("https://www.youtube.com/@owner/", "https://www.youtube.com/@other"),
            frozenset({"https://www.youtube.com/@owner/"}),
        )
        self.assertTrue(db.has_saved_channels())
        channels, owners = db.load_channels()
        self.assertEqual(channels, ("https://www.youtube.com/@owner", "https://www.youtube.com/@other"))
        self.assertEqual(owners, frozenset({"https://www.youtube.com/@owner"}))

        backup_path = Path(self.tmpdir.name) / "backups" / "archive.backup.sqlite3"
        result = db.backup_to(backup_path)
        self.assertEqual(result, backup_path)
        self.assertTrue(backup_path.is_file())
        restored = ArchiveDB(backup_path)
        self.assertEqual(restored.get_video("seed0000001")["status"], "seeded")


if __name__ == "__main__":
    unittest.main()
