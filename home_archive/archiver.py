from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .config import Config
from .database import ArchiveDB

log = logging.getLogger(__name__)

_ALLOWED_YOUTUBE_HOSTS = frozenset({
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
})
_VIDEO_ID_RE = re.compile(r"[A-Za-z0-9_-]{11}")
_AUTH_ERROR_PATTERNS = (
    "sign in to confirm",
    "confirm your age",
    "members-only",
    "members on level",
    "join this channel",
    "login required",
    "cookies",
    "private video",
    "available to this channel's members",
    "http error 401",
    "http error 403",
)
_IGNORED_DOWNLOAD_SUFFIXES = frozenset({
    ".part",
    ".ytdl",
    ".tmp",
    ".json",
    ".webp",
    ".jpg",
    ".jpeg",
    ".png",
    ".vtt",
    ".srt",
})
_TEMP_ARCHIVE_SUFFIXES = frozenset({".part", ".ytdl", ".tmp"})
_ORPHAN_SUFFIXES = frozenset({".part", ".ytdl", ".tmp"})
_COPY_CHUNK_BYTES = 1024 * 1024


class StorageUnavailableError(RuntimeError):
    """Raised when a required external storage mount or sentinel is missing."""


class DownloadError(RuntimeError):
    """Raised when a media download fails."""


class CookieAuthError(DownloadError):
    """Raised when authentication is required or cookies appear expired/invalid."""


@dataclass(frozen=True)
class UpdateResult:
    status: str  # "updated" | "unchanged" | "skipped" | "failed"
    before: str | None
    after: str | None
    message: str


def normalize(value: str) -> str:
    return re.sub(r"[^\w]", "", unicodedata.normalize("NFKC", value).casefold())


def extract_youtube_video_id(url: str) -> str:
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() not in {"http", "https"}:
        raise ValueError("http/https URL만 지원합니다.")
    host = (parsed.hostname or "").lower()
    if host not in _ALLOWED_YOUTUBE_HOSTS:
        raise ValueError("YouTube 영상 URL만 지원합니다.")

    candidate = ""
    parts = [part for part in parsed.path.split("/") if part]
    if host == "youtu.be":
        candidate = parts[0] if parts else ""
    elif parsed.path == "/watch":
        candidate = parse_qs(parsed.query).get("v", [""])[0]
    elif len(parts) >= 2 and parts[0] in {"shorts", "live", "embed"}:
        candidate = parts[1]

    if not _VIDEO_ID_RE.fullmatch(candidate):
        raise ValueError("영상 ID를 확인할 수 없습니다.")
    return candidate


def is_auth_error(message: str) -> bool:
    lowered = message.casefold()
    return any(pattern in lowered for pattern in _AUTH_ERROR_PATTERNS)


def ensure_storage_ready(
    path: Path,
    *,
    require_mount: bool = False,
    sentinel_name: str = "",
) -> None:
    if sentinel_name:
        if not ((path / sentinel_name).exists() or (path.parent / sentinel_name).exists()):
            raise StorageUnavailableError(f"저장소 센티넬 파일({sentinel_name})이 없습니다: {path}")

    if require_mount:
        resolved = path.resolve(strict=False)
        anchor = Path(resolved.anchor) if resolved.anchor else Path("/")
        current = resolved
        mounted = False
        while current != anchor and current != current.parent:
            if os.path.ismount(current):
                mounted = True
                break
            current = current.parent
        if not mounted:
            raise StorageUnavailableError(f"외장 저장소가 마운트되지 않았습니다: {path}")

    path.mkdir(parents=True, exist_ok=True)


def atomic_move_file(source: Path, target_dir: Path, target_name: str | None = None) -> Path:
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / (target_name or source.name)

    same_device = source.stat().st_dev == target_dir.stat().st_dev
    if same_device:
        try:
            source.replace(target)
            return target
        except OSError as exc:
            if exc.errno != errno.EXDEV:
                raise

    tmp = target_dir / f".{target.name}.moving.tmp"
    expected_size = source.stat().st_size
    try:
        with source.open("rb") as src, tmp.open("wb") as dst:
            shutil.copyfileobj(src, dst, length=_COPY_CHUNK_BYTES)
            dst.flush()
            os.fsync(dst.fileno())
        actual_size = tmp.stat().st_size
        if actual_size != expected_size:
            raise OSError(f"복사 크기 불일치: expected={expected_size}, actual={actual_size}")
        tmp.replace(target)
    except BaseException:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                log.warning("Failed to remove temporary move file: %s", tmp)
        raise

    source.unlink()
    return target


def format_cookie_status(path: Path | None) -> str:
    if not path:
        return "설정되지 않음"
    if not path.is_file():
        return "파일 없음"
    stat = path.stat()
    modified = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
    age_seconds = max(0, time.time() - stat.st_mtime)
    days, rem = divmod(int(age_seconds), 86400)
    hours = rem // 3600
    age_text = f"{days}일 {hours}시간 전" if days else f"{hours}시간 전"
    status = f"설정됨 (수정 {modified.strftime('%Y-%m-%d %H:%M UTC')}, {age_text})"
    if os.name == "posix" and (stat.st_mode & 0o077):
        status += " · 주의: 파일 권한이 너무 넓습니다(chmod 600 권장)"
    return status


def collect_system_metrics() -> dict[str, str]:
    try:
        import psutil  # type: ignore[import-not-found]
    except ImportError:
        return {}

    metrics: dict[str, str] = {}
    try:
        mem = psutil.virtual_memory()
        metrics["ram"] = (
            f"{mem.percent:.0f}% ({(mem.total - mem.available) / 1024**3:.1f} / {mem.total / 1024**3:.1f} GB)"
        )
    except Exception:
        pass
    try:
        metrics["cpu"] = f"{psutil.cpu_percent(interval=None):.0f}%"
    except Exception:
        pass
    try:
        battery = psutil.sensors_battery()
        if battery is not None:
            plug = "충전 중" if battery.power_plugged else "배터리"
            metrics["battery"] = f"{battery.percent:.0f}% ({plug})"
    except Exception:
        pass
    return metrics


def _error_snippet(proc: subprocess.CompletedProcess[str], limit: int = 500) -> str:
    combined = "\n".join(part.strip() for part in (proc.stderr, proc.stdout) if part and part.strip())
    return combined[-limit:] if combined else f"종료 코드 {proc.returncode}"


class Archiver:
    def __init__(
        self,
        config: Config,
        db: ArchiveDB,
        on_alert: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self.on_alert = on_alert
        self.lock = asyncio.Lock()
        self.last_error: str | None = None

    async def _notify(self, message: str) -> None:
        if not self.on_alert:
            return
        try:
            await self.on_alert(message)
        except Exception:
            log.exception("Failed to send alert notification")

    @staticmethod
    def _ytdlp_base_cmd() -> list[str]:
        return [sys.executable, "-m", "yt_dlp"]

    def _exec(self, cmd: list[str], *, timeout: int | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            encoding="utf-8",
            errors="replace",
        )

    def _extract_json(self, args: list[str], *, timeout: int = 120) -> dict:
        proc = self._exec(self._ytdlp_base_cmd() + args, timeout=timeout)
        if proc.returncode != 0:
            raise RuntimeError(_error_snippet(proc, limit=300))
        payload = proc.stdout.strip()
        if not payload:
            return {}
        data = json.loads(payload)
        return data if isinstance(data, dict) else {}

    def _check_storages(self) -> None:
        ensure_storage_ready(
            self.config.work_dir,
            require_mount=self.config.require_mount_check,
            sentinel_name=self.config.work_mount_sentinel,
        )
        ensure_storage_ready(
            self.config.archive_dir,
            require_mount=self.config.require_mount_check,
            sentinel_name=self.config.archive_mount_sentinel,
        )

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
        owner_set = {value.rstrip("/") for value in self.config.owner_channels}
        is_owner = channel_url.rstrip("/") in owner_set
        info = self._extract_json([
            "--flat-playlist",
            "--dump-single-json",
            "--no-warnings",
            "--quiet",
            "--playlist-end",
            str(self.config.scan_playlist_limit),
            channel_url.rstrip("/") + "/videos",
        ])
        if not info:
            return 0
        for item in info.get("entries") or []:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            video_id = str(item["id"])
            if self.db.seen(video_id):
                continue
            title = str(item.get("title") or video_id)
            if not is_owner:
                try:
                    details = self._extract_json([
                        "--dump-single-json",
                        "--skip-download",
                        "--no-playlist",
                        "--no-warnings",
                        "--quiet",
                        f"https://www.youtube.com/watch?v={video_id}",
                    ])
                except Exception as exc:
                    log.warning("Metadata fetch failed for %s; deferring decision: %s", video_id, exc)
                    continue
                if not details:
                    log.warning("Empty metadata for %s; deferring decision", video_id)
                    continue
                title = str(details.get("title") or title)
                text = " ".join((
                    title,
                    str(details.get("description") or ""),
                    " ".join(str(tag) for tag in (details.get("tags") or [])),
                ))
                if not self.matches(text):
                    self.db.mark_skipped(video_id, title, channel_url)
                    continue
            self.db.mark_queued(video_id, title, channel_url)
            added += 1
        return added

    async def rescan_skipped(self, limit: int = 30) -> tuple[int, int]:
        if self.lock.locked():
            return 0, 0
        async with self.lock:
            rows = self.db.list_skipped(limit=limit)
            return await asyncio.to_thread(self._rescan_skipped_sync, rows)

    def _rescan_skipped_sync(self, rows: list[dict]) -> tuple[int, int]:
        checked = 0
        requeued = 0
        for row in rows:
            video_id = str(row["video_id"])
            channel = str(row["channel"])
            title = str(row["title"])
            try:
                details = self._extract_json([
                    "--dump-single-json",
                    "--skip-download",
                    "--no-playlist",
                    "--no-warnings",
                    "--quiet",
                    f"https://www.youtube.com/watch?v={video_id}",
                ])
            except Exception as exc:
                log.warning("Skipped rescan metadata fetch failed for %s: %s", video_id, exc)
                continue
            if not details:
                continue
            checked += 1
            title = str(details.get("title") or title)
            text = " ".join((
                title,
                str(details.get("description") or ""),
                " ".join(str(tag) for tag in (details.get("tags") or [])),
            ))
            if self.matches(text):
                self.db.mark_queued(video_id, title, channel, reset_retries=True)
                requeued += 1
        return checked, requeued

    def matches(self, text: str) -> bool:
        haystack = normalize(text)
        return any(normalize(word) in haystack for word in self.config.keywords if normalize(word))

    async def process_queue(self, limit: int = 3) -> int:
        if self.lock.locked():
            return 0
        async with self.lock:
            try:
                self._check_storages()
            except StorageUnavailableError as exc:
                message = str(exc)
                self.last_error = message
                log.error("Storage check failed: %s", message)
                await self._notify(f"저장소 접근 불가: {message}")
                return 0

            rows = self.db.fetch_due_queue(limit=limit)
            done = 0
            for row in rows:
                work_free_gb = shutil.disk_usage(self.config.work_dir).free / (1024**3)
                archive_free_gb = shutil.disk_usage(self.config.archive_dir).free / (1024**3)
                if (
                    work_free_gb < self.config.work_min_free_gb
                    or archive_free_gb < self.config.archive_min_free_gb
                ):
                    message = (
                        f"저장소 여유 공간 부족 "
                        f"(작업 {work_free_gb:.1f}/{self.config.work_min_free_gb} GB, "
                        f"보관 {archive_free_gb:.1f}/{self.config.archive_min_free_gb} GB)"
                    )
                    self.last_error = message
                    await self._notify(message)
                    break

                video_id = str(row["video_id"])
                title = str(row["title"])
                channel = str(row["channel"])
                self.db.mark_downloading(video_id, title, channel)
                try:
                    target = await asyncio.to_thread(self._download, video_id)
                    self.db.mark_completed(video_id, title, channel, str(target) if target else None)
                    done += 1
                except CookieAuthError as exc:
                    message = str(exc)[:500]
                    status, retries, _ = self.db.mark_failed(
                        video_id,
                        title,
                        channel,
                        message,
                        max_retries=self.config.max_retry_count,
                        base_backoff_minutes=self.config.retry_base_minutes,
                    )
                    self.last_error = f"쿠키 인증 오류: {title} ({message[:120]})"
                    log.warning("Auth error for %s (%s, attempt %d)", video_id, status, retries)
                    await self._notify(f"쿠키 인증 오류(만료 의심): {title} — {message[:180]}")
                except Exception as exc:
                    message = str(exc)[:500]
                    status, retries, _ = self.db.mark_failed(
                        video_id,
                        title,
                        channel,
                        message,
                        max_retries=self.config.max_retry_count,
                        base_backoff_minutes=self.config.retry_base_minutes,
                    )
                    self.last_error = f"다운로드 오류: {title} ({message[:120]})"
                    log.exception("Download failed for %s (%s, attempt %d)", video_id, status, retries)
                    if status == "permanent_failed":
                        await self._notify(f"영구 실패 ({retries}회 시도): {title} — {message[:180]}")
            return done

    def _download_args(self, url: str, *, authenticated: bool = False) -> list[str]:
        args = [
            "--no-playlist",
            "--no-warnings",
            "--format",
            "bestvideo+bestaudio/best",
            "--merge-output-format",
            "mkv",
            "--remux-video",
            "mkv",
            "--continue",
            "--no-overwrites",
            "--output",
            str(self.config.work_dir / "%(id)s.%(ext)s"),
        ]
        if authenticated and self.config.cookies_file and self.config.cookies_file.is_file():
            args.extend(["--cookies", str(self.config.cookies_file)])
        args.append(url)
        return args

    def _find_existing_archive(self, video_id: str) -> Path | None:
        target_dir = self.config.archive_dir / video_id[:2]
        if not target_dir.is_dir():
            return None
        candidates = [
            p
            for p in target_dir.glob(f"{video_id}.*")
            if p.is_file() and p.suffix.lower() not in _TEMP_ARCHIVE_SUFFIXES
        ]
        if not candidates:
            return None
        return max(candidates, key=lambda p: p.stat().st_mtime)

    def _download(self, video_id: str) -> Path:
        self._check_storages()
        existing = self._find_existing_archive(video_id)
        if existing is not None:
            return existing

        url = f"https://www.youtube.com/watch?v={video_id}"
        proc = self._exec(self._ytdlp_base_cmd() + self._download_args(url))
        if proc.returncode != 0:
            err_text = _error_snippet(proc)
            if is_auth_error(err_text):
                if self.config.cookies_file and self.config.cookies_file.is_file():
                    auth_proc = self._exec(
                        self._ytdlp_base_cmd() + self._download_args(url, authenticated=True)
                    )
                    if auth_proc.returncode != 0:
                        auth_err = _error_snippet(auth_proc)
                        if is_auth_error(auth_err):
                            raise CookieAuthError(auth_err)
                        raise DownloadError(auth_err)
                else:
                    raise CookieAuthError(f"인증 필요(쿠키 없음): {err_text[:400]}")
            else:
                raise DownloadError(err_text)

        candidates = [
            p
            for p in self.config.work_dir.glob(f"{video_id}.*")
            if p.is_file() and p.suffix.lower() not in _IGNORED_DOWNLOAD_SUFFIXES
        ]
        if not candidates:
            raise DownloadError("다운로드 완료 파일을 찾지 못했습니다")
        source = max(candidates, key=lambda p: p.stat().st_mtime)
        target_dir = self.config.archive_dir / video_id[:2]
        return atomic_move_file(source, target_dir)

    def cleanup_orphans(self) -> int:
        if not self.config.work_dir.is_dir():
            return 0
        protected = self.db.active_and_queued_ids()
        cutoff = time.time() - self.config.orphan_max_age_hours * 3600
        removed = 0
        for entry in self.config.work_dir.iterdir():
            if not entry.is_file():
                continue
            if entry.suffix.lower() not in _ORPHAN_SUFFIXES:
                continue
            stem_id = entry.name.split(".", 1)[0]
            if stem_id in protected:
                continue
            try:
                if entry.stat().st_mtime >= cutoff:
                    continue
                entry.unlink()
                removed += 1
            except OSError:
                log.warning("Failed to remove orphan temp file: %s", entry)
        return removed

    async def update_ytdlp(self) -> UpdateResult:
        if self.lock.locked() or self.db.active():
            return UpdateResult("skipped", None, None, "건너뜀: 다운로드 작업 중")
        async with self.lock:
            if self.db.active():
                return UpdateResult("skipped", None, None, "건너뜀: 다운로드 작업 중")
            before: str | None = None
            after: str | None = None
            try:
                before = await asyncio.to_thread(self._version)
                cmd = (
                    shlex.split(self.config.ytdlp_update_cmd)
                    if self.config.ytdlp_update_cmd
                    else [sys.executable, "-m", "pip", "install", "-U", "yt-dlp"]
                )
                proc = await asyncio.to_thread(self._exec, cmd, timeout=300)
                if proc.returncode != 0:
                    err = _error_snippet(proc, limit=400)
                    result = UpdateResult("failed", before, after, f"업데이트 실패: {err}")
                    await self._notify(f"yt-dlp 업데이트 실패: {err[:180]}")
                    return result
                after = await asyncio.to_thread(self._version)
                if before != after:
                    result = UpdateResult("updated", before, after, f"{before} → {after}")
                    await self._notify(f"yt-dlp 업데이트 완료: {before} → {after}")
                    return result
                return UpdateResult("unchanged", before, after, f"최신 상태 ({after})")
            except Exception as exc:
                err = str(exc)[:300]
                result = UpdateResult("failed", before, after, f"업데이트 실패: {err}")
                await self._notify(f"yt-dlp 업데이트 실패: {err[:180]}")
                return result

    def _version(self) -> str:
        proc = self._exec(self._ytdlp_base_cmd() + ["--version"], timeout=15)
        if proc.returncode != 0:
            raise RuntimeError(_error_snippet(proc, limit=200))
        return proc.stdout.strip()

    def cookie_status(self) -> str:
        return format_cookie_status(self.config.cookies_file)
