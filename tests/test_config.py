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

    def test_phase2_options_and_defaults(self) -> None:
        env = {
            "HOME": "/tmp/fakehome",
            "USERPROFILE": "/tmp/fakehome",
            "SEED_EXISTING_ON_FIRST_SCAN": "false",
            "ENABLE_LIVE_RECORDING": "true",
            "LIVE_POLL_INTERVAL_MINUTES": "1",
            "LIVE_MAX_CONCURRENT": "9",
            "DB_BACKUP_DIR": "/tmp/backups",
            "DB_BACKUP_INTERVAL_HOURS": "12",
            "GEMINI_API_KEY": "AIzaTest",
            "MAIL_RELAY_ENABLED": "true",
            "MAIL_RELAY_CONFIG": "/tmp/mail_relay.json",
            "MAIL_POLL_INTERVAL_MINUTES": "3",
        }
        with patch.dict(os.environ, env, clear=True):
            cfg = Config.from_env()
        self.assertFalse(cfg.seed_existing_on_first_scan)
        self.assertTrue(cfg.enable_live_recording)
        self.assertEqual(cfg.live_poll_interval_minutes, 2)
        self.assertEqual(cfg.live_max_concurrent, 4)
        self.assertEqual(str(cfg.db_backup_dir).replace("\\", "/"), "/tmp/backups")
        self.assertEqual(cfg.db_backup_interval_hours, 12)
        self.assertEqual(cfg.gemini_api_key, "AIzaTest")
        self.assertTrue(cfg.mail_relay_enabled)
        self.assertEqual(str(cfg.mail_relay_config_path).replace("\\", "/"), "/tmp/mail_relay.json")
        self.assertEqual(cfg.mail_poll_interval_minutes, 3)

    def test_x_spaces_options_and_defaults(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            defaults = Config.from_env()
        self.assertFalse(defaults.enable_x_spaces)
        self.assertEqual(defaults.x_space_urls, ())
        self.assertEqual(defaults.x_space_accounts, ())
        self.assertIsNone(defaults.x_cookies_file)
        self.assertEqual(defaults.x_space_poll_min_seconds, 30)
        self.assertEqual(defaults.x_space_poll_max_seconds, 120)
        self.assertEqual(defaults.x_space_max_concurrent, 2)
        self.assertEqual(defaults.x_space_live_retries, 5)
        self.assertEqual(defaults.x_space_live_retry_delay_seconds, 10)
        self.assertEqual(defaults.x_space_replay_check_minutes, 5)
        self.assertEqual(defaults.x_space_replay_check_max, 5)
        self.assertEqual(defaults.x_space_backoff_seconds, 600)
        self.assertEqual(defaults.x_graphql_user_query_id, "")
        self.assertEqual(defaults.x_graphql_space_query_id, "")

        env = {
            "ENABLE_X_SPACES": "true",
            "X_SPACE_URLS": "https://x.com/i/spaces/1aaaabbbbcccc, https://x.com/i/spaces/1ddddeeeeffff",
            "X_SPACE_ACCOUNTS": "@host1, host2, @@host3",
            "X_COOKIES_FILE": "/tmp/x_cookies.txt",
            "X_SPACE_POLL_MIN_SECONDS": "90",
            "X_SPACE_POLL_MAX_SECONDS": "40",  # clamped up to poll_min
            "X_SPACE_MAX_CONCURRENT": "8",  # clamped to 4
            "X_SPACE_LIVE_RETRIES": "3",
            "X_SPACE_LIVE_RETRY_DELAY_SECONDS": "15",
            "X_SPACE_REPLAY_CHECK_MINUTES": "7",
            "X_SPACE_REPLAY_CHECK_MAX": "4",
            "X_SPACE_BACKOFF_SECONDS": "10",  # clamped to 60
            "X_GRAPHQL_USER_QUERY_ID": "USER_QID",
            "X_GRAPHQL_SPACE_QUERY_ID": "SPACE_QID",
        }
        with patch.dict(os.environ, env, clear=True):
            cfg = Config.from_env()
        self.assertTrue(cfg.enable_x_spaces)
        self.assertEqual(
            cfg.x_space_urls,
            ("https://x.com/i/spaces/1aaaabbbbcccc", "https://x.com/i/spaces/1ddddeeeeffff"),
        )
        self.assertEqual(cfg.x_space_accounts, ("host1", "host2", "host3"))
        self.assertEqual(str(cfg.x_cookies_file).replace("\\", "/"), "/tmp/x_cookies.txt")
        self.assertEqual(cfg.x_space_poll_min_seconds, 90)
        self.assertEqual(cfg.x_space_poll_max_seconds, 90)
        self.assertEqual(cfg.x_space_max_concurrent, 4)
        self.assertEqual(cfg.x_space_live_retries, 3)
        self.assertEqual(cfg.x_space_live_retry_delay_seconds, 15)
        self.assertEqual(cfg.x_space_replay_check_minutes, 7)
        self.assertEqual(cfg.x_space_replay_check_max, 4)
        self.assertEqual(cfg.x_space_backoff_seconds, 60)
        self.assertEqual(cfg.x_graphql_user_query_id, "USER_QID")
        self.assertEqual(cfg.x_graphql_space_query_id, "SPACE_QID")


if __name__ == "__main__":
    unittest.main()
