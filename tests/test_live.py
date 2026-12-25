from __future__ import annotations

import asyncio
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from home_archive.archiver import Archiver
from home_archive.config import Config
from home_archive.database import ArchiveDB
from home_archive.live import LiveManager


class _FakeProcess:
    def __init__(self, on_communicate, returncode: int = 0) -> None:
        self._on_communicate = on_communicate
        self.returncode: int | None = None
        self._final_rc = returncode
        self.signals: list[object] = []
        self.terminated = False
        self.killed = False

    async def communicate(self) -> tuple[bytes, bytes]:
        out, err = await self._on_communicate()
        self.returncode = self._final_rc
        return out, err

    def send_signal(self, sig) -> None:
        self.signals.append(sig)

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True


class LiveManagerTests(unittest.TestCase):
    def setUp(self) -> None:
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
            keywords=(),
            work_dir=self.work_dir,
            archive_dir=self.archive_dir,
            database_path=root / "archive.sqlite3",
            cookies_file=None,
            poll_interval_minutes=30,
            update_interval_hours=168,
            min_free_gb=1,
            work_min_free_gb=1,
            archive_min_free_gb=1,
            enable_live_recording=True,
            live_poll_interval_minutes=5,
            live_max_concurrent=1,
        )
        self.alerts: list[str] = []

        async def on_alert(msg: str) -> None:
            self.alerts.append(msg)

        self.archiver = Archiver(self.config, self.db, on_alert=on_alert)
        self.manager = LiveManager(self.config, self.db, self.archiver, on_alert=on_alert)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_disabled_by_default_noop(self) -> None:
        self.manager.config = Config(**{**self.config.__dict__, "enable_live_recording": False})
        self.assertEqual(self.manager.status_summary(), "비활성")
        self.assertEqual(asyncio.run(self.manager.poll_live_channels()), 0)

    def test_polls_streams_respects_limit_and_archives_to_iryshow(self) -> None:
        def fake_exec(cmd: list[str], *, timeout: int | None = None):
            if "--flat-playlist" in cmd:
                return subprocess.CompletedProcess(
                    args=cmd,
                    returncode=0,
                    stdout=json.dumps({
                        "channel": "IRyS Ch.",
                        "entries": [
                            {"id": "live0000001", "title": "Singing Stream", "live_status": "is_live"},
                            {"id": "live0000002", "title": "Second Live", "live_status": "is_live"},
                            {"id": "past0000001", "title": "Past Stream", "live_status": "was_live"},
                        ],
                    }),
                    stderr="",
                )
            # ffmpeg remux to mp4
            if cmd[0] == "ffmpeg":
                Path(cmd[-1]).write_bytes(b"remuxed-mp4")
                return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")
            raise AssertionError(f"Unexpected command: {cmd}")

        async def run_flow() -> int:
            async def fake_spawn(cmd: list[str]):
                self.assertIn("--live-from-start", cmd)
                self.assertFalse(self.archiver.lock.locked())

                async def on_comm():
                    (self.work_dir / "live_live0000001.mkv").write_bytes(b"recorded-mkv")
                    return b"", b""

                return _FakeProcess(on_comm, returncode=0)

            self.manager._spawn_process = fake_spawn  # type: ignore[method-assign]
            with (
                patch.object(self.archiver, "_exec", side_effect=fake_exec),
                patch(
                    "home_archive.live.shutil.disk_usage",
                    return_value=SimpleNamespace(free=100 * 1024**3, total=500 * 1024**3),
                ),
            ):
                started = await self.manager.poll_live_channels()
                pending = [r.task for r in self.manager.active_recordings.values() if r.task is not None]
                if pending:
                    await asyncio.gather(*pending)
                return started

        started = asyncio.run(run_flow())
        self.assertEqual(started, 1)  # capped by live_max_concurrent=1
        row = self.db.get_video("live0000001")
        assert row is not None
        self.assertEqual(row["status"], "completed")
        saved = Path(str(row["file_path"]))
        self.assertEqual(saved.parent.name, "IRyShow")
        self.assertTrue(saved.name.startswith("[IRyS Ch] "))
        self.assertTrue(saved.name.endswith(" Singing Stream.mp4"))
        self.assertEqual(saved.read_bytes(), b"remuxed-mp4")
        self.assertTrue(any("라이브 녹화 완료" in msg for msg in self.alerts))

    def test_stop_all_signals_active_process(self) -> None:
        async def run_stop() -> _FakeProcess:
            release = asyncio.Event()

            async def on_comm():
                await release.wait()
                return b"", b""

            proc = _FakeProcess(on_comm, returncode=0)

            async def fake_spawn(cmd: list[str]):
                return proc

            self.manager._spawn_process = fake_spawn  # type: ignore[method-assign]
            await self.manager.start_recording("live0000099", "https://www.youtube.com/@owner", "Long", "IRyS")
            self.assertIn("녹화 중 1건", self.manager.status_summary())
            release.set()
            await self.manager.stop_all(timeout=5.0)
            return proc

        proc = asyncio.run(run_stop())
        self.assertTrue(proc.terminated or bool(proc.signals))

    def test_adaptive_tick_30min_normal_and_30sec_upcoming(self) -> None:
        self.manager.config = Config(**{
            **self.config.__dict__,
            "live_poll_interval_minutes": 30,
            "live_upcoming_poll_seconds": 30,
            "live_upcoming_lead_seconds": 0,
            "live_upcoming_max_wait_minutes": 120,
        })
        base_t = 1_700_000_000.0
        scheduled_at = base_t + 600.0  # 10 minutes after initial scan

        stream_polls = 0
        video_checks = 0
        video_is_live = False

        def fake_exec(cmd: list[str], *, timeout: int | None = None):
            nonlocal stream_polls, video_checks
            if "--flat-playlist" in cmd:
                stream_polls += 1
                return subprocess.CompletedProcess(
                    args=cmd,
                    returncode=0,
                    stdout=json.dumps({
                        "channel": "IRyS Ch.",
                        "entries": [
                            {
                                "id": "upc00000001",
                                "title": "Scheduled Karaoke",
                                "live_status": "is_upcoming",
                                "release_timestamp": scheduled_at,
                            }
                        ],
                    }),
                    stderr="",
                )
            if "--dump-single-json" in cmd:
                video_checks += 1
                if video_is_live:
                    return subprocess.CompletedProcess(
                        args=cmd,
                        returncode=0,
                        stdout=json.dumps({
                            "id": "upc00000001",
                            "title": "Scheduled Karaoke",
                            "channel": "IRyS Ch.",
                            "live_status": "is_live",
                            "is_live": True,
                        }),
                        stderr="",
                    )
                return subprocess.CompletedProcess(
                    args=cmd,
                    returncode=0,
                    stdout=json.dumps({
                        "id": "upc00000001",
                        "title": "Scheduled Karaoke",
                        "channel": "IRyS Ch.",
                        "live_status": "is_upcoming",
                        "release_timestamp": scheduled_at,
                    }),
                    stderr="",
                )
            if cmd[0] == "ffmpeg":
                Path(cmd[-1]).write_bytes(b"mp4-live")
                return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")
            raise AssertionError(f"Unexpected cmd: {cmd}")

        async def run_scenario() -> None:
            nonlocal video_is_live

            async def fake_spawn(cmd: list[str]):
                async def on_comm():
                    (self.work_dir / "live_upc00000001.mkv").write_bytes(b"mkv-live")
                    return b"", b""

                return _FakeProcess(on_comm, returncode=0)

            self.manager._spawn_process = fake_spawn  # type: ignore[method-assign]
            with (
                patch.object(self.archiver, "_exec", side_effect=fake_exec),
                patch(
                    "home_archive.live.shutil.disk_usage",
                    return_value=SimpleNamespace(free=100 * 1024**3, total=500 * 1024**3),
                ),
            ):
                # T+0: initial /streams scan registers upcoming stream; not due yet.
                self.assertEqual(await self.manager.tick(now=base_t), 0)
                self.assertEqual(stream_polls, 1)
                self.assertEqual(video_checks, 0)
                self.assertIn("upc00000001", self.manager.upcoming_streams)
                self.assertIn("예정 1건", self.manager.status_summary())

                # T+300s (5m before scheduled): neither 30m scan nor 30s upcoming check fires.
                self.assertEqual(await self.manager.tick(now=base_t + 300), 0)
                self.assertEqual(stream_polls, 1)
                self.assertEqual(video_checks, 0)

                # T+600s (exact scheduled time): fast check fires #1, still upcoming.
                self.assertEqual(await self.manager.tick(now=scheduled_at), 0)
                self.assertEqual(video_checks, 1)

                # T+615s (only 15s later): throttled by 30s interval.
                self.assertEqual(await self.manager.tick(now=scheduled_at + 15), 0)
                self.assertEqual(video_checks, 1)

                # T+630s (30s later): goes live -> starts recording & clears upcoming.
                video_is_live = True
                self.assertEqual(await self.manager.tick(now=scheduled_at + 30), 1)
                self.assertEqual(video_checks, 2)
                self.assertNotIn("upc00000001", self.manager.upcoming_streams)

                pending = [r.task for r in self.manager.active_recordings.values() if r.task is not None]
                if pending:
                    await asyncio.gather(*pending)

        asyncio.run(run_scenario())
        row = self.db.get_video("upc00000001")
        assert row is not None
        self.assertEqual(row["status"], "completed")
        self.assertTrue(any("라이브 예정 감지" in msg for msg in self.alerts))

    def test_upcoming_stream_reschedule_and_expiration(self) -> None:
        base_t = 1_700_000_000.0
        self.manager.config = Config(**{
            **self.config.__dict__,
            "live_upcoming_poll_seconds": 30,
            "live_upcoming_max_wait_minutes": 60,
        })
        from home_archive.live import UpcomingStream

        self.manager.upcoming_streams["res00000001"] = UpcomingStream(
            video_id="res00000001",
            channel_url="https://www.youtube.com/@owner",
            channel_name="IRyS",
            title="Delayed",
            scheduled_at=base_t,
        )

        # Rescheduled +30m into the future -> updates scheduled_at and pauses fast polling.
        def fake_reschedule(video_id: str):
            return {"live_status": "is_upcoming", "release_timestamp": base_t + 1800}

        with (
            patch.object(self.archiver, "_fetch_video_metadata", side_effect=fake_reschedule),
            patch(
                "home_archive.live.shutil.disk_usage",
                return_value=SimpleNamespace(free=100 * 1024**3, total=500 * 1024**3),
            ),
        ):
            self.assertEqual(asyncio.run(self.manager.poll_upcoming_streams(now=base_t)), 0)
            self.assertEqual(self.manager.upcoming_streams["res00000001"].scheduled_at, base_t + 1800)

            # Past max_wait_minutes (60m after new scheduled_at) -> pruned automatically.
            self.assertEqual(asyncio.run(self.manager.poll_upcoming_streams(now=base_t + 1800 + 3601)), 0)
            self.assertNotIn("res00000001", self.manager.upcoming_streams)

    def test_cancel_active_live_cleans_work_and_prevents_rescan(self) -> None:
        vid = "lcn00000001"

        async def run_flow() -> _FakeProcess:
            release = asyncio.Event()

            async def on_comm():
                await release.wait()
                (self.work_dir / f"live_{vid}.mkv.part").write_bytes(b"partial")
                (self.work_dir / f"live_{vid}.mkv").write_bytes(b"incomplete")
                return b"", b""

            proc = _FakeProcess(on_comm, returncode=0)

            async def fake_spawn(cmd: list[str]):
                return proc

            self.manager._spawn_process = fake_spawn  # type: ignore[method-assign]
            started = await self.manager.start_recording(vid, "https://www.youtube.com/@owner", "Live Cancel", "IRyS")
            self.assertTrue(started)

            res = await self.manager.cancel(vid)
            self.assertEqual(res, "live_recording")
            release.set()
            task = self.manager.active_recordings[vid].task
            if task is not None:
                await task
            return proc

        proc = asyncio.run(run_flow())
        self.assertTrue(proc.terminated or bool(proc.signals))
        self.assertEqual(self.db.get_video(vid)["status"], "cancelled")
        self.assertEqual(list(self.work_dir.glob(f"live_{vid}.*")), [])
        self.assertEqual(list(self.archive_dir.rglob("*")), [])
        self.assertTrue(any("라이브 녹화 취소됨" in msg for msg in self.alerts))

        # Subsequent /streams poll must NOT re-record a cancelled live stream.
        def fake_exec(cmd: list[str], *, timeout: int | None = None):
            return subprocess.CompletedProcess(
                args=cmd,
                returncode=0,
                stdout=json.dumps({
                    "channel": "IRyS",
                    "entries": [{"id": vid, "title": "Live Cancel", "live_status": "is_live"}],
                }),
                stderr="",
            )

        with (
            patch.object(self.archiver, "_exec", side_effect=fake_exec),
            patch(
                "home_archive.live.shutil.disk_usage",
                return_value=SimpleNamespace(free=100 * 1024**3, total=500 * 1024**3),
            ),
        ):
            self.assertEqual(asyncio.run(self.manager.poll_live_channels()), 0)

    def test_cancel_upcoming_and_cancel_all(self) -> None:
        from home_archive.live import UpcomingStream

        async def run_flow() -> None:
            self.manager.upcoming_streams["upc00000011"] = UpcomingStream(
                video_id="upc00000011",
                channel_url="https://www.youtube.com/@owner",
                channel_name="IRyS",
                title="Upcoming 1",
                scheduled_at=1_700_000_000.0,
            )
            self.assertEqual(await self.manager.cancel("upc00000011"), "upcoming")
            self.assertNotIn("upc00000011", self.manager.upcoming_streams)
            self.assertEqual(self.db.get_video("upc00000011")["status"], "cancelled")

            release = asyncio.Event()

            async def on_comm():
                await release.wait()
                return b"", b""

            proc = _FakeProcess(on_comm, returncode=0)

            async def fake_spawn(cmd: list[str]):
                return proc

            self.manager._spawn_process = fake_spawn  # type: ignore[method-assign]
            await self.manager.start_recording("lcn00000022", "https://www.youtube.com/@owner", "Active", "IRyS")
            self.manager.upcoming_streams["upc00000022"] = UpcomingStream(
                video_id="upc00000022",
                channel_url="https://www.youtube.com/@owner",
                channel_name="IRyS",
                title="Upcoming 2",
                scheduled_at=1_700_000_500.0,
            )
            live_cnt, upcoming_cnt = await self.manager.cancel_all()
            self.assertEqual((live_cnt, upcoming_cnt), (1, 1))
            release.set()
            task = self.manager.active_recordings["lcn00000022"].task
            if task is not None:
                await task

        asyncio.run(run_flow())
        self.assertEqual(self.db.get_video("lcn00000022")["status"], "cancelled")
        self.assertEqual(self.db.get_video("upc00000022")["status"], "cancelled")


if __name__ == "__main__":
    unittest.main()
