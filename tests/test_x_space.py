from __future__ import annotations

import asyncio
import json
import subprocess
import tempfile
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from home_archive.archiver import Archiver
from home_archive.config import Config
from home_archive.database import ArchiveDB
from home_archive.x_space import (
    XSpaceManager,
    extract_x_auth_cookies,
    parse_x_space_target,
    validate_x_account,
    validate_x_space_url,
    verify_audio_file,
)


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

    def send_signal(self, sig: object) -> None:
        self.signals.append(sig)

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True


def _completed(
    cmd: list[str],
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=cmd, returncode=returncode, stdout=stdout, stderr=stderr)


class XSpaceHelperTests(unittest.TestCase):
    def test_validate_url_account_and_target(self) -> None:
        sid, canon = validate_x_space_url("https://twitter.com/i/spaces/1RDGlaBcDeFgH/peek?s=20")
        self.assertEqual(sid, "1RDGlaBcDeFgH")
        self.assertEqual(canon, "https://x.com/i/spaces/1RDGlaBcDeFgH")

        sid2, canon2 = validate_x_space_url("https://x.com/i/spaces/1mnxZpQrStUvW/")
        self.assertEqual(sid2, "1mnxZpQrStUvW")
        self.assertEqual(canon2, "https://x.com/i/spaces/1mnxZpQrStUvW")

        for bad_url in (
            "ftp://x.com/i/spaces/1RDGlaBcDeFgH",
            "https://evil.example/i/spaces/1RDGlaBcDeFgH",
            "https://x.com/i/spaces/short",
            "https://x.com/user/status/12345",
        ):
            with self.assertRaises(ValueError):
                validate_x_space_url(bad_url)

        self.assertEqual(validate_x_account("@My_Handle"), "my_handle")
        self.assertEqual(validate_x_account("https://x.com/HostUser"), "hostuser")
        for bad_account in ("", "home", "https://evil.example/user", "way_too_long_handle_123"):
            with self.assertRaises(ValueError):
                validate_x_account(bad_account)

        self.assertEqual(
            parse_x_space_target("https://x.com/i/spaces/1RDGlaBcDeFgH"),
            ("url", "https://x.com/i/spaces/1RDGlaBcDeFgH"),
        )
        self.assertEqual(parse_x_space_target("@RadioHost"), ("account", "radiohost"))

    def test_extract_x_auth_cookies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cookie_file = Path(tmp) / "cookies.txt"
            now = 1_700_000_000.0
            cookie_file.write_text(
                "\n".join([
                    "# Netscape HTTP Cookie File",
                    f"#HttpOnly_.twitter.com\tTRUE\t/\tTRUE\t{int(now + 3600)}\tauth_token\ttw_auth",
                    f".twitter.com\tTRUE\t/\tTRUE\t{int(now + 3600)}\tct0\ttw_ct0",
                    f"#HttpOnly_.x.com\tTRUE\t/\tTRUE\t{int(now + 3600)}\tauth_token\tx_auth",
                    f".x.com\tTRUE\t/\tTRUE\t{int(now + 3600)}\tct0\tx_ct0",
                ]),
                encoding="utf-8",
            )
            self.assertEqual(extract_x_auth_cookies(cookie_file, now=now), ("x_auth", "x_ct0"))

            # Expired auth_token must be rejected.
            cookie_file.write_text(
                "\n".join([
                    "# Netscape HTTP Cookie File",
                    f".x.com\tTRUE\t/\tTRUE\t{int(now - 60)}\tauth_token\told_auth",
                    f".x.com\tTRUE\t/\tTRUE\t{int(now + 3600)}\tct0\tx_ct0",
                ]),
                encoding="utf-8",
            )
            self.assertIsNone(extract_x_auth_cookies(cookie_file, now=now))

            # Missing ct0 returns None.
            cookie_file.write_text(
                ".x.com\tTRUE\t/\tTRUE\t0\tauth_token\tonly_auth\n",
                encoding="utf-8",
            )
            self.assertIsNone(extract_x_auth_cookies(cookie_file, now=now))
            self.assertIsNone(extract_x_auth_cookies(None, now=now))

    def test_verify_audio_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            audio = Path(tmp) / "space_1.m4a"
            self.assertFalse(verify_audio_file(audio)[0])

            audio.write_bytes(b"")
            self.assertFalse(verify_audio_file(audio)[0])

            audio.write_bytes(b"audio-bytes")
            ok_proc = _completed(
                ["ffprobe"],
                returncode=0,
                stdout=json.dumps({
                    "format": {"duration": "42.5"},
                    "streams": [{"codec_type": "audio", "duration": "42.5"}],
                }),
            )
            ok, dur, reason = verify_audio_file(audio, exec_fn=lambda cmd, timeout=15: ok_proc)
            self.assertTrue(ok)
            self.assertEqual(dur, 42.5)
            self.assertEqual(reason, "ok")

            zero_proc = _completed(
                ["ffprobe"],
                returncode=0,
                stdout=json.dumps({"format": {"duration": "0"}, "streams": [{"codec_type": "audio"}]}),
            )
            self.assertFalse(verify_audio_file(audio, exec_fn=lambda cmd, timeout=15: zero_proc)[0])

            no_audio_proc = _completed(
                ["ffprobe"],
                returncode=0,
                stdout=json.dumps({"format": {"duration": "10.0"}, "streams": [{"codec_type": "video"}]}),
            )
            self.assertFalse(verify_audio_file(audio, exec_fn=lambda cmd, timeout=15: no_audio_proc)[0])

            bad_json_proc = _completed(["ffprobe"], returncode=0, stdout="{bad")
            self.assertFalse(verify_audio_file(audio, exec_fn=lambda cmd, timeout=15: bad_json_proc)[0])


class XSpaceManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.work_dir = self.root / "work"
        self.archive_dir = self.root / "archive"
        self.work_dir.mkdir()
        self.archive_dir.mkdir()
        self.cookie_file = self.root / "x_cookies.txt"
        self.cookie_file.write_text(
            "# Netscape HTTP Cookie File\n"
            ".x.com\tTRUE\t/\tTRUE\t0\tauth_token\tsecret_auth_val\n"
            ".x.com\tTRUE\t/\tTRUE\t0\tct0\tsecret_ct0_val",
            encoding="utf-8",
        )
        self.db = ArchiveDB(self.root / "archive.sqlite3")
        self.config = Config(
            token="tok",
            allowed_user_ids=frozenset({1}),
            channels=(),
            owner_channels=frozenset(),
            keywords=(),
            work_dir=self.work_dir,
            archive_dir=self.archive_dir,
            database_path=self.root / "archive.sqlite3",
            cookies_file=None,
            poll_interval_minutes=30,
            update_interval_hours=168,
            min_free_gb=1,
            work_min_free_gb=1,
            archive_min_free_gb=1,
            enable_x_spaces=True,
            x_cookies_file=self.cookie_file,
            x_space_poll_min_seconds=30,
            x_space_poll_max_seconds=120,
            x_space_max_concurrent=2,
            x_space_live_retries=5,
            x_space_live_retry_delay_seconds=10,
            x_space_replay_check_minutes=5,
            x_space_replay_check_max=5,
            x_space_backoff_seconds=600,
        )
        self.alerts: list[str] = []
        self.sleeps: list[float] = []

        async def on_alert(msg: str) -> None:
            self.alerts.append(msg)

        async def fake_sleep(delay: float) -> None:
            self.sleeps.append(delay)

        self.archiver = Archiver(self.config, self.db, on_alert=on_alert)
        self.manager = XSpaceManager(
            self.config,
            self.db,
            self.archiver,
            on_alert=on_alert,
            rng_uniform=lambda lo, hi: (lo + hi) / 2,
            sleep_fn=fake_sleep,
        )
        self._disk_patch = patch(
            "home_archive.x_space.shutil.disk_usage",
            return_value=SimpleNamespace(free=100 * 1024**3, total=500 * 1024**3),
        )
        self._disk_patch.start()

    def tearDown(self) -> None:
        self._disk_patch.stop()
        self.tmpdir.cleanup()

    def test_disabled_by_default_noop(self) -> None:
        self.manager.config = Config(**{**self.config.__dict__, "enable_x_spaces": False})
        self.assertEqual(self.manager.status_summary(), "비활성")
        self.assertEqual(asyncio.run(self.manager.tick(now=1_700_000_000.0)), 0)

    def test_cookie_fallback_to_main_cookies_file(self) -> None:
        yt_cookie = self.root / "yt_cookies.txt"
        self.manager.config = Config(**{**self.config.__dict__, "x_cookies_file": None, "cookies_file": yt_cookie})
        self.assertEqual(self.manager.effective_cookies_file, yt_cookie)

    def test_polling_jitter_and_multi_target_staggering(self) -> None:
        url1 = "https://x.com/i/spaces/1aaaabbbbcccc"
        url2 = "https://x.com/i/spaces/1ddddeeeeffff"
        self.manager.config = Config(**{**self.config.__dict__, "x_space_urls": (url1, url2)})
        base_t = 1_700_000_000.0
        probed: list[str] = []

        def fake_run(cmd: list[str], *, timeout: int | None = None):
            probed.append(cmd[-1])
            return _completed(cmd, returncode=0, stdout=json.dumps({"live_status": "is_upcoming"}))

        self.manager._run_cmd = fake_run  # type: ignore[method-assign]

        async def run_flow() -> None:
            # At T+0 only first target is due due to staggering.
            await self.manager.tick(now=base_t)
            self.assertEqual(probed, [url1])
            # At T+20 still waiting for staggered second target (step = 30s).
            await self.manager.tick(now=base_t + 20)
            self.assertEqual(probed, [url1])
            # At T+30 second target becomes due; first target rescheduled to T+75 (midpoint of 30..120).
            await self.manager.tick(now=base_t + 30)
            self.assertEqual(probed, [url1, url2])
            # At T+74 neither is due.
            await self.manager.tick(now=base_t + 74)
            self.assertEqual(probed, [url1, url2])
            # At T+75 first target is due again.
            await self.manager.tick(now=base_t + 75)
            self.assertEqual(probed, [url1, url2, url1])

        asyncio.run(run_flow())

    def test_rate_limit_and_auth_expiry_trigger_backoff_and_alert(self) -> None:
        import time

        url = "https://x.com/i/spaces/1rateLimit123"
        self.manager.config = Config(**{**self.config.__dict__, "x_space_urls": (url,)})
        base_t = time.time()
        calls = 0

        def fake_429(cmd: list[str], *, timeout: int | None = None):
            nonlocal calls
            calls += 1
            return _completed(cmd, returncode=1, stderr="ERROR: HTTP Error 429: Too Many Requests")

        self.manager._run_cmd = fake_429  # type: ignore[method-assign]

        async def run_429() -> None:
            await self.manager.tick(now=base_t)
            # Blocked during 600s backoff.
            await self.manager.tick(now=base_t + 300)
            self.assertEqual(calls, 1)
            self.assertIn("백오프", self.manager.status_summary())
            # Resumes after 600s backoff.
            await self.manager.tick(now=base_t + 601)
            self.assertEqual(calls, 2)

        asyncio.run(run_429())
        self.assertTrue(any("백오프" in msg for msg in self.alerts))

        # Auth expiry also triggers backoff without leaking secrets.
        self.manager._backoff_until = 0.0
        self.manager._next_check_at.clear()
        self.alerts.clear()

        def fake_401(cmd: list[str], *, timeout: int | None = None):
            return _completed(cmd, returncode=1, stderr="ERROR: HTTP Error 401: Unauthorized")

        self.manager._run_cmd = fake_401  # type: ignore[method-assign]
        asyncio.run(self.manager.tick(now=base_t + 2000))
        self.assertGreater(self.manager._backoff_until, base_t + 2000)
        self.assertTrue(any("인증/쿠키 오류" in msg for msg in self.alerts))
        for alert in self.alerts:
            self.assertNotIn("secret_auth_val", alert)
            self.assertNotIn("secret_ct0_val", alert)

    def test_account_graphql_discovery_override_fallback_and_skip_on_error(self) -> None:
        url_target = "https://x.com/i/spaces/1directUrl999"
        self.manager.config = Config(**{
            **self.config.__dict__,
            "x_space_urls": (url_target,),
            "x_space_accounts": ("host_ok", "host_bad"),
            "x_graphql_user_query_id": "CUSTOM_USER_QID",
            "x_graphql_space_query_id": "CUSTOM_SPACE_QID",
        })
        requested_urls: list[str] = []

        def fake_http(url: str, headers: dict[str, str]) -> dict:
            requested_urls.append(url)
            self.assertIn("x-csrf-token", headers)
            if "CUSTOM_USER_QID" in url and "host_ok" in url:
                return {"data": {"user": {"result": {"rest_id": "111222"}}}}
            if "CUSTOM_SPACE_QID" in url:
                raise urllib.error.HTTPError(url, 404, "Not Found", hdrs=None, fp=None)  # type: ignore[arg-type]
            if "avatar_content" in url and "111222" in url:
                return {
                    "users": {
                        "111222": {
                            "spaces": {
                                "live_content": {"audiospace": {"broadcast_id": "1foundSpace88"}}
                            }
                        }
                    }
                }
            if "host_bad" in url:
                raise RuntimeError("temporary network failure")
            return {}

        self.manager._http_get_json = fake_http

        # Account discovery with fallback succeeds while broken account skips cleanly.
        discovered = self.manager._discover_account_live_spaces("host_ok")
        self.assertEqual(discovered, [("1foundSpace88", "https://x.com/i/spaces/1foundSpace88")])
        self.assertTrue(any("CUSTOM_USER_QID" in u for u in requested_urls))
        self.assertTrue(any("CUSTOM_SPACE_QID" in u for u in requested_urls))
        self.assertTrue(any("avatar_content" in u for u in requested_urls))

        with self.assertLogs("home_archive.x_space", level="WARNING") as cm:
            self.assertEqual(self.manager._discover_account_live_spaces("host_bad"), [])
        self.assertTrue(any("host_bad" in line for line in cm.output))

    def test_stage1_live_recording_single_segment_and_korean_logs(self) -> None:
        sid = "1liveSpace001"
        url = f"https://x.com/i/spaces/{sid}"
        self.manager.config = Config(**{**self.config.__dict__, "x_space_urls": (url,)})
        base_t = 1_700_000_000.0
        probe_states = ["live", "ended"]
        spawn_cmds: list[list[str]] = []

        def fake_run(cmd: list[str], *, timeout: int | None = None):
            state = probe_states.pop(0) if probe_states else "ended"
            if state == "live":
                return _completed(
                    cmd,
                    stdout=json.dumps({"live_status": "is_live", "is_live": True, "title": "Night Talk"}),
                )
            return _completed(cmd, stdout=json.dumps({"live_status": "post_live", "title": "Night Talk"}))

        async def fake_spawn(cmd: list[str]):
            spawn_cmds.append(cmd)
            self.assertIn("--part", cmd)
            self.assertIn("--retries", cmd)
            self.assertIn("--fragment-retries", cmd)
            self.assertIn("--cookies", cmd)

            async def on_comm():
                out_dir = self.work_dir / "x_spaces"
                out_dir.mkdir(parents=True, exist_ok=True)
                (out_dir / f"space_{sid}_live.part1.m4a").write_bytes(b"live-audio")
                return b"", b""

            return _FakeProcess(on_comm, returncode=0)

        self.manager._run_cmd = fake_run  # type: ignore[method-assign]
        self.manager._spawn_process = fake_spawn  # type: ignore[method-assign]

        async def run_flow() -> None:
            started = await self.manager.tick(now=base_t)
            self.assertEqual(started, 1)
            await self.manager.wait_for_tasks()

        with self.assertLogs("home_archive.x_space", level="INFO") as cm:
            asyncio.run(run_flow())

        self.assertEqual(len(spawn_cmds), 1)
        live_file = self.work_dir / "x_spaces" / f"space_{sid}_live.m4a"
        self.assertTrue(live_file.is_file())
        self.assertEqual(live_file.read_bytes(), b"live-audio")
        row = self.db.get_x_space(sid)
        assert row is not None
        self.assertEqual(row["status"], "checking_replay")
        self.assertEqual(row["live_path"], str(live_file))
        self.assertEqual(row["replay_attempts"], 0)
        joined_logs = "\n".join(cm.output)
        self.assertIn("라이브 녹화 중", joined_logs)
        self.assertIn("리플레이 확인 중", joined_logs)
        self.assertTrue(any("라이브 녹화 시작" in msg for msg in self.alerts))

    def test_stage1_network_drop_retries_and_concats_segments(self) -> None:
        sid = "1dropSpace002"
        url = f"https://x.com/i/spaces/{sid}"
        self.manager.config = Config(**{
            **self.config.__dict__,
            "x_space_urls": (url,),
            "x_space_live_retries": 3,
            "x_space_live_retry_delay_seconds": 10,
        })
        probe_states = ["live", "live", "ended"]
        spawn_count = 0
        concat_cmds: list[list[str]] = []

        def fake_run(cmd: list[str], *, timeout: int | None = None):
            if cmd[0] == "ffmpeg":
                concat_cmds.append(cmd)
                self.assertIn("-f", cmd)
                self.assertIn("mp4", cmd)
                Path(cmd[-1]).write_bytes(b"seg1+seg2-merged")
                return _completed(cmd, returncode=0)
            state = probe_states.pop(0) if probe_states else "ended"
            if state == "live":
                return _completed(cmd, stdout=json.dumps({"live_status": "is_live", "title": "Drop Test"}))
            return _completed(cmd, stdout=json.dumps({"live_status": "post_live", "title": "Drop Test"}))

        async def fake_spawn(cmd: list[str]):
            nonlocal spawn_count
            spawn_count += 1
            seg_idx = spawn_count

            async def on_comm():
                out_dir = self.work_dir / "x_spaces"
                out_dir.mkdir(parents=True, exist_ok=True)
                (out_dir / f"space_{sid}_live.part{seg_idx}.m4a").write_bytes(f"seg{seg_idx}".encode())
                return b"", b"network dropped"

            return _FakeProcess(on_comm, returncode=1 if seg_idx == 1 else 0)

        self.manager._run_cmd = fake_run  # type: ignore[method-assign]
        self.manager._spawn_process = fake_spawn  # type: ignore[method-assign]

        async def run_flow() -> None:
            await self.manager.tick(now=1_700_000_000.0)
            await self.manager.wait_for_tasks()

        asyncio.run(run_flow())

        self.assertEqual(spawn_count, 2)
        self.assertEqual(self.sleeps, [10])
        self.assertEqual(len(concat_cmds), 1)
        live_file = self.work_dir / "x_spaces" / f"space_{sid}_live.m4a"
        self.assertEqual(live_file.read_bytes(), b"seg1+seg2-merged")
        self.assertFalse((self.work_dir / "x_spaces" / f"space_{sid}_live.part1.m4a").exists())
        self.assertFalse((self.work_dir / "x_spaces" / f"space_{sid}_live.part2.m4a").exists())
        self.assertFalse((self.work_dir / "x_spaces" / f"space_{sid}_concat.txt").exists())

    def test_stage2_replay_shorter_than_live_wins_and_deletes_live_after_verify(self) -> None:
        sid = "1replayWin003"
        url = f"https://x.com/i/spaces/{sid}"
        work_spaces = self.work_dir / "x_spaces"
        work_spaces.mkdir(parents=True, exist_ok=True)
        live_file = work_spaces / f"space_{sid}_live.m4a"
        live_file.write_bytes(b"very-long-live-bytes" * 20)
        self.db.mark_x_space_checking_replay(
            sid,
            url=url,
            title="Replay Space",
            live_path=str(live_file),
            replay_attempts=0,
            next_replay_check_at="2000-01-01 00:00:00",
        )

        def fake_run(cmd: list[str], *, timeout: int | None = None):
            if "--dump-single-json" in cmd:
                return _completed(
                    cmd,
                    stdout=json.dumps({
                        "live_status": "was_live",
                        "title": "Replay Space",
                        "formats": [{"ext": "m4a"}],
                    }),
                )
            if cmd[0] == "ffprobe":
                target = Path(cmd[-1])
                if "replay" in target.name:
                    # Replay is intentionally much shorter than live -> replay must STILL win.
                    return _completed(
                        cmd,
                        stdout=json.dumps({
                            "format": {"duration": "12.0"},
                            "streams": [{"codec_type": "audio", "duration": "12.0"}],
                        }),
                    )
                raise AssertionError(f"Unexpected ffprobe target: {target}")
            raise AssertionError(f"Unexpected command: {cmd}")

        async def fake_spawn(cmd: list[str]):
            async def on_comm():
                (work_spaces / f"space_{sid}_replay.m4a").write_bytes(b"replay-audio")
                return b"", b""

            return _FakeProcess(on_comm, returncode=0)

        self.manager._run_cmd = fake_run  # type: ignore[method-assign]
        self.manager._spawn_process = fake_spawn  # type: ignore[method-assign]

        async def run_flow() -> None:
            started = await self.manager.poll_replay_checks(now=1_700_000_000.0)
            self.assertEqual(started, 1)
            await self.manager.wait_for_tasks()

        with self.assertLogs("home_archive.x_space", level="INFO") as cm:
            asyncio.run(run_flow())

        archived = self.archive_dir / "x_spaces" / f"space_{sid}.m4a"
        self.assertTrue(archived.is_file())
        self.assertEqual(archived.read_bytes(), b"replay-audio")
        self.assertFalse(live_file.exists())
        row = self.db.get_x_space(sid)
        assert row is not None
        self.assertEqual(row["status"], "replaced")
        self.assertEqual(row["final_path"], str(archived))
        self.assertIsNone(row["live_path"])
        self.assertTrue(any("교체 완료" in line for line in cm.output))
        self.assertTrue(any("교체 완료(리플레이)" in msg for msg in self.alerts))

    def test_stage2_replay_failure_preserves_live_then_finalizes(self) -> None:
        sid = "1replayFail04"
        url = f"https://x.com/i/spaces/{sid}"
        work_spaces = self.work_dir / "x_spaces"
        work_spaces.mkdir(parents=True, exist_ok=True)
        live_file = work_spaces / f"space_{sid}_live.m4a"
        live_file.write_bytes(b"preserved-live")
        self.manager.config = Config(**{**self.config.__dict__, "x_space_replay_check_max": 2})
        self.db.mark_x_space_checking_replay(
            sid,
            url=url,
            title="Corrupt Replay",
            live_path=str(live_file),
            replay_attempts=0,
            next_replay_check_at="2000-01-01 00:00:00",
        )

        def fake_run(cmd: list[str], *, timeout: int | None = None):
            if "--dump-single-json" in cmd:
                return _completed(
                    cmd,
                    stdout=json.dumps({"live_status": "was_live", "formats": [{"ext": "m4a"}]}),
                )
            if cmd[0] == "ffprobe":
                # Invalid / zero duration replay
                return _completed(
                    cmd,
                    stdout=json.dumps({"format": {"duration": "0"}, "streams": [{"codec_type": "audio"}]}),
                )
            raise AssertionError(f"Unexpected command: {cmd}")

        async def fake_spawn(cmd: list[str]):
            async def on_comm():
                (work_spaces / f"space_{sid}_replay.m4a").write_bytes(b"corrupt")
                return b"", b""

            return _FakeProcess(on_comm, returncode=0)

        self.manager._run_cmd = fake_run  # type: ignore[method-assign]
        self.manager._spawn_process = fake_spawn  # type: ignore[method-assign]

        async def run_flow() -> None:
            # Attempt 1 fails integrity check -> live preserved, replay temp removed, stays checking_replay.
            await self.manager.poll_replay_checks(now=1_700_000_000.0)
            await self.manager.wait_for_tasks()
            self.assertTrue(live_file.is_file())
            self.assertFalse((work_spaces / f"space_{sid}_replay.m4a").exists())
            row1 = self.db.get_x_space(sid)
            assert row1 is not None
            self.assertEqual(row1["status"], "checking_replay")
            self.assertEqual(row1["replay_attempts"], 1)

            # Attempt 2 (after 5 min) also fails -> reaches max=2, promotes _live to archive!
            await self.manager.poll_replay_checks(now=1_700_000_300.0)
            await self.manager.wait_for_tasks()

        asyncio.run(run_flow())

        archived = self.archive_dir / "x_spaces" / f"space_{sid}.m4a"
        self.assertTrue(archived.is_file())
        self.assertEqual(archived.read_bytes(), b"preserved-live")
        self.assertFalse(live_file.exists())
        row2 = self.db.get_x_space(sid)
        assert row2 is not None
        self.assertEqual(row2["status"], "finalized_live")
        self.assertTrue(any("교체 완료(라이브 확정)" in msg for msg in self.alerts))

    def test_stage2_no_replay_created_finalizes_live(self) -> None:
        sid = "1noReplay0005"
        url = f"https://x.com/i/spaces/{sid}"
        work_spaces = self.work_dir / "x_spaces"
        work_spaces.mkdir(parents=True, exist_ok=True)
        live_file = work_spaces / f"space_{sid}_live.m4a"
        live_file.write_bytes(b"only-live-audio")
        self.manager.config = Config(**{**self.config.__dict__, "x_space_replay_check_max": 2})
        self.db.mark_x_space_checking_replay(
            sid,
            url=url,
            title="No Replay",
            live_path=str(live_file),
            replay_attempts=1,
            next_replay_check_at="2000-01-01 00:00:00",
        )

        def fake_run(cmd: list[str], *, timeout: int | None = None):
            return _completed(cmd, stdout=json.dumps({"live_status": "post_live"}))

        self.manager._run_cmd = fake_run  # type: ignore[method-assign]

        async def run_flow() -> None:
            await self.manager.poll_replay_checks(now=1_700_000_000.0)
            await self.manager.wait_for_tasks()

        asyncio.run(run_flow())

        archived = self.archive_dir / "x_spaces" / f"space_{sid}.m4a"
        self.assertEqual(archived.read_bytes(), b"only-live-audio")
        row = self.db.get_x_space(sid)
        assert row is not None
        self.assertEqual(row["status"], "finalized_live")

    def test_restart_persistence_and_interrupted_recording_recovery(self) -> None:
        sid_rec = "1interrupted1"
        sid_rep = "1pendingRep02"
        work_spaces = self.work_dir / "x_spaces"
        work_spaces.mkdir(parents=True, exist_ok=True)
        live_file = work_spaces / f"space_{sid_rec}_live.m4a"
        live_file.write_bytes(b"recovered-live")

        self.db.mark_x_space_recording(
            sid_rec,
            f"https://x.com/i/spaces/{sid_rec}",
            title="Interrupted",
            live_path=str(live_file),
        )
        self.db.mark_x_space_checking_replay(
            sid_rep,
            url=f"https://x.com/i/spaces/{sid_rep}",
            title="Pending Replay",
            live_path=None,
            replay_attempts=2,
            next_replay_check_at="2099-01-01 00:00:00",
        )

        restarted = XSpaceManager(self.config, self.db, self.archiver)

        def fake_run(cmd: list[str], *, timeout: int | None = None):
            return _completed(cmd, stdout=json.dumps({"live_status": "post_live"}))

        restarted._run_cmd = fake_run  # type: ignore[method-assign]

        async def run_flow() -> None:
            with patch(
                "home_archive.x_space.shutil.disk_usage",
                return_value=SimpleNamespace(free=100 * 1024**3, total=500 * 1024**3),
            ):
                await restarted.tick(now=1_700_000_000.0)
                await restarted.wait_for_tasks()

        asyncio.run(run_flow())

        row_rec = self.db.get_x_space(sid_rec)
        assert row_rec is not None
        self.assertEqual(row_rec["status"], "checking_replay")
        self.assertEqual(row_rec["replay_attempts"], 1)
        row_rep = self.db.get_x_space(sid_rep)
        assert row_rep is not None
        self.assertEqual(row_rep["status"], "checking_replay")
        self.assertEqual(row_rep["replay_attempts"], 2)

    def test_stop_all_signals_active_process(self) -> None:
        sid = "1stopSpace006"

        async def run_stop() -> _FakeProcess:
            release = asyncio.Event()

            async def on_comm():
                await release.wait()
                return b"", b""

            proc = _FakeProcess(on_comm, returncode=0)

            async def fake_spawn(cmd: list[str]):
                return proc

            self.manager._spawn_process = fake_spawn  # type: ignore[method-assign]
            await self.manager.start_recording(sid, f"https://x.com/i/spaces/{sid}", title="Long Space")
            await asyncio.sleep(0)
            self.assertIn("라이브 녹화 중 1건", self.manager.status_summary())
            release.set()
            await self.manager.stop_all(timeout=5.0)
            return proc

        proc = asyncio.run(run_stop())
        self.assertTrue(proc.terminated or bool(proc.signals))

    def test_request_download_one_shot_even_when_disabled(self) -> None:
        sid = "1oneShotDl001"
        url = f"https://x.com/i/spaces/{sid}"
        self.manager.config = Config(**{**self.config.__dict__, "enable_x_spaces": False})
        work_spaces = self.work_dir / "x_spaces"

        def fake_run(cmd: list[str], *, timeout: int | None = None):
            if "--dump-single-json" in cmd:
                return _completed(
                    cmd,
                    stdout=json.dumps({
                        "live_status": "was_live",
                        "title": "Ended Replay",
                        "formats": [{"ext": "m4a"}],
                    }),
                )
            if cmd[0] == "ffprobe":
                return _completed(
                    cmd,
                    stdout=json.dumps({
                        "format": {"duration": "30.0"},
                        "streams": [{"codec_type": "audio", "duration": "30.0"}],
                    }),
                )
            raise AssertionError(f"Unexpected command: {cmd}")

        async def fake_spawn(cmd: list[str]):
            async def on_comm():
                work_spaces.mkdir(parents=True, exist_ok=True)
                (work_spaces / f"space_{sid}_replay.m4a").write_bytes(b"ended-replay-audio")
                return b"", b""

            return _FakeProcess(on_comm, returncode=0)

        self.manager._run_cmd = fake_run  # type: ignore[method-assign]
        self.manager._spawn_process = fake_spawn  # type: ignore[method-assign]

        async def run_flow() -> tuple[tuple[str, str], tuple[str, str]]:
            res1 = await self.manager.request_download(f"https://twitter.com/i/spaces/{sid}/peek")
            await self.manager.wait_for_tasks()
            res2 = await self.manager.request_download(url)
            return res1, res2

        (status1, msg1), (status2, msg2) = asyncio.run(run_flow())
        self.assertEqual(status1, "started")
        self.assertIn("1회 다운로드", msg1)
        self.assertEqual(status2, "already_completed")
        self.assertIn("이미 완료", msg2)
        self.assertEqual(self.manager.config.x_space_urls, ())
        archived = self.archive_dir / "x_spaces" / f"space_{sid}.m4a"
        self.assertTrue(archived.is_file())
        self.assertEqual(archived.read_bytes(), b"ended-replay-audio")
        row = self.db.get_x_space(sid)
        assert row is not None
        self.assertEqual(row["status"], "replaced")

    def test_one_shot_download_failure_marks_failed_immediately_when_disabled(self) -> None:
        sid = "1oneShotFail1"
        url = f"https://x.com/i/spaces/{sid}"
        self.manager.config = Config(**{**self.config.__dict__, "enable_x_spaces": False})

        def fake_run(cmd: list[str], *, timeout: int | None = None):
            return _completed(cmd, stdout=json.dumps({"live_status": "post_live", "title": "No Replay"}))

        self.manager._run_cmd = fake_run  # type: ignore[method-assign]

        async def run_flow() -> None:
            status, _ = await self.manager.request_download(url)
            self.assertEqual(status, "started")
            await self.manager.wait_for_tasks()

        asyncio.run(run_flow())
        row = self.db.get_x_space(sid)
        assert row is not None
        self.assertEqual(row["status"], "failed")
        self.assertIn("리플레이 미생성", str(row["error"]))
        self.assertTrue(any("실패" in msg and "리플레이 미생성" in msg for msg in self.alerts))
        self.assertIn("리플레이 미생성", self.manager.detailed_status())

    def test_cancel_single_and_all_and_detailed_status_shows_error(self) -> None:
        sid1 = "1cancelSpace1"
        sid2 = "1cancelSpace2"
        work_spaces = self.work_dir / "x_spaces"
        work_spaces.mkdir(parents=True, exist_ok=True)
        replay_tmp = work_spaces / f"space_{sid1}_replay.m4a.part"
        replay_tmp.write_bytes(b"partial")

        self.db.mark_x_space_checking_replay(
            sid1,
            url=f"https://x.com/i/spaces/{sid1}",
            title="Stuck 1",
            replay_attempts=2,
            next_replay_check_at="2099-01-01 00:00:00",
            error="리플레이 미생성 (상태: ended)",
        )
        self.db.mark_x_space_checking_replay(
            sid2,
            url=f"https://x.com/i/spaces/{sid2}",
            title="Stuck 2",
            replay_attempts=1,
            next_replay_check_at="2099-01-01 00:00:00",
            error="다운로드 타임아웃",
        )

        status_text = self.manager.detailed_status()
        self.assertIn("사유: 리플레이 미생성 (상태: ended)", status_text)
        self.assertIn("사유: 다운로드 타임아웃", status_text)

        res1, msg1 = asyncio.run(self.manager.cancel(f"https://x.com/i/spaces/{sid1}"))
        self.assertEqual(res1, "cancelled_db")
        self.assertIn(sid1, msg1)
        self.assertFalse(replay_tmp.exists())
        row1 = self.db.get_x_space(sid1)
        assert row1 is not None
        self.assertEqual(row1["status"], "failed")
        self.assertEqual(row1["error"], "사용자 취소")

        res_all, msg_all = asyncio.run(self.manager.cancel("all"))
        self.assertEqual(res_all, "cancelled_all")
        self.assertIn("리플레이 중단 1건", msg_all)
        row2 = self.db.get_x_space(sid2)
        assert row2 is not None
        self.assertEqual(row2["status"], "failed")

        # Cancelling again when nothing is active reports not_found.
        res_empty, _ = asyncio.run(self.manager.cancel("all"))
        self.assertEqual(res_empty, "not_found")

    def test_cancel_replay_waits_for_subprocess_exit_before_cleanup(self) -> None:
        sid = "1replayRace01"
        url = f"https://x.com/i/spaces/{sid}"
        work_spaces = self.work_dir / "x_spaces"
        work_spaces.mkdir(parents=True, exist_ok=True)
        live_file = work_spaces / f"space_{sid}_live.m4a"
        live_file.write_bytes(b"keep-live-audio")

        self.db.mark_x_space_checking_replay(
            sid,
            url=url,
            title="Racing Replay",
            live_path=str(live_file),
            replay_attempts=0,
            next_replay_check_at="2000-01-01 00:00:00",
        )

        events: list[str] = []
        orig_cleanup = self.manager._cleanup_space_work_files

        def tracked_cleanup(space_id: str, *, include_live: bool) -> None:
            events.append("cleanup")
            orig_cleanup(space_id, include_live=include_live)

        self.manager._cleanup_space_work_files = tracked_cleanup  # type: ignore[method-assign]

        def fake_run(cmd: list[str], *, timeout: int | None = None):
            return _completed(
                cmd,
                stdout=json.dumps({
                    "live_status": "was_live",
                    "title": "Racing Replay",
                    "formats": [{"ext": "m4a"}],
                }),
            )

        self.manager._run_cmd = fake_run  # type: ignore[method-assign]

        async def run_flow() -> tuple[str, str]:
            proc_started = asyncio.Event()
            release_proc = asyncio.Event()

            class _SignaledProcess(_FakeProcess):
                def send_signal(self, sig: object) -> None:
                    events.append("signaled")
                    super().send_signal(sig)
                    release_proc.set()

                def terminate(self) -> None:
                    events.append("signaled")
                    super().terminate()
                    release_proc.set()

                def kill(self) -> None:
                    events.append("killed")
                    super().kill()
                    release_proc.set()

            async def fake_spawn(cmd: list[str]):
                async def on_comm():
                    proc_started.set()
                    await release_proc.wait()
                    # Simulate a late write while shutting down before exit completes.
                    (work_spaces / f"space_{sid}_replay.m4a.part").write_bytes(b"late-chunk")
                    events.append("exited")
                    return b"", b""

                return _SignaledProcess(on_comm, returncode=130)

            self.manager._spawn_process = fake_spawn  # type: ignore[method-assign]
            await self.manager.poll_replay_checks(now=1_700_000_000.0)
            await asyncio.wait_for(proc_started.wait(), timeout=2.0)
            return await self.manager.cancel(sid)

        res, _ = asyncio.run(run_flow())
        self.assertEqual(res, "cancelled_replay")
        self.assertEqual(events, ["signaled", "exited", "cleanup"])
        self.assertEqual(list(work_spaces.glob(f"space_{sid}_replay*")), [])
        self.assertTrue(live_file.is_file())
        row = self.db.get_x_space(sid)
        assert row is not None
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["error"], "사용자 취소")
        self.assertEqual(self.manager.active_replay_processes, {})
        self.assertEqual(self.manager.active_replay_tasks, {})


if __name__ == "__main__":
    unittest.main()
