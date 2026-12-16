from __future__ import annotations

import asyncio
import logging
import re
import shutil
import unicodedata
from pathlib import Path

from yt_dlp import YoutubeDL

from .config import Config
from .database import ArchiveDB

log = logging.getLogger(__name__)


def normalize(value: str) -> str:
    return re.sub(r"[^\w]", "", unicodedata.normalize("NFKC", value).casefold())


class Archiver:
    def __init__(self, config: Config, db: ArchiveDB) -> None:
        self.config, self.db = config, db
        self.lock = asyncio.Lock()
        self.last_error: str | None = None

    def _options(self, *, flat: bool = False, authenticated: bool = False) -> dict:
        opts: dict = {"quiet": True, "no_warnings": True, "ignoreerrors": True, "noplaylist": not flat}
        if flat:
            opts.update(extract_flat="in_playlist", skip_download=True)
        else:
            opts.update({
                "format": "bestvideo+bestaudio/best",
                "merge_output_format": "mkv",
                "outtmpl": str(self.config.work_dir / "%(id)s.%(ext)s"),
                "continuedl": True,
                "overwrites": False,
                "postprocessors": [{"key": "FFmpegVideoRemuxer", "preferedformat": "mkv"}],
            })
            if authenticated and self.config.cookies_file and self.config.cookies_file.is_file():
                opts["cookiefile"] = str(self.config.cookies_file)
        return opts

    async def scan(self) -> int:
        if self.lock.locked():
            return 0
        async with self.lock:
            count = 0
            for channel_url in self.config.channels:
                try:
                    count += await asyncio.to_thread(self._scan_channel, channel_url)
                except Exception:
                    log.exception("Channel scan failed: %s", channel_url)
                    self.last_error = f"채널 검색 실패: {channel_url}"
            return count

    def _scan_channel(self, channel_url: str) -> int:
        added = 0
        is_owner = channel_url.rstrip("/") in {value.rstrip("/") for value in self.config.owner_channels}
        with YoutubeDL(self._options(flat=True)) as ydl:
            info = ydl.extract_info(channel_url.rstrip("/") + "/videos", download=False)
            if not info:
                return 0
            for item in info.get("entries") or []:
                if not item or not item.get("id"):
                    continue
                video_id = str(item["id"])
                if self.db.seen(video_id):
                    continue
                title = str(item.get("title") or video_id)
                if not is_owner:
                    details = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False) or item
                    title = str(details.get("title") or title)
                    text = " ".join((title, str(details.get("description") or ""), " ".join(details.get("tags") or [])))
                    if not self.matches(text):
                        self.db.record(video_id, title, channel_url, "skipped")
                        continue
                self.db.record(video_id, title, channel_url, "queued")
                added += 1
        return added

    def matches(self, text: str) -> bool:
        haystack = normalize(text)
        return any(normalize(word) in haystack for word in self.config.keywords if normalize(word))

    async def process_queue(self, limit: int = 3) -> int:
        if self.lock.locked():
            return 0
        async with self.lock:
            with self.db.connect() as db:
                rows = list(db.execute("SELECT * FROM videos WHERE status='queued' ORDER BY updated_at LIMIT ?", (limit,)))
            done = 0
            for row in rows:
                free_gb = shutil.disk_usage(self.config.work_dir).free / (1024**3)
                archive_free_gb = shutil.disk_usage(self.config.archive_dir).free / (1024**3)
                if min(free_gb, archive_free_gb) < self.config.min_free_gb:
                    self.last_error = (f"저장소 여유 공간 부족 (작업 {free_gb:.1f} GB, "
                                       f"보관 {archive_free_gb:.1f} GB)")
                    break
                self.db.record(row["video_id"], row["title"], row["channel"], "downloading")
                try:
                    await asyncio.to_thread(self._download, row["video_id"])
                    self.db.record(row["video_id"], row["title"], row["channel"], "completed")
                    done += 1
                except Exception as exc:
                    message = str(exc)[:500]
                    self.db.record(row["video_id"], row["title"], row["channel"], "failed", message)
                    self.last_error = f"다운로드 오류: {row['title']} ({message[:120]})"
                    log.exception("Download failed for %s", row["video_id"])
            return done

    def _download(self, video_id: str) -> None:
        self.config.work_dir.mkdir(parents=True, exist_ok=True)
        self.config.archive_dir.mkdir(parents=True, exist_ok=True)
        if list((self.config.archive_dir / video_id[:2]).glob(f"{video_id}.*")):
            return
        url = f"https://www.youtube.com/watch?v={video_id}"
        # Retry with cookies only when an unauthenticated public request fails.
        try:
            options = self._options()
            options["ignoreerrors"] = False
            with YoutubeDL(options) as ydl:
                ydl.download([url])
        except Exception:
            if not self.config.cookies_file or not self.config.cookies_file.is_file():
                raise
            options = self._options(authenticated=True)
            options["ignoreerrors"] = False
            with YoutubeDL(options) as ydl:
                ydl.download([url])
        candidates = list(self.config.work_dir.glob(f"{video_id}.*"))
        candidates = [p for p in candidates if p.is_file() and not p.name.endswith((".part", ".ytdl"))]
        if not candidates:
            raise RuntimeError("다운로드 완료 파일을 찾지 못했습니다")
        source = max(candidates, key=lambda p: p.stat().st_mtime)
        target_dir = self.config.archive_dir / video_id[:2]
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / source.name
        source.replace(target)

    async def update_ytdlp(self) -> str:
        if self.lock.locked() or self.db.active():
            return "건너뜀: 다운로드 작업 중"
        self.lock.acquire()
        try:
            before = await asyncio.to_thread(self._version)
            process = await asyncio.create_subprocess_exec("yt-dlp", "-U", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            output, _ = await process.communicate()
            after = await asyncio.to_thread(self._version)
            message = output.decode(errors="replace")[-1000:]
            if process.returncode:
                raise RuntimeError(message or f"yt-dlp -U 종료 코드 {process.returncode}")
            return f"{before} → {after}" if before != after else (message.strip() or f"최신 상태 ({after})")
        finally:
            self.lock.release()

    @staticmethod
    def _version() -> str:
        import subprocess
        result = subprocess.run(["yt-dlp", "--version"], check=True, capture_output=True, text=True, timeout=15)
        return result.stdout.strip()

    def cookie_status(self) -> str:
        path = self.config.cookies_file
        if not path:
            return "설정되지 않음"
        if not path.is_file():
            return "파일 없음"
        return f"설정됨 (수정 {path.stat().st_mtime_ns})"
