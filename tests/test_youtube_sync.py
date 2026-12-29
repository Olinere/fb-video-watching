"""
Comprehensive offline unit tests for Event-Driven 2-Way YouTube Watch Progress Sync.
Covers core behavior and all 11 edge cases from youtube_watch_sync_plan.md (v4).
100% mocked network, zero real HTTP requests, < 1s runtime.
"""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch, MagicMock
import urllib.error
import urllib.parse

from main.constants import DEFAULT_SETTINGS
from main.extractors.base import ResolvedVideo
from main.hotkeys import DEFAULT_HOTKEYS
from main.privacy_session import RuntimePersistencePolicy
import main.youtube_sync as ys
from main.youtube_sync import (
    YouTubeAuthContext,
    SyncDiagnosticResult,
    _InboundHistoryCache,
    _SyncSession,
    YouTubeWatchSyncManager,
    extract_youtube_video_id,
    extract_youtube_url_timestamp_ms,
    build_youtube_timestamp_url,
    load_youtube_auth_context,
    build_sapisidhash_header,
    test_sync_capabilities,
)


SAMPLE_VID = "dQw4w9WgXcQ"
SAMPLE_URL = f"https://www.youtube.com/watch?v={SAMPLE_VID}"


class _SyncExecutor:
    """Deterministic inline executor for unit tests (zero thread flakiness)."""

    def submit(self, fn, *args, **kwargs):
        fn(*args, **kwargs)
        fut = MagicMock()
        fut.done.return_value = True
        return fut


def _make_cookie_file(tmpdir: str, content: str, name: str = "cookies.txt") -> str:
    path = Path(tmpdir) / name
    path.write_text(content, encoding="utf-8")
    return str(path)


def _valid_netscape_cookies(future_ts: int = 4102444800) -> str:
    return (
        "\ufeff# Netscape HTTP Cookie File\n"
        "#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t0\tLOGIN_INFO\tAFmmF2swRQIhALoginToken\n"
        f"#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t{future_ts}\tSID\tSID_YT_VALUE\n"
        f".google.com\tTRUE\t/\tTRUE\t{future_ts}\tSAPISID\tGOOGLE_SAPISID_FALLBACK\n"
        f".youtube.com\tTRUE\t/\tTRUE\t{future_ts}\tSAPISID\tYT_SAPISID_PRIMARY\n"
        f".youtube.com\tTRUE\t/\tTRUE\t1000000\tEXPIRED_COOKIE\tSHOULD_SKIP\n"
    )


def _player_json(vid: str = SAMPLE_VID, length_sec: int = 600, logged_in: bool = True) -> bytes:
    payload = {
        "responseContext": {
            "serviceTrackingParams": [
                {
                    "service": "GFEEDBACK",
                    "params": [{"key": "logged_in", "value": "1" if logged_in else "0"}],
                }
            ]
        },
        "videoDetails": {"videoId": vid, "lengthSeconds": str(length_sec)},
        "playbackTracking": {
            "videostatsPlaybackUrl": {
                "baseUrl": f"https://www.youtube.com/api/stats/playback?docid={vid}&plid=PLID123&ei=EI123"
            },
            "videostatsWatchtimeUrl": {
                "baseUrl": f"https://www.youtube.com/api/stats/watchtime?docid={vid}&plid=PLID123&ei=EI123"
            },
        },
    }
    return json.dumps(payload).encode("utf-8")


def _history_json(items=None, paused: bool = False, logged_in: bool = True) -> bytes:
    renderers = []
    for item in (items or []):
        vid = item["vid"]
        vr = {
            "videoId": vid,
            "lengthText": {"simpleText": item.get("length_text", "10:00")},
            "navigationEndpoint": {"watchEndpoint": {"videoId": vid}},
            "thumbnailOverlays": [],
        }
        if "start_sec" in item:
            vr["navigationEndpoint"]["watchEndpoint"]["startTimeSeconds"] = item["start_sec"]
        if "percent" in item:
            vr["thumbnailOverlays"].append(
                {
                    "thumbnailOverlayResumePlaybackRenderer": {
                        "percentDurationWatched": item["percent"]
                    }
                }
            )
        renderers.append({"videoRenderer": vr})

    actions = []
    if paused:
        actions.append(
            {
                "buttonRenderer": {
                    "text": {"runs": [{"text": "Turn on watch history"}]},
                }
            }
        )

    payload = {
        "responseContext": {
            "serviceTrackingParams": [
                {
                    "service": "GFEEDBACK",
                    "params": [{"key": "logged_in", "value": "1" if logged_in else "0"}],
                }
            ]
        },
        "contents": {
            "twoColumnBrowseResultsRenderer": {
                "tabs": [
                    {
                        "tabRenderer": {
                            "content": {
                                "sectionListRenderer": {
                                    "contents": [
                                        {
                                            "itemSectionRenderer": {
                                                "contents": renderers,
                                            }
                                        }
                                    ]
                                }
                            }
                        }
                    }
                ],
                "secondaryContents": {
                    "browseFeedActionsRenderer": {
                        "contents": actions,
                    }
                },
            }
        },
    }
    return json.dumps(payload).encode("utf-8")


class TestYouTubeURLAndTimestampHelpers(unittest.TestCase):
    def test_extract_youtube_video_id_variants(self):
        cases = [
            (f"https://www.youtube.com/watch?v={SAMPLE_VID}&t=42s", SAMPLE_VID),
            (f"https://m.youtube.com/watch?v={SAMPLE_VID}", SAMPLE_VID),
            (f"https://music.youtube.com/watch?v={SAMPLE_VID}&list=PL123", SAMPLE_VID),
            (f"https://youtu.be/{SAMPLE_VID}?t=90", SAMPLE_VID),
            (f"https://www.youtube.com/shorts/{SAMPLE_VID}", SAMPLE_VID),
            (f"https://www.youtube.com/live/{SAMPLE_VID}?feature=share", SAMPLE_VID),
            (f"https://www.youtube.com/embed/{SAMPLE_VID}", SAMPLE_VID),
            ("https://www.facebook.com/watch/?v=12345678901", None),
            ("https://www.youtube.com/watch?v=short", None),
            ("", None),
        ]
        for url, expected in cases:
            with self.subTest(url=url):
                self.assertEqual(extract_youtube_video_id(url), expected)

    def test_extract_youtube_url_timestamp_ms_and_explicit_zero(self):
        self.assertEqual(extract_youtube_url_timestamp_ms(f"{SAMPLE_URL}&t=45"), 45000)
        self.assertEqual(extract_youtube_url_timestamp_ms(f"{SAMPLE_URL}&t=45s"), 45000)
        self.assertEqual(extract_youtube_url_timestamp_ms(f"{SAMPLE_URL}&t=1m30s"), 90000)
        self.assertEqual(extract_youtube_url_timestamp_ms(f"{SAMPLE_URL}&t=1h2m3s"), 3723000)
        self.assertEqual(extract_youtube_url_timestamp_ms(f"{SAMPLE_URL}&start=120"), 120000)
        self.assertEqual(extract_youtube_url_timestamp_ms(f"https://youtu.be/{SAMPLE_VID}?t=2m"), 120000)
        # Edge Case #8: explicit t=0 / t=0s returns 0, NOT None!
        self.assertEqual(extract_youtube_url_timestamp_ms(f"{SAMPLE_URL}&t=0"), 0)
        self.assertEqual(extract_youtube_url_timestamp_ms(f"{SAMPLE_URL}&t=0s"), 0)
        self.assertEqual(extract_youtube_url_timestamp_ms(f"{SAMPLE_URL}&start=0"), 0)
        # Missing param returns None
        self.assertIsNone(extract_youtube_url_timestamp_ms(SAMPLE_URL))
        self.assertIsNone(extract_youtube_url_timestamp_ms("https://example.com/watch?t=30"))

    def test_build_youtube_timestamp_url_deduplicates_t_param(self):
        out = build_youtube_timestamp_url(f"{SAMPLE_URL}&t=10s&list=PL99", 135900)
        self.assertIsNotNone(out)
        parsed = urllib.parse.urlparse(out)
        qs = urllib.parse.parse_qs(parsed.query)
        self.assertEqual(qs.get("v"), [SAMPLE_VID])
        self.assertEqual(qs.get("t"), ["135s"])
        self.assertEqual(qs.get("list"), ["PL99"])
        self.assertNotIn("start", qs)

        # Clamps negative position to 0s
        out_zero = build_youtube_timestamp_url(f"https://youtu.be/{SAMPLE_VID}", -5000)
        self.assertEqual(out_zero, f"https://www.youtube.com/watch?v={SAMPLE_VID}&t=0s")
        self.assertIsNone(build_youtube_timestamp_url("https://www.facebook.com/watch/?v=123", 10000))


class TestCookieParserAndAuth(unittest.TestCase):
    def test_edge_case_1_httponly_bom_session_cookie_domain_priority_readonly(self):
        with tempfile.TemporaryDirectory() as tmp:
            raw = _valid_netscape_cookies()
            cpath = _make_cookie_file(tmp, raw)
            stat_before = os.stat(cpath)
            bytes_before = Path(cpath).read_bytes()

            ctx = load_youtube_auth_context(cpath)
            self.assertIsNotNone(ctx)
            self.assertEqual(ctx.sapisid, "YT_SAPISID_PRIMARY")
            self.assertEqual(ctx.sapisid_source, "SAPISID")
            self.assertTrue(ctx.has_login_cookie)
            self.assertIn("LOGIN_INFO=AFmmF2swRQIhALoginToken", ctx.cookie_header)
            self.assertIn("SID=SID_YT_VALUE", ctx.cookie_header)
            self.assertNotIn("EXPIRED_COOKIE", ctx.cookie_header)

            # Strictly read-only: file content and mtime untouched
            stat_after = os.stat(cpath)
            self.assertEqual(Path(cpath).read_bytes(), bytes_before)
            self.assertEqual(stat_after.st_mtime_ns, stat_before.st_mtime_ns)

    def test_sapisid_fallback_to_3papisid(self):
        with tempfile.TemporaryDirectory() as tmp:
            content = (
                "#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t0\t__Secure-3PSID\tS3P\n"
                ".youtube.com\tTRUE\t/\tTRUE\t4102444800\t__Secure-3PAPISID\tALT_SAPI_3P\n"
            )
            cpath = _make_cookie_file(tmp, content)
            ctx = load_youtube_auth_context(cpath)
            self.assertIsNotNone(ctx)
            self.assertEqual(ctx.sapisid, "ALT_SAPI_3P")
            self.assertEqual(ctx.sapisid_source, "__Secure-3PAPISID")
            self.assertTrue(ctx.has_login_cookie)

    def test_build_sapisidhash_header_format(self):
        header = build_sapisidhash_header("MY_SAPI", "https://www.youtube.com", now_ts=1700000000)
        expected_digest = hashlib.sha1(b"1700000000 MY_SAPI https://www.youtube.com").hexdigest()
        self.assertEqual(header, f"SAPISIDHASH 1700000000_{expected_digest}")


class TestEventDrivenSyncAndEdgeCases(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cookie_path = _make_cookie_file(self.tmp.name, _valid_netscape_cookies())
        self.cfg = {
            ("playback", "youtube_watch_sync"): True,
            ("advanced", "cookie_file"): self.cookie_path,
        }
        self.policy = RuntimePersistencePolicy(False)
        self.executor = _SyncExecutor()
        self.mgr = YouTubeWatchSyncManager(
            settings_getter=lambda s, k, default=None: self.cfg.get((s, k), default),
            persistence_policy=self.policy,
            executor=self.executor,
            config_dir=Path(self.tmp.name),
        )

    def tearDown(self):
        self.tmp.cleanup()

    def test_default_off_and_config_constants(self):
        self.assertFalse(DEFAULT_SETTINGS["playback"]["youtube_watch_sync"])
        self.assertEqual(DEFAULT_HOTKEYS["copy_url_at_time"], "Ctrl+Shift+C")
        rv = ResolvedVideo(
            stream_url="https://example.com/a.mp4",
            title="t",
            duration=120.0,
            thumbnail=None,
            is_live=False,
        )
        self.assertIsNone(rv.remote_resume_ms)

    def test_zero_heartbeat_during_300s_continuous_playback(self):
        calls = []

        def fake_http(url, method="GET", headers=None, body=None, timeout=4.0):
            calls.append((method, url))
            return 200, _player_json()

        with patch.object(ys, "_http_request", side_effect=fake_http):
            self.mgr.start_video(SAMPLE_URL, duration_sec=600.0, is_live=False, initial_pos_sec=0.0)
            for i in range(1, 1201):  # 300 seconds at 250ms tick
                self.mgr.record_play_tick(i * 0.25, 600.0, 0.25)
            self.assertEqual(len(calls), 0, "MUST send 0 HTTP requests during continuous playback!")

    def test_skip_short_watch_short_vod_and_live(self):
        calls = []

        def fake_http(url, method="GET", headers=None, body=None, timeout=4.0):
            calls.append(url)
            return 200, _player_json()

        with patch.object(ys, "_http_request", side_effect=fake_http):
            # 1. Watch < 10s
            self.mgr.start_video(SAMPLE_URL, duration_sec=600.0, is_live=False)
            for i in range(1, 20):  # 4.75s
                self.mgr.record_play_tick(i * 0.25, 600.0, 0.25)
            self.mgr.sync_on_pause(5000, 600000)
            self.assertEqual(len(calls), 0)

            # 2. Short video (< 30s)
            self.mgr.start_video(SAMPLE_URL, duration_sec=20.0, is_live=False)
            for i in range(1, 60):
                self.mgr.record_play_tick(15.0, 20.0, 0.25)
            self.mgr.sync_on_pause(15000, 20000)
            self.assertEqual(len(calls), 0)

            # 3. Live stream
            self.mgr.start_video(SAMPLE_URL, duration_sec=None, is_live=True)
            for i in range(1, 60):
                self.mgr.record_play_tick(15.0, None, 0.25)
            self.mgr.sync_on_pause(15000, 0)
            self.assertEqual(len(calls), 0)

    def test_edge_case_2_rewind_before_pause_never_sends_st_gt_et(self):
        watchtime_urls = []

        def fake_http(url, method="GET", headers=None, body=None, timeout=4.0):
            if "youtubei/v1/player" in url:
                return 200, _player_json()
            if "/api/stats/watchtime" in url:
                watchtime_urls.append(url)
            return 204, b""

        with patch.object(ys, "_http_request", side_effect=fake_http):
            self.mgr.start_video(SAMPLE_URL, duration_sec=1200.0, is_live=False, initial_pos_sec=600.0)
            # Watch 15s from 600s -> 615s
            for i in range(60):
                self.mgr.record_play_tick(600.0 + i * 0.25, 1200.0, 0.25)
            # User rewinds backwards to 135s and immediately pauses!
            self.mgr.sync_on_pause(135000, 1200000)

        self.assertEqual(len(watchtime_urls), 1)
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(watchtime_urls[0]).query)
        st = float(qs["st"][0])
        et = float(qs["et"][0])
        cmt = float(qs["cmt"][0])
        self.assertGreaterEqual(st, 0.0)
        self.assertLessEqual(st, et, f"Rewind MUST keep st <= et, got st={st}, et={et}")
        self.assertGreaterEqual(et - st, 5.0, "Watchtime ping must include a positive watched span")
        self.assertEqual(qs.get("final"), ["1"], "Pause sync MUST send final=1 so YouTube commits resume bar")
        self.assertAlmostEqual(et, 135.0, delta=0.5)
        self.assertAlmostEqual(cmt, 135.0, delta=0.5)

    def test_edge_case_4_reconnect_same_video_preserves_session(self):
        self.mgr.start_video(SAMPLE_URL, duration_sec=600.0, is_live=False, initial_pos_sec=0.0)
        cpn_first = self.mgr._session.cpn
        for i in range(60):
            self.mgr.record_play_tick(i * 0.25, 600.0, 0.25)
        watched_before = self.mgr._session.watched_sec
        self.assertGreaterEqual(watched_before, 14.0)

        # Soft reconnect calls start_video again for the same video ID
        self.mgr.start_video(f"https://youtu.be/{SAMPLE_VID}", duration_sec=600.0, is_live=False, initial_pos_sec=15.0)
        self.assertEqual(self.mgr._session.cpn, cpn_first)
        self.assertGreaterEqual(self.mgr._session.watched_sec, watched_before)

    def test_duplicate_pause_delta_under_3s_skipped(self):
        watchtime_calls = []

        def fake_http(url, method="GET", headers=None, body=None, timeout=4.0):
            if "youtubei/v1/player" in url:
                return 200, _player_json()
            if "/api/stats/watchtime" in url:
                watchtime_calls.append(url)
            return 204, b""

        with patch.object(ys, "_http_request", side_effect=fake_http):
            self.mgr.start_video(SAMPLE_URL, duration_sec=600.0, is_live=False)
            for i in range(60):
                self.mgr.record_play_tick(i * 0.25, 600.0, 0.25)
            self.mgr.sync_on_pause(100000, 600000)
            self.mgr.sync_on_pause(101500, 600000)  # delta = 1.5s < 3s -> skipped!
            self.mgr.sync_on_pause(105000, 600000)  # delta = 5.0s >= 3s -> sent!

        self.assertEqual(len(watchtime_calls), 2)

    def test_edge_case_7_atomic_checkpoint_corrupt_recovery_and_drain(self):
        pending_path = Path(self.tmp.name) / "yt_pending_sync.json"
        # Simulate corrupted JSON from previous power loss
        pending_path.write_text("{corrupted_json...", encoding="utf-8")

        self.mgr.start_video(SAMPLE_URL, duration_sec=600.0, is_live=False)
        for i in range(60):
            self.mgr.record_play_tick(i * 0.25, 600.0, 0.25)

        # Crash checkpoint writes cleanly without network
        self.mgr.save_crash_checkpoint(120000, 600000)
        self.assertTrue(pending_path.is_file())
        data = json.loads(pending_path.read_text(encoding="utf-8"))
        items = data.get("items", data)
        self.assertIn(SAMPLE_VID, items)
        self.assertAlmostEqual(items[SAMPLE_VID]["pos_sec"], 120.0, delta=0.5)

        # Now drain on next startup
        sent = []

        def fake_http(url, method="GET", headers=None, body=None, timeout=4.0):
            if "youtubei/v1/player" in url:
                return 200, _player_json()
            if "/api/stats/watchtime" in url:
                sent.append(url)
            return 204, b""

        with patch.object(ys, "_http_request", side_effect=fake_http):
            self.mgr.clear_session()
            self.mgr.drain_pending_async(exclude_active=False)

        self.assertEqual(len(sent), 1)
        remaining_raw = json.loads(pending_path.read_text(encoding="utf-8")) if pending_path.is_file() else {}
        remaining = remaining_raw.get("items", remaining_raw)
        self.assertNotIn(SAMPLE_VID, remaining)

    def test_edge_case_3_privacy_toggle_mid_playback_purges_checkpoint(self):
        pending_path = Path(self.tmp.name) / "yt_pending_sync.json"
        self.mgr.start_video(SAMPLE_URL, duration_sec=600.0, is_live=False)
        for i in range(60):
            self.mgr.record_play_tick(i * 0.25, 600.0, 0.25)
        self.mgr.save_crash_checkpoint(90000, 600000)
        raw_before = json.loads(pending_path.read_text(encoding="utf-8"))
        self.assertIn(SAMPLE_VID, raw_before.get("items", raw_before))

        # User enables Privacy Mode mid-playback
        self.policy.enabled = True
        self.mgr.purge_active_session_and_checkpoint()

        self.assertIsNone(self.mgr._session)
        raw_after = json.loads(pending_path.read_text(encoding="utf-8")) if pending_path.is_file() else {}
        self.assertNotIn(SAMPLE_VID, raw_after.get("items", raw_after))

    def test_edge_case_5_natural_end_and_loop_restart(self):
        watchtime_urls = []

        def fake_http(url, method="GET", headers=None, body=None, timeout=4.0):
            if "youtubei/v1/player" in url:
                return 200, _player_json()
            if "/api/stats/watchtime" in url:
                watchtime_urls.append(url)
            return 204, b""

        with patch.object(ys, "_http_request", side_effect=fake_http):
            self.mgr.start_video(SAMPLE_URL, duration_sec=600.0, is_live=False)
            for i in range(60):
                self.mgr.record_play_tick(580.0 + i * 0.25, 600.0, 0.25)
            # Loop restart syncs completion and resets segment_start_sec to 0.0
            self.mgr.on_loop_restart(600000)
            self.assertIsNotNone(self.mgr._session)
            self.assertEqual(self.mgr._session.segment_start_sec, 0.0)

            # Natural end snaps to duration - 1 with final=1 and clears session
            self.mgr.finish_video(590000, 600000, natural_end=True)
            self.assertIsNone(self.mgr._session)

        self.assertEqual(len(watchtime_urls), 2)
        qs_final = urllib.parse.parse_qs(urllib.parse.urlparse(watchtime_urls[-1]).query)
        self.assertEqual(qs_final.get("final"), ["1"])
        self.assertAlmostEqual(float(qs_final["et"][0]), 599.0, delta=0.5)

    def test_edge_case_8_and_9_inbound_sync_and_cache_coherence(self):
        history_bytes = _history_json(
            items=[
                {"vid": SAMPLE_VID, "start_sec": 210, "length_text": "10:00"},
                {"vid": "abcdefghijk", "percent": 50, "length_text": "10:00"},  # 300s
                {"vid": "zzzzzzzzzzz", "start_sec": 595, "length_text": "10:00"},  # >= 95% -> ignore
                {"vid": "yyyyyyyyyyy", "start_sec": 3, "length_text": "10:00"},  # < 5s -> ignore
            ]
        )

        def fake_http(url, method="GET", headers=None, body=None, timeout=4.0):
            if "youtubei/v1/browse" in url:
                return 200, history_bytes
            if "youtubei/v1/player" in url:
                return 200, _player_json()
            return 204, b""

        with patch.object(ys, "_http_request", side_effect=fake_http):
            self.assertEqual(self.mgr.fetch_inbound_resume_ms(SAMPLE_URL, duration_sec=600.0), 210000)
            self.assertEqual(
                self.mgr.fetch_inbound_resume_ms("https://youtu.be/abcdefghijk", duration_sec=600.0),
                300000,
            )
            self.assertIsNone(
                self.mgr.fetch_inbound_resume_ms("https://youtu.be/zzzzzzzzzzz", duration_sec=600.0)
            )
            self.assertIsNone(
                self.mgr.fetch_inbound_resume_ms("https://youtu.be/yyyyyyyyyyy", duration_sec=600.0)
            )

            # Edge Case #9: Outbound sync updates inbound cache immediately (no stale 210s!)
            self.mgr.start_video(SAMPLE_URL, duration_sec=600.0, is_live=False, initial_pos_sec=210.0)
            for i in range(60):
                self.mgr.record_play_tick(210.0 + i * 0.25, 600.0, 0.25)
            self.mgr.sync_on_pause(420000, 600000)
            self.assertEqual(self.mgr.fetch_inbound_resume_ms(SAMPLE_URL, duration_sec=600.0), 420000)

    def test_fast_exit_non_blocking_under_50ms(self):
        release_evt = threading.Event()
        entered_evt = threading.Event()

        def slow_http(url, method="GET", headers=None, body=None, timeout=4.0):
            entered_evt.set()
            release_evt.wait(timeout=0.5)
            return 204, b""

        with patch.object(ys, "_http_request", side_effect=slow_http):
            self.mgr.start_video(SAMPLE_URL, duration_sec=600.0, is_live=False)
            for i in range(60):
                self.mgr.record_play_tick(i * 0.25, 600.0, 0.25)
            t0 = time.monotonic()
            self.mgr.flush_on_exit(180000, 600000)
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            self.assertLess(elapsed_ms, 50.0, f"flush_on_exit blocked for {elapsed_ms:.1f}ms")
            pending_path = Path(self.tmp.name) / "yt_pending_sync.json"
            self.assertTrue(pending_path.is_file())
            entered_evt.wait(timeout=0.3)
            release_evt.set()
            # wait_for_exit_flush cleanly joins the daemon flush thread before process exit
            self.mgr.wait_for_exit_flush(timeout=0.5)


class TestDiagnosticProbeAndMemorySafety(unittest.TestCase):
    def test_diagnostic_probe_never_hits_stats_endpoints_and_covers_all_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 1. Missing cookie
            r_no = test_sync_capabilities("")
            self.assertEqual(r_no.mode, "no_cookie")

            # 2. Invalid cookie file (no SAPISID)
            bad_path = _make_cookie_file(tmp, ".youtube.com\tTRUE\t/\tTRUE\t4102444800\tPREF\tfoo\n", "bad.txt")
            r_bad = test_sync_capabilities(bad_path)
            self.assertEqual(r_bad.mode, "auth_failed")

            good_path = _make_cookie_file(tmp, _valid_netscape_cookies(), "good.txt")

            # 3. Two-way OK + privacy warning
            seen_urls = []

            def http_two_way(url, method="GET", headers=None, body=None, timeout=4.0):
                seen_urls.append(url)
                if "youtubei/v1/player" in url:
                    return 200, _player_json()
                return 200, _history_json(items=[{"vid": SAMPLE_VID, "start_sec": 45}])

            with patch.object(ys, "_http_request", side_effect=http_two_way):
                r_2w = test_sync_capabilities(good_path, privacy_enabled=True)
            self.assertEqual(r_2w.mode, "two_way")
            self.assertTrue(r_2w.outbound_ok)
            self.assertTrue(r_2w.inbound_ok)
            self.assertEqual(r_2w.tracked_samples, 1)
            self.assertIn("riêng tư", r_2w.detail.lower())
            for u in seen_urls:
                self.assertNotIn("/api/stats/playback", u)
                self.assertNotIn("/api/stats/watchtime", u)

            # 4. History paused
            def http_paused(url, method="GET", headers=None, body=None, timeout=4.0):
                if "youtubei/v1/player" in url:
                    return 200, _player_json()
                return 200, _history_json(items=[], paused=True)

            with patch.object(ys, "_http_request", side_effect=http_paused):
                r_paused = test_sync_capabilities(good_path)
            self.assertEqual(r_paused.mode, "history_paused")
            self.assertTrue(r_paused.history_paused)

            # 5. One-way outbound only (inbound browse fails) + Brand Account hint
            def http_one_way(url, method="GET", headers=None, body=None, timeout=4.0):
                if "youtubei/v1/player" in url:
                    return 200, _player_json()
                raise urllib.error.URLError("browse timeout")

            with patch.object(ys, "_http_request", side_effect=http_one_way):
                r_1w = test_sync_capabilities(good_path)
            self.assertEqual(r_1w.mode, "one_way_outbound")
            self.assertTrue(r_1w.outbound_ok)
            self.assertFalse(r_1w.inbound_ok)
            self.assertIn("kênh", r_1w.detail.lower())

            # 6. Network error
            with patch.object(ys, "_http_request", side_effect=urllib.error.URLError("offline")):
                r_net = test_sync_capabilities(good_path)
            self.assertEqual(r_net.mode, "network_error")

            # 7. Non-JSON InnerTube response (HTML captcha/splash) MUST NOT raise UnboundLocalError
            with patch.object(ys, "_http_request", return_value=(200, b"<html>not json</html>")):
                r_html = test_sync_capabilities(good_path)
            self.assertEqual(r_html.mode, "auth_failed")

    def test_youtube_domain_sapisid_preferred_over_google_domain(self):
        with tempfile.TemporaryDirectory() as tmp:
            content = (
                ".google.com\tTRUE\t/\tTRUE\t4102444800\tSAPISID\tGOOGLE_STALE\n"
                ".youtube.com\tTRUE\t/\tTRUE\t4102444800\t__Secure-3PAPISID\tYT_3P_FRESH\n"
                "#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tYT_SID\n"
            )
            cpath = _make_cookie_file(tmp, content)
            ctx = load_youtube_auth_context(cpath)
            self.assertIsNotNone(ctx)
            self.assertEqual(ctx.sapisid, "YT_3P_FRESH")
            self.assertEqual(ctx.sapisid_source, "__Secure-3PAPISID")

    def test_untrusted_videostats_url_rejected_and_midflight_privacy_aborts(self):
        with tempfile.TemporaryDirectory() as tmp:
            cpath = _make_cookie_file(tmp, _valid_netscape_cookies())
            policy = RuntimePersistencePolicy(False)
            cfg = {
                ("playback", "youtube_watch_sync"): True,
                ("advanced", "cookie_file"): cpath,
            }
            mgr = YouTubeWatchSyncManager(
                settings_getter=lambda s, k, default=None: cfg.get((s, k), default),
                persistence_policy=policy,
                executor=_SyncExecutor(),
                config_dir=Path(tmp),
            )

            # 1. Untrusted baseUrl (non-youtube host / plain http) must be rejected
            evil_player = json.dumps(
                {
                    "playbackTracking": {
                        "videostatsPlaybackUrl": {"baseUrl": "https://evil.example.com/playback"},
                        "videostatsWatchtimeUrl": {"baseUrl": "http://www.youtube.com/watchtime"},
                    }
                }
            ).encode("utf-8")
            seen = []

            def fake_evil(url, method="GET", headers=None, body=None, timeout=4.0):
                seen.append(url)
                return 200, evil_player

            with patch.object(ys, "_http_request", side_effect=fake_evil):
                mgr.start_video(SAMPLE_URL, duration_sec=600.0, is_live=False)
                for i in range(60):
                    mgr.record_play_tick(i * 0.25, 600.0, 0.25)
                mgr.sync_on_pause(100000, 600000)
            self.assertTrue(all("evil.example.com" not in u and "/watchtime" not in u and "/playback" not in u for u in seen))
            self.assertLessEqual(len(seen), 2, "Should only touch player API and Tier-2 watch fallback")

            # 2. Privacy enabled mid-flight during player fetch must abort before stats pings
            seen_mid = []

            def fake_mid_privacy(url, method="GET", headers=None, body=None, timeout=4.0):
                seen_mid.append(url)
                if "youtubei/v1/player" in url:
                    policy.enabled = True
                    mgr.purge_active_session_and_checkpoint()
                    return 200, _player_json()
                return 204, b""

            with patch.object(ys, "_http_request", side_effect=fake_mid_privacy):
                policy.enabled = False
                mgr.start_video(SAMPLE_URL, duration_sec=600.0, is_live=False)
                for i in range(60):
                    mgr.record_play_tick(i * 0.25, 600.0, 0.25)
                mgr.sync_on_pause(120000, 600000)
            self.assertEqual(len(seen_mid), 1, "Must abort stats pings if Privacy Mode turns on mid-flight")

    def test_record_seek_while_paused_prevents_phantom_segment(self):
        with tempfile.TemporaryDirectory() as tmp:
            cpath = _make_cookie_file(tmp, _valid_netscape_cookies())
            cfg = {
                ("playback", "youtube_watch_sync"): True,
                ("advanced", "cookie_file"): cpath,
            }
            mgr = YouTubeWatchSyncManager(
                settings_getter=lambda s, k, default=None: cfg.get((s, k), default),
                persistence_policy=RuntimePersistencePolicy(False),
                executor=_SyncExecutor(),
                config_dir=Path(tmp),
            )
            mgr.start_video(SAMPLE_URL, duration_sec=1200.0, is_live=False, initial_pos_sec=600.0)
            mgr.record_seek(900.0)
            self.assertEqual(mgr._session.segment_start_sec, 900.0)
            self.assertEqual(mgr._session.last_pos_sec, 900.0)

    def test_mweb_primary_and_watch_page_fallback_when_player_unplayable(self):
        with tempfile.TemporaryDirectory() as tmp:
            cpath = _make_cookie_file(tmp, _valid_netscape_cookies())
            auth = load_youtube_auth_context(cpath)
            self.assertIsNotNone(auth)

            # 1. Verify Tier 1 uses MWEB client and X-Goog-AuthUser
            seen_requests = []

            def fake_mweb_ok(url, method="GET", headers=None, body=None, timeout=4.0):
                seen_requests.append((method, url, headers, body))
                return 200, _player_json(vid=SAMPLE_VID, length_sec=213)

            with patch.object(ys, "_http_request", side_effect=fake_mweb_ok):
                pb, wt, dur, authed = ys._fetch_player_tracking(SAMPLE_VID, auth, timeout=4.0)
            self.assertTrue(authed)
            self.assertEqual(dur, 213.0)
            self.assertIn("/api/stats/playback", pb)
            self.assertIn("/api/stats/watchtime", wt)
            self.assertEqual(len(seen_requests), 1)
            payload_sent = json.loads(seen_requests[0][3].decode("utf-8"))
            self.assertEqual(payload_sent["context"]["client"]["clientName"], "MWEB")
            self.assertEqual(seen_requests[0][2].get("X-Goog-AuthUser"), "0")

            # 2. Verify Tier-2 fallback to GET /watch when Tier 1 returns UNPLAYABLE without playbackTracking
            unplayable_json = json.dumps(
                {
                    "responseContext": {"mainAppWebResponseContext": {"loggedOut": False}},
                    "playabilityStatus": {"status": "UNPLAYABLE", "reason": "The page needs to be reloaded."},
                }
            ).encode("utf-8")
            watch_html = (
                '<html><script>var ytInitialPlayerResponse = {"videoDetails":{"lengthSeconds":"321"},'
                '"playbackTracking":{'
                '"videostatsPlaybackUrl":{"baseUrl":"https://s.youtube.com/api/stats/playback?docid=dQw4w9WgXcQ\\u0026plid=PL99"},'
                '"videostatsWatchtimeUrl":{"baseUrl":"https://s.youtube.com/api/stats/watchtime?docid=dQw4w9WgXcQ\\u0026plid=PL99"}'
                '},"loggedOut":false};</script></html>'
            ).encode("utf-8")

            def fake_tier2(url, method="GET", headers=None, body=None, timeout=4.0):
                if "youtubei/v1/player" in url:
                    return 200, unplayable_json
                if "/watch?v=" in url:
                    return 200, watch_html
                return 404, b""

            with patch.object(ys, "_http_request", side_effect=fake_tier2):
                pb2, wt2, dur2, authed2 = ys._fetch_player_tracking(SAMPLE_VID, auth, timeout=4.0)
            self.assertTrue(authed2)
            self.assertEqual(dur2, 321.0)
            self.assertEqual(pb2, "https://s.youtube.com/api/stats/playback?docid=dQw4w9WgXcQ&plid=PL99")
            self.assertEqual(wt2, "https://s.youtube.com/api/stats/watchtime?docid=dQw4w9WgXcQ&plid=PL99")

            # 3. Verify diagnostic returns one_way_inbound (not auth_failed) when history works but tracking fails
            def fake_inbound_only(url, method="GET", headers=None, body=None, timeout=4.0):
                if "youtubei/v1/browse" in url:
                    return 200, _history_json(items=[{"vid": SAMPLE_VID, "start_sec": 60}])
                return 200, unplayable_json

            with patch.object(ys, "_http_request", side_effect=fake_inbound_only):
                res = test_sync_capabilities(cpath)
            self.assertEqual(res.mode, "one_way_inbound")
            self.assertFalse(res.outbound_ok)
            self.assertTrue(res.inbound_ok)
            self.assertEqual(res.tracked_samples, 1)

            # 4. Verify watchtime ping preserves s.youtube.com plid/ei without injecting mismatched c=WEB
            sent_ping_urls = []

            def fake_ping(url, method="GET", headers=None, body=None, timeout=4.0):
                sent_ping_urls.append(url)
                return 204, b""

            with patch.object(ys, "_http_request", side_effect=fake_ping):
                ok = ys._send_watchtime_ping(
                    "https://s.youtube.com/api/stats/watchtime?docid=dQw4w9WgXcQ&plid=PL99&ei=EI99",
                    cpn="ABCDEFGHIJKLMNOP",
                    docid=SAMPLE_VID,
                    st=10.0,
                    et=50.0,
                    cmt=50.0,
                    length_sec=321.0,
                    state="paused",
                    final=False,
                    auth=auth,
                )
            self.assertTrue(ok)
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(sent_ping_urls[0]).query)
            self.assertEqual(qs.get("plid"), ["PL99"])
            self.assertEqual(qs.get("ei"), ["EI99"])
            self.assertNotIn("c", qs)

    def test_cookie_rotation_overlay_and_revoked_session_diagnostic(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 1. Cookie file with rotating PSIDTS token
            raw = (
                _valid_netscape_cookies()
                + "#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t4102444800\t__Secure-1PSIDTS\tOLD_TS_1\n"
            )
            cpath = _make_cookie_file(tmp, raw)
            bytes_before = Path(cpath).read_bytes()
            stat_before = os.stat(cpath)

            # Diagnostic detects rotated/revoked session and gives Incognito + robots.txt steps
            logged_out_hist = _history_json(items=[], paused=False, logged_in=False)
            logged_out_player = _player_json(vid=SAMPLE_VID, logged_in=False)

            def fake_revoked(url, method="GET", headers=None, body=None, timeout=4.0):
                if "youtubei/v1/browse" in url:
                    return 200, logged_out_hist
                return 200, logged_out_player

            with patch.object(ys, "_http_request", side_effect=fake_revoked):
                diag = test_sync_capabilities(cpath)
            self.assertEqual(diag.mode, "auth_failed")
            self.assertIn("xoay vòng", diag.summary.lower())
            self.assertIn("robots.txt", diag.detail)

            # 2. Runtime overlay captures Set-Cookie without touching cookies.txt
            policy = RuntimePersistencePolicy(False)
            cfg = {
                ("playback", "youtube_watch_sync"): True,
                ("advanced", "cookie_file"): cpath,
            }
            mgr = YouTubeWatchSyncManager(
                settings_getter=lambda s, k, default=None: cfg.get((s, k), default),
                persistence_policy=policy,
                executor=_SyncExecutor(),
                config_dir=Path(tmp),
            )
            self.assertTrue(hasattr(ys._CookieRotationOverlay, "__slots__"))
            auth1 = mgr._get_auth_context()
            self.assertIsNotNone(auth1)
            self.assertIn("__Secure-1PSIDTS=OLD_TS_1", auth1.cookie_header)

            mgr._on_response_set_cookies(
                auth1,
                [
                    "__Secure-1PSIDTS=NEW_ROTATED_TS_2; Path=/; Secure; HttpOnly",
                    "SIDCC=NEW_SIDCC_VAL; Path=/; Secure",
                    "IGNORED_COOKIE=BAD; Path=/",
                ],
            )
            overlay_file = Path(tmp) / "yt_cookie_overlay.json"
            self.assertTrue(overlay_file.is_file())

            auth2 = mgr._get_auth_context()
            self.assertIn("__Secure-1PSIDTS=NEW_ROTATED_TS_2", auth2.cookie_header)
            self.assertIn("SIDCC=NEW_SIDCC_VAL", auth2.cookie_header)
            self.assertNotIn("IGNORED_COOKIE", auth2.cookie_header)

            # Original cookies.txt MUST remain 100% untouched
            self.assertEqual(Path(cpath).read_bytes(), bytes_before)
            self.assertEqual(os.stat(cpath).st_mtime_ns, stat_before.st_mtime_ns)

            # 3. Privacy Mode mid-playback purges overlay from RAM and disk
            policy.enabled = True
            mgr.purge_active_session_and_checkpoint()
            self.assertFalse(overlay_file.exists())

            # 4. New cookies.txt export (different content/size) invalidates stale overlay
            policy.enabled = False
            auth3 = mgr._get_auth_context()
            mgr._on_response_set_cookies(auth3, ["__Secure-1PSIDTS=STALE_OVERLAY; Path=/"])
            self.assertTrue(overlay_file.is_file())
            Path(cpath).write_text(
                _valid_netscape_cookies()
                + "#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t4102444800\t__Secure-1PSIDTS\tFRESH_EXPORT_999\n",
                encoding="utf-8",
            )
            auth4 = mgr._get_auth_context()
            self.assertIn("__Secure-1PSIDTS=FRESH_EXPORT_999", auth4.cookie_header)
            self.assertNotIn("STALE_OVERLAY", auth4.cookie_header)

    def test_youtube_sync_html_guide_and_settings_help_button(self):
        import tkinter as tk
        from main.settings import SettingsManager
        from main.theme import ThemeManager
        from main.gui.settings_dialog import SettingsDialog

        guide_path = Path(__file__).resolve().parent.parent / "main" / "docs" / "youtube_sync_guide.html"
        self.assertTrue(guide_path.is_file(), "youtube_sync_guide.html must exist in main/docs/")
        html = guide_path.read_text(encoding="utf-8")
        self.assertIn("robots.txt", html)
        self.assertIn("Ctrl + Shift + C", html)
        self.assertIn("Privacy Mode", html)

        with tempfile.TemporaryDirectory() as tmp:
            root = tk.Tk()
            root.withdraw()
            try:
                sm = SettingsManager(config_dir=Path(tmp))
                tm = ThemeManager(root, initial_theme="dark")
                dlg = SettingsDialog(root, sm, tm)
                try:
                    # Help '?' button stays enabled even while sync checkbox defaults to OFF
                    self.assertFalse(dlg.youtube_sync_var.get())
                    self.assertEqual(str(dlg.btn_test_yt_sync["state"]), "disabled")
                    self.assertEqual(str(dlg.btn_yt_sync_help["state"]), "normal")

                    with patch("webbrowser.open") as mock_open:
                        dlg._open_youtube_sync_guide()
                    mock_open.assert_called_once()
                    opened_arg = mock_open.call_args[0][0]
                    self.assertIn("youtube_sync_guide.html", opened_arg)
                finally:
                    dlg.destroy()
            finally:
                root.destroy()

    def test_slots_memory_safety(self):
        for cls in (
            YouTubeAuthContext,
            SyncDiagnosticResult,
            _InboundHistoryCache,
            _SyncSession,
            YouTubeWatchSyncManager,
        ):
            with self.subTest(cls=cls.__name__):
                self.assertTrue(hasattr(cls, "__slots__"), f"{cls.__name__} MUST define __slots__")
                self.assertNotIn("__dict__", cls.__dict__, f"{cls.__name__} must not allocate __dict__")


class TestResolveTwoTupleContract(unittest.TestCase):
    def test_edge_case_6_resolve_stream_and_subtitles_keeps_2_tuple(self):
        from main.app import Application

        fake_resolved = ResolvedVideo(
            stream_url="https://example.com/stream.m3u8",
            title="YT Video",
            duration=600.0,
            thumbnail=None,
            is_live=False,
        )
        fake_sync = MagicMock()
        fake_sync.fetch_inbound_resume_ms.return_value = 123000

        with patch("main.app.resolve_facebook_url", return_value=fake_resolved):
            res = Application._resolve_stream_and_subtitles(
                url=SAMPLE_URL,
                cookie_file=None,
                max_height=1080,
                sub_cfg={"enabled": False},
                youtube_sync=fake_sync,
            )

        self.assertIsInstance(res, tuple)
        self.assertEqual(len(res), 2)
        resolved, sub_file = res
        self.assertIsNone(sub_file)
        self.assertEqual(resolved.remote_resume_ms, 123000)


if __name__ == "__main__":
    unittest.main()
