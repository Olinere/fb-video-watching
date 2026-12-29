"""Unit tests for Universal CSR SPA Bundle REST API Discovery, SSR Hydration Hunter,
and Zero-404 / Rate-Limit Safety inside GenericWebExtractor (domain-agnostic)."""

import io
import json
import unittest
import urllib.error
from unittest.mock import patch

from main.extractors import get_extractor
from main.extractors.base import ResolverError
from main.extractors.generic_web import GenericWebExtractor
from main.url_resolver import is_potential_video_url, resolve_facebook_url


class _FakeHTTPResponse:
    def __init__(self, body: bytes, url: str = "https://example.com/", status: int = 200):
        self._buf = io.BytesIO(body)
        self._url = url
        self.status = status

    def geturl(self):
        return self._url

    def read(self, n: int = -1):
        return self._buf.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class TestUniversalSpaAndSsrExtractor(unittest.TestCase):
    def test_vietnamese_and_asian_streaming_paths_route_to_generic_web_extractor(self):
        urls = [
            "https://portal.example.com/xem/some-donghua/phan-4/tap-1",
            "https://portal.example.com/donghua/legend/tap-12",
            "https://portal.example.com/series/show-abc/season-2/episode-5",
            "https://portal.example.com/hoat-hinh/demo-1",
        ]
        for u in urls:
            self.assertTrue(is_potential_video_url(u), f"is_potential_video_url failed for {u}")
            self.assertIsInstance(get_extractor(u), GenericWebExtractor, f"wrong extractor for {u}")

    def test_csr_spa_bundle_exact_arity_two_hop_zero_404_resolution(self):
        """Verify 2-hop REST discovery (page HTML -> entry JS -> Hop1 watch -> Hop2 playback)
        hits exact endpoints on attempt #1 with ZERO speculative 404 requests."""
        page_url = "https://streamportal.example/xem/legend-hero/phan-4/tap-1"
        html_shell = (
            '<!doctype html><html><head><title>Portal</title>'
            '<script>var api = "https://api.streamportal.example/v1";</script>'
            '<script type="module" src="/assets/index-abc123.js"></script>'
            '</head><body><div id="root"></div></body></html>'
        ).encode("utf-8")

        js_bundle = (
            'const routes = ["GET /series/*", "GET /episodes/*", "GET /watch/*/*/*?fresh", '
            '"GET /episodes/*/playback?source"];'
            'async function load(e,n,s){return sr(`/watch/${encodeURIComponent(e)}/${n}/${s}`)}'
            'async function pb(e){return sr(`/episodes/${encodeURIComponent(e)}/playback`)}'
        ).encode("utf-8")

        hop1_json = json.dumps({
            "data": {
                "series": {"title": "Legend Hero"},
                "season": {"seasonNumber": 4},
                "episode": {
                    "id": "2784",
                    "episodeNumber": 1,
                    "title": "FULL",
                    "thumbnail": "https://media.streamportal.example/thumb.jpg",
                },
            }
        }).encode("utf-8")

        hop2_json = json.dumps({
            "data": {
                "type": "hls",
                "playbackUrl": "https://media.streamportal.example/videos/2471/master.m3u8?t=sig123",
            }
        }).encode("utf-8")

        requested_urls = []

        def fake_urlopen(req, context=None, timeout=None):
            u = req.full_url if hasattr(req, "full_url") else str(req)
            requested_urls.append(u)
            if u == page_url:
                return _FakeHTTPResponse(html_shell, url=page_url)
            if u == "https://streamportal.example/assets/index-abc123.js":
                return _FakeHTTPResponse(js_bundle, url=u)
            if u == "https://api.streamportal.example/v1/watch/legend-hero/4/1":
                return _FakeHTTPResponse(hop1_json, url=u)
            if u == "https://api.streamportal.example/v1/episodes/2784/playback":
                return _FakeHTTPResponse(hop2_json, url=u)
            raise urllib.error.HTTPError(u, 404, "Not Found", {}, io.BytesIO(b""))

        ext = GenericWebExtractor()
        with patch("urllib.request.urlopen", side_effect=fake_urlopen), \
             patch.object(ext, "_route_proxy_if_needed", side_effect=lambda s, r: f"proxied::{s}"):
            stream, title, thumb = ext.resolve_stream(page_url)

        self.assertEqual(stream, "proxied::https://media.streamportal.example/videos/2471/master.m3u8?t=sig123")
        self.assertEqual(title, "Legend Hero - Phần 4 - Tập 1")
        self.assertEqual(thumb, "https://media.streamportal.example/thumb.jpg")
        # Exact 4 requests total: HTML, JS bundle, Hop 1, Hop 2 -> ZERO 404 probes!
        self.assertEqual(requested_urls, [
            page_url,
            "https://streamportal.example/assets/index-abc123.js",
            "https://api.streamportal.example/v1/watch/legend-hero/4/1",
            "https://api.streamportal.example/v1/episodes/2784/playback",
        ])

    def test_csr_spa_stops_immediately_on_http_403_block_and_surfaces_reason(self):
        """HTTP 403/429 JSON block from API must abort immediately and raise clear ResolverError
        without falling through to yt-dlp 'Unsupported URL'."""
        page_url = "https://streamportal.example/xem/legend-hero/phan-4/tap-1"
        html_shell = (
            '<!doctype html><html><head>'
            '<script>var api = "https://api.streamportal.example/v1";</script>'
            '<script type="module" src="/assets/index-abc123.js"></script>'
            '</head><body><div id="root"></div></body></html>'
        ).encode("utf-8")
        js_bundle = b'const r = ["GET /watch/*/*/*", "GET /episodes/*/playback"];'
        blocked_body = json.dumps({"error": {"code": "BLOCKED", "message": "Tạm bị chặn 1 giờ."}}).encode("utf-8")

        call_count = {"api": 0}

        def fake_urlopen(req, context=None, timeout=None):
            u = req.full_url if hasattr(req, "full_url") else str(req)
            if u == page_url:
                return _FakeHTTPResponse(html_shell, url=page_url)
            if u.endswith(".js"):
                return _FakeHTTPResponse(js_bundle, url=u)
            call_count["api"] += 1
            raise urllib.error.HTTPError(u, 403, "Forbidden", {}, io.BytesIO(blocked_body))

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            with self.assertRaises(ResolverError) as ctx:
                resolve_facebook_url(page_url)

        self.assertEqual(call_count["api"], 1, "Must stop immediately after first 403 without retrying")
        self.assertIn("Tạm bị chặn 1 giờ", str(ctx.exception))

    def test_same_site_origin_blocks_ssrf_and_third_party_hosts(self):
        self.assertTrue(GenericWebExtractor._is_same_site_origin("https://api.example.com/v1", "example.com"))
        self.assertTrue(GenericWebExtractor._is_same_site_origin("https://api.site.com.vn/v1", "www.site.com.vn"))
        self.assertFalse(GenericWebExtractor._is_same_site_origin("https://evil.com/v1", "example.com"))
        self.assertFalse(GenericWebExtractor._is_same_site_origin("http://127.0.0.1:8080/v1", "example.com"))
        self.assertFalse(GenericWebExtractor._is_same_site_origin("http://169.254.169.254/latest", "example.com"))

    def test_ssr_hydration_next_data_and_next_f_and_inertia(self):
        ext = GenericWebExtractor()

        # 1. Next.js __NEXT_DATA__
        html_next = (
            '<html><body><script id="__NEXT_DATA__" type="application/json">'
            '{"props":{"pageProps":{"video":{"hlsUrl":"https://cdn.site.example/v1/master.m3u8?tok=1"}}}}'
            '</script></body></html>'
        )
        s1, _ = ext._extract_ssr_hydration_media(html_next, "https://site.example/watch/1")
        self.assertEqual(s1, "https://cdn.site.example/v1/master.m3u8?tok=1")

        # 2. Next.js App Router self.__next_f.push
        html_rsc = (
            r'<script>self.__next_f.push([1,"{\"playbackUrl\":\"https:\/\/cdn.rsc.example\/hls\/index.m3u8?k=2\"}"])</script>'
        )
        s2, _ = ext._extract_ssr_hydration_media(html_rsc, "https://rsc.example/watch/2")
        self.assertEqual(s2, "https://cdn.rsc.example/hls/index.m3u8?k=2")

        # 3. Inertia data-page
        html_inertia = (
            '<div id="app" data-page="{&quot;props&quot;:{&quot;stream_url&quot;:&quot;https://cdn.in.example/ep1.mp4&quot;}}"></div>'
        )
        s3, _ = ext._extract_ssr_hydration_media(html_inertia, "https://in.example/watch/3")
        self.assertEqual(s3, "https://cdn.in.example/ep1.mp4")

    def test_youtube_backed_spa_extracts_youtubeVideoId_and_surfaces_unavailable_error(self):
        """YouTube-backed SPA playback ({type: 'youtube', youtubeVideoId: '...'}) must extract
        the 11-char ID and surface YouTube copyright/unavailable errors clearly instead of 'Unsupported URL'."""
        pb_json = {"data": {"type": "youtube", "youtubeVideoId": "lZ6clxHie7s", "backup": True}}
        url, kind = GenericWebExtractor._extract_stream_from_json_obj(pb_json)
        self.assertEqual(kind, "youtube")
        self.assertEqual(url, "https://www.youtube.com/watch?v=lZ6clxHie7s")

        page_url = "https://streamportal.example/xem/show-x/phan-12/tap-1"
        html_shell = (
            '<!doctype html><html><head>'
            '<script>var api = "https://api.streamportal.example/v1";</script>'
            '<script type="module" src="/assets/index-x.js"></script>'
            '</head><body><div id="root"></div></body></html>'
        ).encode("utf-8")
        js_bundle = b'const r = ["GET /watch/*/*/*", "GET /episodes/*/playback"];'
        hop1_json = json.dumps({"data": {"episode": {"id": "3894", "episodeNumber": 1}, "series": {"title": "Show X"}}}).encode("utf-8")
        hop2_json = json.dumps(pb_json).encode("utf-8")

        def fake_urlopen(req, context=None, timeout=None):
            u = req.full_url if hasattr(req, "full_url") else str(req)
            if u == page_url:
                return _FakeHTTPResponse(html_shell, url=page_url)
            if u.endswith(".js"):
                return _FakeHTTPResponse(js_bundle, url=u)
            if "/watch/" in u:
                return _FakeHTTPResponse(hop1_json, url=u)
            if "/playback" in u:
                return _FakeHTTPResponse(hop2_json, url=u)
            raise urllib.error.HTTPError(u, 404, "Not Found", {}, io.BytesIO(b""))

        with patch("urllib.request.urlopen", side_effect=fake_urlopen), \
             patch("main.extractors.youtube.YouTubeExtractor.extract", side_effect=ResolverError("Video unavailable (copyright)")):
            with self.assertRaises(ResolverError) as ctx:
                resolve_facebook_url(page_url)

        self.assertIn("YouTube", str(ctx.exception))
        self.assertIn("copyright", str(ctx.exception))
        self.assertNotIn("Unsupported URL", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
