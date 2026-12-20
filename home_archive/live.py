from __future__ import annotations

import asyncio
import logging
import os
import shutil
import signal
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from .archiver import (
    _IGNORED_DOWNLOAD_SUFFIXES,
    Archiver,
    StorageUnavailableError,
    atomic_move_file,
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
        self.last_error: str | None = None

    async def _notify(self, message: str) -> None:
        if not self.on_alert:
            return
        try:
            await self.on_alert(message)
        except Exception:
            log.exception("Failed to deliver live recording alert")

    async def _spawn_process(self, cmd: list[str]) -> asyncio.subprocess.Process:
        return await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

    def _build_live_cmd(self, video_id: str) -> list[str]:
        url = f"https://www.youtube.com/watch?v={video_id}"
        return [
            *self.archiver._ytdlp_base_cmd(),
            "--live-from-start",
            "--no-playlist",
            "--no-warnings",
            "--format",
            "bestvideo+bestaudio/best",
            "--merge-output-format",
            "mkv",
            "--output",
            str(self.config.work_dir / f"live_{video_id}.%(ext)s"),
            url,
        ]

    async def poll_live_channels(self) -> int:
        if not self.config.enable_live_recording:
            return 0
        if not self.config.owner_channels:
            return 0
        try:
            self.archiver._check_storages()
        except StorageUnavailableError as exc:
            self.last_error = str(exc)
            await self._notify(f"라이브 감지 중단(저장소 접근 불가): {exc}")
            return 0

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
            return 0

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
                if len(self.active_recordings) >= self.config.live_max_concurrent:
                    break
                if not isinstance(item, dict) or not item.get("id"):
                    continue
                is_live = item.get("live_status") == "is_live" or item.get("is_live") is True
                if not is_live:
                    continue
                video_id = str(item["id"])
                if video_id in self.active_recordings:
                    continue
                existing = self.db.get_video(video_id)
                if existing is not None and str(existing["status"]) in {"completed", "downloading"}:
                    continue
                title = str(item.get("title") or video_id)
                channel_name = str(item.get("channel") or item.get("uploader") or default_channel_name)
                if await self.start_recording(video_id, channel_url, title, channel_name):
                    started += 1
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

    async def _monitor_recording(self, rec: LiveRecording) -> None:
        try:
            _, stderr = await rec.process.communicate()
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
            self.db.mark_completed(rec.video_id, rec.title, rec.channel_url, str(moved))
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

    def status_summary(self) -> str:
        if not self.config.enable_live_recording:
            return "비활성"
        if self.active_recordings:
            titles = ", ".join(rec.title for rec in self.active_recordings.values())
            return f"녹화 중 {len(self.active_recordings)}건 ({titles})"
        return "대기 중 (활성)"
