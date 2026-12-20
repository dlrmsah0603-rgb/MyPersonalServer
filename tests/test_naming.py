from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from home_archive.naming import (
    build_archive_filename,
    classify_archive_subfolder,
    format_upload_date,
    resolve_collision_path,
    sanitize_filename_part,
)


class NamingTests(unittest.TestCase):
    def test_sanitize_filename_part(self) -> None:
        self.assertEqual(sanitize_filename_part('A:B/C*D? "E" <F> | G...  '), "A_B_C_D_ _E_ _F_ _ G")
        self.assertEqual(sanitize_filename_part("   ...  "), "unknown")
        self.assertEqual(len(sanitize_filename_part("가" * 200, max_len=30)), 30)

    def test_format_upload_date(self) -> None:
        self.assertEqual(format_upload_date("20261220"), "2026-12-20")
        self.assertEqual(format_upload_date(None, 0), "1970-01-01")
        self.assertRegex(format_upload_date(None, None), r"^\d{4}-\d{2}-\d{2}$")

    def test_classify_archive_subfolder(self) -> None:
        self.assertEqual(classify_archive_subfolder(None, is_live_recording=True), "IRyShow")
        self.assertEqual(classify_archive_subfolder({"is_live": True}), "IRyShow")
        self.assertEqual(classify_archive_subfolder({"was_live": True}), "IRyShow")
        self.assertEqual(classify_archive_subfolder({"live_status": "post_live"}), "IRyShow")
        self.assertEqual(classify_archive_subfolder({"live_status": "not_live"}), "VideoRyS")
        self.assertEqual(classify_archive_subfolder({}), "VideoRyS")

    def test_build_archive_filename(self) -> None:
        name = build_archive_filename("IRyS Ch.", "2026-12-20", "Karaoke: Night/Live?", "mp4")
        self.assertEqual(name, "[IRyS Ch] 2026-12-20 Karaoke_ Night_Live_.mp4")

        long_name = build_archive_filename("Channel", "2026-12-20", "X" * 300, ".mkv")
        self.assertTrue(long_name.endswith(".mkv"))
        self.assertLessEqual(len(long_name), 180)

    def test_resolve_collision_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p1 = resolve_collision_path(root, "[Ch] 2026-12-20 Title.mp4")
            self.assertEqual(p1.name, "[Ch] 2026-12-20 Title.mp4")
            p1.write_bytes(b"1")

            p2 = resolve_collision_path(root, "[Ch] 2026-12-20 Title.mp4")
            self.assertEqual(p2.name, "[Ch] 2026-12-20 Title (2).mp4")
            p2.write_bytes(b"2")

            p3 = resolve_collision_path(root, "[Ch] 2026-12-20 Title.mp4")
            self.assertEqual(p3.name, "[Ch] 2026-12-20 Title (3).mp4")


if __name__ == "__main__":
    unittest.main()
