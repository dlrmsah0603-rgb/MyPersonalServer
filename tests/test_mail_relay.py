from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from home_archive.database import ArchiveDB
from home_archive.mail_relay import (
    MailRelay,
    MailRelayConfig,
    MailSourceConfig,
    apply_subject_prefix,
    load_mail_relay_config,
    matches_mail_filters,
)


def _raw_email(sender: str, subject: str, body: str = "hello") -> bytes:
    return (
        f"From: {sender}\r\n"
        f"To: dest@example.com\r\n"
        f"Subject: {subject}\r\n"
        f"Date: Sat, 20 Dec 2026 04:00:00 +0900\r\n"
        f"\r\n"
        f"{body}\r\n"
    ).encode("utf-8")


class _FakeIMAP:
    def __init__(self, uidvalidity: str = "100", messages: dict[int, bytes] | None = None) -> None:
        self.uidvalidity = uidvalidity
        self.messages = dict(messages or {})
        self.logged_in = False
        self.logged_out = False
        self.created_labels: list[str] = []
        self.appended: list[tuple[str, bytes]] = []

    def login(self, user: str, password: str):
        self.logged_in = True
        return "OK", [b"logged in"]

    def select(self, folder: str, readonly: bool = True):
        return "OK", [b"1"]

    def response(self, code: str):
        if code == "UIDVALIDITY":
            return "UIDVALIDITY", [self.uidvalidity.encode("ascii")]
        return code, [None]

    def uid(self, command: str, *args):
        if command == "SEARCH":
            ids = " ".join(str(k) for k in sorted(self.messages)).encode("ascii")
            return "OK", [ids]
        if command == "FETCH":
            uid = int(args[0])
            raw = self.messages.get(uid)
            if raw is None:
                return "NO", []
            return "OK", [(b"1 (RFC822)", raw)]
        raise AssertionError(f"Unexpected UID command: {command}")

    def create(self, mailbox: str):
        self.created_labels.append(mailbox)
        return "OK", [b"created"]

    def append(self, mailbox: str, flags, date_time, message: bytes):
        self.appended.append((mailbox, message))
        return "OK", [b"appended"]

    def logout(self):
        self.logged_out = True
        return "BYE", []


class MailRelayTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name)
        self.db = ArchiveDB(self.root / "archive.sqlite3")

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_load_config_and_reject_self_loop(self) -> None:
        cfg_path = self.root / "mail.json"
        cfg_path.write_text(
            json.dumps({
                "target": {"imap_host": "imap.gmail.com", "username": "main@gmail.com", "password": "pw"},
                "sources": [
                    {
                        "name": "naver",
                        "imap_host": "imap.naver.com",
                        "username": "id@naver.com",
                        "password": "pw1",
                        "target_label": "NAVER",
                    },
                    {
                        "name": "sub_gmail",
                        "imap_host": "imap.gmail.com",
                        "username": "sub@gmail.com",
                        "password": "pw2",
                        "target_label": "SUB_GMAIL",
                    },
                ],
            }),
            encoding="utf-8",
        )
        loaded = load_mail_relay_config(cfg_path)
        self.assertEqual(len(loaded.sources), 2)
        self.assertEqual(loaded.sources[1].target_label, "SUB_GMAIL")

        # Self-loop must be rejected
        cfg_path.write_text(
            json.dumps({
                "target": {"imap_host": "imap.gmail.com", "username": "main@gmail.com", "password": "pw"},
                "sources": [
                    {
                        "name": "loop",
                        "imap_host": "imap.gmail.com",
                        "username": "MAIN@gmail.com",
                        "password": "pw",
                    }
                ],
            }),
            encoding="utf-8",
        )
        with self.assertRaises(ValueError):
            load_mail_relay_config(cfg_path)

    def test_filters_and_subject_prefix(self) -> None:
        src = MailSourceConfig(
            name="naver",
            imap_host="imap.naver.com",
            username="a@naver.com",
            password="pw",
            allowed_senders=("billing@",),
            subject_keywords=("영수증",),
            subject_prefix="[NAVER]",
        )
        match_msg = _raw_email("billing@shop.com", "12월 영수증")
        miss_msg = _raw_email("promo@shop.com", "광고")
        self.assertTrue(matches_mail_filters(match_msg, src))
        self.assertFalse(matches_mail_filters(miss_msg, src))

        prefixed = apply_subject_prefix(match_msg, "[NAVER]")
        self.assertIn(b"Subject: [NAVER]", prefixed)
        # Idempotent if already prefixed
        self.assertEqual(apply_subject_prefix(prefixed, "[NAVER]"), prefixed)

    def test_baseline_seeding_and_multisource_append(self) -> None:
        naver_imap = _FakeIMAP(uidvalidity="11", messages={1: _raw_email("old@naver.com", "Old")})
        sub_imap = _FakeIMAP(uidvalidity="22", messages={10: _raw_email("old@gmail.com", "Old Sub")})
        target_imap = _FakeIMAP()

        def factory(host: str, port: int):
            if host == "imap.naver.com":
                return naver_imap
            if host == "sub.imap.gmail.com":
                return sub_imap
            return target_imap

        relay_cfg = MailRelayConfig(
            target_username="main@gmail.com",
            target_password="pw",
            sources=(
                MailSourceConfig(
                    name="naver",
                    imap_host="imap.naver.com",
                    username="id@naver.com",
                    password="pw1",
                    target_label="NAVER",
                    subject_prefix="[NAVER]",
                ),
                MailSourceConfig(
                    name="sub_gmail",
                    imap_host="sub.imap.gmail.com",
                    username="sub@gmail.com",
                    password="pw2",
                    target_label="SUB_GMAIL",
                ),
            ),
        )
        relay = MailRelay(relay_cfg, self.db, imap_factory=factory)

        # First run seeds baselines only (0 forwarded, target never opened).
        first = relay.sync_once()
        self.assertEqual(first, {"naver": 0, "sub_gmail": 0})
        self.assertFalse(target_imap.logged_in)

        # New mail arrives in both accounts.
        naver_imap.messages[2] = _raw_email("new@naver.com", "New Naver")
        sub_imap.messages[11] = _raw_email("new@gmail.com", "New Sub")

        second = relay.sync_once()
        self.assertEqual(second, {"naver": 1, "sub_gmail": 1})
        self.assertEqual(len(target_imap.appended), 2)
        self.assertEqual(target_imap.appended[0][0], '"NAVER"')
        self.assertIn(b"[NAVER] New Naver", target_imap.appended[0][1])
        self.assertEqual(target_imap.appended[1][0], '"SUB_GMAIL"')
        self.assertIn(b"New Sub", target_imap.appended[1][1])

        # Third run forwards nothing (duplicate prevention).
        third = relay.sync_once()
        self.assertEqual(third, {"naver": 0, "sub_gmail": 0})

    def test_sync_async_alerts_on_error(self) -> None:
        alerts: list[str] = []

        async def on_alert(msg: str) -> None:
            alerts.append(msg)

        def broken_factory(host: str, port: int):
            raise ConnectionError("IMAP login failed")

        relay_cfg = MailRelayConfig(
            target_username="main@gmail.com",
            target_password="pw",
            sources=(
                MailSourceConfig(
                    name="naver",
                    imap_host="imap.naver.com",
                    username="id@naver.com",
                    password="pw1",
                ),
            ),
        )
        relay = MailRelay(relay_cfg, self.db, on_alert=on_alert, imap_factory=broken_factory)
        result = asyncio.run(relay.sync_async())
        self.assertEqual(result, {})
        self.assertTrue(any("메일 릴레이 오류" in msg for msg in alerts))


if __name__ == "__main__":
    unittest.main()
