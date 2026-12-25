from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from .config import Config
from .database import ArchiveDB
from .naming import (
    build_archive_filename,
    classify_archive_subfolder,
    format_upload_date,
    resolve_collision_path,
)
from .summarizer import summarize_error_log

log = logging.getLogger(__name__)

_ALLOWED_YOUTUBE_HOSTS = frozenset({
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtu.be",
})
_ALLOWED_CHANNEL_HOSTS = frozenset({
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
})
_CHANNEL_SUFFIX_RE = re.compile(r"/(?:videos|streams|shorts|featured|live)/?$", re.IGNORECASE)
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
_YTDLP_PROGRESS_RE = re.compile(
    r"\[download\]\s+(\d{1,3}(?:\.\d+)?%)(?:\s+of\s+[^\s]+)?(?:\s+at\s+([^\s]+))?(?:\s+ETA\s+([^\s]+))?"
)
_FFMPEG_TIME_RE = re.compile(r"\btime=(\d{1,3}:\d{2}:\d{2})(?:\.\d+)?")
_STREAM_TAIL_CHARS = 8192


def parse_progress_line(line: str) -> str | None:
    yt_match = _YTDLP_PROGRESS_RE.search(line)
    if yt_match:
        pct, speed, eta = yt_match.group(1), yt_match.group(2), yt_match.group(3)
        parts = [pct]
        if speed and speed.lower() != "unknown":
            parts.append(speed)
        if eta and eta.lower() != "unknown":
            parts.append(f"ETA {eta}")
        return " · ".join(parts)

    ff_match = _FFMPEG_TIME_RE.search(line)
    if ff_match:
        return ff_match.group(1)

    return None


class StorageUnavailableError(RuntimeError):
    """Raised when a required external storage mount or sentinel is missing."""


class DownloadError(RuntimeError):
    """Raised when a media download fails."""


class DownloadCancelledError(DownloadError):
    """Raised when a download is cancelled by the user."""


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


def parse_cancel_target(raw: str) -> str:
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("취소할 영상의 YouTube URL, 11자리 영상 ID, 또는 'all'을 입력하세요.")
    if cleaned.casefold() == "all":
        return "all"
    if _VIDEO_ID_RE.fullmatch(cleaned):
        return cleaned
    try:
        return extract_youtube_video_id(cleaned)
    except ValueError as exc:
        raise ValueError("취소할 영상의 YouTube URL, 11자리 영상 ID, 또는 'all'을 입력하세요.") from exc


def validate_youtube_channel_url(url: str) -> str:
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() not in {"http", "https"}:
        raise ValueError("http/https URL만 지원합니다.")
    host = (parsed.hostname or "").lower()
    if host not in _ALLOWED_CHANNEL_HOSTS:
        raise ValueError("YouTube 채널 URL만 지원합니다.")
    path = _CHANNEL_SUFFIX_RE.sub("", parsed.path.rstrip("/"))
    parts = [part for part in path.split("/") if part]
    if not parts:
        raise ValueError("올바른 YouTube 채널 경로가 아닙니다.")
    if parts[0].startswith("@") and len(parts[0]) > 1:
        canonical_path = f"/{parts[0]}"
    elif parts[0] in {"channel", "c", "user"} and len(parts) >= 2:
        canonical_path = f"/{parts[0]}/{parts[1]}"
    else:
        raise ValueError("채널 URL은 /@핸들, /channel/ID, /c/이름, /user/이름 형식이어야 합니다.")
    return f"https://www.youtube.com{canonical_path}"


def remux_to_mp4(
    source: Path,
    *,
    exec_fn: Callable[..., subprocess.CompletedProcess[str]],
    timeout: int = 1800,
) -> Path:
    if source.suffix.lower() == ".mp4":
        return source
    mp4_tmp = source.with_name(f"{source.stem}.remux.mp4")
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(source),
        "-c",
        "copy",
        "-movflags",
        "+faststart",
        str(mp4_tmp),
    ]
    try:
        proc = exec_fn(cmd, timeout=timeout)
    except Exception as exc:
        log.warning("ffmpeg remux to mp4 raised (%s); keeping %s", exc, source.name)
        if mp4_tmp.exists():
            try:
                mp4_tmp.unlink()
            except OSError:
                pass
        return source

    if proc.returncode == 0 and mp4_tmp.is_file() and mp4_tmp.stat().st_size > 0:
        final_mp4 = source.with_suffix(".mp4")
        mp4_tmp.replace(final_mp4)
        try:
            source.unlink()
        except OSError:
            log.warning("Failed to remove intermediate file after mp4 remux: %s", source)
        return final_mp4

    log.warning("ffmpeg stream-copy remux to mp4 failed for %s; falling back to %s", source.name, source.suffix)
    if mp4_tmp.exists():
        try:
            mp4_tmp.unlink()
        except OSError:
            pass
    return source


def _parse_frame_rate(raw: Any) -> float | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text or text == "0/0":
        return None
    try:
        if "/" in text:
            num_s, den_s = text.split("/", 1)
            den = float(den_s)
            if den <= 0:
                return None
            value = float(num_s) / den
        else:
            value = float(text)
    except (ValueError, ZeroDivisionError):
        return None
    if 0 < value <= 240:
        return round(value, 2)
    return None


def probe_video_media_info(
    path: Path,
    *,
    exec_fn: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    timeout: int = 15,
) -> tuple[str | None, float | None]:
    if not path.is_file():
        return None, None
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height,r_frame_rate,avg_frame_rate",
        "-of",
        "json",
        str(path),
    ]
    try:
        if exec_fn is not None:
            proc = exec_fn(cmd, timeout=timeout)
        else:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
    except Exception as exc:
        log.warning("ffprobe failed for %s: %s", path.name, exc)
        return None, None

    if proc.returncode != 0 or not (proc.stdout or "").strip():
        return None, None

    try:
        data = json.loads(proc.stdout)
        streams = data.get("streams") if isinstance(data, dict) else None
        if not isinstance(streams, list) or not streams or not isinstance(streams[0], dict):
            return None, None
        stream = streams[0]
    except (json.JSONDecodeError, TypeError, KeyError):
        return None, None

    resolution: str | None = None
    width = stream.get("width")
    height = stream.get("height")
    if isinstance(width, int) and isinstance(height, int) and width > 0 and height > 0:
        resolution = f"{min(width, height)}p"

    fps = _parse_frame_rate(stream.get("avg_frame_rate"))
    if fps is None:
        fps = _parse_frame_rate(stream.get("r_frame_rate"))

    return resolution, fps


def format_media_info(resolution: str | None, fps: float | None) -> str | None:
    parts: list[str] = []
    if resolution:
        parts.append(resolution)
    if fps is not None and fps > 0:
        if abs(fps - round(fps)) < 0.005:
            parts.append(f"{int(round(fps))}fps")
        else:
            fps_text = f"{fps:.2f}".rstrip("0").rstrip(".")
            parts.append(f"{fps_text}fps")
    return "/".join(parts) if parts else None


def is_auth_error(message: str) -> bool:
    lowered = message.casefold()
    return any(pattern in lowered for pattern in _AUTH_ERROR_PATTERNS)


def should_retry_with_cookies(message: str) -> bool:
    if is_auth_error(message):
        return True
    lowered = message.casefold()
    return "requested format is not available" in lowered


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


def _signal_process_tree(proc: subprocess.Popen[str], *, force: bool = False) -> None:
    if proc.poll() is not None:
        return
    sig_name = "SIGKILL" if force else "SIGTERM"
    killed_children = 0
    try:
        import psutil  # type: ignore[import-not-found]

        parent = psutil.Process(proc.pid)
        children = parent.children(recursive=True)
        for child in children:
            try:
                if force:
                    child.kill()
                else:
                    child.terminate()
                killed_children += 1
            except psutil.Error:
                pass
    except Exception:
        pass

    if os.name == "posix":
        sig = signal.SIGKILL if force else signal.SIGTERM
        try:
            os.killpg(os.getpgid(proc.pid), sig)
        except (ProcessLookupError, PermissionError, OSError):
            pass

    if proc.poll() is None:
        try:
            if force:
                proc.kill()
            else:
                proc.terminate()
        except OSError:
            pass

    log.info(
        "Sent %s to download process pid=%s (children_signaled=%d)",
        sig_name,
        proc.pid,
        killed_children,
    )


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
        self._proc_lock = threading.Lock()
        self._active_video_id: str | None = None
        self._active_proc: subprocess.Popen[str] | None = None
        self._cancel_requested: set[str] = set()
        self._rerun_requested = False
        self._progress: dict[str, str] = {}

    def get_progress(self, video_id: str) -> str | None:
        with self._proc_lock:
            return self._progress.get(video_id)

    def _set_progress(self, video_id: str, value: str | None) -> None:
        with self._proc_lock:
            if value:
                self._progress[video_id] = value
            else:
                self._progress.pop(video_id, None)

    def _is_cancelled(self, video_id: str) -> bool:
        with self._proc_lock:
            return video_id in self._cancel_requested

    def _raise_if_cancelled(self, video_id: str) -> None:
        if self._is_cancelled(video_id):
            raise DownloadCancelledError("다운로드가 취소되었습니다.")

    def _cleanup_work_files(self, video_id: str) -> int:
        if not self.config.work_dir.is_dir():
            return 0
        removed = 0
        for path in self.config.work_dir.glob(f"{video_id}.*"):
            if not path.is_file():
                continue
            try:
                path.unlink()
                removed += 1
            except OSError:
                log.warning("Failed to remove work file during cancel: %s", path)
        return removed

    @staticmethod
    def _cancel_proc_with_escalation(proc: subprocess.Popen[str], grace_seconds: float = 2.0) -> None:
        if proc.poll() is not None:
            return
        _signal_process_tree(proc, force=False)

        def _force_kill() -> None:
            if proc.poll() is None:
                _signal_process_tree(proc, force=True)

        timer = threading.Timer(grace_seconds, _force_kill)
        timer.daemon = True
        timer.start()

    def cancel(self, video_id: str) -> str | None:
        proc: subprocess.Popen[str] | None = None
        is_active = False
        with self._proc_lock:
            if self._active_video_id == video_id:
                self._cancel_requested.add(video_id)
                proc = self._active_proc
                is_active = True
        if is_active:
            log.info("Cancel requested for active download %s (has_proc=%s)", video_id, proc is not None)
            if proc is not None:
                self._cancel_proc_with_escalation(proc)
            return "downloading"

        if self.db.cancel_queued(video_id) > 0:
            self._cleanup_work_files(video_id)
            return "queued"
        return None

    def cancel_all(self) -> tuple[int, int]:
        proc: subprocess.Popen[str] | None = None
        active_count = 0
        with self._proc_lock:
            if self._active_video_id is not None:
                self._cancel_requested.add(self._active_video_id)
                proc = self._active_proc
                active_count = 1
        if active_count:
            log.info("Cancel-all requested for active download (has_proc=%s)", proc is not None)
        if proc is not None:
            self._cancel_proc_with_escalation(proc)

        pending_ids = [
            str(row["video_id"])
            for row in self.db.list_queue(limit=500)
            if str(row["status"]) in ("queued", "failed")
        ]
        queued_count = self.db.cancel_queued(None)
        for vid in pending_ids:
            self._cleanup_work_files(vid)
        return active_count, queued_count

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

    def _exec(
        self,
        cmd: list[str],
        *,
        timeout: int | None = None,
        on_line: Callable[[str], None] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        with self._proc_lock:
            if self._active_video_id and self._active_video_id in self._cancel_requested:
                raise DownloadCancelledError("다운로드가 취소되었습니다.")

        popen_kwargs: dict[str, Any] = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
        }
        if os.name == "posix":
            popen_kwargs["start_new_session"] = True
        proc = subprocess.Popen(cmd, **popen_kwargs)
        cancelled_before_register = False
        with self._proc_lock:
            if self._active_video_id and self._active_video_id in self._cancel_requested:
                cancelled_before_register = True
            else:
                self._active_proc = proc

        if cancelled_before_register:
            try:
                _signal_process_tree(proc)
                try:
                    proc.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    _signal_process_tree(proc, force=True)
                    proc.communicate()
            except OSError:
                pass
            raise DownloadCancelledError("다운로드가 취소되었습니다.")

        try:
            if on_line is None:
                try:
                    stdout, stderr = proc.communicate(timeout=timeout)
                except subprocess.TimeoutExpired:
                    _signal_process_tree(proc, force=True)
                    proc.communicate()
                    raise
            else:
                stdout_chunks: list[str] = []
                stderr_chunks: list[str] = []

                def _drain(stream: Any, bucket: list[str]) -> None:
                    buf = ""
                    total = 0
                    try:
                        while True:
                            ch = stream.read(256)
                            if not ch:
                                break
                            bucket.append(ch)
                            total += len(ch)
                            while total > _STREAM_TAIL_CHARS and len(bucket) > 1:
                                dropped = bucket.pop(0)
                                total -= len(dropped)
                            buf += ch
                            parts = re.split(r"[\r\n]+", buf)
                            buf = parts[-1]
                            for line in parts[:-1]:
                                if line:
                                    try:
                                        on_line(line)
                                    except Exception:
                                        pass
                        if buf:
                            try:
                                on_line(buf)
                            except Exception:
                                pass
                    finally:
                        try:
                            stream.close()
                        except Exception:
                            pass

                t_out = threading.Thread(target=_drain, args=(proc.stdout, stdout_chunks), daemon=True)
                t_err = threading.Thread(target=_drain, args=(proc.stderr, stderr_chunks), daemon=True)
                t_out.start()
                t_err.start()
                try:
                    proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    _signal_process_tree(proc, force=True)
                    proc.wait()
                    raise
                finally:
                    t_out.join(timeout=5)
                    t_err.join(timeout=5)
                stdout = "".join(stdout_chunks)
                stderr = "".join(stderr_chunks)
        finally:
            with self._proc_lock:
                if self._active_proc is proc:
                    self._active_proc = None

        with self._proc_lock:
            if self._active_video_id and self._active_video_id in self._cancel_requested:
                raise DownloadCancelledError("다운로드가 취소되었습니다.")

        return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)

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
        entries = [item for item in (info.get("entries") or []) if isinstance(item, dict) and item.get("id")]
        if self.config.seed_existing_on_first_scan and not self.db.is_channel_seeded(channel_url):
            for item in entries:
                video_id = str(item["id"])
                if not self.db.seen(video_id):
                    title = str(item.get("title") or video_id)
                    self.db.mark_seeded(video_id, title, channel_url)
            self.db.mark_channel_seeded(channel_url)
            log.info("Seeded %d existing videos for channel %s", len(entries), channel_url)
            return 0
        for item in entries:
            video_id = str(item["id"])
            if self.db.seen(video_id):
                continue
            live_status = str(item.get("live_status") or "").strip().lower()
            if live_status == "is_upcoming":
                log.info("Skipping upcoming stream during VOD scan: %s", video_id)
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
            self._rerun_requested = True
            return 0
        async with self.lock:
            done = 0
            while True:
                self._rerun_requested = False
                try:
                    self._check_storages()
                except StorageUnavailableError as exc:
                    message = str(exc)
                    self.last_error = message
                    log.error("Storage check failed: %s", message)
                    await self._notify(f"저장소 접근 불가: {message}")
                    return done

                rows = self.db.fetch_due_queue(limit=limit)
                if not rows:
                    break
                aborted_for_space = False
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
                        aborted_for_space = True
                        break

                    video_id = str(row["video_id"])
                    title = str(row["title"])
                    channel = str(row["channel"])
                    fresh = self.db.get_video(video_id)
                    if fresh is None or str(fresh["status"]) == "cancelled":
                        continue
                    self.db.mark_downloading(video_id, title, channel)
                    try:
                        target = await asyncio.to_thread(self._download, video_id)
                        resolution, fps = (
                            await asyncio.to_thread(probe_video_media_info, target)
                            if target is not None
                            else (None, None)
                        )
                        self.db.mark_completed(
                            video_id,
                            title,
                            channel,
                            str(target) if target else None,
                            resolution=resolution,
                            fps=fps,
                        )
                        done += 1
                    except DownloadCancelledError:
                        self.db.mark_cancelled(video_id, title, channel)
                        log.info("Download cancelled for %s", video_id)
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
                        if "this live event will begin in" in message.casefold():
                            self.db.mark_skipped(video_id, title, channel)
                            log.info("Deferred upcoming live event from VOD queue: %s", video_id)
                            continue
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
                            alert_msg = f"영구 실패 ({retries}회 시도): {title} — {message[:180]}"
                            if self.config.gemini_api_key and len(message) >= 300:
                                summary = await asyncio.to_thread(
                                    summarize_error_log,
                                    message,
                                    api_key=self.config.gemini_api_key,
                                    model=self.config.gemini_summary_model,
                                )
                                if summary:
                                    alert_msg += f"\n요약: {summary}"
                            await self._notify(alert_msg)

                if aborted_for_space or not self._rerun_requested:
                    break
            return done

    def _download_args(self, url: str, *, authenticated: bool = False) -> list[str]:
        args = [
            "--no-playlist",
            "--no-warnings",
            "--newline",
            "--format",
            "bv*+ba/b",
            "--merge-output-format",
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

    def _fetch_video_metadata(self, video_id: str) -> dict[str, Any]:
        base_args = [
            "--dump-single-json",
            "--skip-download",
            "--no-playlist",
            "--no-warnings",
            "--quiet",
        ]
        url = f"https://www.youtube.com/watch?v={video_id}"
        try:
            return self._extract_json([*base_args, url])
        except Exception as exc:
            if (
                is_auth_error(str(exc))
                and self.config.cookies_file
                and self.config.cookies_file.is_file()
            ):
                try:
                    return self._extract_json([*base_args, "--cookies", str(self.config.cookies_file), url])
                except Exception:
                    return {}
            return {}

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
        row = self.db.get_video(video_id)
        if row and row.get("file_path"):
            recorded_path = Path(str(row["file_path"]))
            if recorded_path.is_file() and recorded_path.suffix.lower() not in _TEMP_ARCHIVE_SUFFIXES:
                return recorded_path
        existing = self._find_existing_archive(video_id)
        if existing is not None:
            return existing

        with self._proc_lock:
            self._active_video_id = video_id

        def _on_progress_line(line: str) -> None:
            parsed = parse_progress_line(line)
            if parsed is not None:
                self._set_progress(video_id, parsed)

        def _run_exec(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            try:
                return self._exec(cmd, on_line=_on_progress_line)
            except TypeError:
                return self._exec(cmd)

        try:
            self._raise_if_cancelled(video_id)
            metadata = self._fetch_video_metadata(video_id)
            self._raise_if_cancelled(video_id)
            url = f"https://www.youtube.com/watch?v={video_id}"
            proc = _run_exec(self._ytdlp_base_cmd() + self._download_args(url))
            self._raise_if_cancelled(video_id)
            if proc.returncode != 0:
                err_text = _error_snippet(proc)
                if should_retry_with_cookies(err_text):
                    if self.config.cookies_file and self.config.cookies_file.is_file():
                        auth_proc = _run_exec(
                            self._ytdlp_base_cmd() + self._download_args(url, authenticated=True)
                        )
                        self._raise_if_cancelled(video_id)
                        if auth_proc.returncode != 0:
                            auth_err = _error_snippet(auth_proc)
                            if is_auth_error(auth_err):
                                raise CookieAuthError(auth_err)
                            raise DownloadError(auth_err)
                    elif is_auth_error(err_text):
                        raise CookieAuthError(f"인증 필요(쿠키 없음): {err_text[:400]}")
                    else:
                        raise DownloadError(err_text)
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
            self._set_progress(video_id, "mp4 remux 중...")
            final_work_file = remux_to_mp4(source, exec_fn=self._exec)
            self._raise_if_cancelled(video_id)

            subfolder = classify_archive_subfolder(metadata)
            channel_name = str(
                metadata.get("channel")
                or metadata.get("uploader")
                or (row["channel"] if row else "")
                or "channel"
            )
            title = str(metadata.get("title") or (row["title"] if row else video_id) or video_id)
            upload_date = format_upload_date(
                metadata.get("upload_date") if isinstance(metadata.get("upload_date"), str) else None,
                metadata.get("timestamp") if isinstance(metadata.get("timestamp"), (int, float)) else None,
            )
            target_dir = self.config.archive_dir / subfolder
            target_dir.mkdir(parents=True, exist_ok=True)
            filename = build_archive_filename(channel_name, upload_date, title, final_work_file.suffix.lstrip("."))
            target_path = resolve_collision_path(target_dir, filename)
            self._raise_if_cancelled(video_id)
            self._set_progress(video_id, "보관 폴더 이동 중...")
            return atomic_move_file(final_work_file, target_dir, target_name=target_path.name)
        except DownloadCancelledError:
            self._cleanup_work_files(video_id)
            raise
        finally:
            self._set_progress(video_id, None)
            with self._proc_lock:
                if self._active_video_id == video_id:
                    self._active_video_id = None
                self._cancel_requested.discard(video_id)

    def backup_database(self) -> Path | None:
        if not self.config.db_backup_dir:
            return None
        ensure_storage_ready(
            self.config.db_backup_dir,
            require_mount=self.config.require_mount_check,
        )
        return self.db.backup_to(self.config.db_backup_dir / "archive.backup.sqlite3")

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
