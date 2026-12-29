"""
Theme management module for Light, Dark, and System theme modes
across pluggable UI Theme Styles (e.g. 'classic', 'glass').
Provides palette definitions, widget styling, sv-ttk baseline snapshot/restore,
and OS dark title bar synchronization.
"""

import sys
import tkinter as tk
from tkinter import ttk
from typing import Dict, Any, Optional, Callable, List, Tuple

from main.design_tokens import (
    CLASSIC_PALETTES,
    DEFAULT_STYLE_ID,
    THEME_STYLES,
    ThemeStyleSpec,
    ControlMetrics,
    contrast_text_color,
    get_available_styles,
    get_style_spec,
    resolve_typography_tuple,
)
from main.platform_utils import (
    set_windows_backdrop,
    set_windows_dark_titlebar,
    set_windows_rounded_corners,
    set_windows_titlebar_color,
)


class ThemeManager:
    """Manages application-wide theme styling, palette definitions, style presets, and OS sync."""

    # Class-level default palette preserved for backward compatibility with static lookups.
    PALETTES: Dict[str, Dict[str, str]] = CLASSIC_PALETTES

    # ttk style classes whose base configuration is snapshotted before applying overrides.
    _SNAPSHOT_CLASSES: Tuple[str, ...] = (
        "TFrame",
        "TLabel",
        "TButton",
        "Accent.TButton",
        "TEntry",
        "TCombobox",
        "Horizontal.TScale",
        "TCheckbutton",
    )

    def __init__(
        self,
        root: tk.Tk,
        initial_theme: str = "system",
        initial_style: str = DEFAULT_STYLE_ID,
    ):
        """
        Initialize ThemeManager.

        Args:
            root: Root Tk window.
            initial_theme: 'system' | 'dark' | 'light'.
            initial_style: 'classic' | 'glass'.
        """
        self.root = root
        self.mode = initial_theme
        self.current_theme = "dark"  # Resolved theme ('dark' or 'light')
        self._style_spec: ThemeStyleSpec = get_style_spec(initial_style)
        self.style_id: str = self._style_spec.id
        # Instance-level PALETTES reflects the active style spec so existing callers
        # accessing `self.theme.PALETTES[self.theme.current_theme]` stay in sync.
        self.PALETTES = self._style_spec.palettes
        self._listeners: List[Callable[[str, Dict[str, str]], None]] = []
        self._sv_ttk_baselines: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._available_fonts: Dict[str, str] = self._detect_available_fonts()
        self.style = ttk.Style(self.root)
        self.apply_theme(self.mode, style=self.style_id)

    def _detect_available_fonts(self) -> Dict[str, str]:
        """Auto-detect installed Tk font families once (zero hardcoding across OS versions)."""
        try:
            import tkinter.font as tkfont
            return {f.lower(): f for f in tkfont.families(self.root)}
        except Exception:
            return {}

    def is_dark(self) -> bool:
        """Return True if the active theme is dark mode."""
        return getattr(self, "current_theme", "dark") == "dark"

    def get_style(self) -> str:
        """Return active UI style ID ('classic', 'glass', ...)."""
        return getattr(self, "style_id", DEFAULT_STYLE_ID)

    def get_style_spec(self) -> ThemeStyleSpec:
        """Return active ThemeStyleSpec."""
        return getattr(self, "_style_spec", get_style_spec(DEFAULT_STYLE_ID))

    @staticmethod
    def get_available_styles() -> List[Tuple[str, str]]:
        """Return ordered list of (style_id, display_label) pairs."""
        return get_available_styles()

    def set_style(self, style_id: str) -> None:
        """Switch UI style preset while preserving the active light/dark/system mode."""
        self.apply_theme(mode=self.mode, style=style_id)

    def _detect_system_theme(self) -> str:
        """Query Windows registry to detect OS Dark/Light preference."""
        if sys.platform == "win32":
            try:
                import winreg
                key = winreg.OpenKey(
                    winreg.HKEY_CURRENT_USER,
                    r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
                )
                value, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
                return "light" if value == 1 else "dark"
            except Exception:
                pass
        return "dark"

    def _snapshot_ttk_baselines(self) -> None:
        """Capture original ttk style options for the active ttk theme before mutating."""
        try:
            active_ttk_theme = str(self.style.theme_use())
        except Exception:
            active_ttk_theme = "default"
        for cls_name in self._SNAPSHOT_CLASSES:
            key = (active_ttk_theme, cls_name)
            if key in self._sv_ttk_baselines:
                continue
            try:
                cfg = self.style.configure(cls_name) or {}
                self._sv_ttk_baselines[key] = dict(cfg) if isinstance(cfg, dict) else {}
            except Exception:
                self._sv_ttk_baselines[key] = {}

    def _restore_ttk_baselines(self) -> None:
        """Restore original sv-ttk baseline options when returning to classic style."""
        try:
            active_ttk_theme = str(self.style.theme_use())
        except Exception:
            active_ttk_theme = "default"
        for cls_name in self._SNAPSHOT_CLASSES:
            key = (active_ttk_theme, cls_name)
            baseline = self._sv_ttk_baselines.get(key)
            if baseline is None:
                continue
            try:
                # Reset any option we may have set that wasn't in baseline by clearing to ""
                current_cfg = self.style.configure(cls_name) or {}
                if isinstance(current_cfg, dict):
                    reset_kwargs = {}
                    for opt in current_cfg:
                        if opt in baseline:
                            reset_kwargs[opt] = baseline[opt]
                        else:
                            reset_kwargs[opt] = ""
                    if reset_kwargs:
                        self.style.configure(cls_name, **reset_kwargs)
                if baseline:
                    self.style.configure(cls_name, **baseline)
            except Exception:
                pass

    def apply_theme(self, mode: Optional[str] = None, style: Optional[str] = None) -> None:
        """
        Apply theme mode ('system', 'dark', 'light') and/or UI style ('classic', 'glass').
        Configures ttk.Style, root background, and native titlebar with zero pipeline teardown.
        """
        if mode is not None:
            self.mode = mode.lower()
        if style is not None:
            self._style_spec = get_style_spec(style)
            self.style_id = self._style_spec.id
            self.PALETTES = self._style_spec.palettes

        if self.mode == "system":
            self.current_theme = self._detect_system_theme()
        elif self.mode in ("dark", "light"):
            self.current_theme = self.mode
        else:
            self.current_theme = "dark"

        colors = self.PALETTES[self.current_theme]
        is_dark = (self.current_theme == "dark")

        # Configure root window background
        self.root.configure(bg=colors["bg"])

        # Configure native Windows Title Bar & Backdrop (seamlessly tinted + Mica in Glass style)
        set_windows_dark_titlebar(self.root, dark=is_dark)
        if self.style_id == "glass":
            set_windows_titlebar_color(self.root, colors["bg"])
            set_windows_rounded_corners(self.root, rounded=True)
            set_windows_backdrop(self.root, "mica")
        else:
            set_windows_titlebar_color(self.root, None)
            set_windows_backdrop(self.root, "none")

        # Apply sv-ttk base theme if available
        sv_ttk_loaded = False
        try:
            import sv_ttk
            sv_ttk.set_theme(self.current_theme)
            sv_ttk_loaded = True
        except Exception:
            self._apply_ttk_styles(colors)

        if sv_ttk_loaded:
            # Snapshot untouched sv-ttk baseline for this mode before any custom overrides
            self._snapshot_ttk_baselines()
            if self.style_id == DEFAULT_STYLE_ID:
                self._restore_ttk_baselines()
            else:
                self._apply_custom_style_overrides(colors, self._style_spec)
        elif self.style_id != DEFAULT_STYLE_ID:
            self._apply_custom_style_overrides(colors, self._style_spec)

        # Notify registered theme change listeners
        if hasattr(self, "_listeners"):
            for cb in list(self._listeners):
                try:
                    cb(self.current_theme, colors)
                except Exception:
                    pass

    def add_listener(self, callback: Callable[[str, Dict[str, str]], None]) -> None:
        """Register a callback to be notified whenever the application theme changes."""
        if not hasattr(self, "_listeners"):
            self._listeners = []
        if callback not in self._listeners:
            self._listeners.append(callback)

    def remove_listener(self, callback: Callable[[str, Dict[str, str]], None]) -> None:
        """Unregister a theme change callback."""
        if hasattr(self, "_listeners") and callback in self._listeners:
            self._listeners.remove(callback)

    def _apply_ttk_styles(self, colors: Dict[str, str]) -> None:
        """Fallback ttk.Style configuration when sv-ttk is unavailable."""
        style = self.style
        typo = self._style_spec.typography
        metrics = self._style_spec.metrics

        style.configure("TFrame", background=colors["bg"])
        style.configure("Surface.TFrame", background=colors["surface"])
        style.configure(
            "TLabel",
            background=colors["bg"],
            foreground=colors["fg"],
            font=typo.body,
        )
        style.configure(
            "Title.TLabel",
            background=colors["bg"],
            foreground=colors["fg"],
            font=typo.section,
        )
        style.configure(
            "Subtitle.TLabel",
            background=colors["bg"],
            foreground=colors["disabled"],
            font=typo.caption,
        )
        style.configure(
            "TButton",
            font=typo.body,
            padding=(metrics.button_pad_x, metrics.button_pad_y),
            relief="flat",
        )
        style.configure(
            "Accent.TButton",
            font=typo.body_bold,
            padding=(metrics.accent_button_pad_x, metrics.accent_button_pad_y),
        )
        style.configure(
            "TEntry",
            fieldbackground=colors["entry_bg"],
            foreground=colors["entry_fg"],
            insertcolor=colors["fg"],
            padding=metrics.entry_pad,
        )
        style.configure(
            "TCombobox",
            fieldbackground=colors["entry_bg"],
            foreground=colors["entry_fg"],
            padding=metrics.combo_pad,
        )
        style.configure(
            "Horizontal.TScale",
            background=colors["bg"],
            troughcolor=colors["surface_variant"],
        )

    def _apply_custom_style_overrides(
        self,
        colors: Dict[str, str],
        spec: ThemeStyleSpec,
    ) -> None:
        """
        Register layered Glass.* ttk styles and subtle base overrides on top of sv-ttk.
        Pure ttk style configuration (zero PhotoImage / widget allocations).
        """
        style = self.style
        typo = spec.typography
        metrics = spec.metrics
        accent_fg = colors.get("accent_fg") or contrast_text_color(colors["accent"])

        # Base surfaces harmonize with the Glass obsidian/mist canvas
        style.configure("TFrame", background=colors["bg"])
        style.configure("TLabel", background=colors["bg"], foreground=colors["fg"], font=typo.body)
        style.configure("TCheckbutton", background=colors["bg"], foreground=colors["fg"], font=typo.body)

        # Dedicated Glass layered surfaces & minimal borderless controls
        style.configure("Glass.TFrame", background=colors["bg"])
        style.configure("GlassCard.TFrame", background=colors["surface"])
        style.configure("GlassHairline.TFrame", background=colors["border"])

        style.configure(
            "Glass.TLabel",
            background=colors["surface"],
            foreground=colors["fg"],
            font=typo.body,
        )
        style.configure(
            "GlassSecondary.TLabel",
            background=colors["surface"],
            foreground=colors.get("fg_secondary", colors["disabled"]),
            font=typo.caption,
        )
        style.configure(
            "GlassMono.TLabel",
            background=colors["surface"],
            foreground=colors.get("fg_secondary", colors["fg"]),
            font=typo.mono,
        )
        style.configure(
            "Glass.TCheckbutton",
            background=colors["surface"],
            foreground=colors["fg"],
            font=typo.body,
        )
        style.configure(
            "Glass.TButton",
            background=colors["surface"],
            foreground=colors["fg"],
            borderwidth=0,
            focusthickness=0,
            relief="flat",
            font=typo.body,
            padding=(metrics.button_pad_x, metrics.button_pad_y),
        )
        style.map(
            "Glass.TButton",
            background=[
                ("active", colors["surface_variant"]),
                ("pressed", colors["surface_elevated"]),
                ("disabled", colors["surface"]),
            ],
            foreground=[
                ("disabled", colors["disabled"]),
            ],
        )
        style.configure(
            "GlassAccent.TButton",
            background=colors["accent"],
            foreground=accent_fg,
            borderwidth=0,
            focusthickness=0,
            relief="flat",
            font=typo.body_bold,
            padding=(metrics.accent_button_pad_x, metrics.accent_button_pad_y),
        )
        style.map(
            "GlassAccent.TButton",
            background=[
                ("active", colors["accent_hover"]),
                ("pressed", colors["accent"]),
                ("disabled", colors["surface_variant"]),
            ],
            foreground=[
                ("disabled", colors["disabled"]),
            ],
        )
        style.configure(
            "Glass.TEntry",
            fieldbackground=colors["entry_bg"],
            foreground=colors["entry_fg"],
            insertcolor=colors["fg"],
            padding=metrics.entry_pad,
        )
        style.configure(
            "Glass.TCombobox",
            fieldbackground=colors["entry_bg"],
            foreground=colors["entry_fg"],
            padding=metrics.combo_pad,
        )
        style.configure(
            "Glass.Horizontal.TScale",
            background=colors["surface"],
            troughcolor=colors["surface_variant"],
        )

    def get_palette(self) -> Dict[str, str]:
        """Return the currently active color palette mapping."""
        return self.PALETTES[self.current_theme]

    def get_color(self, key: str) -> str:
        """Get color code from current active theme palette."""
        return self.PALETTES[self.current_theme].get(key, "#000000")

    def get_font(self, role: str = "body") -> Tuple:
        """Return semantic font tuple resolved against installed system fonts."""
        return resolve_typography_tuple(
            self._style_spec,
            role,
            getattr(self, "_available_fonts", {}),
        )

    def get_icon_font(self, size: int = 13) -> Optional[Tuple[str, int]]:
        """
        Return installed ClearType icon font ('Segoe Fluent Icons' or 'Segoe MDL2 Assets')
        or None if neither is available on the host OS (never falls back to Latin fonts).
        """
        avail = getattr(self, "_available_fonts", {})
        for cand in self._style_spec.typography.icon_font_candidates:
            match = avail.get(cand.lower())
            if match:
                return (match, int(size))
        return None

    def get_spacing(self, level: str = "sm") -> int:
        """Return spacing value (px) from active style spacing tokens."""
        spacing = self._style_spec.spacing
        return int(getattr(spacing, level, spacing.sm))

    def get_metrics(self) -> ControlMetrics:
        """Return active control metrics dataclass."""
        return self._style_spec.metrics

    def apply_window_chrome(
        self,
        window: tk.Misc,
        alpha: float = 0.93,
        backdrop: str = "acrylic",
    ) -> None:
        """
        Apply cohesive Glass translucent chrome (tinted titlebar, rounded corners,
        Windows 11 DWM Acrylic/Mica backdrop, and subtle frosted alpha) to any
        secondary dialog/popup when style == 'glass'. Safe no-op in 'classic' mode
        and strictly silent when the host window is withdrawn during tests.
        """
        colors = self.get_palette()
        is_dark = self.is_dark()
        try:
            window.configure(bg=colors["bg"])
        except Exception:
            pass
        set_windows_dark_titlebar(window, dark=is_dark)

        if self.get_style() != "glass":
            set_windows_titlebar_color(window, None)
            set_windows_backdrop(window, "none")
            return

        set_windows_titlebar_color(window, colors["bg"])
        set_windows_rounded_corners(window, rounded=True)
        set_windows_backdrop(window, backdrop)
        try:
            if str(window.state()) != "withdrawn":
                window.attributes("-alpha", float(alpha))
        except Exception:
            pass

    def get_contrast_fg(self, bg_hex: str) -> str:
        """Return accessible dark/light foreground for a given background color."""
        return contrast_text_color(bg_hex)
