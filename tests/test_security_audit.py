"""
Security regression test suite validating fixes from Cloudflare Security Audit:
- LFI & Local SSRF prevention in StreamProxyServer
- Removal of wildcard CORS Access-Control-Allow-Origin in StreamProxy
- Restriction of custom protocol scheme fbvw:// to HTTP/HTTPS to prevent NetNTLM leaks
"""

import urllib.parse
import urllib.request
import urllib.error
import unittest

from main.stream_proxy import StreamProxyServer
from main.windows_integration import parse_fbvw_uri, parse_launch_args


class TestSecurityAuditHardening(unittest.TestCase):
    """Test suite for security audit remediations."""

    def setUp(self):
        self.proxy = StreamProxyServer.get_instance()
        self.port = self.proxy.ensure_started()

    def tearDown(self):
        self.proxy.stop()

    def test_lfi_file_scheme_blocked_in_proxy(self):
        """Verify file:/// scheme is strictly rejected with HTTP 400."""
        target_file_url = "file:///C:/Windows/win.ini"
        proxy_url = f"http://127.0.0.1:{self.port}/segment.ts?url={urllib.parse.quote(target_file_url)}"

        req = urllib.request.Request(proxy_url)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=3)
        self.assertEqual(ctx.exception.code, 400)
        self.assertIn("Invalid URL scheme", str(ctx.exception.read()))

    def test_cloud_metadata_ssrf_blocked_in_proxy(self):
        """Verify AWS/GCP cloud metadata IP is blocked with HTTP 403."""
        target_meta_url = "http://169.254.169.254/latest/meta-data/"
        proxy_url = f"http://127.0.0.1:{self.port}/stream.mp4?url={urllib.parse.quote(target_meta_url)}"

        req = urllib.request.Request(proxy_url)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=3)
        self.assertEqual(ctx.exception.code, 403)
        self.assertIn("metadata services is blocked", str(ctx.exception.read()))

    def test_cors_header_removed_from_proxy(self):
        """Verify Access-Control-Allow-Origin: * is NOT returned in stream proxy responses."""
        # Use a safe dummy HTTP target
        target_url = "http://example.com/playlist.m3u8"
        proxy_url = f"http://127.0.0.1:{self.port}/playlist.m3u8?url={urllib.parse.quote(target_url)}"

        try:
            req = urllib.request.Request(proxy_url)
            with urllib.request.urlopen(req, timeout=3) as resp:
                self.assertIsNone(resp.headers.get("Access-Control-Allow-Origin"))
        except urllib.error.HTTPError as ex:
            # Even in error response, CORS must not be present
            self.assertIsNone(ex.headers.get("Access-Control-Allow-Origin"))

    def test_fbvw_protocol_rejects_file_uri(self):
        """Verify web scheme fbvw:// rejects file:/// input to prevent local probing."""
        malicious_uri = "fbvw://play?url=file%3A%2F%2F%2FC%3A%2FWindows%2FSystem32%2Fcalc.exe"
        with self.assertRaises(ValueError) as ctx:
            parse_fbvw_uri(malicious_uri)
        self.assertIn("chỉ chấp nhận liên kết web", str(ctx.exception))

    def test_fbvw_protocol_rejects_drive_path(self):
        """Verify web scheme fbvw:// rejects raw drive path C:\\... input."""
        malicious_uri = "fbvw://play?url=C%3A%5CUsers%5CVictim%5Cprivate.mp4"
        with self.assertRaises(ValueError) as ctx:
            parse_fbvw_uri(malicious_uri)
        self.assertIn("chỉ chấp nhận liên kết web", str(ctx.exception))

    def test_cli_args_still_permits_local_file_for_user(self):
        """Verify local file opening via CLI / Explorer drag-drop remains supported."""
        req = parse_launch_args(["C:\\Videos\\my_local_recording.mp4"])
        self.assertEqual(req.items, ("C:\\Videos\\my_local_recording.mp4",))

    def test_fbvw_protocol_accepts_valid_web_urls(self):
        """Verify valid HTTP/HTTPS streaming URLs are accepted cleanly."""
        valid_uri = "fbvw://play?url=https%3A%2F%2Fexample.com%2Fvideo%2F123"
        req = parse_fbvw_uri(valid_uri)
        self.assertEqual(req.items, ("https://example.com/video/123",))

    def test_fbvw_uri_drops_untrusted_cookie_and_strips_crlf(self):
        """Verify EXT-01/EXT-07/NEW-01: fbvw:// ignores cookie param and strips CR/LF/Tab from metadata."""
        uri = (
            "fbvw://play?url=https%3A%2F%2Fexample.com%2Fv"
            "&cookie=SID%3Dsecret%0A.youtube.com%09TRUE"
            "&title=Hello%0D%0AInjected%09Title"
            "&referer=javascript%3Aalert(1)"
        )
        req = parse_fbvw_uri(uri)
        self.assertEqual(req.cookie, "")
        self.assertNotIn("\r", req.title)
        self.assertNotIn("\n", req.title)
        self.assertNotIn("\t", req.title)
        self.assertEqual(req.referer, "")

    def test_extension_manifest_least_privilege_and_zero_cookie_transfer(self):
        """Verify EXT-01/EXT-04/NEW-01: extension requests no cookies/tabs/<all_urls> and never sends cookies."""
        import json
        from pathlib import Path

        ext_dir = Path(__file__).resolve().parent.parent / "extension"
        manifest = json.loads((ext_dir / "manifest.json").read_text(encoding="utf-8"))
        perms = set(manifest.get("permissions", []))
        self.assertNotIn("cookies", perms)
        self.assertNotIn("tabs", perms)
        self.assertNotIn("host_permissions", manifest)
        self.assertEqual(manifest["content_scripts"][0]["matches"], ["http://*/*", "https://*/*"])

        for js_name in ("background.js", "content.js", "popup.js"):
            src = (ext_dir / js_name).read_text(encoding="utf-8")
            self.assertNotIn("chrome.cookies", src, f"{js_name} must not access chrome.cookies")
            self.assertNotIn("&cookie=", src, f"{js_name} must not embed cookies in fbvw:// URIs")

    def test_windows_toast_prevents_powershell_command_injection(self):
        """Verify NEW-03 (CWE-78): backtick + $ subexpression in title/filename is NEVER interpolated into PS code."""
        import base64
        import sys
        from unittest.mock import patch
        from main.platform_utils import show_windows_toast

        if sys.platform != "win32":
            return

        malicious = 'video_`$(Start-Process calc.exe)_"test".mp4'
        with patch("subprocess.Popen") as mock_popen:
            ok = show_windows_toast("Download Done", malicious)
            self.assertTrue(ok)
            mock_popen.assert_called_once()
            args, kwargs = mock_popen.call_args
            cmd = args[0]
            enc_idx = cmd.index("-EncodedCommand") + 1
            decoded_ps = base64.b64decode(cmd[enc_idx]).decode("utf-16le")
            self.assertNotIn("calc.exe", decoded_ps)
            self.assertIn("$env:FBVW_TOAST_TITLE", decoded_ps)
            self.assertIn("$env:FBVW_TOAST_MSG", decoded_ps)
            self.assertEqual(kwargs["env"]["FBVW_TOAST_MSG"], malicious)

    def test_ipc_pipe_uses_json_bytes_not_pickle(self):
        """Verify NEW-02 (CWE-502): Named Pipe IPC uses JSON send_bytes/recv_bytes without hardcoded authkey."""
        import os
        import sys
        import threading
        import time
        from unittest.mock import patch
        from main.platform_utils import start_ipc_server, send_to_existing_instance, stop_ipc_server, _get_ipc_authkey

        if sys.platform != "win32":
            return

        authkey = _get_ipc_authkey()
        self.assertNotEqual(authkey, b"fbvw_ipc")
        self.assertGreaterEqual(len(authkey), 32)

        test_pipe = rf"\\.\pipe\fbvw_ipc_sec_test_{os.getpid()}_{int(time.time() * 1000)}"
        received = []
        evt = threading.Event()
        with patch("main.platform_utils._get_ipc_pipe_name", return_value=test_pipe):
            srv = start_ipc_server(lambda p: (received.append(p), evt.set()))
            self.assertIsNotNone(srv)
            try:
                sent = send_to_existing_instance({"action": "play", "items": ["https://www.youtube.com/watch?v=dQw4w9WgXcQ"], "privacy": True})
                self.assertTrue(sent)
                self.assertTrue(evt.wait(timeout=2.0))
                self.assertEqual(received[0]["action"], "play")
                self.assertTrue(received[0]["privacy"])
            finally:
                stop_ipc_server()
                time.sleep(0.05)


if __name__ == "__main__":
    unittest.main()
