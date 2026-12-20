from __future__ import annotations

import json
import logging
import re
from urllib.request import Request, urlopen

log = logging.getLogger(__name__)

_GEMINI_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
_PROMPT_PREFIX = "아래 홈서버 에러 로그의 핵심 원인과 권장 조치를 한국어 2~3줄로 요약하세요.\n\n"

_REDACTION_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"AIza[0-9A-Za-z_\-]{20,}"), "[REDACTED_API_KEY]"),
    (re.compile(r"[A-Za-z0-9_\-]{24}\.[A-Za-z0-9_\-]{6}\.[A-Za-z0-9_\-]{27,}"), "[REDACTED_DISCORD_TOKEN]"),
    (re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-+/=]+"), "Bearer [REDACTED]"),
    (re.compile(r"(?i)\b(key|token|password|passwd|secret|cookie|authorization)\s*([=:])\s*[^\s,;\"']+"), r"\1\2[REDACTED]"),
    (re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"), "[REDACTED_EMAIL]"),
    (re.compile(r"(?i)\b[a-z]:\\(?:[^\s\"'<>|]+\\)*[^\s\"'<>|]*"), "[REDACTED_PATH]"),
    (re.compile(r"/(?:mnt|home|Users|root|var|etc|tmp)/[^\s\"'<>|]*"), "[REDACTED_PATH]"),
)


def mask_sensitive_text(text: str) -> str:
    masked = text
    for pattern, replacement in _REDACTION_PATTERNS:
        masked = pattern.sub(replacement, masked)
    return masked


def summarize_error_log(
    error_text: str,
    *,
    api_key: str,
    model: str = "gemini-2.5-flash-lite",
    min_length: int = 300,
    timeout: int = 15,
) -> str | None:
    cleaned_key = api_key.strip()
    if not cleaned_key or len(error_text) < min_length:
        return None

    masked = mask_sensitive_text(error_text)[:4000]
    url = _GEMINI_ENDPOINT.format(model=model.strip() or "gemini-2.5-flash-lite")
    body = json.dumps({
        "contents": [{"parts": [{"text": _PROMPT_PREFIX + masked}]}],
        "generationConfig": {"maxOutputTokens": 256, "temperature": 0.2},
    }).encode("utf-8")

    request = Request(
        url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": cleaned_key,
        },
        method="POST",
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8", errors="replace"))
        candidates = payload.get("candidates") or []
        if not candidates:
            return None
        parts = ((candidates[0].get("content") or {}).get("parts")) or []
        text = "".join(str(part.get("text") or "") for part in parts if isinstance(part, dict)).strip()
        if not text:
            return None
        return text[:400]
    except Exception as exc:
        log.warning("Cloud error summary failed: %s", mask_sensitive_text(str(exc))[:200])
        return None
