"""Unit tests for Queue Playlist Expansion in BulkImportDialog, SmartTextParser, and YouTubeExtractor."""

import threading
import time
import tkinter as tk
import unittest
from unittest.mock import MagicMock, patch

from main.bulk_import_dialog import BulkImportDialog
from main.collection import CollectionEntry, ResolvedCollection
from main.extractors.youtube import YouTubeExtractor, _is_unavailable_playlist_entry
from main.text_parser import ParsedVideoItem, SmartTextParser
from main.theme import ThemeManager
from main.url_resolver import is_collection_url


class TestPlaylistParserAndResolver(unittest.TestCase):
    def test_canonical_key_distinguishes_two_youtube_playlists(self):
        raw = (
            "List A: https://www.youtube.com/playlist?list=PLbfxu8Z3Dvq8\n"
            "List B: https://www.youtube.com/playlist?list=PLother999999\n"
            "List A dup: https://www.youtube.com/playlist?list=PLbfxu8Z3Dvq8&si=track123\n"
        )
        items = SmartTextParser.parse_text(raw)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0].canonical_key, "yt:playlist:PLbfxu8Z3Dvq8")
        self.assertEqual(items[1].canonical_key, "yt:playlist:PLother999999")

    def test_pure_playlist_vs_watch_with_list(self):
        pl_url = "https://www.youtube.com/playlist?list=PLbfxu8Z3Dvq8"
        watch_pl_url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PLbfxu8Z3Dvq8"
        mix_url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=RDdQw4w9WgXcQ"
        plain_watch = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"

        self.assertTrue(SmartTextParser.is_pure_playlist_url(pl_url))
        self.assertFalse(SmartTextParser.is_pure_playlist_url(watch_pl_url))
        self.assertFalse(SmartTextParser.is_pure_playlist_url(plain_watch))

        # Main URL bar is_collection_url must NOT auto-expand single watch?v=...&list=...
        # OR youtu.be/<id>?list=... OR /shorts/<id>?list=... OR /live/<id>?list=...
        youtu_be_pl = "https://youtu.be/dQw4w9WgXcQ?list=PLbfxu8Z3Dvq8"
        youtu_be_mix = "https://youtu.be/dQw4w9WgXcQ?list=RDdQw4w9WgXcQ"
        shorts_pl = "https://www.youtube.com/shorts/dQw4w9WgXcQ?list=PLbfxu8Z3Dvq8"
        live_pl = "https://www.youtube.com/live/dQw4w9WgXcQ?list=PLbfxu8Z3Dvq8"

        self.assertTrue(is_collection_url(pl_url))
        self.assertFalse(is_collection_url(watch_pl_url))
        self.assertFalse(is_collection_url(mix_url))
        self.assertFalse(is_collection_url(plain_watch))
        self.assertFalse(is_collection_url(youtu_be_pl))
        self.assertFalse(is_collection_url(youtu_be_mix))
        self.assertFalse(is_collection_url(shorts_pl))
        self.assertFalse(is_collection_url(live_pl))

        self.assertFalse(SmartTextParser.is_pure_playlist_url(youtu_be_pl))
        self.assertFalse(SmartTextParser.is_pure_playlist_url(shorts_pl))
        self.assertFalse(SmartTextParser.is_pure_playlist_url(live_pl))

        # Helper extracts canonical playlist URL for PL... and ignores infinite Mix RD...
        self.assertEqual(
            SmartTextParser.extract_watch_playlist_url(watch_pl_url),
            "https://www.youtube.com/playlist?list=PLbfxu8Z3Dvq8",
        )
        self.assertEqual(
            SmartTextParser.extract_watch_playlist_url(youtu_be_pl),
            "https://www.youtube.com/playlist?list=PLbfxu8Z3Dvq8",
        )
        self.assertEqual(
            SmartTextParser.extract_watch_playlist_url(shorts_pl),
            "https://www.youtube.com/playlist?list=PLbfxu8Z3Dvq8",
        )
        self.assertIsNone(SmartTextParser.extract_watch_playlist_url(youtu_be_mix))
        self.assertIsNone(SmartTextParser.extract_watch_playlist_url(mix_url))
        self.assertIsNone(SmartTextParser.extract_watch_playlist_url(plain_watch))

    def test_unavailable_playlist_entry_filter(self):
        self.assertTrue(_is_unavailable_playlist_entry({"title": "[Deleted video]"}))
        self.assertTrue(_is_unavailable_playlist_entry({"title": "[Private video]"}))
        self.assertTrue(_is_unavailable_playlist_entry({"title": "Hidden", "availability": "private", "duration": None}))
        self.assertFalse(_is_unavailable_playlist_entry({"title": "Episode 1", "duration": 600}))

    def test_youtube_extract_collection_public_first_and_filters_deleted(self):
        extractor = YouTubeExtractor()
        calls = []

        class _FakeYDL:
            def __init__(self, opts):
                calls.append(dict(opts))

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def extract_info(self, url, download=False):
                return {
                    "title": "Demo Playlist",
                    "entries": [
                        {"id": "aaaaaaaaaaa", "title": "Tap 1", "duration": 120},
                        {"id": "bbbbbbbbbbb", "title": "[Deleted video]", "duration": None},
                        {"id": "ccccccccccc", "title": "[Private video]", "duration": None},
                        {"id": "ddddddddddd", "title": "Tap 2", "duration": 3665},
                    ],
                }

        with patch("yt_dlp.YoutubeDL", side_effect=_FakeYDL):
            col = extractor.extract_collection(
                "https://www.youtube.com/playlist?list=PLbfxu8Z3Dvq8",
                cookie_file="C:/fake/cookies.txt",
            )

        # Public-first succeeded on first attempt without cookiefile
        self.assertEqual(len(calls), 1)
        self.assertNotIn("cookiefile", calls[0])
        self.assertEqual(col.title, "Demo Playlist")
        self.assertEqual(len(col.entries), 2)
        self.assertEqual(col.entries[0].source_url, "https://www.youtube.com/watch?v=aaaaaaaaaaa")
        self.assertEqual(col.entries[0].duration_ms, 120000)
        self.assertEqual(col.entries[1].title, "Tap 2")
        self.assertEqual(col.entries[1].duration_ms, 3665000)

    def test_youtube_extract_collection_falls_back_to_cookie_when_public_fails(self):
        extractor = YouTubeExtractor()
        attempt = {"n": 0}

        class _FakeYDL:
            def __init__(self, opts):
                self.opts = opts

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def extract_info(self, url, download=False):
                attempt["n"] += 1
                if attempt["n"] == 1:
                    raise RuntimeError("This playlist is private")
                return {
                    "title": "Private Playlist",
                    "entries": [{"id": "eeeeeeeeeee", "title": "Secret Ep 1", "duration": 90}],
                }

        with patch("yt_dlp.YoutubeDL", side_effect=_FakeYDL), \
             patch("main.extractors.youtube.isolated_cookie_file") as mock_iso:
            mock_iso.return_value.__enter__.return_value = "C:/tmp/safe_cookie.txt"
            mock_iso.return_value.__exit__.return_value = False
            col = extractor.extract_collection(
                "https://www.youtube.com/playlist?list=PLprivate123",
                cookie_file="C:/fake/cookies.txt",
            )

        self.assertEqual(attempt["n"], 2)
        self.assertEqual(len(col.entries), 1)
        self.assertEqual(col.entries[0].title, "Secret Ep 1")

    def test_youtube_single_extract_sets_noplaylist_true(self):
        extractor = YouTubeExtractor()
        captured_opts = []

        class _FakeYDL:
            def __init__(self, opts):
                captured_opts.append(dict(opts))

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def extract_info(self, url, download=False):
                return {
                    "id": "dQw4w9WgXcQ",
                    "title": "Single Episode",
                    "duration": 212,
                    "formats": [
                        {
                            "format_id": "18",
                            "url": "https://cdn.example/video.mp4",
                            "vcodec": "avc1",
                            "acodec": "mp4a",
                            "height": 360,
                            "ext": "mp4",
                        }
                    ],
                }

        with patch("yt_dlp.YoutubeDL", side_effect=_FakeYDL):
            res = extractor.extract("https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PLbfxu8Z3Dvq8")

        self.assertTrue(captured_opts[0].get("noplaylist"))
        self.assertEqual(res.title, "Single Episode")


class TestBulkImportDialogPlaylistExpansion(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self.theme = ThemeManager(self.root)

    def tearDown(self):
        try:
            self.root.destroy()
        except Exception:
            pass

    def _pump_until(self, predicate, timeout_sec: float = 2.0):
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            self.root.update()
            if predicate():
                return True
            time.sleep(0.01)
        return predicate()

    def test_playlist_url_expands_into_all_video_urls_and_imports(self):
        imported = []

        def fake_resolve(url: str) -> ResolvedCollection:
            return ResolvedCollection(
                source_url=url,
                title="My Series",
                entries=(
                    CollectionEntry("https://www.youtube.com/watch?v=vid00000001", "vid00000001", "Tập 1", None, 600000, "youtube"),
                    CollectionEntry("https://www.youtube.com/watch?v=vid00000002", "vid00000002", "Tập 2", None, 720000, "youtube"),
                    CollectionEntry("https://www.youtube.com/watch?v=vid00000003", "vid00000003", "Tập 3", None, 840000, "youtube"),
                ),
            )

        dlg = BulkImportDialog(
            parent=self.root,
            theme_mgr=self.theme,
            on_import_to_queue=lambda items: imported.extend(items),
            initial_text="https://www.youtube.com/playlist?list=PLbfxu8Z3Dvq8",
            resolve_collection_fn=fake_resolve,
        )

        ok = self._pump_until(lambda: len(dlg.parsed_items) == 3)
        self.assertTrue(ok, "Playlist entries did not populate in time")
        self.assertEqual([it.url for it in dlg.parsed_items], [
            "https://www.youtube.com/watch?v=vid00000001",
            "https://www.youtube.com/watch?v=vid00000002",
            "https://www.youtube.com/watch?v=vid00000003",
        ])
        self.assertEqual(dlg.parsed_items[0].description, "Tập 1")
        self.assertEqual(dlg.parsed_items[0].duration_ms, 600000)

        # Select only item #2 and import selected
        dlg.tree.selection_set("1")
        dlg._update_selection_buttons()
        dlg._import_selected_to_queue()
        self.assertEqual(len(imported), 1)
        self.assertEqual(imported[0].url, "https://www.youtube.com/watch?v=vid00000002")
        self.assertFalse(dlg.top.winfo_exists())

    def test_mixed_text_and_playlist_preserves_order_and_deduplicates(self):
        def fake_resolve(url: str) -> ResolvedCollection:
            return ResolvedCollection(
                source_url=url,
                title="PL",
                entries=(
                    CollectionEntry("https://www.youtube.com/watch?v=vid00000001", "vid00000001", "Dup Ep 1", None, 100000, "youtube"),
                    CollectionEntry("https://www.youtube.com/watch?v=vid00000002", "vid00000002", "Ep 2", None, 200000, "youtube"),
                ),
            )

        raw = (
            "Mở đầu: https://youtu.be/vid00000001\n"
            "Danh sách: https://www.youtube.com/playlist?list=PLbfxu8Z3Dvq8\n"
            "Kết thúc: https://youtu.be/vid00000009\n"
        )
        dlg = BulkImportDialog(
            parent=self.root,
            theme_mgr=self.theme,
            on_import_to_queue=lambda items: None,
            initial_text=raw,
            resolve_collection_fn=fake_resolve,
        )
        ok = self._pump_until(lambda: len(dlg.parsed_items) == 3)
        self.assertTrue(ok)
        self.assertEqual([it.canonical_key for it in dlg.parsed_items], [
            "yt:vid00000001",
            "yt:vid00000002",
            "yt:vid00000009",
        ])
        dlg._on_close()

    def test_single_watch_with_list_in_bulk_dialog_expands_automatically(self):
        called_urls = []

        def fake_resolve(url: str) -> ResolvedCollection:
            called_urls.append(url)
            return ResolvedCollection(
                source_url=url,
                title="PL",
                entries=(
                    CollectionEntry("https://www.youtube.com/watch?v=vidA0000001", "vidA0000001", "Ep A", None, 120000, "youtube"),
                    CollectionEntry("https://www.youtube.com/watch?v=vidB0000002", "vidB0000002", "Ep B", None, 180000, "youtube"),
                ),
            )

        dlg = BulkImportDialog(
            parent=self.root,
            theme_mgr=self.theme,
            on_import_to_queue=lambda items: None,
            initial_text="https://www.youtube.com/watch?v=vidA0000001&list=PLbfxu8Z3Dvq8",
            resolve_collection_fn=fake_resolve,
        )
        ok = self._pump_until(lambda: len(dlg.parsed_items) == 2)
        self.assertTrue(ok)
        self.assertEqual(called_urls, ["https://www.youtube.com/playlist?list=PLbfxu8Z3Dvq8"])
        dlg._on_close()

    def test_cancel_and_close_mid_playlist_fetch_is_safe(self):
        gate = threading.Event()

        def slow_resolve(url: str) -> ResolvedCollection:
            gate.wait(timeout=2.0)
            return ResolvedCollection(
                source_url=url,
                title="Slow",
                entries=(
                    CollectionEntry("https://www.youtube.com/watch?v=late0000001", "late0000001", "Late", None, 10000, "youtube"),
                ),
            )

        dlg = BulkImportDialog(
            parent=self.root,
            theme_mgr=self.theme,
            on_import_to_queue=lambda items: None,
            initial_text="https://www.youtube.com/playlist?list=PLslow123",
            resolve_collection_fn=slow_resolve,
        )
        self.root.update()
        dlg._on_close()
        gate.set()
        time.sleep(0.05)
        self.root.update()
        self.assertFalse(dlg.top.winfo_exists())
        self.assertEqual(dlg.parsed_items, [])


if __name__ == "__main__":
    unittest.main()
