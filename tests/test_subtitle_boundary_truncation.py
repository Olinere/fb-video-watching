"""
Unit tests for subtitle buffer boundary multi-byte character truncation handling.
Verifies validate_subtitle_file and PlatformCaptionExtractor resilience against
split UTF-8 sequences at 64KB boundary slices.
"""

import sys
import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch, MagicMock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from main.subtitle.core import validate_subtitle_file
from main.subtitle.platform_captions import PlatformCaptionExtractor
from main.subtitle.manager import TempSubtitleManager


class TestSubtitleBoundaryTruncation(unittest.TestCase):
    """Test suite for boundary slice truncation resilience in validate_subtitle_file."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.dir_path = Path(self.temp_dir.name)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_vtt_multibyte_truncation_at_64kb_boundary(self):
        """
        Verify that a WebVTT file larger than 64KB whose 65,535th byte is the first byte
        of a 2-byte or 3-byte UTF-8 sequence (e.g. 0xC3) decodes and validates successfully.
        """
        # Construct header + body
        header = "WEBVTT\nKind: captions\nLanguage: vi\n\n00:00:01.000 --> 00:00:04.000\nLời mở đầu video\n\n"
        header_bytes = header.encode("utf-8")

        # Fill up to byte 65,534
        filler_needed = 65535 - len(header_bytes)
        filler = ("00:00:05.000 --> 00:00:08.000\nDoan van ban dem noi dung phu de\n\n" * 1500).encode("utf-8")
        raw_prefix = header_bytes + filler[:filler_needed]
        self.assertEqual(len(raw_prefix), 65535)

        # Place 'ã' (0xC3 0xA3) right across the 65,536 boundary
        # byte 65,535 is 0xC3; byte 65,536 is 0xA3
        multibyte_char = "ã".encode("utf-8")  # b'\xc3\xa3'
        tail = ("\n\n00:00:09.000 --> 00:00:12.000\nDoan ket thuc\n\n" * 100).encode("utf-8")

        full_content = raw_prefix + multibyte_char + tail
        self.assertGreater(len(full_content), 65536)
        self.assertEqual(full_content[65535], 0xC3)
        self.assertEqual(full_content[65536], 0xA3)

        test_file = self.dir_path / "test_boundary.vtt"
        test_file.write_bytes(full_content)

        is_valid, fmt, msg = validate_subtitle_file(test_file)
        self.assertTrue(is_valid, f"Validation failed unexpectedly: {msg}")
        self.assertEqual(fmt, "WebVTT Subtitle (.vtt)")

    def test_srt_multibyte_truncation_at_64kb_boundary(self):
        """
        Verify that an SRT file larger than 64KB with a truncated multi-byte sequence
        at byte 65,535 validates successfully.
        """
        header = "1\n00:00:01,000 --> 00:00:04,000\nPhu de bat dau\n\n"
        header_bytes = header.encode("utf-8")

        filler_needed = 65535 - len(header_bytes)
        filler = ("2\n00:00:05,000 --> 00:00:08,000\nDong noi dung tiep theo day du\n\n" * 1500).encode("utf-8")
        raw_prefix = header_bytes + filler[:filler_needed]
        self.assertEqual(len(raw_prefix), 65535)

        multibyte_char = "ệ".encode("utf-8")  # 3-byte sequence (b'\xe1\xbb\x87')
        tail = ("\n\n3\n00:00:09,000 --> 00:00:12,000\nKet thuc\n\n" * 100).encode("utf-8")

        full_content = raw_prefix + multibyte_char + tail
        self.assertGreater(len(full_content), 65536)

        test_file = self.dir_path / "test_boundary.srt"
        test_file.write_bytes(full_content)

        is_valid, fmt, msg = validate_subtitle_file(test_file)
        self.assertTrue(is_valid, f"SRT validation failed: {msg}")
        self.assertEqual(fmt, "SubRip Subtitle (.srt)")

    def test_small_vtt_file_unaffected(self):
        """Small files (< 64KB) validate normally without triggering boundary slicing."""
        content = "WEBVTT\n\n00:00:01.000 --> 00:00:05.000\nXin chào các bạn\n"
        test_file = self.dir_path / "short.vtt"
        test_file.write_text(content, encoding="utf-8")

        is_valid, fmt, msg = validate_subtitle_file(test_file)
        self.assertTrue(is_valid)
        self.assertEqual(fmt, "WebVTT Subtitle (.vtt)")

    def test_utf16_with_bom_validates_correctly(self):
        """Files encoded in UTF-16 with BOM are recognized and validated properly."""
        content = "WEBVTT\n\n00:00:01.000 --> 00:00:05.000\nHello in UTF-16\n"
        raw_utf16 = content.encode("utf-16")  # Adds BOM b'\xff\xfe' or b'\xfe\xff'
        test_file = self.dir_path / "utf16_bom.vtt"
        test_file.write_bytes(raw_utf16)

        is_valid, fmt, msg = validate_subtitle_file(test_file)
        self.assertTrue(is_valid, f"UTF-16 with BOM failed: {msg}")
        self.assertEqual(fmt, "WebVTT Subtitle (.vtt)")

    def test_bogus_utf16_cjk_ideograph_prevented(self):
        """
        Verify that pure ASCII/UTF-8 byte streams without BOM or null bytes
        are NOT falsely decoded as UTF-16 CJK ideographs.
        """
        # Even length ASCII byte sequence
        raw_ascii = b"WEBVTT\n\n00:00:01.000 --> 00:00:04.000\nTest even length string!! "
        self.assertEqual(len(raw_ascii) % 2, 0)
        test_file = self.dir_path / "ascii_even.vtt"
        test_file.write_bytes(raw_ascii)

        is_valid, fmt, msg = validate_subtitle_file(test_file)
        self.assertTrue(is_valid)
        self.assertEqual(fmt, "WebVTT Subtitle (.vtt)")


if __name__ == "__main__":
    unittest.main()
