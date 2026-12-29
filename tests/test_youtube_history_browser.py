"""Unit tests for 'Xem YTB' YouTube Watch History Browser & 5-layer Shorts Exclusion."""

import os
import tempfile
import time
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from main.privacy_session import RuntimePersistencePolicy
from main.theme import ThemeManager
from main.youtube_history_dialog import YouTubeHistoryDialog, _format_progress_label
from main.youtube_sync import (
    YouTubeHistoryItem,
    YouTubeHistoryResult,
    YouTubeWatchSyncManager,
    parse_youtube_history_payload,
)


def _make_lockup(
    vid: str,
    title: str,
    channel: str,
    duration_text: str,
    start_percent: int | None = None,
    start_time_sec: int | None = None,
    content_type: str = "LOCKUP_CONTENT_TYPE_VIDEO",
    badge_style: str = "THUMBNAIL_OVERLAY_BADGE_STYLE_DEFAULT",
    url_path: str | None = None,
    use_reel_endpoint: bool = False,
):
    cmd = (
        {"reelWatchEndpoint": {"videoId": vid}}
        if use_reel_endpoint
        else {
            "commandMetadata": {
                "webCommandMetadata": {
                    "url": url_path or f"/watch?v={vid}",
                }
            },
            "watchEndpoint": {
                "videoId": vid,
                **({"startTimeSeconds": start_time_sec} if start_time_sec is not None else {}),
            },
        }
    )
    bot_overlay = {
        "badges": [
            {
                "thumbnailBadgeViewModel": {
                    "text": duration_text,
                    "badgeStyle": badge_style,
                }
            }
        ]
    }
    if start_percent is not None:
        bot_overlay["progressBar"] = {
            "thumbnailOverlayProgressBarViewModel": {"startPercent": start_percent}
        }
    return {
        "lockupViewModel": {
            "contentId": vid,
            "contentType": content_type,
            "metadata": {
                "lockupMetadataViewModel": {
                    "title": {"content": title},
                    "metadata": {
                        "contentMetadataViewModel": {
                            "metadataRows": [
                                {
                                    "metadataParts": [
                                        {"text": {"content": channel}},
                                        {"text": {"content": "10 N lượt xem"}},
                                    ]
                                }
                            ]
                        }
                    },
                }
            },
            "contentImage": {
                "thumbnailViewModel": {
                    "overlays": [{"thumbnailBottomOverlayViewModel": bot_overlay}]
                }
            },
            "rendererContext": {
                "commandContext": {
                    "onTap": {
                        "innertubeCommand": cmd,
                    }
                }
            },
        }
    }


def _make_legacy_video_renderer(
    vid: str,
    title: str,
    channel: str,
    length_text: str,
    start_time_sec: int | None = None,
    pct: int | None = None,
    short_style: bool = False,
):
    overlays = []
    if pct is not None:
        overlays.append(
            {"thumbnailOverlayResumePlaybackRenderer": {"percentDurationWatched": pct}}
        )
    if short_style:
        overlays.append(
            {
                "thumbnailOverlayTimeStatusRenderer": {
                    "style": "SHORTS",
                    "text": {"simpleText": "SHORTS"},
                }
            }
        )
    return {
        "videoRenderer": {
            "videoId": vid,
            "title": {"runs": [{"text": title}]},
            "ownerText": {"runs": [{"text": channel}]},
            "lengthText": {"simpleText": length_text},
            "navigationEndpoint": {
                "watchEndpoint": {
                    "videoId": vid,
                    **({"startTimeSeconds": start_time_sec} if start_time_sec is not None else {}),
                }
            },
            "thumbnailOverlays": overlays,
        }
    }


class TestYouTubeHistoryParserAndShortsFilter(unittest.TestCase):
    def test_parses_2026_lockup_and_legacy_while_excluding_all_5_shorts_layers(self):
        payload = {
            "responseContext": {"mainAppWebResponseContext": {"loggedOut": False}},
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
                                                    "header": {
                                                        "itemSectionHeaderRenderer": {
                                                            "title": {"runs": [{"text": "Hôm nay"}]}
                                                        }
                                                    },
                                                    "contents": [
                                                        # Layer 1: reelShelfRenderer (3 Shorts)
                                                        {
                                                            "reelShelfRenderer": {
                                                                "items": [
                                                                    {"shortsLockupViewModel": {"entityId": "s1"}},
                                                                    {"shortsLockupViewModel": {"entityId": "s2"}},
                                                                    {"shortsLockupViewModel": {"entityId": "s3"}},
                                                                ]
                                                            }
                                                        },
                                                        # Layer 2: standalone shortsLockupViewModel
                                                        {"shortsLockupViewModel": {"entityId": "s4"}},
                                                        # Layer 3: lockupViewModel with SHORT contentType
                                                        _make_lockup(
                                                            "short000001", "Short Type", "Ch", "0:45",
                                                            content_type="LOCKUP_CONTENT_TYPE_SHORT",
                                                        ),
                                                        # Layer 4a: reelWatchEndpoint
                                                        _make_lockup(
                                                            "short000002", "Reel EP", "Ch", "0:30",
                                                            use_reel_endpoint=True,
                                                        ),
                                                        # Layer 4b: /shorts/ URL path
                                                        _make_lockup(
                                                            "short000003", "Shorts URL", "Ch", "0:55",
                                                            url_path="/shorts/short000003",
                                                        ),
                                                        # Layer 5a: SHORTS badgeStyle
                                                        _make_lockup(
                                                            "short000004", "Shorts Badge", "Ch", "SHORTS",
                                                            badge_style="THUMBNAIL_OVERLAY_BADGE_STYLE_SHORTS",
                                                        ),
                                                        # Non-video playlist lockup (skip, not counted as short)
                                                        _make_lockup(
                                                            "pl000000001", "A Playlist", "Ch", "12",
                                                            content_type="LOCKUP_CONTENT_TYPE_PLAYLIST",
                                                        ),
                                                        # Valid VOD 1: exact startTimeSeconds
                                                        _make_lockup(
                                                            "vod00000001", "Tập 1 Dài", "Lão Quái", "2:12:46",
                                                            start_percent=30, start_time_sec=2434,
                                                        ),
                                                        # Valid VOD 2: YouTube startPercent=10 floor (NO startTimeSeconds -> must NOT jump to 10%)
                                                        _make_lockup(
                                                            "vod00000002", "Tập 2 Mới Mở", "Lão Quái", "1:00:00",
                                                            start_percent=10, start_time_sec=None,
                                                        ),
                                                        # Valid VOD 3: Completed (100%)
                                                        _make_lockup(
                                                            "vod00000003", "Tập 3 Đã Xong", "Lão Quái", "1:37",
                                                            start_percent=100, start_time_sec=None,
                                                        ),
                                                    ],
                                                }
                                            },
                                            {
                                                "itemSectionRenderer": {
                                                    "header": {
                                                        "itemSectionHeaderRenderer": {
                                                            "title": {"simpleText": "Hôm qua"}
                                                        }
                                                    },
                                                    "contents": [
                                                        # Layer 5b: Legacy Shorts renderer
                                                        _make_legacy_video_renderer(
                                                            "short000005", "Legacy Short", "Ch", "0:40",
                                                            short_style=True,
                                                        ),
                                                        # Valid legacy VOD with estimated percent (50% of 20:00 = 600s)
                                                        _make_legacy_video_renderer(
                                                            "vod00000004", "Legacy VOD", "Channel Old", "20:00",
                                                            start_time_sec=None, pct=50,
                                                        ),
                                                    ],
                                                }
                                            },
                                        ]
                                    }
                                }
                            }
                        }
                    ]
                }
            },
        }

        items, skipped_shorts, history_paused, logged_in = parse_youtube_history_payload(payload)
        self.assertTrue(logged_in)
        self.assertFalse(history_paused)
        # 3 (shelf) + 1 (standalone) + 4 (lockup shorts) + 1 (legacy short) = 9
        self.assertEqual(skipped_shorts, 9)
        self.assertEqual(len(items), 4)

        # Verify chronological order & fields
        it0, it1, it2, it3 = items
        self.assertEqual(it0.video_id, "vod00000001")
        self.assertEqual(it0.title, "Tập 1 Dài")
        self.assertEqual(it0.channel, "Lão Quái")
        self.assertEqual(it0.watched_group, "Hôm nay")
        self.assertEqual(it0.duration_sec, 7966.0)
        self.assertEqual(it0.resume_sec, 2434.0)
        self.assertTrue(it0.is_exact_resume)
        self.assertFalse(it0.is_completed)

        # Floor guard: startPercent=10 without startTimeSeconds => resume_sec is None!
        self.assertEqual(it1.video_id, "vod00000002")
        self.assertIsNone(it1.resume_sec)
        self.assertEqual(it1.percent_watched, 10)
        self.assertFalse(it1.is_completed)
        self.assertIn("Mới mở", _format_progress_label(it1))

        # Completed VOD still included (user wants ALL non-Shorts history videos)
        self.assertEqual(it2.video_id, "vod00000003")
        self.assertTrue(it2.is_completed)
        self.assertIn("Đã xem xong", _format_progress_label(it2))

        # Legacy VOD in "Hôm qua" group with 50% estimate
        self.assertEqual(it3.video_id, "vod00000004")
        self.assertEqual(it3.watched_group, "Hôm qua")
        self.assertEqual(it3.resume_sec, 600.0)
        self.assertFalse(it3.is_exact_resume)

    def test_manager_fetch_works_even_when_sync_opt_in_is_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            cookie_path = Path(tmp) / "cookies.txt"
            cookie_path.write_text(
                "# Netscape HTTP Cookie File\n"
                ".youtube.com\tTRUE\t/\tTRUE\t0\tSAPISID\tsapi_val\n"
                ".youtube.com\tTRUE\t/\tTRUE\t0\tLOGIN_INFO\tlogin_val\n",
                encoding="utf-8",
            )
            cfg = {
                ("playback", "youtube_watch_sync"): False,  # Outbound sync OFF!
                ("advanced", "cookie_file"): str(cookie_path),
            }
            mgr = YouTubeWatchSyncManager(
                settings_getter=lambda s, k, default=None: cfg.get((s, k), default),
                persistence_policy=RuntimePersistencePolicy(),
                executor=None,
                config_dir=tmp,
            )

            sample_result = YouTubeHistoryResult(
                status="ok",
                items=(
                    YouTubeHistoryItem(
                        video_id="vod00000001",
                        title="Video 1",
                        channel="Ch 1",
                        url="https://www.youtube.com/watch?v=vod00000001",
                        duration_sec=1200.0,
                        resume_sec=300.0,
                        percent_watched=25,
                        is_exact_resume=True,
                    ),
                ),
                skipped_shorts_count=5,
                summary="OK",
            )
            with patch("main.youtube_sync.fetch_youtube_watch_history", return_value=sample_result):
                res = mgr.fetch_watch_history_items()

            self.assertEqual(res.status, "ok")
            self.assertEqual(len(res.items), 1)
            self.assertEqual(res.skipped_shorts_count, 5)

    def test_manager_fetch_returns_no_cookie_when_unconfigured(self):
        with tempfile.TemporaryDirectory() as tmp:
            mgr = YouTubeWatchSyncManager(
                settings_getter=lambda s, k, default=None: "",
                persistence_policy=RuntimePersistencePolicy(),
                executor=None,
                config_dir=tmp,
            )
            res = mgr.fetch_watch_history_items()
            self.assertEqual(res.status, "no_cookie")

    def test_manager_fetch_blocked_when_privacy_mode_active(self):
        with tempfile.TemporaryDirectory() as tmp:
            mgr = YouTubeWatchSyncManager(
                settings_getter=lambda s, k, default=None: "C:/fake/cookies.txt",
                persistence_policy=RuntimePersistencePolicy(enabled=True),
                executor=None,
                config_dir=tmp,
            )
            res = mgr.fetch_watch_history_items()
            self.assertEqual(res.status, "privacy_blocked")

    def test_null_web_command_metadata_and_2026_icon_only_shorts_filtered_safely(self):
        payload = {
            "responseContext": {"mainAppWebResponseContext": {"loggedOut": False}},
            "contents": [
                # Explicit null webCommandMetadata must not crash with AttributeError
                {
                    "lockupViewModel": {
                        "contentId": "vod00000010",
                        "contentType": "LOCKUP_CONTENT_TYPE_VIDEO",
                        "metadata": {"lockupMetadataViewModel": {"title": {"content": "Safe Null Meta"}}},
                        "contentImage": {
                            "thumbnailViewModel": {
                                "overlays": [
                                    {
                                        "thumbnailOverlayBadgeViewModel": {
                                            "thumbnailBadges": [
                                                {"thumbnailBadgeViewModel": {"text": "12:34"}}
                                            ]
                                        }
                                    }
                                ]
                            }
                        },
                        "rendererContext": {
                            "commandContext": {
                                "onTap": {
                                    "innertubeCommand": {
                                        "commandMetadata": {"webCommandMetadata": None},
                                        "watchEndpoint": {"videoId": "vod00000010"},
                                    }
                                }
                            }
                        },
                    }
                },
                # Icon-only Shorts badge in thumbnailOverlayBadgeViewModel
                {
                    "lockupViewModel": {
                        "contentId": "short000099",
                        "contentType": "LOCKUP_CONTENT_TYPE_VIDEO",
                        "metadata": {"lockupMetadataViewModel": {"title": {"content": "Icon Short"}}},
                        "contentImage": {
                            "thumbnailViewModel": {
                                "overlays": [
                                    {
                                        "thumbnailOverlayBadgeViewModel": {
                                            "thumbnailBadges": [
                                                {
                                                    "thumbnailBadgeViewModel": {
                                                        "text": "",
                                                        "icon": {
                                                            "sources": [
                                                                {"clientResource": {"imageName": "YOUTUBE_SHORTS_BRAND_24"}}
                                                            ]
                                                        },
                                                    }
                                                }
                                            ]
                                        }
                                    }
                                ]
                            }
                        },
                    }
                },
                # WEB_PAGE_TYPE_SHORTS
                {
                    "lockupViewModel": {
                        "contentId": "short000098",
                        "contentType": "LOCKUP_CONTENT_TYPE_VIDEO",
                        "metadata": {"lockupMetadataViewModel": {"title": {"content": "PageType Short"}}},
                        "rendererContext": {
                            "commandContext": {
                                "onTap": {
                                    "innertubeCommand": {
                                        "commandMetadata": {
                                            "webCommandMetadata": {"webPageType": "WEB_PAGE_TYPE_SHORTS"}
                                        }
                                    }
                                }
                            }
                        },
                    }
                },
            ],
        }
        items, skipped_shorts, _, _ = parse_youtube_history_payload(payload)
        self.assertEqual(skipped_shorts, 2)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].video_id, "vod00000010")
        self.assertEqual(items[0].duration_sec, 754.0)


class TestYouTubeHistoryDialogUI(unittest.TestCase):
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

    def test_dialog_shows_all_non_shorts_items_supports_search_play_and_queue(self):
        played = []
        queued = []
        items = (
            YouTubeHistoryItem(
                video_id="vod00000001", title="Phim Tiên Hiệp Tập 1", channel="Kênh A",
                url="https://www.youtube.com/watch?v=vod00000001",
                duration_sec=3600.0, resume_sec=1200.0, percent_watched=33, is_exact_resume=True,
                watched_group="Hôm nay",
            ),
            YouTubeHistoryItem(
                video_id="vod00000002", title="Nhạc Chill Cuối Tuần", channel="Kênh B",
                url="https://www.youtube.com/watch?v=vod00000002",
                duration_sec=1800.0, resume_sec=None, percent_watched=100, is_completed=True,
                watched_group="Hôm qua",
            ),
        )

        dlg = YouTubeHistoryDialog(
            parent=self.root,
            theme_mgr=self.theme,
            fetch_history_fn=lambda: YouTubeHistoryResult(status="ok", items=items, skipped_shorts_count=12),
            on_play_item=lambda it, from_start: played.append((it.video_id, from_start)),
            on_add_to_queue=lambda sel: queued.extend(sel),
        )
        self.assertTrue(bool(dlg.top.bind("<Escape>")))
        self.assertTrue(self._pump_until(lambda: len(dlg.tree.get_children()) == 2))
        self.assertIn("12 Shorts", str(dlg.lbl_count.cget("text")))

        # Search filter works
        dlg.search_var.set("nhạc")
        self.root.update()
        self.assertEqual(len(dlg.tree.get_children()), 1)

        # Clear search -> both items back, add both to queue
        dlg.search_var.set("")
        self.root.update()
        self.assertEqual(len(dlg.tree.get_children()), 2)
        dlg.tree.selection_set("0", "1")
        dlg._on_add_selected_to_queue()
        self.assertEqual(len(queued), 2)
        self.assertTrue(dlg.top.winfo_exists(), "Add to queue should keep dialog open")

        # Play first item closes dialog and invokes callback
        dlg.tree.selection_set("0")
        dlg._on_play_selected(from_start=False)
        self.assertEqual(played, [("vod00000001", False)])
        self.assertFalse(dlg.top.winfo_exists())

    def test_dialog_shows_setup_buttons_when_no_cookie(self):
        opened_settings = {"called": False}
        dlg = YouTubeHistoryDialog(
            parent=self.root,
            theme_mgr=self.theme,
            fetch_history_fn=lambda: YouTubeHistoryResult(
                status="no_cookie",
                summary="Chưa chọn file cookies.txt",
                detail="Vui lòng chọn file cookies.txt.",
            ),
            on_play_item=lambda it, fs: None,
            on_open_settings=lambda: opened_settings.__setitem__("called", True),
        )
        self.assertTrue(self._pump_until(lambda: str(dlg.btn_refresh.cget("state")) == "normal"))
        self.assertEqual(dlg.btn_open_settings.winfo_manager(), "pack")
        self.assertEqual(dlg.btn_open_guide.winfo_manager(), "pack")
        dlg._on_open_settings_clicked()
        self.assertTrue(opened_settings["called"])
        self.assertFalse(dlg.top.winfo_exists())


class TestApplicationYouTubeHistoryIntegration(unittest.TestCase):
    def test_privacy_mode_blocks_opening_youtube_history(self):
        from main.app import Application

        app = Application.__new__(Application)
        app.persistence_policy = RuntimePersistencePolicy(enabled=True)
        app.gui = MagicMock()

        app.handle_open_youtube_history()
        app.gui.show_osd_message.assert_called_once()
        self.assertIn("Privacy", app.gui.show_osd_message.call_args[0][0])

    def test_play_from_youtube_history_url_routing(self):
        from main.app import Application

        app = Application.__new__(Application)
        app.gui = MagicMock()
        app.history = MagicMock()
        app.history.get_last_position.return_value = None
        app.handle_play_request = MagicMock()

        # 1. Exact resume -> passes &t=Xs directly (Polling State Machine)
        exact_item = YouTubeHistoryItem(
            video_id="vod00000001", title="Ep 1", channel="Ch",
            url="https://www.youtube.com/watch?v=vod00000001",
            duration_sec=3600.0, resume_sec=2434.0, is_exact_resume=True, is_completed=False,
        )
        app._on_play_from_youtube_history(exact_item, from_start=False)
        app.handle_play_request.assert_called_with(
            "https://www.youtube.com/watch?v=vod00000001&t=2434s",
            title="Ep 1",
        )

        # 2. Completed item -> forces &t=0s (starts from beginning)
        done_item = YouTubeHistoryItem(
            video_id="vod00000002", title="Ep 2", channel="Ch",
            url="https://www.youtube.com/watch?v=vod00000002",
            duration_sec=1200.0, resume_sec=1195.0, is_exact_resume=True, is_completed=True,
        )
        app._on_play_from_youtube_history(done_item, from_start=False)
        app.handle_play_request.assert_called_with(
            "https://www.youtube.com/watch?v=vod00000002&t=0s",
            title="Ep 2",
        )

        # 3. Non-exact estimate when local history already has an exact position -> uses base URL
        app.history.get_last_position.return_value = 95000
        est_item = YouTubeHistoryItem(
            video_id="vod00000003", title="Ep 3", channel="Ch",
            url="https://www.youtube.com/watch?v=vod00000003",
            duration_sec=1200.0, resume_sec=600.0, is_exact_resume=False, is_completed=False,
        )
        app._on_play_from_youtube_history(est_item, from_start=False)
        app.handle_play_request.assert_called_with(
            "https://www.youtube.com/watch?v=vod00000003",
            title="Ep 3",
        )


if __name__ == "__main__":
    unittest.main()
