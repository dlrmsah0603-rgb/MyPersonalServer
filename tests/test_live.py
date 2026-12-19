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


if __name__ == "__main__":
    unittest.main()
