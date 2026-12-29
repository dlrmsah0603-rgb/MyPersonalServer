from __future__ import annotations

import asyncio
import importlib
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from home_archive.archiver import Archiver, UpdateResult
from home_archive.config import Config
from home_archive.database import ArchiveDB


def _install_discord_stubs() -> dict[str, types.ModuleType | None]:
    names = ("discord", "discord.app_commands", "discord.ext", "discord.ext.commands", "discord.ext.tasks")
    saved = {name: sys.modules.get(name) for name in names}

    discord_mod = types.ModuleType("discord")

    class _Intents:
        @staticmethod
        def none():
            return object()

    class _Object:
        def __init__(self, id: int) -> None:
            self.id = id

    class _Interaction:
        pass

    class _Attachment:
        pass

    discord_mod.Intents = _Intents  # type: ignore[attr-defined]
    discord_mod.Object = _Object  # type: ignore[attr-defined]
    discord_mod.Interaction = _Interaction  # type: ignore[attr-defined]
    discord_mod.Attachment = _Attachment  # type: ignore[attr-defined]

    app_commands_mod = types.ModuleType("discord.app_commands")
    app_commands_mod.describe = lambda **kwargs: (lambda fn: fn)  # type: ignore[attr-defined]

    ext_mod = types.ModuleType("discord.ext")
    commands_mod = types.ModuleType("discord.ext.commands")

    class _Tree:
        def __init__(self) -> None:
            self.commands: dict[str, object] = {}

        def command(self, name: str, description: str = ""):
            def decorator(fn):
                self.commands[name] = fn
                return fn
            return decorator

        def copy_global_to(self, guild):
            pass

        async def sync(self, guild=None):
            return []

    class _Bot:
        def __init__(self, command_prefix="!", intents=None) -> None:
            self.tree = _Tree()

        async def wait_until_ready(self):
            pass

        async def close(self):
            pass

    commands_mod.Bot = _Bot  # type: ignore[attr-defined]

    tasks_mod = types.ModuleType("discord.ext.tasks")

    class _Loop:
        def __init__(self, fn) -> None:
            self.fn = fn
            self.interval_minutes = None

        def __get__(self, obj, objtype=None):
            if obj is None:
                return self
            bound = _Loop(lambda: self.fn(obj))
            bound.interval_minutes = self.interval_minutes
            return bound

        def __call__(self, *args, **kwargs):
            return self.fn(*args, **kwargs)

        def change_interval(self, *, minutes: int | None = None, seconds: int | None = None):
            self.interval_minutes = minutes
            self.interval_seconds = seconds

        def start(self):
            pass

        def cancel(self):
            pass

        def before_loop(self, fn):
            return fn

    tasks_mod.loop = lambda **kwargs: (lambda fn: _Loop(fn))  # type: ignore[attr-defined]

    discord_mod.app_commands = app_commands_mod  # type: ignore[attr-defined]
    discord_mod.ext = ext_mod  # type: ignore[attr-defined]
    ext_mod.commands = commands_mod  # type: ignore[attr-defined]
    ext_mod.tasks = tasks_mod  # type: ignore[attr-defined]

    sys.modules["discord"] = discord_mod
    sys.modules["discord.app_commands"] = app_commands_mod
    sys.modules["discord.ext"] = ext_mod
    sys.modules["discord.ext.commands"] = commands_mod
    sys.modules["discord.ext.tasks"] = tasks_mod
    return saved


def _restore_modules(saved: dict[str, types.ModuleType | None]) -> None:
    for name, mod in saved.items():
        if mod is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = mod


class _FakeResponse:
    def __init__(self) -> None:
        self._done = False
        self.messages: list[str] = []

    def is_done(self) -> bool:
        return self._done

    async def send_message(self, content: str, ephemeral: bool = False) -> None:
        self._done = True
        self.messages.append(content)

    async def defer(self, ephemeral: bool = False) -> None:
        self._done = True


class _FakeFollowup:
    def __init__(self) -> None:
        self.messages: list[str] = []

    async def send(self, content: str, ephemeral: bool = False) -> None:
        self.messages.append(content)


class _FakeInteraction:
    def __init__(self, user_id: int = 1) -> None:
        self.user = types.SimpleNamespace(id=user_id)
        self.response = _FakeResponse()
        self.followup = _FakeFollowup()

    @property
    def last_message(self) -> str:
        if self.followup.messages:
            return self.followup.messages[-1]
        return self.response.messages[-1]


class BotLogicTests(unittest.TestCase):
    def setUp(self) -> None:
        self._saved_modules = _install_discord_stubs()
        sys.modules.pop("home_archive.bot", None)
        self.bot_mod = importlib.import_module("home_archive.bot")
        self.tmpdir = tempfile.TemporaryDirectory()
        root = Path(self.tmpdir.name)
        self.work_dir = root / "work"
        self.archive_dir = root / "archive"
        self.work_dir.mkdir()
        self.archive_dir.mkdir()
        self.db = ArchiveDB(root / "archive.sqlite3")
        self.config = Config(
            token="tok",
            allowed_user_ids=frozenset({1}),
            channels=("https://www.youtube.com/@owner",),
            owner_channels=frozenset({"https://www.youtube.com/@owner"}),
            keywords=("홍길동",),
            work_dir=self.work_dir,
            archive_dir=self.archive_dir,
            database_path=root / "archive.sqlite3",
            cookies_file=None,
            poll_interval_minutes=30,
            update_interval_hours=24,
            min_free_gb=1,
            work_min_free_gb=1,
            archive_min_free_gb=1,
        )
        self.archiver = Archiver(self.config, self.db)
        self.bot = self.bot_mod.create_bot(self.config, self.db, self.archiver)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()
        sys.modules.pop("home_archive.bot", None)
        _restore_modules(self._saved_modules)

    def test_keyword_helpers(self) -> None:
        vals, added = self.bot_mod.merge_keyword_add(["홍길동"], " 홍 길 동 ")
        self.assertFalse(added)
        self.assertEqual(vals, ["홍길동"])

        with self.assertRaises(ValueError):
            self.bot_mod.merge_keyword_add(["홍길동"], "a,b")
        with self.assertRaises(ValueError):
            self.bot_mod.merge_keyword_add(["홍길동"], "   ")

        vals, added = self.bot_mod.merge_keyword_add(["홍길동"], "임꺽정")
        self.assertTrue(added)
        self.assertEqual(vals, ["홍길동", "임꺽정"])

        vals, removed = self.bot_mod.merge_keyword_remove(vals, "홍길동")
        self.assertTrue(removed)
        self.assertEqual(vals, ["임꺽정"])

    def test_maintenance_update_timestamp_handling(self) -> None:
        async def noop_scan():
            return 0

        async def noop_queue():
            return 0

        self.archiver.scan = noop_scan  # type: ignore[method-assign]
        self.archiver.process_queue = noop_queue  # type: ignore[method-assign]

        async def return_skipped():
            return UpdateResult("skipped", None, None, "건너뜀: 다운로드 작업 중")

        self.archiver.update_ytdlp = return_skipped  # type: ignore[method-assign]
        asyncio.run(self.bot.maintenance())
        self.assertEqual(self.db.get_setting("last_update_epoch", ""), "")

        async def return_failed():
            return UpdateResult("failed", "1.0", None, "업데이트 실패")

        self.archiver.update_ytdlp = return_failed  # type: ignore[method-assign]
        asyncio.run(self.bot.maintenance())
        self.assertEqual(self.db.get_setting("last_update_epoch", ""), "")
        self.assertGreater(float(self.db.get_setting("next_update_retry_epoch", "0")), 0)

        # Allow retry immediately and simulate success.
        self.db.set_setting("next_update_retry_epoch", "0")

        async def return_updated():
            return UpdateResult("updated", "1.0", "2.0", "1.0 → 2.0")

        self.archiver.update_ytdlp = return_updated  # type: ignore[method-assign]
        asyncio.run(self.bot.maintenance())
        self.assertGreater(float(self.db.get_setting("last_update_epoch", "0")), 0)
        self.assertEqual(self.db.get_setting("last_update_result"), "1.0 → 2.0")

    def test_download_command_validation_and_force(self) -> None:
        cmd = self.bot.tree.commands["download"]
        scheduled: list[object] = []

        def fake_schedule(coro):
            coro.close()
            scheduled.append(coro)
            return None

        self.bot.schedule_task = fake_schedule

        bad = _FakeInteraction()
        asyncio.run(cmd(bad, "https://evil.example/youtube.com/watch?v=dQw4w9WgXcQ"))
        self.assertIn("YouTube", bad.last_message)

        vid = "dQw4w9WgXcQ"
        self.db.mark_completed(vid, "Done", "ch")
        done_ix = _FakeInteraction()
        asyncio.run(cmd(done_ix, f"https://youtu.be/{vid}"))
        self.assertIn("이미 완료", done_ix.last_message)
        self.assertEqual(len(scheduled), 0)

        force_ix = _FakeInteraction()
        asyncio.run(cmd(force_ix, f"https://youtu.be/{vid}", True))
        self.assertIn("대기열에 추가", force_ix.last_message)
        self.assertEqual(self.db.get_video(vid)["status"], "queued")
        self.assertEqual(len(scheduled), 1)

        # Failed item can be re-queued without force.
        vid2 = "abcDEF12345"
        self.db.mark_failed(vid2, "Failed Vid", "ch", "err", max_retries=2, base_backoff_minutes=10)
        retry_ix = _FakeInteraction()
        asyncio.run(cmd(retry_ix, f"https://www.youtube.com/watch?v={vid2}"))
        self.assertIn("대기열에 추가", retry_ix.last_message)
        self.assertEqual(self.db.get_video(vid2)["status"], "queued")

    def test_status_handles_unmounted_drive(self) -> None:
        status_cmd = self.bot.tree.commands["status"]
        ix = _FakeInteraction()
        with patch("home_archive.bot.shutil.disk_usage", side_effect=OSError("no mount")):
            asyncio.run(status_cmd(ix))
        self.assertIn("마운트 안 됨", ix.last_message)
        self.assertIn("라이브 녹화:", ix.last_message)
        self.assertIn("메일 릴레이:", ix.last_message)

    def test_channel_commands_persist_and_validate(self) -> None:
        add_cmd = self.bot.tree.commands["channel_add"]
        list_cmd = self.bot.tree.commands["channels"]
        remove_cmd = self.bot.tree.commands["channel_remove"]

        bad_ix = _FakeInteraction()
        asyncio.run(add_cmd(bad_ix, "https://evil.example/@bad"))
        self.assertIn("YouTube", bad_ix.last_message)

        add_ix = _FakeInteraction()
        asyncio.run(add_cmd(add_ix, "https://www.youtube.com/@NewCh/videos", True, False))
        self.assertIn("저장했습니다", add_ix.last_message)
        self.assertTrue(self.db.is_channel_seeded("https://www.youtube.com/@NewCh"))

        channels, owners = self.db.load_channels()
        self.assertIn("https://www.youtube.com/@NewCh", channels)
        self.assertIn("https://www.youtube.com/@NewCh", owners)

        list_ix = _FakeInteraction()
        asyncio.run(list_cmd(list_ix))
        self.assertIn("[본인] https://www.youtube.com/@NewCh", list_ix.last_message)

        rem_ix = _FakeInteraction()
        asyncio.run(remove_cmd(rem_ix, "https://www.youtube.com/@NewCh"))
        self.assertIn("삭제했습니다", rem_ix.last_message)
        channels_after, _ = self.db.load_channels()
        self.assertNotIn("https://www.youtube.com/@NewCh", channels_after)

    def test_cookie_validation_and_update_command(self) -> None:
        cookie_path = Path(self.tmpdir.name) / "cookies.txt"
        self.bot.config = Config(**{**self.config.__dict__, "cookies_file": cookie_path})
        self.archiver.config = self.bot.config
        bot2 = self.bot_mod.create_bot(self.bot.config, self.db, self.archiver)
        cmd = bot2.tree.commands["cookie_update"]

        class _FakeAttachment:
            def __init__(self, data: bytes) -> None:
                self._data = data

            async def read(self) -> bytes:
                return self._data

        bad_ix = _FakeInteraction()
        asyncio.run(cmd(bad_ix, _FakeAttachment(b"not a cookie file")))
        self.assertIn("갱신 거부", bad_ix.last_message)
        self.assertFalse(cookie_path.exists())

        valid_payload = b"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tsecret\n"
        good_ix = _FakeInteraction()
        asyncio.run(cmd(good_ix, _FakeAttachment(valid_payload)))
        self.assertIn("안전하게 갱신", good_ix.last_message)
        self.assertNotIn(str(cookie_path), good_ix.last_message)
        self.assertEqual(cookie_path.read_bytes(), valid_payload)

    def test_queue_and_cancel_commands(self) -> None:
        from home_archive.live import LiveManager, UpcomingStream

        live_mgr = LiveManager(self.config, self.db, self.archiver)
        live_mgr.upcoming_streams["upc00000001"] = UpcomingStream(
            video_id="upc00000001",
            channel_url="https://www.youtube.com/@owner",
            channel_name="IRyS",
            title="Scheduled Show",
            scheduled_at=1_700_000_000.0,
        )
        bot = self.bot_mod.create_bot(self.config, self.db, self.archiver, live_manager=live_mgr)
        queue_cmd = bot.tree.commands["queue"]
        cancel_cmd = bot.tree.commands["cancel"]
        download_cmd = bot.tree.commands["download"]

        # Empty VOD queue still shows upcoming live stream
        q_ix = _FakeInteraction()
        asyncio.run(queue_cmd(q_ix))
        self.assertIn("upcoming", q_ix.last_message)
        self.assertIn("upc00000001", q_ix.last_message)

        # Queued VOD shows up and can be cancelled by URL
        self.db.mark_queued("que00000010", "Queue Video", "ch")
        q_ix2 = _FakeInteraction()
        asyncio.run(queue_cmd(q_ix2))
        self.assertIn("que00000010", q_ix2.last_message)

        c_ix = _FakeInteraction()
        asyncio.run(cancel_cmd(c_ix, "https://youtu.be/que00000010"))
        self.assertIn("대기열에서 취소", c_ix.last_message)
        self.assertEqual(self.db.get_video("que00000010")["status"], "cancelled")

        # Already cancelled video reports appropriate message
        c_dup = _FakeInteraction()
        asyncio.run(cancel_cmd(c_dup, "que00000010"))
        self.assertIn("이미 취소된 영상", c_dup.last_message)

        # Completed video cannot be cancelled
        self.db.mark_completed("don00000010", "Done", "ch")
        c_done = _FakeInteraction()
        asyncio.run(cancel_cmd(c_done, "don00000010"))
        self.assertIn("이미 완료된 영상", c_done.last_message)

        # Invalid target rejected
        c_bad = _FakeInteraction()
        asyncio.run(cancel_cmd(c_bad, "not-a-valid-target"))
        self.assertIn("all", c_bad.last_message)

        # Cancel all clears queued VOD and upcoming stream
        self.db.mark_queued("que00000020", "Queue 2", "ch")
        c_all = _FakeInteraction()
        asyncio.run(cancel_cmd(c_all, "all"))
        self.assertIn("대기 취소 1건", c_all.last_message)
        self.assertIn("예정 취소 1건", c_all.last_message)

        # Cancelled video can be re-queued via /download without force
        scheduled: list[object] = []

        def fake_schedule(coro):
            coro.close()
            scheduled.append(coro)
            return None

        bot.schedule_task = fake_schedule
        dl_ix = _FakeInteraction()
        asyncio.run(download_cmd(dl_ix, "https://youtu.be/que00000010"))
        self.assertIn("대기열에 추가", dl_ix.last_message)
        self.assertEqual(self.db.get_video("que00000010")["status"], "queued")
        self.assertEqual(len(scheduled), 1)

    def test_status_shows_resolution_and_fps_for_completed_videos(self) -> None:
        status_cmd = self.bot.tree.commands["status"]
        legacy_file = self.archive_dir / "legacy.mp4"
        legacy_file.write_bytes(b"fake")

        self.db.mark_completed(
            "cmp00000001",
            "Cached Video",
            "ch",
            str(self.archive_dir / "cached.mp4"),
            resolution="1080p",
            fps=60.0,
        )
        self.db.mark_completed(
            "cmp00000002",
            "Legacy Video",
            "ch",
            str(legacy_file),
        )
        self.db.mark_queued("que00000099", "Queued Video", "ch")

        ix = _FakeInteraction()
        with (
            patch("home_archive.bot.shutil.disk_usage", side_effect=OSError("no mount")),
            patch("home_archive.bot.probe_video_media_info", return_value=("1440p", 29.97)) as probe_mock,
        ):
            asyncio.run(status_cmd(ix))

        self.assertIn("최근: [completed] Cached Video — 1080p/60fps", ix.last_message)
        self.assertIn("최근: [completed] Legacy Video — 1440p/29.97fps", ix.last_message)
        self.assertIn("최근: [queued] Queued Video", ix.last_message)
        self.assertEqual(probe_mock.call_count, 1)
        legacy_row = self.db.get_video("cmp00000002")
        assert legacy_row is not None
        self.assertEqual(legacy_row["resolution"], "1440p")
        self.assertEqual(legacy_row["fps"], 29.97)

    def test_xspace_command_and_status_integration(self) -> None:
        from home_archive.x_space import XSpaceManager

        cfg = Config(**{**self.config.__dict__, "enable_x_spaces": True})
        mgr = XSpaceManager(cfg, self.db, self.archiver)
        bot = self.bot_mod.create_bot(cfg, self.db, self.archiver, x_space_manager=mgr)

        status_cmd = bot.tree.commands["status"]
        s_ix = _FakeInteraction()
        with patch("home_archive.bot.shutil.disk_usage", side_effect=OSError("no mount")):
            asyncio.run(status_cmd(s_ix))
        self.assertIn("X 스페이스:", s_ix.last_message)

        xspace_cmd = bot.tree.commands["xspace"]

        # Unauthorized user rejected.
        unauth_ix = _FakeInteraction(user_id=999)
        asyncio.run(xspace_cmd(unauth_ix, "list"))
        self.assertIn("권한이 없습니다", unauth_ix.last_message)

        # Add URL & account.
        add_url_ix = _FakeInteraction()
        asyncio.run(xspace_cmd(add_url_ix, "add", "https://twitter.com/i/spaces/1botSpaceTest1/peek"))
        self.assertIn("URL을 추가", add_url_ix.last_message)
        self.assertEqual(cfg.x_space_urls, ("https://x.com/i/spaces/1botSpaceTest1",))
        self.assertEqual(self.db.get_x_space("1botSpaceTest1")["status"], "waiting")

        # Duplicate URL rejected cleanly.
        dup_ix = _FakeInteraction()
        asyncio.run(xspace_cmd(dup_ix, "add", "https://x.com/i/spaces/1botSpaceTest1"))
        self.assertIn("이미 등록된", dup_ix.last_message)

        add_acc_ix = _FakeInteraction()
        asyncio.run(xspace_cmd(add_acc_ix, "add", "@Host_Bot"))
        self.assertIn("@host_bot", add_acc_ix.last_message)
        self.assertEqual(cfg.x_space_accounts, ("host_bot",))

        # Invalid target rejected cleanly.
        bad_ix = _FakeInteraction()
        asyncio.run(xspace_cmd(bad_ix, "add", "https://evil.example/i/spaces/1botSpaceTest1"))
        self.assertIn("x.com", bad_ix.last_message)

        # Missing target rejected cleanly.
        missing_ix = _FakeInteraction()
        asyncio.run(xspace_cmd(missing_ix, "add", None))
        self.assertIn("입력하세요", missing_ix.last_message)

        # List and status show targets & counts without leaking cookie path.
        list_ix = _FakeInteraction()
        asyncio.run(xspace_cmd(list_ix, "list"))
        self.assertIn("https://x.com/i/spaces/1botSpaceTest1", list_ix.last_message)
        self.assertIn("@host_bot", list_ix.last_message)

        st_ix = _FakeInteraction()
        asyncio.run(xspace_cmd(st_ix, "status"))
        self.assertIn("대기 중 1", st_ix.last_message)
        self.assertIn("URL 1건 · 계정 1건", st_ix.last_message)

        # Remove URL by bare ID and account by handle.
        rem_url_ix = _FakeInteraction()
        asyncio.run(xspace_cmd(rem_url_ix, "remove", "1botSpaceTest1"))
        self.assertIn("URL을 제거", rem_url_ix.last_message)
        self.assertEqual(cfg.x_space_urls, ())

        rem_acc_ix = _FakeInteraction()
        asyncio.run(xspace_cmd(rem_acc_ix, "remove", "host_bot"))
        self.assertIn("계정을 제거", rem_acc_ix.last_message)
        self.assertEqual(cfg.x_space_accounts, ())

        # Removing nonexistent item reports cleanly.
        rem_missing_ix = _FakeInteraction()
        asyncio.run(xspace_cmd(rem_missing_ix, "remove", "ghost_user"))
        self.assertIn("찾지 못했습니다", rem_missing_ix.last_message)

        # Download action validates URL and invokes manager.request_download.
        dl_missing_ix = _FakeInteraction()
        asyncio.run(xspace_cmd(dl_missing_ix, "download", None))
        self.assertIn("URL", dl_missing_ix.last_message)

        dl_bad_ix = _FakeInteraction()
        asyncio.run(xspace_cmd(dl_bad_ix, "download", "https://evil.example/i/spaces/1botSpaceTest2"))
        self.assertIn("x.com", dl_bad_ix.last_message)

        dl_ok_ix = _FakeInteraction()
        called_urls: list[str] = []

        async def fake_request_download(url: str) -> tuple[str, str]:
            called_urls.append(url)
            return "started", "X 스페이스 1회 다운로드를 시작했습니다: `1botSpaceTest2`"

        mgr.request_download = fake_request_download  # type: ignore[method-assign]
        asyncio.run(xspace_cmd(dl_ok_ix, "download", "https://x.com/i/spaces/1botSpaceTest2"))
        self.assertEqual(called_urls, ["https://x.com/i/spaces/1botSpaceTest2"])
        self.assertIn("1회 다운로드", dl_ok_ix.last_message)

        # Cancel action validates target and cancels DB checking_replay row.
        c_missing_ix = _FakeInteraction()
        asyncio.run(xspace_cmd(c_missing_ix, "cancel", None))
        self.assertIn("all", c_missing_ix.last_message)

        self.db.mark_x_space_checking_replay(
            "1botCancel001",
            url="https://x.com/i/spaces/1botCancel001",
            title="Cancel Me",
        )
        c_ok_ix = _FakeInteraction()
        asyncio.run(xspace_cmd(c_ok_ix, "cancel", "all"))
        self.assertIn("전체 취소 완료", c_ok_ix.last_message)
        self.assertEqual(self.db.get_x_space("1botCancel001")["status"], "failed")


if __name__ == "__main__":
    unittest.main()
