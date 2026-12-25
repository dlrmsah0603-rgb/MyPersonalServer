from __future__ import annotations

import asyncio
import errno
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from home_archive.archiver import (
    Archiver,
    CookieAuthError,
    StorageUnavailableError,
    atomic_move_file,
    ensure_storage_ready,
    extract_youtube_video_id,
    format_cookie_status,
    is_auth_error,
    normalize,
    parse_cancel_target,
    parse_progress_line,
    remux_to_mp4,
    validate_youtube_channel_url,
)
from home_archive.config import Config
from home_archive.database import ArchiveDB


def _completed(args: list[str], returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=args, returncode=returncode, stdout=stdout, stderr=stderr)


class HelperTests(unittest.TestCase):
    def test_normalize(self) -> None:
        self.assertEqual(normalize("Ｈｅｌｌｏ, 홍길동!"), "hello홍길동")

    def test_extract_youtube_video_id_valid_and_invalid(self) -> None:
        vid = "dQw4w9WgXcQ"
        valid_urls = [
            f"https://www.youtube.com/watch?v={vid}",
            f"https://youtube.com/watch?v={vid}&t=10",
            f"https://m.youtube.com/shorts/{vid}",
            f"https://www.youtube.com/live/{vid}",
            f"https://youtu.be/{vid}?si=abc",
            f"https://music.youtube.com/watch?v={vid}",
        ]
        for url in valid_urls:
            self.assertEqual(extract_youtube_video_id(url), vid, url)

        invalid_urls = [
            f"https://evil.example/youtube.com/watch?v={vid}",
            f"https://youtube.com.evil.example/watch?v={vid}",
            f"javascript:youtube.com/watch?v={vid}",
            "https://www.youtube.com/watch?v=short",
            "https://www.youtube.com/@channel",
        ]
        for url in invalid_urls:
            with self.assertRaises(ValueError, msg=url):
                extract_youtube_video_id(url)

    def test_validate_youtube_channel_url(self) -> None:
        self.assertEqual(
            validate_youtube_channel_url("https://www.youtube.com/@IRyS/streams"),
            "https://www.youtube.com/@IRyS",
        )
        self.assertEqual(
            validate_youtube_channel_url("https://youtube.com/channel/UC123456/videos/"),
            "https://www.youtube.com/channel/UC123456",
        )
        with self.assertRaises(ValueError):
            validate_youtube_channel_url("https://evil.example/@IRyS")
        with self.assertRaises(ValueError):
            validate_youtube_channel_url("https://www.youtube.com/watch?v=dQw4w9WgXcQ")

    def test_parse_cancel_target(self) -> None:
        self.assertEqual(parse_cancel_target("all"), "all")
        self.assertEqual(parse_cancel_target("  ALL "), "all")
        self.assertEqual(parse_cancel_target("dQw4w9WgXcQ"), "dQw4w9WgXcQ")
        self.assertEqual(
            parse_cancel_target("https://youtu.be/dQw4w9WgXcQ?t=10"),
            "dQw4w9WgXcQ",
        )
        for bad in ("", "   ", "short", "https://evil.example/watch?v=dQw4w9WgXcQ"):
            with self.assertRaises(ValueError, msg=bad):
                parse_cancel_target(bad)

    def test_parse_progress_line(self) -> None:
        self.assertEqual(
            parse_progress_line("[download]  45.2% of ~1.23GiB at  4.56MiB/s ETA 02:34"),
            "45.2% · 4.56MiB/s · ETA 02:34",
        )
        self.assertEqual(
            parse_progress_line("[download] 100% of 50.00MiB at Unknown ETA Unknown"),
            "100%",
        )
        self.assertEqual(
            parse_progress_line("frame=1200 fps=30 q=-1.0 size=12345kB time=00:12:34.56 bitrate=1234.5kbits/s"),
            "00:12:34",
        )
        self.assertIsNone(parse_progress_line("[youtube] Extracting URL"))

    def test_remux_to_mp4_success_and_mkv_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            mkv = root / "sample.mkv"
            mkv.write_bytes(b"mkv-data")

            def ok_ffmpeg(cmd: list[str], *, timeout: int | None = None):
                Path(cmd[-1]).write_bytes(b"mp4-data")
                return _completed(cmd, returncode=0)

            out = remux_to_mp4(mkv, exec_fn=ok_ffmpeg)
            self.assertEqual(out.suffix, ".mp4")
            self.assertEqual(out.read_bytes(), b"mp4-data")
            self.assertFalse(mkv.exists())

            mkv2 = root / "vp9.mkv"
            mkv2.write_bytes(b"vp9-mkv-data")

            def fail_ffmpeg(cmd: list[str], *, timeout: int | None = None):
                return _completed(cmd, returncode=1, stderr="codec not supported in mp4")

            fallback = remux_to_mp4(mkv2, exec_fn=fail_ffmpeg)
            self.assertEqual(fallback, mkv2)
            self.assertTrue(mkv2.exists())

    def test_is_auth_error(self) -> None:
        self.assertTrue(is_auth_error("ERROR: Sign in to confirm your age"))
        self.assertTrue(is_auth_error("Join this channel to get access to members-only content"))
        self.assertTrue(is_auth_error("HTTP Error 403: Forbidden"))
        self.assertFalse(is_auth_error("ERROR: Unable to download webpage: timed out"))

    def test_format_cookie_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(format_cookie_status(None), "설정되지 않음")
            missing = Path(tmp) / "missing.txt"
            self.assertEqual(format_cookie_status(missing), "파일 없음")
            cookie = Path(tmp) / "cookies.txt"
            cookie.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
            text = format_cookie_status(cookie)
            self.assertIn("설정됨", text)
            self.assertIn("UTC", text)

    def test_ensure_storage_ready_sentinel(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "work"
            with self.assertRaises(StorageUnavailableError):
                ensure_storage_ready(target, sentinel_name=".mount_ok")
            (Path(tmp) / ".mount_ok").write_text("ok", encoding="utf-8")
            ensure_storage_ready(target, sentinel_name=".mount_ok")
            self.assertTrue(target.is_dir())

    def test_atomic_move_file_same_device_and_exdev_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src_dir = Path(tmp) / "src"
            dst_dir = Path(tmp) / "dst"
            src_dir.mkdir()
            source = src_dir / "abc.mkv"
            source.write_bytes(b"video-bytes-12345")

            # Same-device move
            moved = atomic_move_file(source, dst_dir)
            self.assertEqual(moved.read_bytes(), b"video-bytes-12345")
            self.assertFalse(source.exists())

            # Forced EXDEV cross-device fallback
            source2 = src_dir / "def.mkv"
            source2.write_bytes(b"cross-device-payload")
            with patch.object(Path, "replace", autospec=True) as mock_replace:
                def side_effect(path_obj: Path, target_obj: Path) -> Path:
                    if path_obj == source2:
                        raise OSError(errno.EXDEV, "Invalid cross-device link")
                    return os.replace(path_obj, target_obj) or target_obj

                mock_replace.side_effect = side_effect
                moved2 = atomic_move_file(source2, dst_dir)
            self.assertEqual(moved2.read_bytes(), b"cross-device-payload")
            self.assertFalse(source2.exists())
            self.assertEqual(list(dst_dir.glob("*.moving.tmp")), [])

    def test_atomic_move_cleans_tmp_on_copy_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src_dir = Path(tmp) / "src"
            dst_dir = Path(tmp) / "dst"
            src_dir.mkdir()
            source = src_dir / "fail.mkv"
            source.write_bytes(b"payload")

            real_stat = Path.stat

            def fake_stat(self_path: Path, *args, **kwargs):
                st = real_stat(self_path, *args, **kwargs)
                if self_path == source:
                    return SimpleNamespace(st_dev=1, st_size=st.st_size, st_mode=st.st_mode, st_mtime=st.st_mtime)
                if self_path == dst_dir:
                    return SimpleNamespace(st_dev=2, st_size=st.st_size, st_mode=st.st_mode, st_mtime=st.st_mtime)
                return st

            with (
                patch.object(Path, "stat", fake_stat),
                patch("home_archive.archiver.shutil.copyfileobj", side_effect=OSError("disk full")),
            ):
                with self.assertRaises(OSError):
                    atomic_move_file(source, dst_dir)

            self.assertTrue(source.exists())
            self.assertEqual(list(dst_dir.glob("*.moving.tmp")), [])


class ArchiverTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        root = Path(self.tmpdir.name)
        self.work_dir = root / "work"
        self.archive_dir = root / "archive"
        self.work_dir.mkdir()
        self.archive_dir.mkdir()
        self.db = ArchiveDB(root / "archive.sqlite3")
        self.cookies = root / "cookies.txt"
        self.cookies.write_text("# cookies\n", encoding="utf-8")
        self.config = Config(
            token="tok",
            allowed_user_ids=frozenset({1}),
            channels=("https://www.youtube.com/@owner", "https://www.youtube.com/@other"),
            owner_channels=frozenset({"https://www.youtube.com/@owner"}),
            keywords=("홍길동",),
            work_dir=self.work_dir,
            archive_dir=self.archive_dir,
            database_path=root / "archive.sqlite3",
            cookies_file=self.cookies,
            poll_interval_minutes=30,
            update_interval_hours=168,
            min_free_gb=1,
            work_min_free_gb=1,
            archive_min_free_gb=1,
            scan_playlist_limit=15,
            max_retry_count=2,
            retry_base_minutes=10,
            orphan_max_age_hours=24,
            seed_existing_on_first_scan=False,
        )
        self.alerts: list[str] = []

        async def record_alert(msg: str) -> None:
            self.alerts.append(msg)

        self.archiver = Archiver(self.config, self.db, on_alert=record_alert)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_scan_channel_respects_limit_and_defers_metadata_errors(self) -> None:
        calls: list[list[str]] = []

        def fake_exec(cmd: list[str], *, timeout: int | None = None):
            calls.append(cmd)
            if "--flat-playlist" in cmd:
                if "@owner" in cmd[-1]:
                    return _completed(cmd, stdout=json.dumps({"entries": [{"id": "own00000001", "title": "Owner Vid"}]}))
                return _completed(cmd, stdout=json.dumps({
                    "entries": [
                        {"id": "oth00000001", "title": "Transient Err"},
                        {"id": "oth00000002", "title": "Match"},
                        {"id": "oth00000003", "title": "No Match"},
                    ]
                }))
            url = cmd[-1]
            if url.endswith("oth00000001"):
                return _completed(cmd, returncode=1, stderr="HTTP Error 429")
            if url.endswith("oth00000002"):
                return _completed(cmd, stdout=json.dumps({"title": "Clip", "description": "출연: 홍길동", "tags": []}))
            return _completed(cmd, stdout=json.dumps({"title": "Other", "description": "nothing", "tags": []}))

        with patch.object(self.archiver, "_exec", side_effect=fake_exec):
            added = asyncio.run(self.archiver.scan())

        self.assertEqual(added, 2)
        self.assertTrue(any("--playlist-end" in c and "15" in c for c in calls))
        self.assertEqual(self.db.get_video("own00000001")["status"], "queued")
        self.assertIsNone(self.db.get_video("oth00000001"))  # deferred, NOT skipped
        self.assertEqual(self.db.get_video("oth00000002")["status"], "queued")
        self.assertEqual(self.db.get_video("oth00000003")["status"], "skipped")

    def test_download_does_not_use_cookies_for_non_auth_error(self) -> None:
        calls: list[list[str]] = []

        def fake_exec(cmd: list[str], *, timeout: int | None = None):
            calls.append(cmd)
            return _completed(cmd, returncode=1, stderr="ERROR: network timed out")

        with patch.object(self.archiver, "_exec", side_effect=fake_exec):
            with self.assertRaises(Exception):
                self.archiver._download("vid00000010")
        download_calls = [c for c in calls if "--dump-single-json" not in c]
        self.assertEqual(len(download_calls), 1)
        self.assertNotIn("--cookies", download_calls[0])

    def test_download_retries_with_cookies_and_alerts_on_auth_failure(self) -> None:
        calls: list[list[str]] = []

        def fake_exec(cmd: list[str], *, timeout: int | None = None):
            calls.append(cmd)
            return _completed(cmd, returncode=1, stderr="ERROR: Sign in to confirm your age")

        self.db.mark_queued("vid00000011", "Age Restricted", "ch")
        with (
            patch.object(self.archiver, "_exec", side_effect=fake_exec),
            patch("home_archive.archiver.shutil.disk_usage", return_value=SimpleNamespace(free=100 * 1024**3, total=500 * 1024**3)),
        ):
            done = asyncio.run(self.archiver.process_queue(limit=1))

        self.assertEqual(done, 0)
        download_calls = [c for c in calls if "--dump-single-json" not in c]
        self.assertEqual(len(download_calls), 2)
        self.assertNotIn("--cookies", download_calls[0])
        self.assertIn("--cookies", download_calls[1])
        self.assertTrue(any("쿠키 인증 오류" in msg for msg in self.alerts))

    def test_download_moves_completed_file_and_ignores_temp_in_archive(self) -> None:
        vid = "vid00000012"
        existing_dir = self.archive_dir / vid[:2]
        existing_dir.mkdir(parents=True)
        (existing_dir / f"{vid}.mkv.part").write_bytes(b"incomplete")

        def fake_exec(cmd: list[str], *, timeout: int | None = None):
            if "--dump-single-json" in cmd:
                return _completed(
                    cmd,
                    stdout=json.dumps({
                        "title": "Good Video",
                        "channel": "IRyS Ch.",
                        "upload_date": "20261220",
                        "is_live": False,
                        "was_live": False,
                    }),
                )
            if cmd[0] == "ffmpeg":
                Path(cmd[-1]).write_bytes(b"remuxed-video")
                return _completed(cmd, returncode=0)
            (self.work_dir / f"{vid}.mkv").write_bytes(b"complete-video")
            return _completed(cmd, returncode=0)

        self.db.mark_queued(vid, "Good Video", "ch")
        with (
            patch.object(self.archiver, "_exec", side_effect=fake_exec),
            patch("home_archive.archiver.shutil.disk_usage", return_value=SimpleNamespace(free=100 * 1024**3, total=500 * 1024**3)),
        ):
            done = asyncio.run(self.archiver.process_queue(limit=1))

        self.assertEqual(done, 1)
        row = self.db.get_video(vid)
        assert row is not None
        self.assertEqual(row["status"], "completed")
        saved = Path(str(row["file_path"]))
        self.assertEqual(saved.parent.name, "VideoRyS")
        self.assertEqual(saved.name, "[IRyS Ch] 2026-12-20 Good Video.mp4")
        self.assertEqual(saved.read_bytes(), b"remuxed-video")
        self.assertFalse((self.work_dir / f"{vid}.mkv").exists())

    def test_scan_seeds_existing_videos_on_first_run(self) -> None:
        self.archiver.config = Config(**{**self.config.__dict__, "seed_existing_on_first_scan": True})

        def fake_exec(cmd: list[str], *, timeout: int | None = None):
            if "--flat-playlist" in cmd:
                if "@owner" in cmd[-1]:
                    return _completed(cmd, stdout=json.dumps({"entries": [{"id": "old00000001", "title": "Old"}]}))
                return _completed(cmd, stdout=json.dumps({"entries": []}))
            raise AssertionError(f"Unexpected command during seeding: {cmd}")

        with patch.object(self.archiver, "_exec", side_effect=fake_exec):
            added = asyncio.run(self.archiver.scan())

        self.assertEqual(added, 0)
        self.assertEqual(self.db.get_video("old00000001")["status"], "seeded")
        self.assertTrue(self.db.is_channel_seeded("https://www.youtube.com/@owner"))

    def test_download_classifies_was_live_into_iryshow_and_mkv_fallback(self) -> None:
        vid = "liv00000022"

        def fake_exec(cmd: list[str], *, timeout: int | None = None):
            if "--dump-single-json" in cmd:
                return _completed(
                    cmd,
                    stdout=json.dumps({
                        "title": "Night Karaoke",
                        "channel": "IRyS Ch.",
                        "upload_date": "20261219",
                        "was_live": True,
                    }),
                )
            if cmd[0] == "ffmpeg":
                return _completed(cmd, returncode=1, stderr="incompatible codec")
            (self.work_dir / f"{vid}.mkv").write_bytes(b"vp9-live")
            return _completed(cmd, returncode=0)

        with patch.object(self.archiver, "_exec", side_effect=fake_exec):
            saved = self.archiver._download(vid)

        self.assertEqual(saved.parent.name, "IRyShow")
        self.assertEqual(saved.name, "[IRyS Ch] 2026-12-19 Night Karaoke.mkv")
        self.assertEqual(saved.read_bytes(), b"vp9-live")

    def test_permanent_failed_appends_gemini_summary(self) -> None:
        self.archiver.config = Config(**{
            **self.config.__dict__,
            "max_retry_count": 0,
            "gemini_api_key": "AIzaSyTest12345678901234567890",
        })
        long_err = "ERROR: " + ("something broke badly " * 20)
        self.db.mark_queued("err00000001", "Broken", "ch")

        def fake_exec(cmd: list[str], *, timeout: int | None = None):
            if "--dump-single-json" in cmd:
                return _completed(cmd, stdout=json.dumps({"title": "Broken"}))
            return _completed(cmd, returncode=1, stderr=long_err)

        with (
            patch.object(self.archiver, "_exec", side_effect=fake_exec),
            patch("home_archive.archiver.shutil.disk_usage", return_value=SimpleNamespace(free=100 * 1024**3, total=500 * 1024**3)),
            patch("home_archive.archiver.summarize_error_log", return_value="핵심 원인 요약"),
        ):
            done = asyncio.run(self.archiver.process_queue(limit=1))

        self.assertEqual(done, 0)
        self.assertTrue(any("요약: 핵심 원인 요약" in msg for msg in self.alerts))

    def test_process_queue_enforces_separate_disk_thresholds(self) -> None:
        self.config = Config(**{**self.config.__dict__, "work_min_free_gb": 30, "archive_min_free_gb": 400})
        self.archiver.config = self.config
        self.db.mark_queued("vid00000013", "Big Video", "ch")

        def fake_usage(path: Path):
            if path == self.work_dir:
                return SimpleNamespace(free=100 * 1024**3, total=200 * 1024**3)
            return SimpleNamespace(free=350 * 1024**3, total=4000 * 1024**3)

        with patch("home_archive.archiver.shutil.disk_usage", side_effect=fake_usage):
            done = asyncio.run(self.archiver.process_queue(limit=1))

        self.assertEqual(done, 0)
        self.assertTrue(any("여유 공간 부족" in msg for msg in self.alerts))
        self.assertEqual(self.db.get_video("vid00000013")["status"], "queued")

    def test_process_queue_aborts_when_sentinel_missing(self) -> None:
        self.archiver.config = Config(**{**self.config.__dict__, "archive_mount_sentinel": ".mount_ok"})
        self.db.mark_queued("vid00000014", "Unmounted", "ch")
        done = asyncio.run(self.archiver.process_queue(limit=1))
        self.assertEqual(done, 0)
        self.assertTrue(any("저장소 접근 불가" in msg for msg in self.alerts))

    def test_cleanup_orphans_preserves_protected_and_recent(self) -> None:
        self.db.mark_queued("keep0000001", "Queued", "ch")
        old_time = time.time() - 48 * 3600

        orphan = self.work_dir / "gone0000001.f137.mp4.part"
        orphan.write_bytes(b"old-orphan")
        os.utime(orphan, (old_time, old_time))

        protected = self.work_dir / "keep0000001.f137.mp4.part"
        protected.write_bytes(b"active-part")
        os.utime(protected, (old_time, old_time))

        recent = self.work_dir / "new00000001.part"
        recent.write_bytes(b"recent-part")

        removed = self.archiver.cleanup_orphans()
        self.assertEqual(removed, 1)
        self.assertFalse(orphan.exists())
        self.assertTrue(protected.exists())
        self.assertTrue(recent.exists())

    def test_rescan_skipped_requeues_matching_videos(self) -> None:
        self.db.mark_skipped("skp00000001", "Skipped Vid", "https://www.youtube.com/@other")
        self.archiver.config = Config(**{**self.config.__dict__, "keywords": ("신규키워드",)})

        def fake_exec(cmd: list[str], *, timeout: int | None = None):
            return _completed(cmd, stdout=json.dumps({"title": "Skipped Vid", "description": "신규키워드 포함", "tags": []}))

        with patch.object(self.archiver, "_exec", side_effect=fake_exec):
            checked, requeued = asyncio.run(self.archiver.rescan_skipped())

        self.assertEqual((checked, requeued), (1, 1))
        self.assertEqual(self.db.get_video("skp00000001")["status"], "queued")

    def test_update_ytdlp_async_lock_and_results(self) -> None:
        versions = iter(["2025.01.01", "2026.03.17", "2026.03.17", "2026.03.17", "2026.03.17"])

        def fake_exec(cmd: list[str], *, timeout: int | None = None):
            if "--version" in cmd:
                return _completed(cmd, stdout=next(versions) + "\n")
            if "fail" in self.archiver.config.ytdlp_update_cmd:
                return _completed(cmd, returncode=1, stderr="pip failed")
            return _completed(cmd, stdout="Successfully installed yt-dlp\n")

        with patch.object(self.archiver, "_exec", side_effect=fake_exec):
            r_updated = asyncio.run(self.archiver.update_ytdlp())
            self.assertEqual(r_updated.status, "updated")
            self.assertEqual(r_updated.message, "2025.01.01 → 2026.03.17")
            self.assertFalse(self.archiver.lock.locked())

            r_unchanged = asyncio.run(self.archiver.update_ytdlp())
            self.assertEqual(r_unchanged.status, "unchanged")

            self.archiver.config = Config(**{**self.config.__dict__, "ytdlp_update_cmd": "fail-cmd"})
            r_failed = asyncio.run(self.archiver.update_ytdlp())
            self.assertEqual(r_failed.status, "failed")
            self.assertTrue(any("업데이트 실패" in msg for msg in self.alerts))

        # Busy DB returns skipped without error
        self.db.mark_downloading("busy0000001", "Busy", "ch")
        r_skipped = asyncio.run(self.archiver.update_ytdlp())
        self.assertEqual(r_skipped.status, "skipped")

    def test_download_raises_cookie_auth_error_without_cookie_file(self) -> None:
        self.archiver.config = Config(**{**self.config.__dict__, "cookies_file": None})

        def fake_exec(cmd: list[str], *, timeout: int | None = None):
            return _completed(cmd, returncode=1, stderr="ERROR: Private video")

        with patch.object(self.archiver, "_exec", side_effect=fake_exec):
            with self.assertRaises(CookieAuthError):
                self.archiver._download("prv00000001")

    def test_cancel_queued_removes_temp_files(self) -> None:
        vid = "can00000001"
        self.db.mark_queued(vid, "Cancel Me", "ch")
        part_file = self.work_dir / f"{vid}.mkv.part"
        part_file.write_bytes(b"partial")

        self.assertEqual(self.archiver.cancel(vid), "queued")
        self.assertEqual(self.db.get_video(vid)["status"], "cancelled")
        self.assertFalse(part_file.exists())
        self.assertIsNone(self.archiver.cancel("nonexist001"))

    def test_cancel_active_download_cleans_work_and_skips_archive(self) -> None:
        vid = "act00000010"
        self.db.mark_queued(vid, "Active Cancel", "ch")

        def fake_exec(cmd: list[str], *, timeout: int | None = None):
            if "--dump-single-json" in cmd:
                return _completed(cmd, stdout=json.dumps({"title": "Active Cancel", "channel": "Ch"}))
            # Create partial work file and trigger cancel mid-download.
            (self.work_dir / f"{vid}.mkv.part").write_bytes(b"partial")
            (self.work_dir / f"{vid}.mkv").write_bytes(b"incomplete-final")
            self.assertEqual(self.archiver.cancel(vid), "downloading")
            return _completed(cmd, returncode=0)

        with (
            patch.object(self.archiver, "_exec", side_effect=fake_exec),
            patch(
                "home_archive.archiver.shutil.disk_usage",
                return_value=SimpleNamespace(free=100 * 1024**3, total=500 * 1024**3),
            ),
        ):
            done = asyncio.run(self.archiver.process_queue(limit=1))

        self.assertEqual(done, 0)
        self.assertEqual(self.db.get_video(vid)["status"], "cancelled")
        self.assertIsNone(self.archiver.last_error)
        self.assertEqual(list(self.work_dir.glob(f"{vid}.*")), [])
        self.assertEqual(list(self.archive_dir.rglob("*")), [])

    def test_cancel_second_item_during_batch_and_cancel_all(self) -> None:
        v1 = "bat00000001"
        v2 = "bat00000002"
        self.db.mark_queued(v1, "First", "ch")
        self.db.mark_queued(v2, "Second", "ch")
        (self.work_dir / f"{v2}.part").write_bytes(b"tmp")

        def fake_exec(cmd: list[str], *, timeout: int | None = None):
            if "--dump-single-json" in cmd:
                return _completed(cmd, stdout=json.dumps({"title": "First", "channel": "Ch"}))
            if cmd[0] == "ffmpeg":
                Path(cmd[-1]).write_bytes(b"mp4-ok")
                return _completed(cmd, returncode=0)
            # While v1 downloads, cancel v2 in queue.
            self.assertEqual(self.archiver.cancel(v2), "queued")
            (self.work_dir / f"{v1}.mkv").write_bytes(b"mkv-ok")
            return _completed(cmd, returncode=0)

        with (
            patch.object(self.archiver, "_exec", side_effect=fake_exec),
            patch(
                "home_archive.archiver.shutil.disk_usage",
                return_value=SimpleNamespace(free=100 * 1024**3, total=500 * 1024**3),
            ),
        ):
            done = asyncio.run(self.archiver.process_queue(limit=2))

        self.assertEqual(done, 1)
        self.assertEqual(self.db.get_video(v1)["status"], "completed")
        self.assertEqual(self.db.get_video(v2)["status"], "cancelled")
        self.assertFalse((self.work_dir / f"{v2}.part").exists())

        # cancel_all test
        self.db.mark_queued("all00000001", "All 1", "ch")
        self.db.mark_queued("all00000002", "All 2", "ch")
        (self.work_dir / "all00000001.part").write_bytes(b"p1")
        active_cnt, queued_cnt = self.archiver.cancel_all()
        self.assertEqual((active_cnt, queued_cnt), (0, 2))
        self.assertFalse((self.work_dir / "all00000001.part").exists())

    def test_probe_and_format_media_info(self) -> None:
        from home_archive.archiver import format_media_info, probe_video_media_info

        media = self.archive_dir / "sample.mp4"
        media.write_bytes(b"mp4")

        def ok_1080p60(cmd, timeout=15):
            return _completed(
                cmd,
                stdout='{"streams":[{"width":1920,"height":1080,"avg_frame_rate":"60/1","r_frame_rate":"60/1"}]}',
            )

        res, fps = probe_video_media_info(media, exec_fn=ok_1080p60)
        self.assertEqual((res, fps), ("1080p", 60.0))
        self.assertEqual(format_media_info(res, fps), "1080p/60fps")

        # Vertical video uses short side and falls back to r_frame_rate when avg_frame_rate is 0/0.
        def vertical_fallback(cmd, timeout=15):
            return _completed(
                cmd,
                stdout='{"streams":[{"width":1080,"height":1920,"avg_frame_rate":"0/0","r_frame_rate":"30000/1001"}]}',
            )

        res2, fps2 = probe_video_media_info(media, exec_fn=vertical_fallback)
        self.assertEqual((res2, fps2), ("1080p", 29.97))
        self.assertEqual(format_media_info(res2, fps2), "1080p/29.97fps")

        # Partial and empty formatting
        self.assertEqual(format_media_info("720p", None), "720p")
        self.assertEqual(format_media_info(None, 30.0), "30fps")
        self.assertIsNone(format_media_info(None, None))

        # Missing file or ffprobe failure
        self.assertEqual(probe_video_media_info(self.archive_dir / "missing.mp4"), (None, None))
        self.assertEqual(
            probe_video_media_info(media, exec_fn=lambda cmd, timeout=15: _completed(cmd, returncode=1)),
            (None, None),
        )


if __name__ == "__main__":
    unittest.main()
