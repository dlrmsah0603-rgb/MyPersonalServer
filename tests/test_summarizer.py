from __future__ import annotations

import json
import unittest
from unittest.mock import patch

from home_archive.summarizer import mask_sensitive_text, summarize_error_log


class _FakeHTTPResponse:
    def __init__(self, payload: dict) -> None:
        self._data = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._data

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        pass


class SummarizerTests(unittest.TestCase):
    def test_mask_sensitive_text(self) -> None:
        raw = (
            "key=AIzaSyDummyKey12345678901234567890 "
            "email=user@example.com "
            "path=/mnt/sn770m/.home-archive/cookies.txt "
            "win=C:\\Users\\alice\\secret.txt "
            "cookie=sessionid123"
        )
        masked = mask_sensitive_text(raw)
        self.assertNotIn("AIzaSyDummyKey", masked)
        self.assertNotIn("user@example.com", masked)
        self.assertNotIn("/mnt/sn770m", masked)
        self.assertNotIn("C:\\Users\\alice", masked)
        self.assertNotIn("sessionid123", masked)
        self.assertIn("[REDACTED_EMAIL]", masked)
        self.assertIn("[REDACTED_PATH]", masked)

    def test_skips_when_disabled_or_short(self) -> None:
        self.assertIsNone(summarize_error_log("x" * 500, api_key=""))
        self.assertIsNone(summarize_error_log("short error", api_key="secret-key"))

    def test_calls_gemini_with_header_and_handles_errors(self) -> None:
        captured = {}

        def fake_urlopen(req, timeout=15):
            captured["url"] = req.full_url
            captured["headers"] = dict(req.header_items())
            captured["body"] = json.loads(req.data.decode("utf-8"))
            return _FakeHTTPResponse({
                "candidates": [{"content": {"parts": [{"text": "요약 결과입니다."}]}}]
            })

        long_error = "ERROR " + ("timeout on /mnt/archive/video.mkv " * 20)
        with patch("home_archive.summarizer.urlopen", side_effect=fake_urlopen):
            summary = summarize_error_log(long_error, api_key="AIzaSySecretKey1234567890123456")

        self.assertEqual(summary, "요약 결과입니다.")
        self.assertNotIn("AIzaSySecretKey", captured["url"])
        headers_lower = {k.lower(): v for k, v in captured["headers"].items()}
        self.assertEqual(headers_lower.get("x-goog-api-key"), "AIzaSySecretKey1234567890123456")
        prompt_text = captured["body"]["contents"][0]["parts"][0]["text"]
        self.assertNotIn("/mnt/archive/video.mkv", prompt_text)

        with patch("home_archive.summarizer.urlopen", side_effect=OSError("offline")):
            self.assertIsNone(summarize_error_log(long_error, api_key="AIzaSySecretKey1234567890123456"))


if __name__ == "__main__":
    unittest.main()
