"""
Unit tests for GenericWebExtractor Engine G (SPA REST API & Tokenized Manifest Hunter),
Turnstile Fail-Fast Guard, IPv4 connection binding, and Extension IPC integration.
"""

import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch, MagicMock

from main.extractors.generic_web import (
    GenericWebExtractor,
    _clean_old_temp_hls_files,
    _read_cookies_from_file,
    _request_ipv4,
)
from main.extractors.base import ResolverError, VideoNotFoundError
from main.windows_integration import parse_fbvw_uri, parse_launch_args


class TestGenericWebSPA(unittest.TestCase):
    """Test suite for Engine G and SPA tokenized manifest hunter."""

    def setUp(self):
        self.extractor = GenericWebExtractor()

    def test_parse_fbvw_uri_with_all_extension_params(self):
        """Verify URI scheme parser captures cookie, ua, referer, title cleanly."""
        raw_uri = (
            "fbvw://play?url=https%3A%2F%2Fallshorts.net%2Fwatch%2F123"
            "&cookie=cf_clearance%3Dabc123xyz%3B+session%3Dfoo"
            "&ua=Mozilla%2F5.0+TestBrowser"
            "&referer=https%3A%2F%2Fallshorts.net%2F"
            "&title=Test+Drama+Episode+1"
        )
        req = parse_fbvw_uri(raw_uri)
        self.assertEqual(req.action, "play")
        self.assertEqual(req.items, ("https://allshorts.net/watch/123",))
        self.assertEqual(req.cookie, "cf_clearance=abc123xyz; session=foo")
        self.assertEqual(req.ua, "Mozilla/5.0 TestBrowser")
        self.assertEqual(req.referer, "https://allshorts.net/")
        self.assertEqual(req.title, "Test Drama Episode 1")

    def test_turnstile_fail_fast_without_cookie(self):
        """Verify Turnstile-protected pages raise ResolverError immediately when no cookie is passed."""
        html_with_turnstile = """
        <!DOCTYPE html>
        <html>
        <head><title>Short Drama - Protected</title></head>
        <body>
            <div id="root"></div>
            <script src="https://challenges.cloudflare.com/turnstile/v0/api.js"></script>
        </body>
        </html>
        """
        with patch("urllib.request.urlopen") as mock_urlopen:
            mock_resp = MagicMock()
            mock_resp.geturl.return_value = "https://shortdrama.example.com/watch/99"
            mock_resp.read.return_value = html_with_turnstile.encode("utf-8")
            mock_urlopen.return_value.__enter__.return_value = mock_resp

            with self.assertRaises(ResolverError) as ctx:
                self.extractor.resolve_stream("https://shortdrama.example.com/watch/99")
            self.assertIn("Cloudflare Turnstile", str(ctx.exception))

    def test_turnstile_pass_with_cookie(self):
        """Verify Turnstile guard does NOT trigger if valid cf_clearance cookie is provided."""
        html_with_turnstile = """
        <!DOCTYPE html>
        <html>
        <head><title>Video Page</title></head>
        <body>
            <div id="cf-turnstile"></div>
            <video src="https://cdn.example.com/stream.mp4"></video>
        </body>
        </html>
        """
        with tempfile.NamedTemporaryFile("w", delete=False) as tf:
            tf.write(".example.com\tTRUE\t/\tTRUE\t9999999999\tcf_clearance\tvalid_clearance_token\n")
            cookie_path = tf.name

        try:
            with patch("urllib.request.urlopen") as mock_urlopen:
                mock_resp = MagicMock()
                mock_resp.geturl.return_value = "https://example.com/watch/99"
                mock_resp.read.return_value = html_with_turnstile.encode("utf-8")
                mock_urlopen.return_value.__enter__.return_value = mock_resp

                stream_url, title, thumb = self.extractor.resolve_stream(
                    "https://example.com/watch/99",
                    cookie_file=cookie_path,
                )
                self.assertIsNotNone(stream_url)
                self.assertIn("stream.mp4", stream_url)
        finally:
            try:
                os.remove(cookie_path)
            except Exception:
                pass

    def test_read_cookies_from_netscape_file(self):
        """Verify cookie parser correctly reads Netscape format."""
        with tempfile.NamedTemporaryFile("w", delete=False) as tf:
            tf.write("# Netscape HTTP Cookie File\n")
            tf.write(".example.com\tTRUE\t/\tTRUE\t9999999999\tsid\tabc\n")
            tf.write(".example.com\tTRUE\t/\tTRUE\t9999999999\ttoken\txyz\n")
            cookie_path = tf.name

        try:
            cookie_header = _read_cookies_from_file(cookie_path, "example.com")
            self.assertIn("sid=abc", cookie_header)
            self.assertIn("token=xyz", cookie_header)
        finally:
            try:
                os.remove(cookie_path)
            except Exception:
                pass

    def test_clean_old_temp_hls_files(self):
        """Verify old temporary HLS playlist files are purged safely."""
        with tempfile.TemporaryDirectory() as td:
            temp_dir = Path(td)
            old_file = temp_dir / "fbw_spa_123_old.m3u8"
            old_file.write_text("old", encoding="utf-8")
            # Set modification time to 2 hours ago
            os.utime(old_file, (time.time() - 7200, time.time() - 7200))

            new_file = temp_dir / "fbw_spa_456_new.m3u8"
            new_file.write_text("new", encoding="utf-8")

            _clean_old_temp_hls_files(temp_dir, max_age_seconds=3600)

            self.assertFalse(old_file.exists())
            self.assertTrue(new_file.exists())

    def test_probe_spa_api_manifest_pipeline(self):
        """Verify Engine G resolves video ID, queries API, fetches CDN manifest, and rewrites HLS fMP4."""
        test_url = "https://spa-portal.example.com/video/55555"

        meta_json = {
            "title": "Mock SPA Video Title",
            "cover": "https://img.example.com/covers/55555/640.jpg",
            "duration": 1200,
        }
        master_m3u8 = """#EXTM3U
#EXT-X-VERSION:3
#EXT-X-STREAM-INF:BANDWIDTH=3000000,RESOLUTION=1920x1080
1080p.m3u8
"""
        sub_m3u8 = """#EXTM3U
#EXT-X-VERSION:6
#EXT-X-MAP:URI="init.mp4"
#EXTINF:6.0,
segment_0.m4s
#EXTINF:6.0,
segment_1.m4s
"""
        def mock_request_ipv4(url, headers=None, timeout=6.0, data=None, method=None):
            if "master.m3u8" in url:
                return 200, master_m3u8.encode("utf-8"), {}
            elif "cdn-access" in url:
                return 200, json.dumps({"access_token": "JWT_TEST_TOKEN_123"}).encode("utf-8"), {}
            elif "geo.js" in url:
                return 200, json.dumps({"token_v2": "tok2", "expires": "999", "ip": "1.2.3.4"}).encode("utf-8"), {}
            elif ".m3u8" in url:
                return 200, sub_m3u8.encode("utf-8"), {}
            elif "/api/v1/videos/55555" in url:
                return 200, json.dumps(meta_json).encode("utf-8"), {}
            return 404, b"", {}

        with patch("main.extractors.generic_web._request_ipv4", side_effect=mock_request_ipv4):
            local_stream, referer, title, thumb = self.extractor._probe_spa_api_manifest(
                "", test_url, timeout=10
            )
            self.assertIsNotNone(local_stream)
            self.assertTrue(local_stream.startswith("file:///"))
            self.assertEqual(title, "Mock SPA Video Title")
            self.assertEqual(thumb, "https://img.example.com/covers/55555/640.jpg")

            # Verify contents of generated local m3u8 file
            clean_path_str = local_stream.replace("file:///", "").replace("file://", "")
            local_path = Path(clean_path_str)
            self.assertTrue(local_path.exists())
            try:
                m3u8_text = local_path.read_text(encoding="utf-8")
                self.assertIn("access_token=JWT_TEST_TOKEN_123", m3u8_text)
                self.assertIn('#EXT-X-MAP:URI="https://', m3u8_text)
                self.assertIn("init.mp4?access_token=JWT_TEST_TOKEN_123", m3u8_text)
                self.assertIn("segment_0.m4s?access_token=JWT_TEST_TOKEN_123", m3u8_text)
            finally:
                try:
                    local_path.unlink()
                except Exception:
                    pass

    def test_probe_spa_dual_stack_ipv6_auto_match_and_is_hot_cap(self):
        """Verify Dual-Stack CDN uses OS-default IP for geo+cdn-access, caps non-hot at 720p, and ignores boolean cover."""
        import base64

        test_url = "https://spa-portal.example.com/vn/video/197758"
        meta_json = {
            "title": "Non-Hot SPA Video",
            "cover": True,  # Boolean flag, not a URL
            "storage_base": "/20260312p/TEST-001",
        }
        master_m3u8 = """#EXTM3U
#EXT-X-VERSION:3
#EXT-X-STREAM-INF:RESOLUTION=640x360
index90-sv1-v1-a1.m3u8
#EXT-X-STREAM-INF:RESOLUTION=1280x720
index90-sv2-v1-a1.m3u8
#EXT-X-STREAM-INF:RESOLUTION=1920x1080
index90-sv3-v1-a1.m3u8
"""
        sub_sv3 = """#EXTM3U
#EXT-X-MAP:URI="https://customers.cdn.example/hls/init-sv3-v1-a1.mp4"
#EXTINF:9.0,
https://customers.cdn.example/hls/file90-1-sv3-v1-a1.m4s
"""
        sub_sv2 = """#EXTM3U
#EXT-X-MAP:URI="https://customers.cdn.example/hls/init-sv2-v1-a1.mp4"
#EXTINF:9.0,
https://customers.cdn.example/hls/file90-1-sv2-v1-a1.m4s
"""
        jwt_body = base64.urlsafe_b64encode(
            json.dumps({"ip": "2402:800::1", "is_hot": False}).encode("utf-8")
        ).decode("ascii").rstrip("=")
        fake_jwt = f"hdr.{jwt_body}.sig"

        os_default_calls = []

        def mock_os_default(url, headers=None, timeout=6.0):
            os_default_calls.append(url)
            if "geo.js" in url:
                return 200, json.dumps({"token_v2": "t2", "expires": "999", "ip": "2402:800::1"}).encode("utf-8"), {}
            if "cdn-access" in url:
                return 200, json.dumps({"access_token": fake_jwt}).encode("utf-8"), {}
            return 404, b"", {}

        def mock_ipv4(url, headers=None, timeout=6.0, data=None, method=None):
            if "master.m3u8" in url:
                return 200, master_m3u8.encode("utf-8"), {}
            if "sv3" in url:
                return 200, sub_sv3.encode("utf-8"), {}
            if "sv2" in url:
                return 200, sub_sv2.encode("utf-8"), {}
            if "/api/v1/videos/197758" in url:
                return 200, json.dumps(meta_json).encode("utf-8"), {}
            return 404, b"", {}

        with patch("main.extractors.generic_web._host_supports_ipv6", return_value=True), \
             patch("main.extractors.generic_web._request_os_default", side_effect=mock_os_default), \
             patch("main.extractors.generic_web._request_ipv4", side_effect=mock_ipv4):
            local_stream, referer, title, thumb = self.extractor._probe_spa_api_manifest(
                "", test_url, max_height=1080, timeout=10
            )
            self.assertIsNotNone(local_stream)
            self.assertIsNone(thumb)  # Boolean cover=True must NOT leak as thumb
            self.assertTrue(any("geo.js" in u for u in os_default_calls))
            self.assertTrue(any("cdn-access" in u for u in os_default_calls))

            local_path = Path(local_stream.replace("file:///", "").replace("file://", ""))
            try:
                m3u8_text = local_path.read_text(encoding="utf-8")
                # Non-hot video capped at 720p (sv2) with IPv6 JWT token attached
                self.assertIn("init-sv2-v1-a1.mp4?access_token=" + fake_jwt, m3u8_text)
                self.assertIn("file90-1-sv2-v1-a1.m4s?access_token=" + fake_jwt, m3u8_text)
            finally:
                try:
                    local_path.unlink()
                except Exception:
                    pass


if __name__ == "__main__":
    unittest.main()
