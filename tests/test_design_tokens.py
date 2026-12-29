"""
Unit tests for design_tokens, ThemeManager dual-axis mode x style,
sv-ttk baseline snapshot/restore, GlassStyleRenderer <-> ClassicStyleRenderer
lossless switching, and zero-leak cleanup.
"""

import tempfile
import unittest
from pathlib import Path
import tkinter as tk

from main.constants import DEFAULT_SETTINGS
from main.design_tokens import (
    CLASSIC_PALETTES,
    DEFAULT_STYLE_ID,
    FLUENT_ICON_GLYPHS,
    THEME_STYLES,
    contrast_text_color,
    get_available_styles,
    get_style_spec,
    is_light_palette,
)
from main.settings import SettingsManager
from main.theme import ThemeManager
from main.gui.glass_widgets import get_shape_cache_for
from main.gui.main_window import MainWindow
from main.gui.style_renderer import (
    ClassicStyleRenderer,
    GlassStyleRenderer,
    create_style_renderer,
)


REQUIRED_LEGACY_PALETTE_KEYS = {
    "bg",
    "fg",
    "surface",
    "surface_variant",
    "accent",
    "accent_hover",
    "border",
    "disabled",
    "video_surface",
    "entry_bg",
    "entry_fg",
}


class TestDesignTokens(unittest.TestCase):
    """Pure Python token integrity & WCAG contrast tests."""

    def test_styles_registry_contains_classic_and_glass(self):
        self.assertIn("classic", THEME_STYLES)
        self.assertIn("glass", THEME_STYLES)
        ids = [sid for sid, _ in get_available_styles()]
        self.assertEqual(ids[0], "classic")
        self.assertIn("glass", ids)
        # Ensure no vendor brand names leak into style IDs or labels
        for sid, label in get_available_styles():
            self.assertNotIn("apple", sid.lower())
            self.assertNotIn("apple", label.lower())

    def test_all_styles_preserve_legacy_palette_keys(self):
        for sid, spec in THEME_STYLES.items():
            for mode in ("light", "dark"):
                self.assertIn(mode, spec.palettes, f"{sid} missing {mode}")
                missing = REQUIRED_LEGACY_PALETTE_KEYS - set(spec.palettes[mode].keys())
                self.assertFalse(missing, f"{sid}/{mode} missing keys: {missing}")

    def test_classic_palette_matches_legacy_exact_hexes(self):
        self.assertEqual(CLASSIC_PALETTES["light"]["surface"], "#ffffff")
        self.assertEqual(CLASSIC_PALETTES["light"]["fg"], "#1a1a1a")
        self.assertEqual(CLASSIC_PALETTES["dark"]["surface"], "#2c2c2c")
        self.assertEqual(CLASSIC_PALETTES["dark"]["fg"], "#f0f0f0")
        self.assertEqual(CLASSIC_PALETTES["dark"]["pip_bg"], "#1a1a1a")

    def test_contrast_text_color_wcag(self):
        self.assertEqual(contrast_text_color("#ffffff"), "#000000")
        self.assertEqual(contrast_text_color("#4cc2ff"), "#000000")
        self.assertEqual(contrast_text_color("#0e1015"), "#ffffff")
        self.assertEqual(contrast_text_color("#0071e3"), "#ffffff")
        self.assertTrue(is_light_palette(CLASSIC_PALETTES["light"]))
        self.assertFalse(is_light_palette(CLASSIC_PALETTES["dark"]))

    def test_get_style_spec_fallback(self):
        self.assertEqual(get_style_spec("nonexistent").id, DEFAULT_STYLE_ID)
        self.assertEqual(get_style_spec("GLASS").id, "glass")

    def test_default_settings_includes_theme_style(self):
        self.assertEqual(DEFAULT_SETTINGS["ui"]["theme_style"], "classic")
        with tempfile.TemporaryDirectory() as tmpdir:
            mgr = SettingsManager(config_dir=Path(tmpdir))
            self.assertEqual(mgr.get("ui", "theme_style"), "classic")


class TestThemeStyleSwitchingAndMemoryHygiene(unittest.TestCase):
    """Live Tk tests for ThemeManager, StyleRenderer, and zero-leak cleanup."""

    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self._tmpdir = tempfile.TemporaryDirectory()
        self.settings = SettingsManager(config_dir=Path(self._tmpdir.name))
        self.theme = ThemeManager(self.root, initial_theme="dark", initial_style="classic")
        self.gui = MainWindow(
            root=self.root,
            settings_mgr=self.settings,
            theme_mgr=self.theme,
            on_play_request=lambda u: None,
            on_pause_toggle=lambda: None,
            on_seek_request=lambda p: None,
            on_seek_relative=lambda s: None,
            on_volume_change=lambda v: None,
            on_mute_toggle=lambda: None,
            on_rate_change=lambda s: None,
        )

    def tearDown(self):
        try:
            self.gui.destroy()
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass
        self._tmpdir.cleanup()

    def test_theme_manager_classic_glass_classic_roundtrip(self):
        self.assertEqual(self.theme.get_style(), "classic")
        self.assertEqual(self.theme.get_color("surface"), "#2c2c2c")

        # Switch to glass
        self.theme.apply_theme("dark", style="glass")
        self.assertEqual(self.theme.get_style(), "glass")
        self.assertEqual(self.theme.get_color("surface"), "#17191e")
        self.assertEqual(self.theme.PALETTES["dark"]["surface"], "#17191e")
        # Class-level PALETTES stays untouched for static backward compatibility
        self.assertEqual(ThemeManager.PALETTES["dark"]["surface"], "#2c2c2c")

        # Switch back to classic
        self.theme.apply_theme("dark", style="classic")
        self.assertEqual(self.theme.get_style(), "classic")
        self.assertEqual(self.theme.get_color("surface"), "#2c2c2c")

    def test_glass_shell_transforms_syncs_and_restores_without_leaks(self):
        baseline_top_children = len(self.gui.top_wrapper.winfo_children())
        baseline_bot_children = len(self.gui.bottom_wrapper.winfo_children())
        self.assertEqual(self.gui.menu_bar.winfo_manager(), "pack")
        self.assertEqual(self.gui.url_bar.winfo_manager(), "pack")
        self.assertEqual(self.gui.bottom_inner.winfo_manager(), "pack")

        # Stress test 10 full classic -> glass (dark & light) -> classic cycles
        for _ in range(10):
            self.theme.apply_theme("dark", style="glass")
            self.gui.apply_theme()
            self.assertIsInstance(self.gui._style_renderer, GlassStyleRenderer)
            shell = self.gui._style_renderer.shell
            self.assertIsNotNone(shell)
            self.assertTrue(shell.is_mounted)
            # Classic chrome hidden; Glass header & dock mounted
            self.assertEqual(self.gui.menu_bar.winfo_manager(), "")
            self.assertEqual(self.gui.url_bar.winfo_manager(), "")
            self.assertEqual(self.gui.bottom_inner.winfo_manager(), "")
            self.assertEqual(shell.header_bar.winfo_manager(), "pack")
            self.assertEqual(shell.media_dock.winfo_manager(), "pack")

            # Live Dark -> Light re-tokening inside Glass
            self.theme.apply_theme("light", style="glass")
            self.gui.apply_theme()
            self.assertEqual(shell.header_bar.cget("bg"), self.theme.get_color("bg"))

            # Two-way URL sync via shared url_var & state sync hooks
            self.gui.url_entry.delete(0, tk.END)
            self.gui.url_entry.insert(0, "https://example.com/video")
            self.assertEqual(shell._omnibar_entry.get(), "https://example.com/video")
            self.gui.set_play_pause_button_state(True)
            self.assertEqual(shell._btn_play_pause._text, "⏸")
            self.gui.update_playback_time(30000, 120000)
            self.assertEqual(shell._lbl_cur_time.cget("text"), "00:30")
            self.assertEqual(shell._lbl_dur_time.cget("text"), "02:00")
            self.gui.set_mute_button_state(True)
            self.assertEqual(shell._btn_mute._text, "🔇")
            self.gui.set_loop_state(True)
            self.assertTrue(shell._btn_loop._active)
            # Devlog pill appears when developer mode is unlocked and syncs active state
            shell.sync_dev_mode(True)
            self.assertEqual(shell._btn_devlog.winfo_manager(), "pack")
            shell.sync_devlog_state(True)
            self.assertTrue(shell._btn_devlog._active)
            shell.sync_fullscreen_state(True)
            self.assertTrue(shell._btn_fs._active)

            # 2-Column Unified Glass Menu Popover stays 100% withdrawn in silent tests
            shell._open_unified_menu()
            self.assertIsNotNone(shell._active_popover)
            self.assertEqual(str(shell._active_popover.top.state()), "withdrawn")
            self.assertEqual(len(shell._active_popover._left_pane.winfo_children()), 5)
            self.assertGreater(len(shell._active_popover._right_pane.winfo_children()), 0)
            # Tooltips must be suppressed while popover is open (never overlap menu text)
            self.assertTrue(all(tip.suppress_when() for tip in shell._tooltips if tip.suppress_when))
            # Right action capsule must have ample width for all 6 icons (no cut-off)
            self.assertGreaterEqual(int(shell._right_capsule.cget("width")), 236)
            shell._close_popover()
            self.assertIsNone(shell._active_popover)

            # Switch back to classic -> GlassShell destroyed cleanly, shape cache cleared
            self.theme.apply_theme("dark", style="classic")
            self.gui.apply_theme()
            self.assertIsInstance(self.gui._style_renderer, ClassicStyleRenderer)
            self.assertFalse(self.gui._is_glass_active())
            self.assertEqual(self.gui.menu_bar.winfo_manager(), "pack")
            self.assertEqual(self.gui.url_bar.winfo_manager(), "pack")
            self.assertEqual(self.gui.bottom_inner.winfo_manager(), "pack")
            cache = get_shape_cache_for(self.root)
            self.assertEqual(len(cache), 0)

        # Verify zero child widget leak after 10 full mount/destroy cycles
        self.assertEqual(len(self.gui.top_wrapper.winfo_children()), baseline_top_children)
        self.assertEqual(len(self.gui.bottom_wrapper.winfo_children()), baseline_bot_children)

    def test_create_style_renderer_factory(self):
        self.assertIsInstance(create_style_renderer("glass"), GlassStyleRenderer)
        self.assertIsInstance(create_style_renderer("classic"), ClassicStyleRenderer)
        self.assertIsInstance(create_style_renderer("unknown"), ClassicStyleRenderer)


if __name__ == "__main__":
    unittest.main()
