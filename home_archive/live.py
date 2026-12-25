from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import signal
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from .archiver import (
    _IGNORED_DOWNLOAD_SUFFIXES,
    Archiver,
    StorageUnavailableError,
    atomic_move_file,
    parse_progress_line,
    probe_video_media_info,
    remux_to_mp4,
)
from .config import Config
from .database import ArchiveDB
from .naming import (
    build_archive_filename,
    format_upload_date,
    resolve_collision_path,
)

log = logging.getLogger(__name__)


@dataclass
class LiveRecording:
    video_id: str
    channel_url: str
    channel_name: str
    title: str
    started_at: float
    process: Any
    task: asyncio.Task[None] | None = None
    progress: str = ""


@dataclass
class UpcomingStream:
    video_id: str
    channel_url: str
    channel_name: str
    title: str
    scheduled_at: float
    last_checked_at: float = 0.0


def _format_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _extract_scheduled_timestamp(item: dict[str, Any]) -> float | None:
    for key in ("release_timestamp", "scheduled_start_time"):
        value = item.get(key)
        if isinstance(value, (int, float)) and value > 0:
            return float(value)
    return None


class LiveManager:
    def __init__(
        self,
        config: Config,
        db: ArchiveDB,
        archiver: Archiver,
        on_alert: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self.archiver = archiver
        self.on_alert = on_alert
        self.active_recordings: dict[str, LiveRecording] = {}
        self.upcoming_streams: dict[str, UpcomingStream] = {}
        self._cancelled_ids: set[str] = set()
        self._last_channel_scan_at: float = 0.0
        self.last_error: str | None = None

    @staticmethod
    def _signal_process(proc: Any) -> None:
        if proc.returncode is not None:
            return
        if os.name == "posix":
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGINT)
                return
            except (ProcessLookupError, PermissionError, OSError, AttributeError):
                pass
        try:
            if os.name == "posix":
                proc.send_signal(signal.SIGINT)
            else:
                proc.terminate()
        except ProcessLookupError:
            pass
        except OSError:
            pass

    def _cleanup_live_work_files(self, video_id: str) -> int:
        if not self.config.work_dir.is_dir():
            return 0
        removed = 0
        for path in self.config.work_dir.glob(f"live_{video_id}.*"):
            if not path.is_file():
                continue
            try:
                path.unlink()
                removed += 1
            except OSError:
                log.warning("Failed to remove live work file during cancel: %s", path)
        return removed

    async def cancel(self, video_id: str) -> str | None:
        if video_id in self.active_recordings:
            self._cancelled_ids.add(video_id)
            self._signal_process(self.active_recordings[video_id].process)
            return "live_recording"
        if video_id in self.upcoming_streams:
            stream = self.upcoming_streams.pop(video_id)
            self.db.mark_cancelled(video_id, stream.title, stream.channel_url)
            return "upcoming"
        return None

    async def cancel_all(self) -> tuple[int, int]:
        live_count = 0
        for video_id, rec in list(self.active_recordings.items()):
            self._cancelled_ids.add(video_id)
            self._signal_process(rec.process)
            live_count += 1

        upcoming_count = 0
        for video_id, stream in list(self.upcoming_streams.items()):
            self.upcoming_streams.pop(video_id, None)
            self.db.mark_cancelled(video_id, stream.title, stream.channel_url)
            upcoming_count += 1
        return live_count, upcoming_count

    async def _notify(self, message: str) -> None:
        if not self.on_alert:
            return
        try:
            await self.on_alert(message)
        except Exception:
            log.exception("Failed to deliver live recording alert")

    async def _spawn_process(self, cmd: list[str]) -> asyncio.subprocess.Process:
        kwargs: dict[str, Any] = {
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
        }
        if os.name == "posix":
            kwargs["start_new_session"] = True
        return await asyncio.create_subprocess_exec(*cmd, **kwargs)

    def _build_live_cmd(self, video_id: str) -> list[str]:
        url = f"https://www.youtube.com/watch?v={video_id}"
        return [
            *self.archiver._ytdlp_base_cmd(),
            "--live-from-start",
            "--no-playlist",
            "--no-warnings",
            "--format",
            "bv*+ba/b",
            "--merge-output-format",
            "mkv",
            "--output",
            str(self.config.work_dir / f"live_{video_id}.%(ext)s"),
            url,
        ]

    async def _check_ready_for_live(self) -> bool:
        try:
            self.archiver._check_storages()
        except StorageUnavailableError as exc:
            self.last_error = str(exc)
            await self._notify(f"라이브 감지 중단(저장소 접근 불가): {exc}")
            return False

        work_free_gb = shutil.disk_usage(self.config.work_dir).free / (1024**3)
        archive_free_gb = shutil.disk_usage(self.config.archive_dir).free / (1024**3)
        if work_free_gb < self.config.work_min_free_gb or archive_free_gb < self.config.archive_min_free_gb:
            msg = (
                f"라이브 감지 중단(여유 공간 부족): "
                f"작업 {work_free_gb:.1f}/{self.config.work_min_free_gb} GB, "
                f"보관 {archive_free_gb:.1f}/{self.config.archive_min_free_gb} GB"
            )
            self.last_error = msg
            await self._notify(msg)
            return False
        return True

    async def tick(self, *, now: float | None = None) -> int:
        """Adaptive scheduler: scan channels slowly, watch due upcoming streams every 30s."""
        if not self.config.enable_live_recording:
            return 0
        current = time.time() if now is None else now
        started = 0

        scan_interval = self.config.live_poll_interval_minutes * 60
        if self._last_channel_scan_at == 0.0 or (current - self._last_channel_scan_at) >= scan_interval:
            self._last_channel_scan_at = current
            started += await self.poll_live_channels(now=current)

        started += await self.poll_upcoming_streams(now=current)
        return started

    async def poll_live_channels(self, *, now: float | None = None) -> int:
        if not self.config.enable_live_recording:
            return 0
        if not self.config.owner_channels:
            return 0
        if not await self._check_ready_for_live():
            return 0

        current = time.time() if now is None else now
        started = 0
        for channel_url in sorted(self.config.owner_channels):
            if len(self.active_recordings) >= self.config.live_max_concurrent:
                break
            try:
                info = await asyncio.to_thread(
                    self.archiver._extract_json,
                    [
                        "--flat-playlist",
                        "--dump-single-json",
                        "--no-warnings",
                        "--quiet",
                        "--playlist-end",
                        "10",
                        channel_url.rstrip("/") + "/streams",
                    ],
                )
            except Exception as exc:
                log.warning("Live stream poll failed for %s: %s", channel_url, exc)
                self.last_error = f"라이브 감지 실패: {channel_url}"
                continue
            if not info:
                continue
            default_channel_name = str(info.get("channel") or info.get("uploader") or channel_url)
            for item in info.get("entries") or []:
                if not isinstance(item, dict) or not item.get("id"):
                    continue
                video_id = str(item["id"])
                live_status = str(item.get("live_status") or "").strip().lower()
                is_live = live_status == "is_live" or item.get("is_live") is True
                is_upcoming = live_status == "is_upcoming"

                if not is_live and not is_upcoming:
                    continue
                if video_id in self.active_recordings:
                    continue
                existing = self.db.get_video(video_id)
                if existing is not None and str(existing["status"]) in {"completed", "downloading", "cancelled"}:
                    continue

                title = str(item.get("title") or video_id)
                channel_name = str(item.get("channel") or item.get("uploader") or default_channel_name)

                if is_live:
                    if len(self.active_recordings) >= self.config.live_max_concurrent:
                        continue
                    self.upcoming_streams.pop(video_id, None)
                    if await self.start_recording(video_id, channel_url, title, channel_name):
                        started += 1
                elif is_upcoming:
                    scheduled_at = _extract_scheduled_timestamp(item)
                    if scheduled_at is None:
                        meta = await asyncio.to_thread(self.archiver._fetch_video_metadata, video_id)
                        scheduled_at = _extract_scheduled_timestamp(meta)
                        if meta.get("title"):
                            title = str(meta["title"])
                        if meta.get("channel") or meta.get("uploader"):
                            channel_name = str(meta.get("channel") or meta.get("uploader"))
                    if scheduled_at is None:
                        scheduled_at = current

                    prev = self.upcoming_streams.get(video_id)
                    if prev is None:
                        self.upcoming_streams[video_id] = UpcomingStream(
                            video_id=video_id,
                            channel_url=channel_url,
                            channel_name=channel_name,
                            title=title,
                            scheduled_at=scheduled_at,
                        )
                        log.info(
                            "Scheduled stream detected: %s (%s) at %s",
                            title,
                            video_id,
                            _format_utc(scheduled_at),
                        )
                        await self._notify(f"라이브 예정 감지: {title} ({_format_utc(scheduled_at)})")
                    else:
                        prev.title = title
                        prev.channel_name = channel_name
                        prev.scheduled_at = scheduled_at
        return started

    async def poll_upcoming_streams(self, *, now: float | None = None) -> int:
        if not self.config.enable_live_recording or not self.upcoming_streams:
            return 0
        current = time.time() if now is None else now
        lead = self.config.live_upcoming_lead_seconds
        poll_interval = self.config.live_upcoming_poll_seconds
        max_wait_seconds = self.config.live_upcoming_max_wait_minutes * 60

        due: list[UpcomingStream] = []
        expired_ids: list[str] = []
        for video_id, stream in list(self.upcoming_streams.items()):
            if video_id in self.active_recordings:
                expired_ids.append(video_id)
                continue
            if current > stream.scheduled_at + max_wait_seconds:
                expired_ids.append(video_id)
                continue
            if current < stream.scheduled_at - lead:
                continue
            if stream.last_checked_at > 0 and (current - stream.last_checked_at) < poll_interval:
                continue
            due.append(stream)

        for vid in expired_ids:
            removed = self.upcoming_streams.pop(vid, None)
            if removed is not None:
                log.info("Removed expired/active upcoming stream: %s (%s)", removed.title, vid)

        if not due:
            return 0
        if not await self._check_ready_for_live():
            return 0

        started = 0
        for stream in due:
            if len(self.active_recordings) >= self.config.live_max_concurrent:
                break
            stream.last_checked_at = current
            meta = await asyncio.to_thread(self.archiver._fetch_video_metadata, stream.video_id)
            if not meta:
                continue
            live_status = str(meta.get("live_status") or "").strip().lower()
            is_live = live_status == "is_live" or meta.get("is_live") is True
            if meta.get("title"):
                stream.title = str(meta["title"])
            if meta.get("channel") or meta.get("uploader"):
                stream.channel_name = str(meta.get("channel") or meta.get("uploader"))

            if is_live:
                self.upcoming_streams.pop(stream.video_id, None)
                if await self.start_recording(
                    stream.video_id,
                    stream.channel_url,
                    stream.title,
                    stream.channel_name,
                ):
                    started += 1
            elif live_status in {"was_live", "post_live", "not_live"}:
                self.upcoming_streams.pop(stream.video_id, None)
                log.info("Upcoming stream %s ended/changed (%s); stopped fast polling", stream.video_id, live_status)
            else:
                new_ts = _extract_scheduled_timestamp(meta)
                if new_ts is not None and abs(new_ts - stream.scheduled_at) >= 60:
                    log.info(
                        "Upcoming stream %s rescheduled: %s -> %s",
                        stream.video_id,
                        _format_utc(stream.scheduled_at),
                        _format_utc(new_ts),
                    )
                    stream.scheduled_at = new_ts
        return started

    async def start_recording(
        self,
        video_id: str,
        channel_url: str,
        title: str,
        channel_name: str,
    ) -> bool:
        if video_id in self.active_recordings:
            return False
        if len(self.active_recordings) >= self.config.live_max_concurrent:
            return False
        cmd = self._build_live_cmd(video_id)
        try:
            proc = await self._spawn_process(cmd)
        except Exception as exc:
            self.last_error = f"라이브 녹화 시작 실패: {title} ({exc})"
            log.exception("Failed to spawn live recording for %s", video_id)
            await self._notify(self.last_error)
            return False

        rec = LiveRecording(
            video_id=video_id,
            channel_url=channel_url,
            channel_name=channel_name,
            title=title,
            started_at=time.time(),
            process=proc,
        )
        self.db.mark_downloading(video_id, title, channel_url)
        self.active_recordings[video_id] = rec
        rec.task = asyncio.create_task(self._monitor_recording(rec))
        await self._notify(f"라이브 녹화 시작: {title} (`{video_id}`)")
        return True

    async def _read_process_with_progress(self, rec: LiveRecording) -> bytes:
        proc = rec.process
        stderr_stream = getattr(proc, "stderr", None)
        stdout_stream = getattr(proc, "stdout", None)
        if stderr_stream is None or not hasattr(stderr_stream, "read"):
            _, stderr = await proc.communicate()
            return stderr or b""

        stderr_tail: list[bytes] = []

        async def _drain_stdout() -> None:
            if stdout_stream is None or not hasattr(stdout_stream, "read"):
                return
            while True:
                chunk = await stdout_stream.read(1024)
                if not chunk:
                    break

        async def _drain_stderr() -> None:
            buf = ""
            total = 0
            while True:
                chunk = await stderr_stream.read(512)
                if not chunk:
                    break
                stderr_tail.append(chunk)
                total += len(chunk)
                while total > 8192 and len(stderr_tail) > 1:
                    total -= len(stderr_tail.pop(0))
                buf += chunk.decode("utf-8", errors="replace")
                parts = re.split(r"[\r\n]+", buf)
                buf = parts[-1]
                for line in parts[:-1]:
                    parsed = parse_progress_line(line)
                    if parsed is not None:
                        rec.progress = parsed

        await asyncio.gather(_drain_stdout(), _drain_stderr())
        await proc.wait()
        return b"".join(stderr_tail)

    async def _monitor_recording(self, rec: LiveRecording) -> None:
        try:
            stderr = await self._read_process_with_progress(rec)
            if rec.video_id in self._cancelled_ids:
                await asyncio.to_thread(self._cleanup_live_work_files, rec.video_id)
                self.db.mark_cancelled(rec.video_id, rec.title, rec.channel_url)
                await self._notify(f"라이브 녹화 취소됨: {rec.title} (`{rec.video_id}`)")
                return
            candidates = [
                p
                for p in self.config.work_dir.glob(f"live_{rec.video_id}.*")
                if p.is_file() and p.suffix.lower() not in _IGNORED_DOWNLOAD_SUFFIXES
            ]
            if not candidates:
                err_text = (stderr or b"").decode("utf-8", errors="replace").strip()[-300:]
                message = err_text or f"라이브 녹화 파일을 찾지 못했습니다 (종료 코드 {rec.process.returncode})"
                self.db.mark_failed(
                    rec.video_id,
                    rec.title,
                    rec.channel_url,
                    message,
                    max_retries=self.config.max_retry_count,
                    base_backoff_minutes=self.config.retry_base_minutes,
                )
                self.last_error = f"라이브 녹화 실패: {rec.title}"
                await self._notify(f"라이브 녹화 실패: {rec.title} — {message[:180]}")
                return

            source = max(candidates, key=lambda p: p.stat().st_mtime)
            final_work_file = await asyncio.to_thread(remux_to_mp4, source, exec_fn=self.archiver._exec)
            target_dir = self.config.archive_dir / "IRyShow"
            target_dir.mkdir(parents=True, exist_ok=True)
            filename = build_archive_filename(
                rec.channel_name,
                format_upload_date(timestamp=rec.started_at),
                rec.title,
                final_work_file.suffix.lstrip("."),
            )
            target_path = resolve_collision_path(target_dir, filename)
            moved = await asyncio.to_thread(
                atomic_move_file,
                final_work_file,
                target_dir,
                target_name=target_path.name,
            )
            resolution, fps = await asyncio.to_thread(probe_video_media_info, moved)
            self.db.mark_completed(
                rec.video_id,
                rec.title,
                rec.channel_url,
                str(moved),
                resolution=resolution,
                fps=fps,
            )
            await self._notify(f"라이브 녹화 완료: {rec.title} → IRyShow/{moved.name}")
        except Exception as exc:
            message = str(exc)[:400]
            self.db.mark_failed(
                rec.video_id,
                rec.title,
                rec.channel_url,
                message,
                max_retries=self.config.max_retry_count,
                base_backoff_minutes=self.config.retry_base_minutes,
            )
            self.last_error = f"라이브 후처리 오류: {rec.title}"
            log.exception("Live recording monitor failed for %s", rec.video_id)
            await self._notify(f"라이브 후처리 오류: {rec.title} — {message[:180]}")
        finally:
            self._cancelled_ids.discard(rec.video_id)
            self.active_recordings.pop(rec.video_id, None)

    async def stop_all(self, timeout: float = 20.0) -> None:
        recordings = list(self.active_recordings.values())
        if not recordings:
            return
        for rec in recordings:
            proc = rec.process
            if proc.returncode is not None:
                continue
            try:
                if os.name == "posix":
                    proc.send_signal(signal.SIGINT)
                else:
                    proc.terminate()
            except ProcessLookupError:
                pass
            except Exception:
                log.warning("Failed to signal live process for %s", rec.video_id)

        tasks = [rec.task for rec in recordings if rec.task is not None]
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=timeout)
            for rec in recordings:
                if rec.process.returncode is None:
                    try:
                        rec.process.kill()
                    except Exception:
                        pass
            if pending:
                await asyncio.wait(pending, timeout=5.0)

    @staticmethod
    def _format_elapsed(started_at: float) -> str:
        secs = max(0, int(time.time() - started_at))
        hours, rem = divmod(secs, 3600)
        mins, secs = divmod(rem, 60)
        return f"{hours:02d}:{mins:02d}:{secs:02d}"

    def status_summary(self) -> str:
        if not self.config.enable_live_recording:
            return "비활성"
        parts: list[str] = []
        if self.active_recordings:
            items = []
            for rec in self.active_recordings.values():
                elapsed = rec.progress or self._format_elapsed(rec.started_at)
                items.append(f"{rec.title} ({elapsed})")
            parts.append(f"녹화 중 {len(self.active_recordings)}건 ({', '.join(items)})")
        if self.upcoming_streams:
            next_stream = min(self.upcoming_streams.values(), key=lambda s: s.scheduled_at)
            parts.append(
                f"예정 {len(self.upcoming_streams)}건 (다음: {next_stream.title}, {_format_utc(next_stream.scheduled_at)})"
            )
        return " · ".join(parts) if parts else "대기 중 (활성)"
