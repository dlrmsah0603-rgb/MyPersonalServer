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
        self.assertIsNone(row["resolution"])
        self.assertIsNone(row["fps"])

    def test_completed_media_info_persistence(self) -> None:
        db = ArchiveDB(self.db_path)
        db.mark_completed("med00000001", "Full HD", "ch", "/archive/a.mp4", resolution="1080p", fps=60.0)
        row = db.get_video("med00000001")
        assert row is not None
        self.assertEqual(row["resolution"], "1080p")
        self.assertEqual(row["fps"], 60.0)

        db.mark_completed("med00000002", "Legacy", "ch", "/archive/b.mp4")
        row2 = db.get_video("med00000002")
        assert row2 is not None
        self.assertIsNone(row2["resolution"])
        self.assertIsNone(row2["fps"])

        db.set_video_media_info("med00000002", "1440p", 59.94)
        row2_after = db.get_video("med00000002")
        assert row2_after is not None
        self.assertEqual(row2_after["resolution"], "1440p")
        self.assertEqual(row2_after["fps"], 59.94)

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

    def test_cancel_helpers_and_list_queue(self) -> None:
        db = ArchiveDB(self.db_path)
        db.mark_downloading("act00000001", "Active", "ch")
        db.mark_queued("que00000001", "Queued 1", "ch")
        db.mark_queued("que00000002", "Queued 2", "ch")
        db.mark_failed("ret00000001", "Retryable", "ch", "err", max_retries=2, base_backoff_minutes=10)
        db.mark_completed("don00000001", "Done", "ch")

        # Ordering: downloading -> queued -> retry-pending failed
        queue = db.list_queue()
        self.assertEqual(
            [row["video_id"] for row in queue],
            ["act00000001", "que00000001", "que00000002", "ret00000001"],
        )

        # Single cancel works for queued, does not touch completed
        self.assertEqual(db.cancel_queued("que00000001"), 1)
        self.assertEqual(db.get_video("que00000001")["status"], "cancelled")
        self.assertEqual(db.cancel_queued("don00000001"), 0)

        # Bulk cancel clears remaining queued + retry-pending failed, leaves downloading/completed
        self.assertEqual(db.cancel_queued(None), 2)
        self.assertEqual(db.get_video("que00000002")["status"], "cancelled")
        self.assertEqual(db.get_video("ret00000001")["status"], "cancelled")
        self.assertIsNone(db.get_video("ret00000001")["next_retry_at"])
        self.assertEqual(db.get_video("act00000001")["status"], "downloading")

        # requeue_failed must NOT resurrect cancelled items
        self.assertEqual(db.requeue_failed(), 0)
        self.assertEqual(db.get_video("ret00000001")["status"], "cancelled")

        # mark_cancelled inserts new row when title & channel are provided, returns False otherwise
        self.assertFalse(db.mark_cancelled("new00000001"))
        self.assertTrue(db.mark_cancelled("new00000001", "New Upcoming", "ch"))
        self.assertEqual(db.get_video("new00000001")["status"], "cancelled")


if __name__ == "__main__":
    unittest.main()
