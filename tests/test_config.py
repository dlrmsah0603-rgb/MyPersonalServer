from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from home_archive.config import Config, default_database_path


class ConfigTests(unittest.TestCase):
    def test_defaults_use_internal_database_path(self) -> None:
        env = {
            "HOME": "/tmp/fakehome",
            "USERPROFILE": "/tmp/fakehome",
            "DISCORD_TOKEN": "tok",
            "DISCORD_ALLOWED_USER_IDS": "123, 456",
            "YOUTUBE_CHANNELS": "https://www.youtube.com/@a, https://www.youtube.com/@b",
        }
        with patch.dict(os.environ, env, clear=True):
            cfg = Config.from_env()
            expected_db = default_database_path()
        self.assertEqual(cfg.database_path, expected_db)
        self.assertEqual(cfg.allowed_user_ids, frozenset({123, 456}))
        self.assertEqual(cfg.min_free_gb, 20)
        self.assertEqual(cfg.work_min_free_gb, 20)
        self.assertEqual(cfg.archive_min_free_gb, 20)
        self.assertEqual(cfg.scan_playlist_limit, 25)
        self.assertEqual(cfg.max_retry_count, 3)
        self.assertFalse(cfg.require_mount_check)
        self.assertIsNone(cfg.guild_id)
        self.assertIsNone(cfg.alert_channel_id)

    def test_separate_free_space_thresholds_and_clamping(self) -> None:
        env = {
            "MIN_FREE_GB": "50",
            "WORK_MIN_FREE_GB": "30",
            "ARCHIVE_MIN_FREE_GB": "400",
            "POLL_INTERVAL_MINUTES": "1",
            "YTDLP_UPDATE_INTERVAL_HOURS": "2",
            "SCAN_PLAYLIST_LIMIT": "0",
            "REQUIRE_MOUNT_CHECK": "true",
            "DISCORD_GUILD_ID": "999",
            "DISCORD_ALERT_CHANNEL_ID": "888",
            "DATABASE_PATH": "/tmp/custom.sqlite3",
        }
        with patch.dict(os.environ, env, clear=True):
            cfg = Config.from_env()
        self.assertEqual(cfg.work_min_free_gb, 30)
        self.assertEqual(cfg.archive_min_free_gb, 400)
        self.assertEqual(cfg.poll_interval_minutes, 5)
        self.assertEqual(cfg.update_interval_hours, 24)
        self.assertEqual(cfg.scan_playlist_limit, 1)
        self.assertTrue(cfg.require_mount_check)
        self.assertEqual(cfg.guild_id, 999)
        self.assertEqual(cfg.alert_channel_id, 888)
        self.assertEqual(str(cfg.database_path).replace("\\", "/"), "/tmp/custom.sqlite3")

    def test_min_free_gb_fallback(self) -> None:
        env = {
            "HOME": "/tmp/fakehome",
            "USERPROFILE": "/tmp/fakehome",
            "MIN_FREE_GB": "75",
        }
        with patch.dict(os.environ, env, clear=True):
            cfg = Config.from_env()
        self.assertEqual(cfg.work_min_free_gb, 75)
        self.assertEqual(cfg.archive_min_free_gb, 75)


if __name__ == "__main__":
    unittest.main()
