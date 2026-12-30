from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .archiver import (
    _IGNORED_DOWNLOAD_SUFFIXES,
    Archiver,
    StorageUnavailableError,
    atomic_move_file,
    format_cookie_status,
    parse_progress_line,
)
from .config import Config
from .database import ArchiveDB

log = logging.getLogger(__name__)

SPACE_STATUS_LABELS: dict[str, str] = {
    "waiting": "대기 중",
    "recording": "라이브 녹화 중",
    "checking_replay": "리플레이 확인 중",
    "replaced": "교체 완료",
    "finalized_live": "교체 완료(라이브 확정)",
    "failed": "실패",
}

_ALLOWED_X_HOSTS = frozenset({
    "x.com",
    "www.x.com",
    "mobile.x.com",
    "twitter.com",
    "www.twitter.com",
    "mobile.twitter.com",
})
_RESERVED_X_PATHS = frozenset({
    "i",
    "home",
    "explore",
    "search",
    "settings",
    "notifications",
    "messages",
    "compose",
    "intent",
    "share",
    "login",
    "signup",
    "tos",
    "privacy",
})
_SPACE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,32}$")
_X_HANDLE_RE = re.compile(r"^[A-Za-z0-9_]{1,15}$")

_RATE_LIMIT_PATTERNS = (
    "http error 429",
    "status 429",
    "429 too many",
    "too many requests",
    "rate limit",
    "ratelimit",
)
_AUTH_ERROR_PATTERNS = (
    "http error 401",
    "http error 403",
    "status 401",
    "status 403",
    "unauthorized",
    "login required",
    "log in",
    "cookies",
    "could not authenticate",
    "csrf",
    "auth_token",
)

# Public X web client bearer token (not a user credential).
_DEFAULT_X_BEARER_TOKEN = (
    "AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejRCOuH5E6I8xnZz4puTs%3D"
    "1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA"
)
_DEFAULT_USER_BY_SCREEN_NAME_QUERY_ID = "G3KGOASz96M-Qu0nwmGXNg"
_DEFAULT_AUDIO_SPACE_BY_AUTHOR_QUERY_ID = "xjTKygiZBMO_4K8X0M2F0Q"

_USER_BY_SCREEN_NAME_FEATURES = {
    "hidden_profile_subscriptions_enabled": True,
    "rweb_tipjar_consumption_enabled": True,
    "responsive_web_graphql_exclude_directive_enabled": True,
    "verified_phone_label_enabled": False,
    "subscriptions_verification_info_is_identity_verified_enabled": True,
    "highlights_tweets_tab_ui_enabled": True,
    "responsive_web_twitter_article_notes_tab_enabled": True,
    "creator_subscriptions_tweet_preview_api_enabled": True,
    "responsive_web_graphql_skip_user_profile_image_extensions_enabled": False,
    "responsive_web_graphql_timeline_navigation_enabled": True,
}
_SPACE_BY_AUTHOR_FEATURES = {
    "spaces_2022_h2_spaces_communities": True,
    "spaces_2022_h2_clipping": True,
    "creator_subscriptions_tweet_preview_api_enabled": True,
}


class XSpaceBackoffError(RuntimeError):
    """Raised on HTTP 429 or auth/cookie expiry requiring temporary backoff."""


@dataclass
class ActiveSpaceRecording:
    space_id: str
    url: str
    account: str
    title: str
    started_at: float
    process: Any | None = None
    task: asyncio.Task[None] | None = None
    progress: str = ""
    attempt: int = 0


def _utc_timestamp_from_epoch(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%d %H:%M:%S")


def _format_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%d %H:%M UTC")


def _error_snippet(proc: subprocess.CompletedProcess[str], limit: int = 400) -> str:
    combined = "\n".join(part.strip() for part in (proc.stderr, proc.stdout) if part and part.strip())
    return combined[-limit:] if combined else f"종료 코드 {proc.returncode}"


def validate_x_space_url(url: str) -> tuple[str, str]:
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() not in {"http", "https"}:
        raise ValueError("http/https 형식의 X 스페이스 URL만 지원합니다.")
    host = (parsed.hostname or "").lower()
    if host not in _ALLOWED_X_HOSTS:
        raise ValueError("x.com 또는 twitter.com 스페이스 URL만 지원합니다.")
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) < 3 or parts[0].lower() != "i" or parts[1].lower() != "spaces":
        raise ValueError("스페이스 URL은 https://x.com/i/spaces/<ID> 형식이어야 합니다.")
    if len(parts) > 4 or (len(parts) == 4 and parts[3].lower() != "peek"):
        raise ValueError("올바른 X 스페이스 URL 경로가 아닙니다.")
    space_id = parts[2]
    if not _SPACE_ID_RE.fullmatch(space_id):
        raise ValueError("올바른 X 스페이스 ID 형식이 아닙니다.")
    return space_id, f"https://x.com/i/spaces/{space_id}"


def validate_x_account(raw: str) -> str:
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("X 계정 아이디를 입력하세요.")
    if cleaned.startswith(("http://", "https://")):
        parsed = urlparse(cleaned)
        host = (parsed.hostname or "").lower()
        if host not in _ALLOWED_X_HOSTS:
            raise ValueError("x.com 또는 twitter.com 계정 URL만 지원합니다.")
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) != 1:
            raise ValueError("계정 URL은 https://x.com/<아이디> 형식이어야 합니다.")
        handle = parts[0]
    else:
        handle = cleaned.lstrip("@")
    if handle.lower() in _RESERVED_X_PATHS or not _X_HANDLE_RE.fullmatch(handle):
        raise ValueError("올바른 X 계정 아이디 형식이 아닙니다 (영문/숫자/밑줄 1~15자).")
    return handle.lower()


def parse_x_space_target(raw: str) -> tuple[str, str]:
    cleaned = raw.strip()
    if cleaned.startswith(("http://", "https://")) and "/i/spaces/" in cleaned.lower():
        _, canonical_url = validate_x_space_url(cleaned)
        return "url", canonical_url
    return "account", validate_x_account(cleaned)


def extract_x_auth_cookies(
    cookie_path: Path | None,
    *,
    now: float | None = None,
) -> tuple[str, str] | None:
    if cookie_path is None or not cookie_path.is_file():
        return None
    current = time.time() if now is None else now
    found: dict[str, dict[str, str]] = {"x.com": {}, "twitter.com": {}}
    try:
        content = cookie_path.read_text(encoding="utf-8-sig")
    except OSError:
        return None

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_"):]
        elif line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) != 7:
            continue
        domain, _, _, _, expiry_raw, name, value = parts
        if name not in {"auth_token", "ct0"} or not value:
            continue
        clean_domain = domain.lstrip(".").lower()
        if clean_domain == "x.com" or clean_domain.endswith(".x.com"):
            bucket = "x.com"
        elif clean_domain == "twitter.com" or clean_domain.endswith(".twitter.com"):
            bucket = "twitter.com"
        else:
            continue
        try:
            expiry = int(float(expiry_raw))
        except ValueError:
            expiry = 0
        if expiry > 0 and expiry < current:
            continue
        found[bucket][name] = value

    for bucket in ("x.com", "twitter.com"):
        auth_token = found[bucket].get("auth_token")
        ct0 = found[bucket].get("ct0")
        if auth_token and ct0:
            return auth_token, ct0
    auth_token = found["x.com"].get("auth_token") or found["twitter.com"].get("auth_token")
    ct0 = found["x.com"].get("ct0") or found["twitter.com"].get("ct0")
    if auth_token and ct0:
        return auth_token, ct0
    return None


def is_x_rate_limit_error(message: str) -> bool:
    lowered = message.casefold()
    return any(pattern in lowered for pattern in _RATE_LIMIT_PATTERNS)


def is_x_auth_error(message: str) -> bool:
    lowered = message.casefold()
    return any(pattern in lowered for pattern in _AUTH_ERROR_PATTERNS)


def _parse_positive_float(raw: Any) -> float | None:
    if raw is None:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def verify_audio_file(
    path: Path,
    *,
    exec_fn: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    timeout: int = 15,
) -> tuple[bool, float | None, str]:
    if not path.is_file():
        return False, None, "파일이 존재하지 않습니다."
    try:
        size = path.stat().st_size
    except OSError as exc:
        return False, None, f"파일 크기 확인 실패: {exc}"
    if size <= 0:
        return False, None, "파일 크기가 0바이트입니다."

    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration:stream=codec_type,duration",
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
                check=False,
            )
    except Exception as exc:  # noqa: BLE001
        return False, None, f"ffprobe 실행 실패: {exc}"

    if proc.returncode != 0:
        return False, None, f"ffprobe 오류: {_error_snippet(proc, limit=200)}"
    payload = (proc.stdout or "").strip()
    if not payload:
        return False, None, "ffprobe 출력이 비어 있습니다."
    try:
        data = json.loads(payload)
    except json.JSONDecodeError as exc:
        return False, None, f"ffprobe JSON 파싱 실패: {exc}"
    if not isinstance(data, dict):
        return False, None, "ffprobe 출력 형식이 올바르지 않습니다."

    streams = data.get("streams")
    audio_stream_duration: float | None = None
    if isinstance(streams, list) and streams:
        audio_streams = [
            stream
            for stream in streams
            if isinstance(stream, dict) and stream.get("codec_type") == "audio"
        ]
        if not audio_streams:
            return False, None, "오디오 스트림이 없습니다."
        for stream in audio_streams:
            dur = _parse_positive_float(stream.get("duration"))
            if dur is not None:
                audio_stream_duration = dur
                break

    fmt = data.get("format")
    duration = _parse_positive_float(fmt.get("duration")) if isinstance(fmt, dict) else None
    if duration is None:
        duration = audio_stream_duration
    if duration is None or duration <= 0:
        return False, None, "재생 길이(duration)가 유효하지 않습니다."
    return True, duration, "ok"


def _extract_space_status(meta: dict[str, Any]) -> str:
    live_status = str(meta.get("live_status") or "").strip().lower()
    if live_status == "is_live" or meta.get("is_live") is True:
        return "live"
    if live_status == "is_upcoming":
        return "upcoming"
    if live_status == "post_live":
        return "ended"
    if live_status == "was_live" or meta.get("was_live") is True:
        if "formats" in meta:
            return "replay" if bool(meta.get("formats")) else "ended"
        return "replay"
    if live_status == "not_live":
        return "ended"
    if not live_status and meta.get("formats"):
        return "replay"
    return "waiting"


def _extract_running_space_ids(payload: Any) -> list[str]:
    found: list[str] = []

    def _add(candidate: Any) -> None:
        if isinstance(candidate, str) and _SPACE_ID_RE.fullmatch(candidate) and candidate not in found:
            found.append(candidate)

    def _walk(node: Any) -> None:
        if isinstance(node, dict):
            state = str(node.get("state") or "").strip().lower()
            if state == "running":
                for key in ("rest_id", "broadcast_id", "id"):
                    _add(node.get(key))
            if "audiospace" in node and isinstance(node["audiospace"], dict):
                audiospace = node["audiospace"]
                _add(audiospace.get("broadcast_id") or audiospace.get("rest_id"))
            for key, value in node.items():
                if key in {"audiospace", "metadata"} and isinstance(value, dict):
                    meta_state = str(value.get("state") or "").strip().lower()
                    if meta_state == "running":
                        _add(value.get("rest_id") or value.get("broadcast_id") or node.get("rest_id"))
                _walk(value)
        elif isinstance(node, list):
            for item in node:
                _walk(item)

    _walk(payload)
    return found


def _default_http_get_json(url: str, headers: dict[str, str]) -> dict[str, Any]:
    parsed = urlparse(url)
    if parsed.scheme != "https":
        raise ValueError("Only https URLs are allowed for X API requests")
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=15) as resp:
        body = resp.read().decode("utf-8", errors="replace")
    data = json.loads(body)
    return data if isinstance(data, dict) else {}


def _is_not_found_or_bad_request(exc: BaseException) -> bool:
    if isinstance(exc, urllib.error.HTTPError) and exc.code in {400, 404}:
        return True
    text = str(exc).casefold()
    return "http error 400" in text or "http error 404" in text or "status 400" in text or "status 404" in text


class XSpaceManager:
    def __init__(
        self,
        config: Config,
        db: ArchiveDB,
        archiver: Archiver,
        on_alert: Callable[[str], Awaitable[None]] | None = None,
        *,
        rng_uniform: Callable[[float, float], float] = random.uniform,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
        http_get_json_fn: Callable[[str, dict[str, str]], dict[str, Any]] | None = None,
    ) -> None:
        self.config = config
        self.db = db
        self.archiver = archiver
        self.on_alert = on_alert
        self._rng_uniform = rng_uniform
        self._sleep = sleep_fn
        self._http_get_json = http_get_json_fn or _default_http_get_json

        self.active_recordings: dict[str, ActiveSpaceRecording] = {}
        self.active_replay_tasks: dict[str, asyncio.Task[None]] = {}
        self.active_replay_processes: dict[str, Any] = {}
        self._cancelled_ids: set[str] = set()
        self._next_check_at: dict[str, float] = {}
        self._user_id_cache: dict[str, str] = {}
        self._backoff_until: float = 0.0
        self._backoff_reason: str = ""
        self._recovered: bool = False
        self._stop_requested: bool = False
        self.last_error: str | None = None

    @property
    def effective_cookies_file(self) -> Path | None:
        return self.config.x_cookies_file or self.config.cookies_file

    @property
    def work_spaces_dir(self) -> Path:
        return self.config.work_dir / "x_spaces"

    @property
    def archive_spaces_dir(self) -> Path:
        return self.config.archive_dir / "x_spaces"

    @staticmethod
    def _ytdlp_base_cmd() -> list[str]:
        return [sys.executable, "-m", "yt_dlp"]

    def _run_cmd(self, cmd: list[str], *, timeout: int | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )

    async def _spawn_process(self, cmd: list[str]) -> asyncio.subprocess.Process:
        kwargs: dict[str, Any] = {
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.PIPE,
        }
        if os.name == "posix":
            kwargs["start_new_session"] = True
        return await asyncio.create_subprocess_exec(*cmd, **kwargs)

    @staticmethod
    def _signal_process(proc: Any) -> None:
        if getattr(proc, "returncode", None) is not None:
            return
        if os.name == "posix" and hasattr(proc, "pid"):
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
        except (ProcessLookupError, OSError):
            pass

    @staticmethod
    def _kill_process(proc: Any) -> None:
        if getattr(proc, "returncode", None) is not None:
            return
        if os.name == "posix" and hasattr(proc, "pid"):
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                return
            except (ProcessLookupError, PermissionError, OSError, AttributeError):
                pass
        try:
            proc.kill()
        except Exception as exc:  # noqa: BLE001
            log.debug("[XSpace] 프로세스 강제 종료 실패: %s", exc)

    async def _notify(self, message: str) -> None:
        if not self.on_alert:
            return
        try:
            await self.on_alert(message)
        except Exception:
            log.exception("[XSpace] 알림 전송 실패")

    async def _enter_backoff(self, now: float, reason: str) -> None:
        already_backed_off = now < self._backoff_until
        self._backoff_until = max(self._backoff_until, now + self.config.x_space_backoff_seconds)
        self._backoff_reason = reason
        self.last_error = reason
        log.warning(
            "[XSpace][대기 중] 백오프 진입 (%ds, 재개 %s): %s",
            self.config.x_space_backoff_seconds,
            _format_utc(self._backoff_until),
            reason,
        )
        if not already_backed_off:
            await self._notify(
                f"X 스페이스 일시 중단(백오프 {self.config.x_space_backoff_seconds // 60}분): {reason[:180]}"
            )

    async def _check_ready(self) -> bool:
        try:
            self.archiver._check_storages()
        except StorageUnavailableError as exc:
            self.last_error = str(exc)
            log.error("[XSpace][실패] 저장소 접근 불가: %s", exc)
            await self._notify(f"X 스페이스 중단(저장소 접근 불가): {exc}")
            return False

        try:
            work_free_gb = shutil.disk_usage(self.config.work_dir).free / (1024**3)
            archive_free_gb = shutil.disk_usage(self.config.archive_dir).free / (1024**3)
        except OSError as exc:
            self.last_error = f"디스크 여유 공간 확인 실패: {exc}"
            await self._notify(f"X 스페이스 중단({self.last_error})")
            return False

        if work_free_gb < self.config.work_min_free_gb or archive_free_gb < self.config.archive_min_free_gb:
            msg = (
                f"X 스페이스 중단(여유 공간 부족): "
                f"작업 {work_free_gb:.1f}/{self.config.work_min_free_gb} GB, "
                f"보관 {archive_free_gb:.1f}/{self.config.archive_min_free_gb} GB"
            )
            self.last_error = msg
            log.warning("[XSpace][대기 중] %s", msg)
            await self._notify(msg)
            return False
        return True

    def _build_cookies_args(self) -> list[str]:
        cookies = self.effective_cookies_file
        if cookies is not None and cookies.is_file():
            return ["--cookies", str(cookies)]
        return []

    def _build_live_cmd(self, url: str, output_stem: str) -> list[str]:
        return [
            *self._ytdlp_base_cmd(),
            "--no-playlist",
            "--no-warnings",
            "--newline",
            "--part",
            "--retries",
            "10",
            "--fragment-retries",
            "10",
            "--retry-sleep",
            "fragment:exp=1:10",
            "--format",
            "bestaudio[ext=m4a]/bestaudio/best",
            *self._build_cookies_args(),
            "--output",
            str(self.work_spaces_dir / f"{output_stem}.%(ext)s"),
            url,
        ]

    def _build_replay_cmd(self, url: str, output_stem: str) -> list[str]:
        return [
            *self._ytdlp_base_cmd(),
            "--no-playlist",
            "--no-warnings",
            "--newline",
            "--part",
            "--retries",
            "10",
            "--fragment-retries",
            "10",
            "--format",
            "bestaudio[ext=m4a]/bestaudio/best",
            *self._build_cookies_args(),
            "--output",
            str(self.work_spaces_dir / f"{output_stem}.%(ext)s"),
            url,
        ]

    def _probe_space_status(self, url: str) -> tuple[str, dict[str, Any]]:
        cmd = [
            *self._ytdlp_base_cmd(),
            "--dump-single-json",
            "--skip-download",
            "--no-playlist",
            "--no-warnings",
            "--quiet",
            *self._build_cookies_args(),
            url,
        ]
        try:
            proc = self._run_cmd(cmd, timeout=90)
        except Exception as exc:
            text = str(exc)
            if is_x_rate_limit_error(text):
                raise XSpaceBackoffError(f"레이트 리미트 감지 (HTTP 429): {text[:160]}") from exc
            if is_x_auth_error(text):
                raise XSpaceBackoffError(f"X 인증/쿠키 오류: {text[:160]}") from exc
            log.warning("[XSpace][대기 중] 상태 조회 실패 (%s): %s", url, exc)
            return "waiting", {}

        if proc.returncode != 0:
            err_text = _error_snippet(proc, limit=300)
            if is_x_rate_limit_error(err_text):
                raise XSpaceBackoffError(f"레이트 리미트 감지 (HTTP 429): {err_text[:160]}")
            if is_x_auth_error(err_text):
                raise XSpaceBackoffError(f"X 인증/쿠키 오류: {err_text[:160]}")
            lowered = err_text.casefold()
            if any(token in lowered for token in ("not available", "ended", "expired", "unavailable")):
                return "ended", {}
            log.warning("[XSpace][대기 중] 상태 조회 비정상 종료 (%s): %s", url, err_text)
            return "waiting", {}

        payload = (proc.stdout or "").strip()
        if not payload:
            return "waiting", {}
        try:
            data = json.loads(payload)
        except json.JSONDecodeError as exc:
            log.warning("[XSpace][대기 중] 상태 JSON 파싱 실패 (%s): %s", url, exc)
            return "waiting", {}
        if not isinstance(data, dict):
            return "waiting", {}
        return _extract_space_status(data), data

    def _build_x_api_headers(self, auth_token: str, ct0: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {_DEFAULT_X_BEARER_TOKEN}",
            "Cookie": f"auth_token={auth_token}; ct0={ct0}",
            "x-csrf-token": ct0,
            "x-twitter-active-user": "yes",
            "x-twitter-auth-type": "OAuth2Session",
            "User-Agent": "Mozilla/5.0",
        }

    def _call_x_api(self, url: str, headers: dict[str, str]) -> dict[str, Any]:
        try:
            return self._http_get_json(url, headers)
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                raise XSpaceBackoffError("레이트 리미트 감지 (HTTP 429)") from exc
            if exc.code in {401, 403}:
                raise XSpaceBackoffError(f"X 인증/쿠키 오류 (HTTP {exc.code})") from exc
            raise
        except XSpaceBackoffError:
            raise
        except Exception as exc:
            text = str(exc)
            if is_x_rate_limit_error(text):
                raise XSpaceBackoffError(f"레이트 리미트 감지 (HTTP 429): {text[:160]}") from exc
            if is_x_auth_error(text):
                raise XSpaceBackoffError(f"X 인증/쿠키 오류: {text[:160]}") from exc
            raise

    def _discover_account_live_spaces(self, handle: str) -> list[tuple[str, str]]:
        auth = extract_x_auth_cookies(self.effective_cookies_file)
        if auth is None:
            log.warning(
                "[XSpace][대기 중] 계정 @%s 조회 건너뜀: 유효한 X 쿠키(auth_token/ct0) 없음",
                handle,
            )
            return []
        auth_token, ct0 = auth
        headers = self._build_x_api_headers(auth_token, ct0)

        try:
            user_id = self._user_id_cache.get(handle)
            if not user_id:
                user_qid = self.config.x_graphql_user_query_id or _DEFAULT_USER_BY_SCREEN_NAME_QUERY_ID
                user_params = urllib.parse.urlencode({
                    "variables": json.dumps({"screen_name": handle, "withSafetyModeUserFields": True}),
                    "features": json.dumps(_USER_BY_SCREEN_NAME_FEATURES),
                })
                user_url = f"https://x.com/i/api/graphql/{user_qid}/UserByScreenName?{user_params}"
                user_payload = self._call_x_api(user_url, headers)
                user_result = (
                    user_payload.get("data", {}).get("user", {}).get("result", {})
                    if isinstance(user_payload, dict)
                    else {}
                )
                rest_id = user_result.get("rest_id") if isinstance(user_result, dict) else None
                if not rest_id:
                    log.warning("[XSpace][대기 중] 계정 @%s user_id 조회 결과 없음 (건너뜀)", handle)
                    return []
                user_id = str(rest_id)
                self._user_id_cache[handle] = user_id

            space_qid = self.config.x_graphql_space_query_id or _DEFAULT_AUDIO_SPACE_BY_AUTHOR_QUERY_ID
            space_params = urllib.parse.urlencode({
                "variables": json.dumps({"author_id": user_id}),
                "features": json.dumps(_SPACE_BY_AUTHOR_FEATURES),
            })
            space_url = f"https://x.com/i/api/graphql/{space_qid}/AudioSpaceByAuthorId?{space_params}"
            space_ids: list[str] = []
            try:
                space_payload = self._call_x_api(space_url, headers)
                space_ids = _extract_running_space_ids(space_payload)
            except XSpaceBackoffError:
                raise
            except Exception as exc:  # noqa: BLE001
                if _is_not_found_or_bad_request(exc):
                    log.warning(
                        "[XSpace][대기 중] 계정 @%s AudioSpaceByAuthorId 실패(쿼리 ID 변경 의심), "
                        "avatar_content 폴백 시도",
                        handle,
                    )
                else:
                    log.warning("[XSpace][대기 중] 계정 @%s GraphQL 스페이스 조회 실패: %s", handle, exc)

            if not space_ids:
                fallback_url = (
                    f"https://x.com/i/api/fleets/v1/avatar_content?user_ids={user_id}&only_spaces=true"
                )
                fallback_payload = self._call_x_api(fallback_url, headers)
                users_map = fallback_payload.get("users") if isinstance(fallback_payload, dict) else None
                if isinstance(users_map, dict):
                    space_ids = _extract_running_space_ids(users_map.get(user_id) or users_map)

            return [(sid, f"https://x.com/i/spaces/{sid}") for sid in space_ids]
        except XSpaceBackoffError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("[XSpace][대기 중] 계정 @%s 조회 실패(건너뜀): %s", handle, exc)
            return []

    def _remux_to_m4a(self, source: Path, dest: Path) -> Path | None:
        if source == dest:
            return dest if dest.is_file() and dest.stat().st_size > 0 else None
        if source.suffix.lower() == ".m4a":
            source.replace(dest)
            return dest
        tmp = dest.with_name(f"{dest.name}.part")
        cmd = [
            "ffmpeg",
            "-y",
            "-i",
            str(source),
            "-vn",
            "-c:a",
            "copy",
            "-movflags",
            "+faststart",
            "-f",
            "mp4",
            str(tmp),
        ]
        try:
            proc = self._run_cmd(cmd, timeout=900)
        except Exception as exc:  # noqa: BLE001
            log.warning("[XSpace] ffmpeg m4a remux 실패 (%s): %s", source.name, exc)
            if tmp.exists():
                tmp.unlink(missing_ok=True)
            return None
        if proc.returncode == 0 and tmp.is_file() and tmp.stat().st_size > 0:
            tmp.replace(dest)
            if source != dest and source.exists():
                source.unlink(missing_ok=True)
            return dest
        log.warning("[XSpace] ffmpeg m4a remux 비정상 종료 (%s): %s", source.name, _error_snippet(proc, 200))
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        return None

    def _concat_segments(self, space_id: str, segments: list[Path], live_file: Path) -> Path | None:
        valid = [seg for seg in segments if seg.is_file() and seg.stat().st_size > 0]
        if not valid:
            return None
        if len(valid) == 1:
            if valid[0] != live_file:
                valid[0].replace(live_file)
            return live_file

        list_file = self.work_spaces_dir / f"space_{space_id}_concat.txt"
        tmp_part = live_file.with_name(f"{live_file.name}.part")
        lines = []
        for seg in valid:
            escaped = str(seg.resolve()).replace("'", "'\\''")
            lines.append(f"file '{escaped}'")
        list_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

        cmd = [
            "ffmpeg",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(list_file),
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            "-f",
            "mp4",
            str(tmp_part),
        ]
        try:
            proc = self._run_cmd(cmd, timeout=1800)
            if proc.returncode == 0 and tmp_part.is_file() and tmp_part.stat().st_size > 0:
                tmp_part.replace(live_file)
                for seg in valid:
                    if seg != live_file:
                        seg.unlink(missing_ok=True)
                list_file.unlink(missing_ok=True)
                return live_file
            log.warning(
                "[XSpace] 세그먼트 concat 실패 (%s): %s — 가장 큰 세그먼트 사용",
                space_id,
                _error_snippet(proc, 200),
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("[XSpace] 세그먼트 concat 예외 (%s): %s — 가장 큰 세그먼트 사용", space_id, exc)
        finally:
            if tmp_part.exists():
                tmp_part.unlink(missing_ok=True)
            list_file.unlink(missing_ok=True)

        largest = max(valid, key=lambda p: p.stat().st_size)
        if largest != live_file:
            largest.replace(live_file)
        for seg in valid:
            if seg != largest and seg != live_file:
                seg.unlink(missing_ok=True)
        return live_file

    def _cleanup_space_work_files(self, space_id: str, *, include_live: bool) -> None:
        if not self.work_spaces_dir.is_dir():
            return
        patterns = [f"space_{space_id}_replay*"]
        if include_live:
            patterns.extend([f"space_{space_id}_live*", f"space_{space_id}_concat.txt"])
        for pattern in patterns:
            for path in self.work_spaces_dir.glob(pattern):
                if path.is_file():
                    try:
                        path.unlink()
                    except OSError:
                        log.warning("[XSpace] 임시 파일 정리 실패: %s", path)

    def _collect_existing_live_file(self, space_id: str) -> Path | None:
        live_file = self.work_spaces_dir / f"space_{space_id}_live.m4a"
        if live_file.is_file() and live_file.stat().st_size > 0:
            return live_file
        if not self.work_spaces_dir.is_dir():
            return None
        segments = sorted(
            p
            for p in self.work_spaces_dir.glob(f"space_{space_id}_live.part*.m4a")
            if p.is_file() and p.stat().st_size > 0
        )
        if not segments:
            return None
        return self._concat_segments(space_id, segments, live_file)

    async def recover_interrupted_recordings(self, *, now: float | None = None) -> int:
        current = time.time() if now is None else now
        recovered = 0
        recording_rows = self.db.list_x_spaces(statuses=("recording",), limit=50)
        for row in recording_rows:
            space_id = str(row["space_id"])
            if space_id in self.active_recordings:
                continue
            live_file = await asyncio.to_thread(self._collect_existing_live_file, space_id)
            if live_file is not None:
                self.db.mark_x_space_checking_replay(
                    space_id,
                    live_path=str(live_file),
                    replay_attempts=int(row.get("replay_attempts") or 0),
                    next_replay_check_at=_utc_timestamp_from_epoch(current),
                    error=None,
                )
                log.info(
                    "[XSpace][리플레이 확인 중] 재시작 복구 — %s 라이브 녹화본 발견, 리플레이 확인 전환",
                    space_id,
                )
                recovered += 1
            else:
                self.db.reset_x_space_waiting(space_id)
                log.info("[XSpace][대기 중] 재시작 복구 — %s 라이브 파일 없음, 대기 상태 복귀", space_id)

        pending_replays = self.db.list_x_spaces(statuses=("checking_replay",), limit=100)
        if pending_replays:
            log.info("[XSpace][리플레이 확인 중] 재시작 시 기존 리플레이 대기 %d건 이어받음", len(pending_replays))
        return recovered

    def _current_targets(self) -> list[tuple[str, str, str]]:
        targets: list[tuple[str, str, str]] = []
        seen: set[str] = set()
        for raw_url in self.config.x_space_urls:
            try:
                space_id, canonical_url = validate_x_space_url(raw_url)
            except ValueError as exc:
                log.warning("[XSpace][대기 중] 잘못된 스페이스 URL 무시 (%s): %s", raw_url, exc)
                continue
            key = f"url:{space_id}"
            if key not in seen:
                seen.add(key)
                targets.append(("url", space_id, canonical_url))
        for raw_account in self.config.x_space_accounts:
            try:
                handle = validate_x_account(raw_account)
            except ValueError as exc:
                log.warning("[XSpace][대기 중] 잘못된 계정 아이디 무시 (%s): %s", raw_account, exc)
                continue
            key = f"account:{handle}"
            if key not in seen:
                seen.add(key)
                targets.append(("account", handle, handle))
        return targets

    def _next_jitter_delay(self) -> float:
        min_s = float(self.config.x_space_poll_min_seconds)
        max_s = float(max(self.config.x_space_poll_min_seconds, self.config.x_space_poll_max_seconds))
        value = float(self._rng_uniform(min_s, max_s))
        return max(min_s, min(max_s, value))

    async def tick(self, *, now: float | None = None) -> int:
        if not self.config.enable_x_spaces:
            return 0
        current = time.time() if now is None else now
        if not self._recovered:
            self._recovered = True
            await self.recover_interrupted_recordings(now=current)

        if current < self._backoff_until:
            return 0

        targets = self._current_targets()
        active_keys = {f"{kind}:{ident}" for kind, ident, _ in targets}
        for stale_key in list(self._next_check_at):
            if stale_key not in active_keys:
                self._next_check_at.pop(stale_key, None)

        new_keys = [f"{kind}:{ident}" for kind, ident, _ in targets if f"{kind}:{ident}" not in self._next_check_at]
        if new_keys:
            step = max(
                3.0,
                min(
                    float(self.config.x_space_poll_min_seconds),
                    float(self.config.x_space_poll_max_seconds) / max(1, len(new_keys)),
                ),
            )
            for idx, key in enumerate(new_keys):
                self._next_check_at[key] = current + idx * step

        due_targets = [
            (kind, ident, value)
            for kind, ident, value in targets
            if self._next_check_at.get(f"{kind}:{ident}", 0.0) <= current
        ]
        due_replays = self.db.fetch_due_x_space_replays(now_utc=_utc_timestamp_from_epoch(current))
        if not due_targets and not due_replays:
            return 0
        if not await self._check_ready():
            return 0

        started = 0
        entered_backoff = False
        for kind, ident, value in due_targets:
            self._next_check_at[f"{kind}:{ident}"] = current + self._next_jitter_delay()
            if kind == "url":
                space_id, canonical_url = ident, value
                if space_id in self.active_recordings:
                    continue
                existing = self.db.get_x_space(space_id)
                if existing is not None and str(existing["status"]) in {
                    "replaced",
                    "finalized_live",
                    "checking_replay",
                }:
                    continue
                if len(self.active_recordings) >= self.config.x_space_max_concurrent:
                    continue
                try:
                    status, meta = await asyncio.to_thread(self._probe_space_status, canonical_url)
                except XSpaceBackoffError as exc:
                    await self._enter_backoff(current, str(exc))
                    entered_backoff = True
                    break
                title = str(meta.get("title") or (existing["title"] if existing else "") or space_id)
                if status == "live":
                    if await self.start_recording(space_id, canonical_url, title=title):
                        started += 1
                elif status == "replay":
                    self.db.mark_x_space_checking_replay(
                        space_id,
                        url=canonical_url,
                        title=title,
                        live_path=None,
                        replay_attempts=0,
                        next_replay_check_at=_utc_timestamp_from_epoch(current),
                        error=None,
                    )
                    log.info("[XSpace][리플레이 확인 중] %s 리플레이 직접 감지, 다운로드 예약", space_id)
                else:
                    self.db.upsert_x_space_waiting(space_id, canonical_url, title=title)
                    log.info("[XSpace][대기 중] %s (상태: %s)", space_id, status)
            else:
                handle = ident
                try:
                    discovered = await asyncio.to_thread(self._discover_account_live_spaces, handle)
                except XSpaceBackoffError as exc:
                    await self._enter_backoff(current, str(exc))
                    entered_backoff = True
                    break
                if not discovered:
                    log.debug("[XSpace][대기 중] 계정 @%s 진행 중 스페이스 없음", handle)
                    continue
                for space_id, canonical_url in discovered:
                    if space_id in self.active_recordings:
                        continue
                    existing = self.db.get_x_space(space_id)
                    if existing is not None and str(existing["status"]) in {
                        "replaced",
                        "finalized_live",
                        "checking_replay",
                    }:
                        continue
                    if len(self.active_recordings) >= self.config.x_space_max_concurrent:
                        break
                    try:
                        status, meta = await asyncio.to_thread(self._probe_space_status, canonical_url)
                    except XSpaceBackoffError as exc:
                        await self._enter_backoff(current, str(exc))
                        entered_backoff = True
                        break
                    title = str(meta.get("title") or space_id)
                    if status == "live" and await self.start_recording(
                        space_id,
                        canonical_url,
                        account=handle,
                        title=title,
                    ):
                        started += 1
                if entered_backoff:
                    break

        if not entered_backoff:
            started += await self.poll_replay_checks(now=current)
        return started

    async def start_recording(
        self,
        space_id: str,
        url: str,
        *,
        account: str = "",
        title: str = "",
    ) -> bool:
        if space_id in self.active_recordings:
            return False
        if len(self.active_recordings) >= self.config.x_space_max_concurrent:
            return False
        self.work_spaces_dir.mkdir(parents=True, exist_ok=True)
        display_title = title or space_id
        rec = ActiveSpaceRecording(
            space_id=space_id,
            url=url,
            account=account,
            title=display_title,
            started_at=time.time(),
        )
        self.active_recordings[space_id] = rec
        live_file = self.work_spaces_dir / f"space_{space_id}_live.m4a"
        self.db.mark_x_space_recording(
            space_id,
            url,
            account=account,
            title=display_title,
            live_path=str(live_file),
        )
        log.info("[XSpace][라이브 녹화 중] %s (%s) 시작", display_title, space_id)
        await self._notify(f"X 스페이스 라이브 녹화 시작: {display_title} (`{space_id}`)")
        rec.task = asyncio.create_task(self._record_live_session(rec))
        return True

    async def _read_process_with_progress(self, rec: ActiveSpaceRecording, proc: Any) -> bytes:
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

    def _find_segment_candidate(self, output_stem: str) -> Path | None:
        if not self.work_spaces_dir.is_dir():
            return None
        completed = [
            p
            for p in self.work_spaces_dir.glob(f"{output_stem}.*")
            if p.is_file() and p.suffix.lower() not in _IGNORED_DOWNLOAD_SUFFIXES and p.stat().st_size > 0
        ]
        if completed:
            return max(completed, key=lambda p: p.stat().st_mtime)
        parts = [
            p
            for p in self.work_spaces_dir.glob(f"{output_stem}.*.part")
            if p.is_file() and p.stat().st_size > 0
        ]
        if parts:
            return max(parts, key=lambda p: p.stat().st_mtime)
        return None

    async def _record_live_session(self, rec: ActiveSpaceRecording) -> None:
        live_file = self.work_spaces_dir / f"space_{rec.space_id}_live.m4a"
        try:
            self.work_spaces_dir.mkdir(parents=True, exist_ok=True)
            segments: list[Path] = []
            if live_file.is_file() and live_file.stat().st_size > 0:
                part0 = self.work_spaces_dir / f"space_{rec.space_id}_live.part0.m4a"
                live_file.replace(part0)
                segments.append(part0)

            max_retries = self.config.x_space_live_retries
            for attempt in range(max_retries + 1):
                if self._stop_requested or rec.space_id in self._cancelled_ids:
                    break
                rec.attempt = attempt
                seg_num = attempt + 1
                output_stem = f"space_{rec.space_id}_live.part{seg_num}"
                cmd = self._build_live_cmd(rec.url, output_stem)
                try:
                    proc = await self._spawn_process(cmd)
                except Exception as exc:
                    self.last_error = f"X 스페이스 녹화 프로세스 시작 실패: {rec.title} ({exc})"
                    log.exception("[XSpace][실패] %s", self.last_error)
                    break

                rec.process = proc
                stderr = await self._read_process_with_progress(rec, proc)
                rec.process = None
                err_text = (stderr or b"").decode("utf-8", errors="replace").strip()

                if rec.space_id in self._cancelled_ids:
                    break

                candidate = self._find_segment_candidate(output_stem)
                if candidate is not None:
                    target_seg = self.work_spaces_dir / f"{output_stem}.m4a"
                    if candidate.suffix.lower() == ".part":
                        remuxed = await asyncio.to_thread(self._remux_to_m4a, candidate, target_seg)
                        if remuxed is not None:
                            ok, _, _ = await asyncio.to_thread(
                                verify_audio_file,
                                remuxed,
                                exec_fn=self._run_cmd,
                            )
                            if ok:
                                segments.append(remuxed)
                            else:
                                remuxed.unlink(missing_ok=True)
                    elif candidate.suffix.lower() == ".m4a":
                        if candidate != target_seg:
                            candidate.replace(target_seg)
                        segments.append(target_seg)
                    else:
                        remuxed = await asyncio.to_thread(self._remux_to_m4a, candidate, target_seg)
                        if remuxed is not None:
                            segments.append(remuxed)

                if err_text and is_x_rate_limit_error(err_text):
                    await self._enter_backoff(time.time(), f"레이트 리미트 감지 (HTTP 429): {err_text[:160]}")
                    break
                if err_text and is_x_auth_error(err_text):
                    await self._enter_backoff(time.time(), f"X 인증/쿠키 오류: {err_text[:160]}")
                    break
                if self._stop_requested or rec.space_id in self._cancelled_ids:
                    break
                if attempt >= max_retries:
                    break

                try:
                    status, _ = await asyncio.to_thread(self._probe_space_status, rec.url)
                except XSpaceBackoffError as exc:
                    await self._enter_backoff(time.time(), str(exc))
                    break
                if status == "live":
                    log.warning(
                        "[XSpace][라이브 녹화 중] %s 연결 끊김, %ds 후 재시도 (%d/%d)",
                        rec.space_id,
                        self.config.x_space_live_retry_delay_seconds,
                        attempt + 1,
                        max_retries,
                    )
                    await self._sleep(self.config.x_space_live_retry_delay_seconds)
                    continue
                log.info("[XSpace][라이브 녹화 중] %s 방송 종료 감지 (상태: %s)", rec.space_id, status)
                break

            if rec.space_id in self._cancelled_ids:
                self.db.mark_x_space_failed(rec.space_id, "사용자 취소", title=rec.title)
                log.info("[XSpace][실패] %s (%s): 사용자 취소", rec.title, rec.space_id)
                return

            merged = await asyncio.to_thread(self._concat_segments, rec.space_id, segments, live_file)
            if merged is None:
                err_msg = self.last_error or "라이브 녹화 파일을 생성하지 못했습니다."
                self.db.mark_x_space_failed(rec.space_id, err_msg, title=rec.title)
                self.last_error = f"X 스페이스 라이브 녹화 실패: {rec.title}"
                log.error("[XSpace][실패] %s (%s): %s", rec.title, rec.space_id, err_msg)
                await self._notify(f"X 스페이스 실패: {rec.title} (`{rec.space_id}`) — {err_msg[:180]}")
                return

            if self._stop_requested:
                self.db.mark_x_space_recording(
                    rec.space_id,
                    rec.url,
                    account=rec.account,
                    title=rec.title,
                    live_path=str(merged),
                )
                log.info("[XSpace][대기 중] 종료 요청으로 %s 라이브 파일 보존 후 중단", rec.space_id)
                return

            next_check = _utc_timestamp_from_epoch(
                time.time() + self.config.x_space_replay_check_minutes * 60
            )
            self.db.mark_x_space_checking_replay(
                rec.space_id,
                url=rec.url,
                account=rec.account,
                title=rec.title,
                live_path=str(merged),
                replay_attempts=0,
                next_replay_check_at=next_check,
                error=None,
            )
            log.info(
                "[XSpace][리플레이 확인 중] %s (%s) 1단계 녹화 완료, 첫 리플레이 확인 예정: %s",
                rec.title,
                rec.space_id,
                next_check,
            )
        except Exception as exc:
            message = str(exc)[:400]
            self.db.mark_x_space_failed(
                rec.space_id,
                message,
                live_path=str(live_file) if live_file.is_file() else None,
                title=rec.title,
            )
            self.last_error = f"X 스페이스 라이브 처리 오류: {rec.title}"
            log.exception("[XSpace][실패] %s 라이브 처리 오류", rec.space_id)
            await self._notify(f"X 스페이스 실패: {rec.title} (`{rec.space_id}`) — {message[:180]}")
        finally:
            self._cancelled_ids.discard(rec.space_id)
            self.active_recordings.pop(rec.space_id, None)

    async def poll_replay_checks(self, *, now: float | None = None) -> int:
        if not self.config.enable_x_spaces:
            return 0
        current = time.time() if now is None else now
        if current < self._backoff_until:
            return 0
        due_rows = self.db.fetch_due_x_space_replays(now_utc=_utc_timestamp_from_epoch(current))
        started = 0
        for row in due_rows:
            space_id = str(row["space_id"])
            if space_id in self.active_replay_tasks or space_id in self.active_recordings:
                continue
            task = asyncio.create_task(self._run_replay_check(space_id, now=current))
            self.active_replay_tasks[space_id] = task
            task.add_done_callback(lambda _, sid=space_id: self.active_replay_tasks.pop(sid, None))
            started += 1
        return started

    async def request_download(self, url: str, *, now: float | None = None) -> tuple[str, str]:
        """Queue and immediately start a one-shot download for an ended X Space URL."""
        space_id, canonical_url = validate_x_space_url(url)
        if space_id in self.active_recordings or space_id in self.active_replay_tasks:
            return "already_active", f"이미 진행 중인 스페이스입니다: `{space_id}`"

        existing = self.db.get_x_space(space_id)
        if existing is not None and str(existing["status"]) in {"replaced", "finalized_live"}:
            return "already_completed", f"이미 완료된 스페이스입니다: `{space_id}`"

        if not await self._check_ready():
            return "storage_error", self.last_error or "저장소 상태를 확인할 수 없습니다."

        current = time.time() if now is None else now
        title = str(existing.get("title") or space_id) if existing is not None else space_id
        self.db.mark_x_space_checking_replay(
            space_id,
            url=canonical_url,
            title=title,
            live_path=str(existing["live_path"]) if existing and existing.get("live_path") else None,
            replay_attempts=0,
            next_replay_check_at=_utc_timestamp_from_epoch(current),
            error=None,
        )
        task = asyncio.create_task(
            self._run_replay_check(
                space_id,
                now=current,
                one_shot=not self.config.enable_x_spaces,
            )
        )
        self.active_replay_tasks[space_id] = task
        task.add_done_callback(lambda _, sid=space_id: self.active_replay_tasks.pop(sid, None))
        log.info("[XSpace][리플레이 확인 중] %s (%s) 수동 1회 다운로드 시작", title, space_id)
        return (
            "started",
            (
                f"X 스페이스 1회 다운로드를 시작했습니다: `{space_id}`\n"
                f"완료 시 `x_spaces/space_{space_id}.m4a`로 보관됩니다."
            ),
        )

    async def _terminate_replay_task(
        self,
        space_id: str,
        task: asyncio.Task[None],
        *,
        timeout: float = 5.0,
    ) -> None:
        self._cancelled_ids.add(space_id)
        proc = self.active_replay_processes.get(space_id)
        if proc is not None:
            self._signal_process(proc)
        else:
            task.cancel()

        _, pending = await asyncio.wait({task}, timeout=timeout)
        if pending:
            proc = self.active_replay_processes.get(space_id)
            if proc is not None:
                self._kill_process(proc)
            if not task.done():
                _, pending = await asyncio.wait({task}, timeout=2.0)
        if pending:
            task.cancel()
            await asyncio.wait({task}, timeout=2.0)

        self.active_replay_tasks.pop(space_id, None)
        self.active_replay_processes.pop(space_id, None)
        self._cleanup_space_work_files(space_id, include_live=False)
        self.db.mark_x_space_failed(space_id, "사용자 취소")
        self._cancelled_ids.discard(space_id)

    async def cancel(self, target: str) -> tuple[str, str]:
        """Cancel an active or pending X Space recording/replay job (or 'all')."""
        raw = target.strip()
        if not raw:
            raise ValueError("취소할 스페이스 URL, 스페이스 ID, 또는 'all'을 입력하세요.")

        if raw.casefold() == "all":
            handled_ids: set[str] = set()
            live_count = 0
            rec_tasks: list[asyncio.Task[None]] = []
            for space_id, rec in list(self.active_recordings.items()):
                handled_ids.add(space_id)
                self._cancelled_ids.add(space_id)
                if rec.process is not None:
                    self._signal_process(rec.process)
                if rec.task is not None:
                    rec_tasks.append(rec.task)
                self.db.mark_x_space_failed(space_id, "사용자 취소", title=rec.title)
                live_count += 1

            replay_items = list(self.active_replay_tasks.items())
            replay_task_count = 0
            for space_id, task in replay_items:
                handled_ids.add(space_id)
                await self._terminate_replay_task(space_id, task)
                replay_task_count += 1

            if rec_tasks:
                _, pending = await asyncio.wait(rec_tasks, timeout=5.0)
                if pending:
                    for space_id in list(self.active_recordings):
                        proc = self.active_recordings[space_id].process
                        if proc is not None:
                            self._kill_process(proc)
                    await asyncio.wait(pending, timeout=2.0)

            db_rows = self.db.list_x_spaces(statuses=("checking_replay", "recording"), limit=200)
            db_count = 0
            for row in db_rows:
                space_id = str(row["space_id"])
                if space_id in handled_ids:
                    continue
                self._cleanup_space_work_files(space_id, include_live=False)
                self.db.mark_x_space_failed(space_id, "사용자 취소")
                db_count += 1

            total = live_count + replay_task_count + db_count
            if total == 0:
                return "not_found", "취소할 진행 중·리플레이 확인 중인 X 스페이스 작업이 없습니다."
            log.info(
                "[XSpace][실패] 사용자 전체 취소 — 라이브 %d건 · 리플레이 태스크 %d건 · 대기 정리 %d건",
                live_count,
                replay_task_count,
                db_count,
            )
            return (
                "cancelled_all",
                (
                    f"X 스페이스 작업 전체 취소 완료 — 라이브 중단 {live_count}건 · "
                    f"리플레이 중단 {replay_task_count + db_count}건"
                ),
            )

        if raw.startswith(("http://", "https://")):
            space_id, _ = validate_x_space_url(raw)
        elif _SPACE_ID_RE.fullmatch(raw):
            space_id = raw
        else:
            raise ValueError("취소할 스페이스 URL(https://x.com/i/spaces/...), 스페이스 ID, 또는 'all'을 입력하세요.")

        if space_id in self.active_recordings:
            rec = self.active_recordings[space_id]
            self._cancelled_ids.add(space_id)
            if rec.process is not None:
                self._signal_process(rec.process)
            self.db.mark_x_space_failed(space_id, "사용자 취소", title=rec.title)
            log.info("[XSpace][실패] %s 라이브 녹화 사용자 취소", space_id)
            return "cancelled_live", f"진행 중인 X 스페이스 라이브 녹화를 취소했습니다: `{space_id}`"

        if space_id in self.active_replay_tasks:
            task = self.active_replay_tasks[space_id]
            await self._terminate_replay_task(space_id, task)
            log.info("[XSpace][실패] %s 리플레이 다운로드 사용자 취소", space_id)
            return "cancelled_replay", f"진행 중인 X 스페이스 리플레이 확인/다운로드를 취소했습니다: `{space_id}`"

        row = self.db.get_x_space(space_id)
        if row is not None:
            status = str(row["status"])
            if status in {"checking_replay", "recording", "waiting"}:
                self._cleanup_space_work_files(space_id, include_live=False)
                self.db.mark_x_space_failed(space_id, "사용자 취소")
                log.info("[XSpace][실패] %s (%s) 사용자 취소", space_id, status)
                return "cancelled_db", f"X 스페이스 작업을 취소했습니다: `{space_id}` (이전 상태: {SPACE_STATUS_LABELS.get(status, status)})"
            if status in {"replaced", "finalized_live"}:
                return "already_completed", f"이미 완료된 스페이스는 취소할 수 없습니다: `{space_id}`"
        return "not_found", f"진행 중이거나 리플레이 확인 중인 스페이스에서 `{space_id}`를 찾지 못했습니다."

    @staticmethod
    async def _drain_subprocess_stderr(proc: Any) -> bytes:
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
            total = 0
            while True:
                chunk = await stderr_stream.read(512)
                if not chunk:
                    break
                stderr_tail.append(chunk)
                total += len(chunk)
                while total > 8192 and len(stderr_tail) > 1:
                    total -= len(stderr_tail.pop(0))

        await asyncio.gather(_drain_stdout(), _drain_stderr())
        await proc.wait()
        return b"".join(stderr_tail)

    async def _download_replay(self, space_id: str, url: str) -> tuple[Path | None, str]:
        if space_id in self._cancelled_ids:
            return None, "사용자 취소"
        self.work_spaces_dir.mkdir(parents=True, exist_ok=True)
        output_stem = f"space_{space_id}_replay"
        cmd = self._build_replay_cmd(url, output_stem)
        try:
            proc = await self._spawn_process(cmd)
        except Exception as exc:
            text = str(exc)
            if is_x_rate_limit_error(text):
                raise XSpaceBackoffError(f"레이트 리미트 감지 (HTTP 429): {text[:160]}") from exc
            if is_x_auth_error(text):
                raise XSpaceBackoffError(f"X 인증/쿠키 오류: {text[:160]}") from exc
            return None, f"리플레이 다운로드 실행 실패: {exc}"

        self.active_replay_processes[space_id] = proc
        try:
            if space_id in self._cancelled_ids:
                self._signal_process(proc)
            stderr = await asyncio.wait_for(self._drain_subprocess_stderr(proc), timeout=3600)
        except TimeoutError:
            self._kill_process(proc)
            try:
                await asyncio.wait_for(proc.wait(), timeout=5.0)
            except Exception as exc:  # noqa: BLE001
                log.debug("[XSpace] 리플레이 타임아웃 대기 실패 (%s): %s", space_id, exc)
            return None, "리플레이 다운로드 타임아웃 (3600s)"
        except asyncio.CancelledError:
            self._signal_process(proc)
            try:
                await asyncio.wait_for(proc.wait(), timeout=3.0)
            except Exception:  # noqa: BLE001
                self._kill_process(proc)
            raise
        except Exception as exc:
            text = str(exc)
            if is_x_rate_limit_error(text):
                raise XSpaceBackoffError(f"레이트 리미트 감지 (HTTP 429): {text[:160]}") from exc
            if is_x_auth_error(text):
                raise XSpaceBackoffError(f"X 인증/쿠키 오류: {text[:160]}") from exc
            return None, f"리플레이 다운로드 실행 실패: {exc}"
        finally:
            if self.active_replay_processes.get(space_id) is proc:
                self.active_replay_processes.pop(space_id, None)

        if space_id in self._cancelled_ids:
            return None, "사용자 취소"

        err_text = (stderr or b"").decode("utf-8", errors="replace").strip()[-300:]
        if getattr(proc, "returncode", 0) != 0:
            if is_x_rate_limit_error(err_text):
                raise XSpaceBackoffError(f"레이트 리미트 감지 (HTTP 429): {err_text[:160]}")
            if is_x_auth_error(err_text):
                raise XSpaceBackoffError(f"X 인증/쿠키 오류: {err_text[:160]}")
            return None, err_text or f"종료 코드 {proc.returncode}"

        completed = [
            p
            for p in self.work_spaces_dir.glob(f"{output_stem}.*")
            if p.is_file() and p.suffix.lower() not in _IGNORED_DOWNLOAD_SUFFIXES and p.stat().st_size > 0
        ]
        if not completed:
            return None, "리플레이 다운로드 파일을 찾지 못했습니다."
        source = max(completed, key=lambda p: p.stat().st_mtime)
        dest = self.work_spaces_dir / f"{output_stem}.m4a"
        if source.suffix.lower() == ".m4a":
            if source != dest:
                source.replace(dest)
            return dest, ""
        remuxed = await asyncio.to_thread(self._remux_to_m4a, source, dest)
        if remuxed is None:
            return None, "리플레이 m4a remux 실패"
        return remuxed, ""

    async def _run_replay_check(
        self,
        space_id: str,
        *,
        now: float | None = None,
        one_shot: bool = False,
    ) -> None:
        current = time.time() if now is None else now
        row = self.db.get_x_space(space_id)
        if row is None or str(row["status"]) != "checking_replay":
            return

        url = str(row["url"])
        title = str(row.get("title") or space_id)
        live_path_raw = row.get("live_path")
        live_path = Path(str(live_path_raw)) if live_path_raw else None
        prev_attempts = int(row.get("replay_attempts") or 0)
        attempt = prev_attempts + 1
        max_attempts = 1 if one_shot else self.config.x_space_replay_check_max

        log.info(
            "[XSpace][리플레이 확인 중] %s (%s) 확인 (%d/%d)",
            title,
            space_id,
            attempt,
            max_attempts,
        )

        try:
            status, meta = await asyncio.to_thread(self._probe_space_status, url)
        except XSpaceBackoffError as exc:
            await self._enter_backoff(current, str(exc))
            if one_shot:
                err_text = str(exc)[:300]
                self.db.mark_x_space_failed(space_id, err_text, title=title)
                log.error("[XSpace][실패] %s (%s): %s", title, space_id, err_text)
                await self._notify(f"X 스페이스 실패: {title} (`{space_id}`) — {err_text[:180]}")
                return
            next_check = _utc_timestamp_from_epoch(current + self.config.x_space_backoff_seconds)
            self.db.mark_x_space_checking_replay(
                space_id,
                title=title,
                live_path=str(live_path) if live_path else None,
                replay_attempts=prev_attempts,
                next_replay_check_at=next_check,
                error=str(exc)[:300],
            )
            return

        if space_id in self._cancelled_ids:
            return

        if meta.get("title"):
            title = str(meta["title"])

        error_msg: str | None = None
        if status == "replay":
            try:
                replay_file, dl_err = await self._download_replay(space_id, url)
            except XSpaceBackoffError as exc:
                if space_id in self._cancelled_ids:
                    return
                await self._enter_backoff(current, str(exc))
                if one_shot:
                    err_text = str(exc)[:300]
                    self.db.mark_x_space_failed(space_id, err_text, title=title)
                    log.error("[XSpace][실패] %s (%s): %s", title, space_id, err_text)
                    await self._notify(f"X 스페이스 실패: {title} (`{space_id}`) — {err_text[:180]}")
                    return
                next_check = _utc_timestamp_from_epoch(current + self.config.x_space_backoff_seconds)
                self.db.mark_x_space_checking_replay(
                    space_id,
                    title=title,
                    live_path=str(live_path) if live_path else None,
                    replay_attempts=prev_attempts,
                    next_replay_check_at=next_check,
                    error=str(exc)[:300],
                )
                return

            if space_id in self._cancelled_ids:
                return

            if replay_file is not None:
                valid, duration, reason = await asyncio.to_thread(
                    verify_audio_file,
                    replay_file,
                    exec_fn=self._run_cmd,
                )
                if space_id in self._cancelled_ids:
                    return
                if valid:
                    if not await self._check_ready():
                        if space_id in self._cancelled_ids:
                            return
                        next_check = _utc_timestamp_from_epoch(
                            current + self.config.x_space_replay_check_minutes * 60
                        )
                        self.db.mark_x_space_checking_replay(
                            space_id,
                            title=title,
                            live_path=str(live_path) if live_path else None,
                            replay_attempts=prev_attempts,
                            next_replay_check_at=next_check,
                            error="저장소 접근 불가로 교체 보류",
                        )
                        return
                    try:
                        moved = await asyncio.to_thread(
                            atomic_move_file,
                            replay_file,
                            self.archive_spaces_dir,
                            target_name=f"space_{space_id}.m4a",
                        )
                        if not moved.is_file() or moved.stat().st_size <= 0:
                            raise OSError("이동된 리플레이 파일 크기 검증 실패")
                    except OSError as exc:
                        error_msg = f"리플레이 보관 이동 실패: {exc}"
                        log.warning(
                            "[XSpace][리플레이 확인 중] %s %s (라이브 보존)",
                            space_id,
                            error_msg,
                        )
                        self._cleanup_space_work_files(space_id, include_live=False)
                    else:
                        if live_path is not None and live_path.exists():
                            live_path.unlink(missing_ok=True)
                        self._cleanup_space_work_files(space_id, include_live=True)
                        self.db.mark_x_space_replaced(space_id, str(moved), title=title)
                        log.info(
                            "[XSpace][교체 완료] %s (%s) 리플레이 교체 완료 (길이 %.1fs) → %s",
                            title,
                            space_id,
                            duration or 0.0,
                            moved,
                        )
                        await self._notify(
                            f"X 스페이스 교체 완료(리플레이): {title} (`{space_id}`) → x_spaces/{moved.name}"
                        )
                        return
                else:
                    error_msg = f"리플레이 무결성 검증 실패: {reason}"
                    log.warning(
                        "[XSpace][리플레이 확인 중] %s %s (라이브 보존)",
                        space_id,
                        error_msg,
                    )
                    self._cleanup_space_work_files(space_id, include_live=False)
            else:
                error_msg = dl_err or "리플레이 다운로드 실패"
                log.warning(
                    "[XSpace][리플레이 확인 중] %s 다운로드 실패: %s (라이브 보존)",
                    space_id,
                    error_msg,
                )
                self._cleanup_space_work_files(space_id, include_live=False)
        else:
            error_msg = f"리플레이 미생성 (상태: {status})"

        if space_id in self._cancelled_ids:
            return

        if attempt < max_attempts:
            next_check = _utc_timestamp_from_epoch(
                current + self.config.x_space_replay_check_minutes * 60
            )
            self.db.mark_x_space_checking_replay(
                space_id,
                title=title,
                live_path=str(live_path) if live_path else None,
                replay_attempts=attempt,
                next_replay_check_at=next_check,
                error=error_msg,
            )
            log.info(
                "[XSpace][리플레이 확인 중] %s (%d/%d) 대기 — 다음 확인: %s",
                space_id,
                attempt,
                max_attempts,
                next_check,
            )
            return

        if live_path is not None and live_path.is_file() and live_path.stat().st_size > 0:
            if not await self._check_ready():
                if space_id in self._cancelled_ids:
                    return
                next_check = _utc_timestamp_from_epoch(
                    current + self.config.x_space_replay_check_minutes * 60
                )
                self.db.mark_x_space_checking_replay(
                    space_id,
                    title=title,
                    live_path=str(live_path),
                    replay_attempts=prev_attempts,
                    next_replay_check_at=next_check,
                    error="저장소 접근 불가로 라이브 확정 보류",
                )
                return
            try:
                moved = await asyncio.to_thread(
                    atomic_move_file,
                    live_path,
                    self.archive_spaces_dir,
                    target_name=f"space_{space_id}.m4a",
                )
            except OSError as exc:
                err_text = f"라이브 확정 이동 실패: {exc}"
                self.db.mark_x_space_failed(space_id, err_text, live_path=str(live_path), title=title)
                self.last_error = f"X 스페이스 실패: {title}"
                log.error("[XSpace][실패] %s %s", space_id, err_text)
                await self._notify(f"X 스페이스 실패: {title} (`{space_id}`) — {err_text[:180]}")
                return
            self._cleanup_space_work_files(space_id, include_live=True)
            self.db.mark_x_space_finalized_live(space_id, str(moved), title=title)
            log.info(
                "[XSpace][교체 완료(라이브 확정)] %s (%s) 리플레이 없음, 라이브 파일 확정 → %s",
                title,
                space_id,
                moved,
            )
            await self._notify(
                f"X 스페이스 교체 완료(라이브 확정): {title} (`{space_id}`) → x_spaces/{moved.name}"
            )
            return

        err_msg = error_msg or "리플레이 미생성 및 라이브 녹화본 없음"
        self.db.mark_x_space_failed(space_id, err_msg[:300], title=title)
        self.last_error = f"X 스페이스 실패: {title} ({err_msg[:120]})"
        log.error("[XSpace][실패] %s (%s): %s", title, space_id, err_msg)
        await self._notify(f"X 스페이스 실패: {title} (`{space_id}`) — {err_msg[:180]}")

    async def wait_for_tasks(self) -> None:
        while self.active_recordings or self.active_replay_tasks:
            pending = [
                *(rec.task for rec in self.active_recordings.values() if rec.task is not None),
                *self.active_replay_tasks.values(),
            ]
            if not pending:
                break
            await asyncio.gather(*pending, return_exceptions=True)

    async def stop_all(self, timeout: float = 20.0) -> None:
        self._stop_requested = True
        recordings = list(self.active_recordings.values())
        for rec in recordings:
            if rec.process is not None:
                self._signal_process(rec.process)

        replay_procs = list(self.active_replay_processes.values())
        for proc in replay_procs:
            self._signal_process(proc)

        rec_tasks = [rec.task for rec in recordings if rec.task is not None]
        replay_tasks = list(self.active_replay_tasks.values())
        tasks = [*rec_tasks, *replay_tasks]
        if not tasks:
            return
        _, pending = await asyncio.wait(tasks, timeout=timeout)
        for rec in recordings:
            if rec.process is not None and getattr(rec.process, "returncode", None) is None:
                self._kill_process(rec.process)
        for proc in replay_procs:
            if getattr(proc, "returncode", None) is None:
                self._kill_process(proc)
        if pending:
            for task in pending:
                task.cancel()
            await asyncio.wait(pending, timeout=5.0)

    @staticmethod
    def _format_elapsed(started_at: float) -> str:
        secs = max(0, int(time.time() - started_at))
        hours, rem = divmod(secs, 3600)
        mins, secs = divmod(rem, 60)
        return f"{hours:02d}:{mins:02d}:{secs:02d}"

    def status_summary(self) -> str:
        if not self.config.enable_x_spaces:
            return "비활성"
        now = time.time()
        parts: list[str] = []
        if now < self._backoff_until:
            remaining_m = max(1, int((self._backoff_until - now + 59) // 60))
            parts.append(f"백오프 {remaining_m}분 남음")
        if self.active_recordings:
            items = [
                f"{rec.title} ({rec.progress or self._format_elapsed(rec.started_at)})"
                for rec in self.active_recordings.values()
            ]
            parts.append(f"라이브 녹화 중 {len(self.active_recordings)}건 ({', '.join(items)})")
        replay_rows = self.db.list_x_spaces(statuses=("checking_replay",), limit=50)
        if replay_rows:
            parts.append(f"리플레이 확인 중 {len(replay_rows)}건")
        if not parts:
            parts.append(
                f"대기 중 (URL {len(self.config.x_space_urls)} · 계정 {len(self.config.x_space_accounts)})"
            )
        return " · ".join(parts)

    def detailed_status(self) -> str:
        enabled_text = "활성" if self.config.enable_x_spaces else "비활성"
        counts = self.db.x_space_counts_by_status()
        lines = [
            f"X 스페이스: {enabled_text}",
            (
                f"감시 대상: URL {len(self.config.x_space_urls)}건 · "
                f"계정 {len(self.config.x_space_accounts)}건"
            ),
            f"X 쿠키: {format_cookie_status(self.effective_cookies_file)}",
        ]
        now = time.time()
        if now < self._backoff_until:
            lines.append(
                f"백오프: {_format_utc(self._backoff_until)}까지 ({self._backoff_reason or '사유 미상'})"
            )
        count_summary = " · ".join(
            f"{label} {counts.get(key, 0)}" for key, label in SPACE_STATUS_LABELS.items()
        )
        lines.append(f"상태별: {count_summary}")
        if self.active_recordings:
            for rec in self.active_recordings.values():
                elapsed = rec.progress or self._format_elapsed(rec.started_at)
                lines.append(
                    f"[라이브 녹화 중] {rec.title} (`{rec.space_id}`) — {elapsed} (시도 {rec.attempt + 1})"
                )
        replay_rows = self.db.list_x_spaces(statuses=("checking_replay",), limit=10)
        for row in replay_rows:
            sid = str(row["space_id"])
            next_at = row.get("next_replay_check_at") or "즉시"
            run_state = "실행 중" if sid in self.active_replay_tasks else f"다음: {next_at} UTC"
            line = (
                f"[리플레이 확인 중] {row.get('title') or sid} (`{sid}`) — "
                f"{row.get('replay_attempts', 0)}/{self.config.x_space_replay_check_max} ({run_state})"
            )
            if row.get("error"):
                line += f" · 사유: {str(row['error'])[:120]}"
            lines.append(line)
        recent_rows = self.db.list_x_spaces(limit=5)
        for row in recent_rows:
            label = SPACE_STATUS_LABELS.get(str(row["status"]), str(row["status"]))
            line = f"최근: [{label}] {row.get('title') or row['space_id']} (`{row['space_id']}`)"
            if row["status"] == "failed" and row.get("error"):
                line += f" — {str(row['error'])[:100]}"
            lines.append(line)
        if self.last_error:
            lines.append(f"최근 오류: {self.last_error}")
        return "\n".join(lines)
