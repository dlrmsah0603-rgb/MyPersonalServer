from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_FORBIDDEN_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WHITESPACE_RE = re.compile(r"\s+")
_YYYYMMDD_RE = re.compile(r"^\d{8}$")
_LIVE_STATUSES = frozenset({"is_live", "was_live", "post_live", "is_upcoming"})
_MAX_TOTAL_FILENAME_LEN = 180


def sanitize_filename_part(value: str, *, max_len: int = 120) -> str:
    cleaned = _FORBIDDEN_CHARS_RE.sub("_", value)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip().rstrip(". ")
    if max_len > 0 and len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip(". ")
    return cleaned or "unknown"


def format_upload_date(upload_date: str | None = None, timestamp: float | int | None = None) -> str:
    if upload_date and _YYYYMMDD_RE.match(upload_date.strip()):
        raw = upload_date.strip()
        return f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}"
    if timestamp is not None:
        return datetime.fromtimestamp(float(timestamp), tz=timezone.utc).strftime("%Y-%m-%d")
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def classify_archive_subfolder(
    metadata: dict[str, Any] | None,
    *,
    is_live_recording: bool = False,
) -> str:
    if is_live_recording:
        return "IRyShow"
    if not metadata:
        return "VideoRyS"
    if metadata.get("is_live") is True or metadata.get("was_live") is True:
        return "IRyShow"
    live_status = str(metadata.get("live_status") or "").strip().lower()
    if live_status in _LIVE_STATUSES:
        return "IRyShow"
    return "VideoRyS"


def build_archive_filename(channel_name: str, upload_date: str, title: str, ext: str) -> str:
    clean_ext = ext.lstrip(".").strip().lower() or "mkv"
    safe_channel = sanitize_filename_part(channel_name, max_len=40)
    date_str = upload_date.strip() if upload_date and upload_date.strip() else format_upload_date()
    prefix = f"[{safe_channel}] {date_str} "
    suffix = f".{clean_ext}"
    max_title_len = max(16, _MAX_TOTAL_FILENAME_LEN - len(prefix) - len(suffix))
    safe_title = sanitize_filename_part(title, max_len=max_title_len)
    return f"{prefix}{safe_title}{suffix}"


def resolve_collision_path(target_dir: Path, filename: str) -> Path:
    candidate = target_dir / filename
    if not candidate.exists():
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix
    index = 2
    while True:
        next_candidate = target_dir / f"{stem} ({index}){suffix}"
        if not next_candidate.exists():
            return next_candidate
        index += 1
