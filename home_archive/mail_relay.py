from __future__ import annotations

import asyncio
import email
import email.policy
import email.utils
import imaplib
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .database import ArchiveDB

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class MailSourceConfig:
    name: str
    imap_host: str
    username: str
    password: str
    imap_port: int = 993
    source_folder: str = "INBOX"
    target_label: str = "NAVER"
    subject_prefix: str = ""
    allowed_senders: tuple[str, ...] = ()
    subject_keywords: tuple[str, ...] = ()


@dataclass(frozen=True)
class MailRelayConfig:
    target_username: str
    target_password: str
    sources: tuple[MailSourceConfig, ...]
    target_imap_host: str = "imap.gmail.com"
    target_imap_port: int = 993


def _str_tuple(raw: Any) -> tuple[str, ...]:
    if not raw:
        return ()
    if isinstance(raw, list):
        return tuple(str(item).strip() for item in raw if str(item).strip())
    raise ValueError("필터 항목은 문자열 리스트여야 합니다.")


def load_mail_relay_config(path: Path) -> MailRelayConfig:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("메일 릴레이 설정 파일은 JSON 객체여야 합니다.")

    target = data.get("target")
    if not isinstance(target, dict):
        raise ValueError("target 설정 객체가 필요합니다.")

    target_host = str(target.get("imap_host") or "imap.gmail.com").strip()
    target_port = int(target.get("imap_port") or 993)
    target_user = str(target.get("username") or "").strip()
    target_password = str(target.get("password") or "").strip()
    if not target_user or not target_password:
        raise ValueError("target username/password를 설정해야 합니다.")

    raw_sources = data.get("sources")
    if not isinstance(raw_sources, list) or not raw_sources:
        raise ValueError("sources 배열에 최소 1개 이상의 메일 계정이 필요합니다.")

    target_identity = (target_host.lower(), target_user.casefold())
    seen_names: set[str] = set()
    sources: list[MailSourceConfig] = []
    for item in raw_sources:
        if not isinstance(item, dict):
            raise ValueError("각 source 항목은 JSON 객체여야 합니다.")
        name = str(item.get("name") or "").strip()
        if not name:
            raise ValueError("source name이 비어 있습니다.")
        if name in seen_names:
            raise ValueError(f"중복된 source name입니다: {name}")
        seen_names.add(name)

        host = str(item.get("imap_host") or "").strip()
        port = int(item.get("imap_port") or 993)
        username = str(item.get("username") or "").strip()
        password = str(item.get("password") or "").strip()
        if not host or not username or not password:
            raise ValueError(f"source '{name}'의 imap_host/username/password가 필요합니다.")

        if (host.lower(), username.casefold()) == target_identity:
            raise ValueError(f"순환 전달 방지: source '{name}'와 target 계정이 동일합니다.")

        sources.append(
            MailSourceConfig(
                name=name,
                imap_host=host,
                imap_port=port,
                username=username,
                password=password,
                source_folder=str(item.get("source_folder") or "INBOX").strip() or "INBOX",
                target_label=str(item.get("target_label") or name).strip() or name,
                subject_prefix=str(item.get("subject_prefix") or "").strip(),
                allowed_senders=_str_tuple(item.get("allowed_senders")),
                subject_keywords=_str_tuple(item.get("subject_keywords")),
            )
        )

    return MailRelayConfig(
        target_imap_host=target_host,
        target_imap_port=target_port,
        target_username=target_user,
        target_password=target_password,
        sources=tuple(sources),
    )


def matches_mail_filters(raw_bytes: bytes, source: MailSourceConfig) -> bool:
    if not source.allowed_senders and not source.subject_keywords:
        return True
    msg = email.message_from_bytes(raw_bytes, policy=email.policy.default)
    sender = str(msg.get("From") or "").casefold()
    subject = str(msg.get("Subject") or "").casefold()
    if source.allowed_senders and not any(s.casefold() in sender for s in source.allowed_senders):
        return False
    if source.subject_keywords and not any(k.casefold() in subject for k in source.subject_keywords):
        return False
    return True


def apply_subject_prefix(raw_bytes: bytes, prefix: str) -> bytes:
    cleaned = prefix.strip()
    if not cleaned:
        return raw_bytes
    msg = email.message_from_bytes(raw_bytes, policy=email.policy.default)
    subject = str(msg.get("Subject") or "")
    if subject.startswith(cleaned):
        return raw_bytes
    new_subject = f"{cleaned} {subject}".strip()
    if "Subject" in msg:
        msg.replace_header("Subject", new_subject)
    else:
        msg["Subject"] = new_subject
    return msg.as_bytes()


def extract_internal_date(raw_bytes: bytes) -> float | None:
    msg = email.message_from_bytes(raw_bytes, policy=email.policy.default)
    date_header = msg.get("Date")
    if not date_header:
        return None
    try:
        dt = email.utils.parsedate_to_datetime(str(date_header))
        return dt.timestamp()
    except Exception:
        return None


def _parse_uid_list(search_data: Any) -> list[int]:
    if not search_data or not search_data[0]:
        return []
    raw = search_data[0]
    text = raw.decode("ascii", errors="ignore") if isinstance(raw, (bytes, bytearray)) else str(raw)
    uids: list[int] = []
    for token in text.split():
        if token.isdigit():
            uids.append(int(token))
    return sorted(uids)


def _extract_fetch_bytes(fetch_data: Any) -> bytes | None:
    if not fetch_data:
        return None
    for part in fetch_data:
        if isinstance(part, tuple) and len(part) >= 2 and isinstance(part[1], (bytes, bytearray)):
            return bytes(part[1])
    return None


def _read_uidvalidity(conn: Any) -> str:
    try:
        _, values = conn.response("UIDVALIDITY")
    except Exception:
        return "0"
    if not values or not values[0]:
        return "0"
    raw = values[0]
    return raw.decode("ascii", errors="ignore") if isinstance(raw, (bytes, bytearray)) else str(raw)


def _safe_logout(conn: Any | None) -> None:
    if conn is None:
        return
    try:
        conn.logout()
    except Exception:
        pass


class MailRelay:
    def __init__(
        self,
        relay_config: MailRelayConfig,
        db: ArchiveDB,
        on_alert: Callable[[str], Awaitable[None]] | None = None,
        imap_factory: Callable[[str, int], Any] | None = None,
    ) -> None:
        self.relay_config = relay_config
        self.db = db
        self.on_alert = on_alert
        self._imap_factory = imap_factory or (lambda host, port: imaplib.IMAP4_SSL(host, port, timeout=30))
        self.lock = asyncio.Lock()
        self.last_error: str | None = None

    async def _notify(self, message: str) -> None:
        if not self.on_alert:
            return
        try:
            await self.on_alert(message)
        except Exception:
            log.exception("Failed to send mail relay alert")

    def sync_once(self) -> dict[str, int]:
        results: dict[str, int] = {}
        errors: list[str] = []
        dst: Any | None = None
        try:
            for source in self.relay_config.sources:
                try:
                    forwarded, dst = self._sync_source(source, dst)
                    results[source.name] = forwarded
                except Exception as exc:
                    err_msg = f"{source.name}: {exc}"
                    errors.append(err_msg)
                    log.exception("Mail relay source '%s' failed", source.name)
                    _safe_logout(dst)
                    dst = None
        finally:
            _safe_logout(dst)
        if errors and not results:
            raise RuntimeError("; ".join(errors))
        if errors:
            self.last_error = f"메일 릴레이 일부 실패: {'; '.join(errors)[:160]}"
        return results

    def _ensure_target(self, dst: Any | None, label: str) -> Any:
        if dst is None:
            dst = self._imap_factory(self.relay_config.target_imap_host, self.relay_config.target_imap_port)
            dst.login(self.relay_config.target_username, self.relay_config.target_password)
        if label.upper() != "INBOX":
            try:
                dst.create(f'"{label}"')
            except Exception:
                # Label may already exist on Gmail.
                pass
        return dst

    def _sync_source(self, source: MailSourceConfig, dst: Any | None) -> tuple[int, Any | None]:
        src: Any | None = None
        forwarded = 0
        try:
            src = self._imap_factory(source.imap_host, source.imap_port)
            src.login(source.username, source.password)
            status, _ = src.select(source.source_folder, readonly=True)
            if status != "OK":
                raise RuntimeError(f"메일함 선택 실패: {source.source_folder}")

            uidvalidity = _read_uidvalidity(src)
            if not self.db.has_mail_baseline(source.name):
                status, data = src.uid("SEARCH", None, "ALL")
                if status != "OK":
                    raise RuntimeError("UID 검색 실패")
                uids = _parse_uid_list(data)
                self.db.record_mail_uids(source.name, uidvalidity, uids, "seeded")
                self.db.set_mail_baseline(source.name, uidvalidity)
                log.info("Seeded %d baseline mail UIDs for source '%s'", len(uids), source.name)
                return 0, dst

            max_uid = self.db.get_max_mail_uid(source.name, uidvalidity)
            if max_uid is not None:
                status, data = src.uid("SEARCH", None, "UID", f"{max_uid + 1}:*")
                if status != "OK":
                    raise RuntimeError("신규 UID 검색 실패")
                uids = [uid for uid in _parse_uid_list(data) if uid > max_uid]
            else:
                status, data = src.uid("SEARCH", None, "ALL")
                if status != "OK":
                    raise RuntimeError("UID 검색 실패")
                uids = _parse_uid_list(data)

            unseen = [uid for uid in uids if not self.db.is_mail_seen(source.name, uidvalidity, uid)]
            if not unseen:
                return 0, dst

            log.info("Found %d unseen mail(s) for source '%s' (sample=%s)", len(unseen), source.name, unseen[:5])
            dst = self._ensure_target(dst, source.target_label)
            for uid in unseen:
                f_status, f_data = src.uid("FETCH", str(uid), "(BODY.PEEK[])")
                if f_status != "OK":
                    raise RuntimeError(f"메일 조회 실패 ({source.name} UID {uid})")
                raw_bytes = _extract_fetch_bytes(f_data)
                if raw_bytes is None:
                    log.warning("Empty message body for %s UID %s; skipping", source.name, uid)
                    self.db.record_mail_uids(source.name, uidvalidity, [uid], "filtered")
                    continue
                if not matches_mail_filters(raw_bytes, source):
                    self.db.record_mail_uids(source.name, uidvalidity, [uid], "filtered")
                    continue
                payload = apply_subject_prefix(raw_bytes, source.subject_prefix)
                msg_ts = extract_internal_date(raw_bytes) or time.time()
                date_time = imaplib.Time2Internaldate(msg_ts)
                a_status, _ = dst.append(f'"{source.target_label}"', None, date_time, payload)
                if a_status != "OK":
                    raise RuntimeError(f"Gmail APPEND 실패 ({source.name} UID {uid})")
                self.db.record_mail_uids(source.name, uidvalidity, [uid], "forwarded")
                forwarded += 1
            return forwarded, dst
        finally:
            _safe_logout(src)

    async def sync_async(self) -> dict[str, int]:
        if self.lock.locked():
            return {}
        async with self.lock:
            try:
                return await asyncio.to_thread(self.sync_once)
            except Exception as exc:
                self.last_error = f"메일 릴레이 오류: {type(exc).__name__}"
                log.exception("Mail relay sync failed")
                await self._notify(f"메일 릴레이 오류: {str(exc)[:180]}")
                return {}

    def status_summary(self) -> str:
        names = ", ".join(s.name for s in self.relay_config.sources)
        return f"활성 (소스 {len(self.relay_config.sources)}개: {names})"
