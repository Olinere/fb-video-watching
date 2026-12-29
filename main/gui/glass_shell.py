"""
GlassShell — Complete, visually distinct modern minimal chrome shell for MainWindow.

Replaces the traditional multi-row menu/toolbar/bottom-bar layout with:
1. Unified Cinema Header (☰ unified menu | centered Floating Omnibar Pill | icon pills)
2. Single Floating Media Dock (Cinema vector SeekBar + symmetrical 3-zone transport dock
   with dead-center accent Play/Pause circle and on-demand Timestamp/Speed popovers)

Mounts inside MainWindow.top_wrapper and MainWindow.bottom_wrapper so:
- VLC video_container (set_hwnd) is NEVER touched (0ms playback continuity)
- Fullscreen auto-hide/slide-reveal and PiP work seamlessly
- destroy() releases every widget, popover, tooltip, and menu cleanly (0 RAM leak)
"""

import tkinter as tk
from typing import Any, Dict, List, Optional

from main.constants import SPEED_OPTIONS
from main.design_tokens import ThemeStyleSpec, contrast_text_color
from main.gui.components import WidgetTooltip
from main.gui.glass_widgets import (
    GlassCapsuleFrame,
    GlassPillButton,
    GlassPopover,
    GlassSeekBar,
    GlassVolumeSlider,
    clear_shape_cache_for,
)


class GlassShell:
    """Self-contained Glass UI shell mounted onto MainWindow."""

    def __init__(
        self,
        window: Any,
        palette: Dict[str, str],
        spec: ThemeStyleSpec,
    ):
        self.window = window
        self.palette = palette
        self.spec = spec
        self._mounted = False
        self._destroyed = False

        self.header_bar: Optional[tk.Frame] = None
        self.media_dock: Optional[tk.Frame] = None
        self._unified_menu: Optional[tk.Menu] = None
        self._active_popover: Optional[GlassPopover] = None
        self._tooltips: List[WidgetTooltip] = []
        self._pill_buttons: List[GlassPillButton] = []

        # Key synced widgets
        self._omnibar_border: Optional[tk.Frame] = None
        self._omnibar_inner: Optional[tk.Frame] = None
        self._omnibar_entry: Optional[tk.Entry] = None
        self._lbl_status: Optional[tk.Label] = None
        self._lbl_cur_time: Optional[tk.Label] = None
        self._lbl_dur_time: Optional[tk.Label] = None
        self._lbl_vol_pct: Optional[tk.Label] = None
        self._seekbar: Optional[GlassSeekBar] = None
        self._vol_slider: Optional[GlassVolumeSlider] = None
        self._btn_play_pause: Optional[GlassPillButton] = None
        self._btn_mute: Optional[GlassPillButton] = None
        self._btn_speed: Optional[GlassPillButton] = None
        self._btn_loop: Optional[GlassPillButton] = None
        self._btn_ab: Optional[GlassPillButton] = None
        self._btn_privacy: Optional[GlassPillButton] = None
        self._btn_jump: Optional[GlassPillButton] = None
        self._btn_devlog: Optional[GlassPillButton] = None
        self._btn_fs: Optional[GlassPillButton] = None
        self._btn_menu: Optional[GlassPillButton] = None

    @property
    def is_mounted(self) -> bool:
        return self._mounted and not self._destroyed

    @property
    def has_active_popover(self) -> bool:
        return self._active_popover is not None

    def mount(self) -> None:
        """Hide classic chrome bars and mount GlassHeaderBar + GlassMediaDock."""
        if self._mounted or self._destroyed:
            return

        w = self.window
        # 1. Hide classic chrome without destroying it (instant lossless rollback)
        for attr in ("menu_bar", "url_bar", "bottom_inner"):
            widget = getattr(w, attr, None)
            if widget is not None:
                try:
                    if widget.winfo_exists():
                        widget.pack_forget()
                        widget.place_forget()
                except Exception:
                    pass

        # 2. Build Unified Header inside top_wrapper
        self._build_header_bar()
        # 3. Build Single Floating Media Dock inside bottom_wrapper
        self._build_media_dock()
        # 4. Sync initial state from MainWindow
        self._sync_initial_state()

        self._mounted = True

    def _add_tip(self, widget: tk.Widget, text: str) -> None:
        tip = WidgetTooltip(
            widget,
            text,
            theme_mgr=getattr(self.window, "theme", None),
            delay_ms=260,
            suppress_when=lambda: self.has_active_popover,
        )
        self._tooltips.append(tip)

    def _hide_all_tooltips(self) -> None:
        for tip in list(self._tooltips):
            try:
                tip._hide()
            except Exception:
                pass

    def _register_btn(self, btn: GlassPillButton, tip_text: Optional[str] = None) -> GlassPillButton:
        self._pill_buttons.append(btn)
        if tip_text:
            self._add_tip(btn, tip_text)
        return btn

    def _font(self, role: str):
        theme = getattr(self.window, "theme", None)
        if theme is not None and hasattr(theme, "get_font"):
            return theme.get_font(role)
        return getattr(self.spec.typography, role, self.spec.typography.body)

    def _icon_font(self, size: int = 13):
        theme = getattr(self.window, "theme", None)
        if theme is not None and hasattr(theme, "get_icon_font"):
            return theme.get_icon_font(size)
        return None

    def _open_unified_menu(self) -> None:
        """
        Open a unified 2-column Glass Menu Popover:
        - Left column: 5 menu categories (hover or click switches right pane without losing parent)
        - Right column: live-introspected items from the selected tk.Menu (supports separators,
          disabled states, dynamic Devlog, and inline sub-cascades like PiP Aspect Ratio).
        """
        if self._btn_menu is None:
            return
        self._hide_all_tooltips()
        self._close_popover()
        w = self.window
        p = self.palette
        spec = self.spec
        surface = p.get("surface_elevated", p["surface"])
        left_bg = p["surface"]
        border_col = p["border"]
        fg = p["fg"]
        fg_sec = p.get("fg_secondary", p["disabled"])
        disabled_fg = p["disabled"]
        hover_bg = p.get("surface_variant", "#262c3b")

        pop = GlassPopover(
            self._btn_menu,
            p,
            on_close=lambda: setattr(self, "_active_popover", None),
            pad_x=0,
            pad_y=0,
        )
        self._active_popover = pop

        container = tk.Frame(pop.body, bg=surface)
        container.pack(fill=tk.BOTH, expand=True)

        left_pane = tk.Frame(container, bg=left_bg, padx=6, pady=6)
        left_pane.pack(side=tk.LEFT, fill=tk.Y)
        pop._left_pane = left_pane

        divider = tk.Frame(container, bg=border_col, width=1)
        divider.pack(side=tk.LEFT, fill=tk.Y)

        right_pane = tk.Frame(container, bg=surface, padx=8, pady=6, width=290)
        right_pane.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        pop._right_pane = right_pane

        cascades = [
            (label, sub)
            for label, sub in (
                ("Tập tin", getattr(w, "menu_file", None)),
                ("Danh sách phát", getattr(w, "menu_queue", None)),
                ("Phát lại", getattr(w, "menu_playback", None)),
                ("Công cụ", getattr(w, "menu_tools", None)),
                ("Trợ giúp", getattr(w, "menu_help", None)),
            )
            if sub is not None
        ]

        cat_buttons: List[GlassPillButton] = []

        def _invoke_and_close(target_menu: tk.Menu, idx: int) -> None:
            # Close popover FIRST so modal dialogs (filedialog) or Quit (root.destroy) never collide
            self._close_popover()
            try:
                target_menu.invoke(idx)
            except Exception:
                pass

        def _render_menu_items(
            tk_menu: tk.Menu,
            parent_menu: Optional[tk.Menu] = None,
            parent_title: str = "",
        ) -> None:
            for child in list(right_pane.winfo_children()):
                try:
                    child.destroy()
                except Exception:
                    pass

            if parent_menu is not None:
                back_row = tk.Frame(right_pane, bg=surface, cursor="hand2")
                back_row.pack(fill=tk.X, pady=(0, 4))
                back_lbl = tk.Label(
                    back_row,
                    text=f"← {parent_title}",
                    bg=surface,
                    fg=p["accent"],
                    font=self._font("body_bold"),
                    anchor=tk.W,
                    padx=8,
                    pady=4,
                )
                back_lbl.pack(fill=tk.X)
                back_lbl.bind("<Button-1>", lambda _e: _render_menu_items(parent_menu))
                tk.Frame(right_pane, bg=border_col, height=1).pack(fill=tk.X, pady=(2, 4))

            try:
                last = tk_menu.index("end")
            except Exception:
                last = None
            if last is None:
                tk.Label(
                    right_pane, text="(Trống)", bg=surface, fg=disabled_fg,
                    font=self._font("caption"), padx=8, pady=6,
                ).pack(anchor=tk.W)
                return

            for idx in range(last + 1):
                try:
                    etype = tk_menu.type(idx)
                except Exception:
                    continue

                if etype == "separator":
                    tk.Frame(right_pane, bg=border_col, height=1).pack(fill=tk.X, pady=4, padx=4)
                    continue

                if etype not in ("command", "cascade", "checkbutton", "radiobutton"):
                    continue

                try:
                    label_text = str(tk_menu.entrycget(idx, "label") or "")
                except Exception:
                    label_text = ""
                try:
                    accel_text = str(tk_menu.entrycget(idx, "accelerator") or "")
                except Exception:
                    accel_text = ""
                try:
                    is_disabled = str(tk_menu.entrycget(idx, "state")) == "disabled"
                except Exception:
                    is_disabled = False

                row = tk.Frame(
                    right_pane,
                    bg=surface,
                    cursor="" if is_disabled else "hand2",
                    padx=8,
                    pady=5,
                )
                row.pack(fill=tk.X, pady=1)

                lbl_main = tk.Label(
                    row,
                    text=label_text,
                    bg=surface,
                    fg=disabled_fg if is_disabled else fg,
                    font=self._font("body"),
                    anchor=tk.W,
                )
                lbl_main.pack(side=tk.LEFT, fill=tk.X, expand=True)

                right_hint = "▸" if etype == "cascade" else accel_text
                lbl_accel = None
                if right_hint:
                    lbl_accel = tk.Label(
                        row,
                        text=right_hint,
                        bg=surface,
                        fg=disabled_fg if is_disabled else fg_sec,
                        font=self._font("caption"),
                        anchor=tk.E,
                    )
                    lbl_accel.pack(side=tk.RIGHT, padx=(14, 0))

                if not is_disabled:
                    def _on_enter(_e, r=row, lm=lbl_main, la=lbl_accel):
                        r.configure(bg=hover_bg)
                        lm.configure(bg=hover_bg)
                        if la is not None:
                            la.configure(bg=hover_bg)

                    def _on_leave(_e, r=row, lm=lbl_main, la=lbl_accel):
                        r.configure(bg=surface)
                        lm.configure(bg=surface)
                        if la is not None:
                            la.configure(bg=surface)

                    if etype == "cascade":
                        sub_menu = None
                        try:
                            sub_name = tk_menu.entrycget(idx, "menu")
                            if sub_name:
                                sub_menu = tk_menu.nametowidget(sub_name)
                        except Exception:
                            sub_menu = None

                        def _on_click(_e, sm=sub_menu, pm=tk_menu, pt=label_text):
                            if sm is not None:
                                _render_menu_items(sm, parent_menu=pm, parent_title=pt)
                    else:
                        def _on_click(_e, tm=tk_menu, i=idx):
                            _invoke_and_close(tm, i)

                    for target in (row, lbl_main, lbl_accel):
                        if target is not None:
                            target.bind("<Enter>", _on_enter)
                            target.bind("<Leave>", _on_leave)
                            target.bind("<Button-1>", _on_click)

        def _select_category(cat_idx: int) -> None:
            for i, b in enumerate(cat_buttons):
                b.set_active(i == cat_idx)
            _, sub = cascades[cat_idx]
            _render_menu_items(sub)

        for idx, (label, _sub) in enumerate(cascades):
            btn = GlassPillButton(
                left_pane,
                label,
                p,
                spec,
                command=lambda i=idx: _select_category(i),
                variant="ghost",
                width=142,
                height=32,
                font=self._font("body"),
                parent_bg=left_bg,
                anchor=tk.W,
                radius=8,
            )
            btn.bind("<Enter>", lambda _e, i=idx: _select_category(i), add="+")
            btn.pack(fill=tk.X, pady=2)
            cat_buttons.append(btn)

        if cascades:
            _select_category(0)

        pop.show_below(offset_y=6, align_left=True)

    def _build_header_bar(self) -> None:
        """
        True macOS Floating Glass Islands Header:
        - Left Island: Standalone 40x40 frosted glass circle (Menu ☰) + subtle status
        - Center Island: Rounded 20px GlassCapsuleFrame Omnibar Pill with integrated Play circle
        - Right Island: Grouped Rounded 20px GlassCapsuleFrame action pill cluster
        """
        w = self.window
        p = self.palette
        spec = self.spec
        m = spec.metrics
        bg = p["bg"]
        surface = p["surface"]
        entry_bg = p["entry_bg"]
        entry_fg = p["entry_fg"]
        fg_sec = p.get("fg_secondary", p["disabled"])

        outer = tk.Frame(w.top_wrapper, bg=bg, padx=14, pady=8)
        outer.pack(fill=tk.BOTH, expand=True)
        self.header_bar = outer

        outer.columnconfigure(0, weight=0)
        outer.columnconfigure(1, weight=1)
        outer.columnconfigure(2, weight=0)

        # --- Left Island: Floating Glass Menu Circle + Status ---
        left = tk.Frame(outer, bg=bg)
        left.grid(row=0, column=0, sticky=tk.W, padx=(0, 12))
        self._header_left = left

        self._btn_menu = self._register_btn(
            GlassPillButton(
                left, "☰", p, spec,
                command=self._open_unified_menu,
                variant="glass",
                width=40,
                height=40,
                font=self._font("title"),
                parent_bg=bg,
                icon="menu",
                icon_size=15,
            ),
            "Menu (Tập tin · Phát lại · Công cụ · Trợ giúp)",
        )
        self._btn_menu.pack(side=tk.LEFT)

        self._lbl_status = tk.Label(
            left,
            text="",
            bg=bg,
            fg=fg_sec,
            font=self._font("caption"),
            anchor=tk.W,
        )
        self._lbl_status.pack(side=tk.LEFT, padx=(8, 0))

        # --- Center Island: True Rounded Floating Omnibar Capsule ---
        self._omnibar_capsule = GlassCapsuleFrame(
            outer,
            p,
            radius=20,
            pad_x=12,
            pad_y=3,
            shadow_pad=3,
            parent_bg=bg,
            fill_top_key="glass_capsule_top",
            fill_bottom_key="entry_bg",
            content_bg_key="entry_bg",
            height=44,
        )
        self._omnibar_capsule.grid(row=0, column=1, sticky=tk.EW, padx=4)
        self._omnibar_border = self._omnibar_capsule
        self._omnibar_inner = self._omnibar_capsule.content

        self._omnibar_icon = GlassPillButton(
            self._omnibar_inner, "", p, spec,
            command=None,
            variant="ghost",
            width=22,
            height=22,
            parent_bg=entry_bg,
            icon="link",
            icon_size=13,
        )
        self._omnibar_icon.set_disabled(True)
        self._omnibar_icon.pack(side=tk.LEFT, padx=(0, 6))
        self._pill_buttons.append(self._omnibar_icon)

        url_var = getattr(w, "url_var", None)
        entry_kwargs: Dict[str, Any] = {
            "bg": entry_bg,
            "fg": entry_fg,
            "insertbackground": p["accent"],
            "relief": tk.FLAT,
            "bd": 0,
            "highlightthickness": 0,
            "font": self._font("body"),
        }
        if url_var is not None:
            entry_kwargs["textvariable"] = url_var

        omni_entry = tk.Entry(self._omnibar_inner, **entry_kwargs)
        omni_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))
        omni_entry.bind("<Return>", lambda _e: w._on_play_click())
        omni_entry.bind("<Escape>", lambda _e: w.root.focus_set())
        omni_entry.bind("<FocusIn>", lambda _e: self._set_omnibar_focus(True))
        omni_entry.bind("<FocusOut>", lambda _e: self._set_omnibar_focus(False))
        self._omnibar_entry = omni_entry

        self._btn_omni_play = self._register_btn(
            GlassPillButton(
                self._omnibar_inner, "▶", p, spec,
                command=w._on_play_click,
                variant="hero",
                width=28,
                height=28,
                font=self._font("body_bold"),
                parent_bg=entry_bg,
                icon="play",
                icon_size=11,
            ),
            "Phát URL (Enter)",
        )
        self._btn_omni_play.pack(side=tk.RIGHT)

        # --- Right Island: Grouped macOS Glass Action Pill Cluster ---
        # 6 buttons * (32px + 2px padx) = 204px; width=240 with pad_x=12 + shadow_pad=3 -> 210px inner (zero cut-off)
        self._right_capsule = GlassCapsuleFrame(
            outer,
            p,
            radius=20,
            pad_x=12,
            pad_y=3,
            shadow_pad=3,
            parent_bg=bg,
            content_bg_key="surface",
            height=44,
            width=240,
        )
        self._right_capsule.grid(row=0, column=2, sticky=tk.E, padx=(12, 0))
        right = self._right_capsule.content
        self._header_right = right

        right_specs = (
            ("history", "📺", w._on_youtube_history_clicked, "Lịch sử xem YouTube", None, None),
            ("plus", "＋", w._on_add_to_queue_click, "Thêm vào hàng đợi (Queue)", None, None),
            ("queue", "📋", w.toggle_queue, "Ẩn / hiện bảng hàng đợi", None, None),
            (
                "download",
                "⬇",
                w._on_download_clicked,
                "Tải video (Chuột phải: chọn MP4 / MP3)",
                lambda e: getattr(w, "_dl_menu", None) and w._dl_menu.post(e.x_root, e.y_root),
                None,
            ),
            ("lock", "🔒", w._on_privacy_toggle, "Bật / tắt phiên riêng tư", None, "privacy"),
            ("settings", "⚙", w.open_settings_dialog, "Cài đặt ứng dụng", None, None),
        )
        for icon_name, fallback_txt, cmd, tip_text, rclick, tag in right_specs:
            btn = self._register_btn(
                GlassPillButton(
                    right, fallback_txt, p, spec,
                    command=cmd,
                    variant="ghost",
                    width=32,
                    height=32,
                    font=self._font("body"),
                    parent_bg=surface,
                    right_click_command=rclick,
                    icon=icon_name,
                    icon_size=14,
                ),
                tip_text,
            )
            btn.pack(side=tk.LEFT, padx=1)
            if tag == "privacy":
                self._btn_privacy = btn

        for frame in (outer, left, self._omnibar_capsule, self._omnibar_inner, self._right_capsule, right):
            frame.bind("<Motion>", w._on_fs_mouse_motion, add="+")

    def _set_omnibar_focus(self, focused: bool) -> None:
        if getattr(self, "_omnibar_capsule", None) is None:
            return
        try:
            self._omnibar_capsule.set_border_accent(self.palette["accent"] if focused else None)
        except Exception:
            pass

    def _build_media_dock(self) -> None:
        """
        True Floating Liquid Glass Media Dock Capsule (radius=22px, soft ambient shadow,
        continuous specular top rim, dead-center luminous Hero Play circle).
        """
        w = self.window
        p = self.palette
        spec = self.spec
        m = spec.metrics
        bg = p["bg"]
        surface = p["surface"]
        fg_sec = p.get("fg_secondary", p["disabled"])

        outer = tk.Frame(w.bottom_wrapper, bg=bg, padx=18, pady=8)
        outer.pack(fill=tk.BOTH, expand=True)
        self.media_dock = outer

        self._dock_capsule = GlassCapsuleFrame(
            outer,
            p,
            radius=22,
            pad_x=18,
            pad_y=10,
            shadow_pad=4,
            parent_bg=bg,
            content_bg_key="surface",
            height=96,
        )
        self._dock_capsule.pack(fill=tk.X)
        card = self._dock_capsule.content
        self._dock_card = card

        # --- Row 1: Cinema Timeline ---
        timeline_row = tk.Frame(card, bg=surface)
        timeline_row.pack(fill=tk.X, pady=(0, 6))
        self._timeline_row = timeline_row

        self._lbl_cur_time = tk.Label(
            timeline_row,
            text="00:00",
            bg=surface,
            fg=fg_sec,
            font=self._font("mono"),
            width=7,
            anchor=tk.W,
        )
        self._lbl_cur_time.pack(side=tk.LEFT)

        self._seekbar = GlassSeekBar(
            timeline_row,
            p,
            spec,
            on_seek=self._on_glass_seek,
            on_preview=self._on_glass_preview,
            parent_bg=surface,
        )
        self._seekbar.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=8)

        self._lbl_dur_time = tk.Label(
            timeline_row,
            text="00:00",
            bg=surface,
            fg=fg_sec,
            font=self._font("mono"),
            width=7,
            anchor=tk.E,
        )
        self._lbl_dur_time.pack(side=tk.RIGHT)

        # --- Row 2: 3-Zone Symmetrical Controls Dock ---
        dock_row = tk.Frame(card, bg=surface)
        dock_row.pack(fill=tk.X)
        self._dock_row = dock_row
        dock_row.columnconfigure(0, weight=1, uniform="dock_side")
        dock_row.columnconfigure(1, weight=0)
        dock_row.columnconfigure(2, weight=1, uniform="dock_side")

        # Left Zone: Volume + Frosted Speed Pill
        left = tk.Frame(dock_row, bg=surface)
        left.grid(row=0, column=0, sticky=tk.W)
        self._dock_left = left

        self._btn_mute = self._register_btn(
            GlassPillButton(
                left, "🔊", p, spec,
                command=w._on_mute_clicked,
                variant="ghost",
                width=32,
                height=32,
                font=self._font("body"),
                parent_bg=surface,
                icon="volume",
                icon_size=14,
            ),
            "Tắt / bật tiếng (M)",
        )
        self._btn_mute.pack(side=tk.LEFT)

        init_vol = int(w.settings.get("audio", "default_volume", default=80))
        self._vol_slider = GlassVolumeSlider(
            left,
            p,
            spec,
            initial_volume=init_vol,
            max_volume=150,
            on_change=self._on_glass_volume,
            parent_bg=surface,
        )
        self._vol_slider.pack(side=tk.LEFT, padx=(2, 4))

        self._lbl_vol_pct = tk.Label(
            left,
            text=f"{init_vol}%",
            bg=surface,
            fg=fg_sec,
            font=self._font("caption"),
            width=5,
            anchor=tk.W,
        )
        self._lbl_vol_pct.pack(side=tk.LEFT, padx=(0, 8))

        cur_speed = w.speed_var.get() if hasattr(w, "speed_var") else "1.0x"
        self._btn_speed = self._register_btn(
            GlassPillButton(
                left, cur_speed, p, spec,
                command=self._open_speed_popover,
                variant="surface",
                width=52,
                height=28,
                font=self._font("caption"),
                parent_bg=surface,
                radius=14,
            ),
            "Tốc độ phát",
        )
        self._btn_speed.pack(side=tk.LEFT)

        # Center Zone: Symmetrical Cinema Transport (-10s · Luminous Pearl Play Circle · +10s)
        center = tk.Frame(dock_row, bg=surface)
        center.grid(row=0, column=1)
        self._dock_center = center

        short_seek = int(w.settings.get("ui", "seek_short", default=5))
        btn_rw = self._register_btn(
            GlassPillButton(
                center, f"-{short_seek}s", p, spec,
                command=lambda: w.on_seek_relative(-short_seek),
                variant="ghost",
                width=48,
                height=34,
                font=self._font("caption"),
                parent_bg=surface,
            ),
            f"Tua lùi {short_seek} giây",
        )
        btn_rw.pack(side=tk.LEFT, padx=(0, 12))

        self._btn_play_pause = self._register_btn(
            GlassPillButton(
                center, "▶", p, spec,
                command=w.on_pause_toggle,
                variant="hero",
                width=44,
                height=44,
                font=self._font("display"),
                parent_bg=surface,
                icon="play",
                icon_size=16,
            ),
            "Phát / Tạm dừng (Space)",
        )
        self._btn_play_pause.pack(side=tk.LEFT)

        btn_fw = self._register_btn(
            GlassPillButton(
                center, f"+{short_seek}s", p, spec,
                command=lambda: w.on_seek_relative(short_seek),
                variant="ghost",
                width=48,
                height=34,
                font=self._font("caption"),
                parent_bg=surface,
            ),
            f"Tua tới {short_seek} giây",
        )
        btn_fw.pack(side=tk.LEFT, padx=(12, 0))

        # Right Zone: Optional Devlog Pill + Popover Timestamp + Loop + A-B + PiP + Fullscreen
        right = tk.Frame(dock_row, bg=surface)
        right.grid(row=0, column=2, sticky=tk.E)
        self._dock_right = right

        self._btn_devlog = self._register_btn(
            GlassPillButton(
                right, "Devlog", p, spec,
                command=w.toggle_devlog,
                variant="surface",
                width=56,
                height=28,
                font=self._font("caption"),
                parent_bg=surface,
                radius=14,
            ),
            "Nhật ký nhà phát triển (F12)",
        )
        if getattr(w, "_dev_mode_unlocked", False):
            self._btn_devlog.pack(side=tk.LEFT, padx=(0, 6))

        self._btn_jump = self._register_btn(
            GlassPillButton(
                right, "⏱", p, spec,
                command=self._open_jump_popover,
                variant="ghost",
                width=32,
                height=32,
                font=self._font("body"),
                parent_bg=surface,
                icon="clock",
                icon_size=14,
            ),
            "Nhảy tới thời điểm (Timestamp)",
        )
        self._btn_jump.pack(side=tk.LEFT, padx=1)

        self._btn_loop = self._register_btn(
            GlassPillButton(
                right, "↻", p, spec,
                command=w._on_loop_click,
                variant="ghost",
                width=32,
                height=32,
                font=self._font("body"),
                parent_bg=surface,
                icon="loop",
                icon_size=14,
            ),
            "Lặp lại video",
        )
        self._btn_loop.pack(side=tk.LEFT, padx=1)

        self._btn_ab = self._register_btn(
            GlassPillButton(
                right, "A-B", p, spec,
                command=w._on_ab_repeat_click,
                variant="ghost",
                width=42,
                height=32,
                font=self._font("caption"),
                parent_bg=surface,
            ),
            "Lặp đoạn A-B",
        )
        self._btn_ab.pack(side=tk.LEFT, padx=1)

        btn_pip = self._register_btn(
            GlassPillButton(
                right, "⧉", p, spec,
                command=w.toggle_pip,
                variant="ghost",
                width=32,
                height=32,
                font=self._font("body"),
                parent_bg=surface,
                icon="pip",
                icon_size=14,
            ),
            "Cửa sổ nổi (PiP)",
        )
        btn_pip.pack(side=tk.LEFT, padx=1)

        self._btn_fs = self._register_btn(
            GlassPillButton(
                right, "⛶", p, spec,
                command=w.toggle_fullscreen,
                variant="ghost",
                width=32,
                height=32,
                font=self._font("body"),
                parent_bg=surface,
                icon="fullscreen",
                icon_size=14,
            ),
            "Toàn màn hình (F11 / Double-click)",
        )
        self._btn_fs.pack(side=tk.LEFT, padx=1)

        for frame in (outer, self._dock_capsule, card, timeline_row, dock_row, left, center, right):
            frame.bind("<Motion>", w._on_fs_mouse_motion, add="+")

    # ------------------------------------------------------------------
    # Popovers (Timestamp Jump & Speed Selector — created on demand & destroyed on close)
    # ------------------------------------------------------------------
    def _close_popover(self) -> None:
        if self._active_popover is not None:
            pop = self._active_popover
            self._active_popover = None
            pop.destroy()

    def _open_jump_popover(self) -> None:
        if self._btn_jump is None:
            return
        self._hide_all_tooltips()
        self._close_popover()
        w = self.window
        p = self.palette
        spec = self.spec
        surface = p.get("surface_elevated", p["surface"])

        pop = GlassPopover(self._btn_jump, p, on_close=lambda: setattr(self, "_active_popover", None))
        self._active_popover = pop

        tk.Label(
            pop.body,
            text="Nhảy tới thời điểm",
            bg=surface,
            fg=p["fg"],
            font=self._font("body_bold"),
        ).pack(anchor=tk.W, pady=(0, 6))

        row = tk.Frame(pop.body, bg=surface)
        row.pack(fill=tk.X)

        entry_border = tk.Frame(row, bg=p["accent"], padx=1, pady=1)
        entry_border.pack(side=tk.LEFT, padx=(0, 6))
        entry = tk.Entry(
            entry_border,
            width=12,
            bg=p["entry_bg"],
            fg=p["entry_fg"],
            insertbackground=p["accent"],
            relief=tk.FLAT,
            bd=4,
            font=self._font("mono"),
        )
        entry.pack()

        def _do_jump(_e=None):
            val = entry.get().strip()
            if val and hasattr(w, "jump_entry"):
                w.jump_entry.delete(0, tk.END)
                w.jump_entry.insert(0, val)
                w._on_jump_click()
            self._close_popover()

        def _on_space(_e=None):
            entry.insert(tk.INSERT, ":")
            return "break"

        entry.bind("<Return>", _do_jump)
        entry.bind("<space>", _on_space)
        entry.bind("<Shift-space>", _on_space)

        go_btn = GlassPillButton(
            row, "→", p, spec,
            command=_do_jump,
            variant="accent",
            width=30,
            height=26,
            font=self._font("body_bold"),
            parent_bg=surface,
        )
        go_btn.pack(side=tk.LEFT)

        tk.Label(
            pop.body,
            text="VD: 1:30 · 01:15:00 · 90s (Space → :)",
            bg=surface,
            fg=p.get("fg_secondary", p["disabled"]),
            font=self._font("caption"),
        ).pack(anchor=tk.W, pady=(5, 0))

        pop.show_above()
        entry.focus_set()

    def _open_speed_popover(self) -> None:
        if self._btn_speed is None:
            return
        self._hide_all_tooltips()
        self._close_popover()
        w = self.window
        p = self.palette
        spec = self.spec
        surface = p.get("surface_elevated", p["surface"])
        current = w.speed_var.get() if hasattr(w, "speed_var") else "1.0x"

        pop = GlassPopover(self._btn_speed, p, on_close=lambda: setattr(self, "_active_popover", None))
        self._active_popover = pop

        def _pick(rate_float: float) -> None:
            label = f"{rate_float}x"
            if hasattr(w, "speed_var"):
                w.speed_var.set(label)
            self.sync_speed(label)
            if hasattr(w, "on_rate_change") and w.on_rate_change:
                w.on_rate_change(rate_float)
            self._close_popover()

        for s in SPEED_OPTIONS:
            lbl = f"{s}x"
            btn = GlassPillButton(
                pop.body,
                lbl,
                p,
                spec,
                command=lambda val=s: _pick(val),
                variant="ghost",
                width=64,
                height=26,
                font=self._font("body_bold") if lbl == current else self._font("body"),
                parent_bg=surface,
            )
            btn.set_active(lbl == current)
            btn.pack(pady=1)

        pop.show_above()

    # ------------------------------------------------------------------
    # Callbacks bridging Glass widgets -> MainWindow
    # ------------------------------------------------------------------
    def _on_glass_seek(self, fraction: float) -> None:
        w = self.window
        dur = getattr(w, "_current_duration_ms", 0) or 0
        if dur > 0 and hasattr(w, "on_seek_request") and w.on_seek_request:
            target_ms = int(round(fraction * dur))
            w.on_seek_request(target_ms)

    def _on_glass_preview(self, fraction: float) -> None:
        w = self.window
        dur = getattr(w, "_current_duration_ms", 0) or 0
        if dur > 0 and hasattr(w, "_on_seek_preview"):
            w._on_seek_preview(int(round(fraction * dur)))

    def _on_glass_volume(self, volume: int) -> None:
        w = self.window
        if self._lbl_vol_pct is not None:
            try:
                self._lbl_vol_pct.configure(text=f"{volume}%")
            except Exception:
                pass
        if hasattr(w, "volume_scale"):
            try:
                w.volume_scale.set(volume)
            except Exception:
                pass
        if hasattr(w, "_on_volume_slide"):
            w._on_volume_slide(str(volume))

    # ------------------------------------------------------------------
    # State Sync APIs (called by MainWindow when GlassShell is active)
    # ------------------------------------------------------------------
    def _sync_initial_state(self) -> None:
        w = self.window
        if hasattr(w, "btn_toggle"):
            try:
                self.sync_playing_state(w.btn_toggle.cget("text") == "⏸")
            except Exception:
                pass
        if hasattr(w, "lbl_status"):
            try:
                self.sync_status(w.lbl_status.cget("text"))
            except Exception:
                pass
        if hasattr(w, "_privacy_enabled"):
            self.sync_privacy_state(bool(w._privacy_enabled))
        if hasattr(w, "devlog_var"):
            try:
                self.sync_devlog_state(bool(w.devlog_var.get()))
            except Exception:
                pass
        if hasattr(w, "_is_fullscreen"):
            self.sync_fullscreen_state(bool(w._is_fullscreen))
        if hasattr(w, "volume_scale"):
            try:
                self.sync_volume(int(float(w.volume_scale.get())))
            except Exception:
                pass

    def sync_playing_state(self, is_playing: bool) -> None:
        if self._btn_play_pause is not None:
            self._btn_play_pause.set_text("⏸" if is_playing else "▶")
            self._btn_play_pause.set_icon("pause" if is_playing else "play")

    def sync_progress(self, current_ms: int, duration_ms: int, cur_str: str, dur_str: str) -> None:
        if self._lbl_cur_time is not None:
            try:
                self._lbl_cur_time.configure(text=cur_str)
            except Exception:
                pass
        if self._lbl_dur_time is not None:
            try:
                self._lbl_dur_time.configure(text=dur_str)
            except Exception:
                pass
        if self._seekbar is not None and duration_ms > 0:
            self._seekbar.set_progress(current_ms / float(duration_ms))

    def sync_mute_state(self, is_muted: bool) -> None:
        if self._btn_mute is not None:
            self._btn_mute.set_text("🔇" if is_muted else "🔊")
            self._btn_mute.set_icon("mute" if is_muted else "volume")
            self._btn_mute.set_active(is_muted)

    def sync_volume(self, volume: int) -> None:
        if self._vol_slider is not None:
            self._vol_slider.set_volume(volume)
        if self._lbl_vol_pct is not None:
            try:
                self._lbl_vol_pct.configure(text=f"{int(volume)}%")
            except Exception:
                pass

    def sync_speed(self, speed_str: str) -> None:
        if self._btn_speed is not None:
            self._btn_speed.set_text(speed_str)

    def sync_loop_state(self, enabled: bool) -> None:
        if self._btn_loop is not None:
            self._btn_loop.set_active(bool(enabled))

    def sync_ab_state(self, state_str: str) -> None:
        if self._btn_ab is not None:
            active = state_str in ("A", "AB")
            self._btn_ab.set_active(active)
            self._btn_ab.set_text("A-" if state_str == "A" else "A-B")

    def sync_privacy_state(self, enabled: bool) -> None:
        if self._btn_privacy is not None:
            self._btn_privacy.set_active(bool(enabled))

    def sync_dev_mode(self, unlocked: bool) -> None:
        if self._btn_devlog is None:
            return
        try:
            if unlocked:
                if self._btn_devlog.winfo_manager() != "pack":
                    if self._btn_jump is not None and self._btn_jump.winfo_exists():
                        self._btn_devlog.pack(side=tk.LEFT, padx=(0, 6), before=self._btn_jump)
                    else:
                        self._btn_devlog.pack(side=tk.LEFT, padx=(0, 6))
            else:
                self._btn_devlog.pack_forget()
        except Exception:
            pass

    def sync_devlog_state(self, visible: bool) -> None:
        if self._btn_devlog is not None:
            self._btn_devlog.set_active(bool(visible))

    def sync_fullscreen_state(self, is_fullscreen: bool) -> None:
        if self._btn_fs is not None:
            self._btn_fs.set_active(bool(is_fullscreen))

    def sync_status(self, text: str) -> None:
        if self._lbl_status is not None:
            try:
                short = (text[:28] + "…") if len(text) > 29 else text
                self._lbl_status.configure(text=short)
            except Exception:
                pass

    def apply_tokens(self, palette: Dict[str, str], spec: ThemeStyleSpec) -> None:
        """Live re-theme all GlassShell floating capsules & 4x anti-aliased controls."""
        if not self.is_mounted:
            return
        self.palette = palette
        self.spec = spec
        bg = palette["bg"]
        surface = palette["surface"]
        entry_bg = palette["entry_bg"]
        entry_fg = palette["entry_fg"]
        fg_sec = palette.get("fg_secondary", palette["disabled"])

        for w in (self.header_bar, self.media_dock, getattr(self, "_header_left", None)):
            if w is not None:
                try:
                    w.configure(bg=bg)
                except Exception:
                    pass

        for cap in (
            getattr(self, "_omnibar_capsule", None),
            getattr(self, "_right_capsule", None),
            getattr(self, "_dock_capsule", None),
        ):
            if cap is not None:
                cap.apply_tokens(palette, parent_bg=bg)

        for w in (
            getattr(self, "_header_right", None),
            getattr(self, "_dock_card", None),
            getattr(self, "_timeline_row", None),
            getattr(self, "_dock_row", None),
            getattr(self, "_dock_left", None),
            getattr(self, "_dock_center", None),
            getattr(self, "_dock_right", None),
        ):
            if w is not None:
                try:
                    w.configure(bg=surface)
                except Exception:
                    pass

        if self._lbl_status is not None:
            try:
                self._lbl_status.configure(bg=bg, fg=fg_sec)
            except Exception:
                pass
        for lbl in (self._lbl_cur_time, self._lbl_dur_time, self._lbl_vol_pct):
            if lbl is not None:
                try:
                    lbl.configure(bg=surface, fg=fg_sec)
                except Exception:
                    pass

        if self._omnibar_entry is not None:
            try:
                self._omnibar_entry.configure(bg=entry_bg, fg=entry_fg, insertbackground=palette["accent"])
            except Exception:
                pass

        for btn in self._pill_buttons:
            if btn is self._btn_menu:
                parent_bg = bg
            elif btn in (getattr(self, "_btn_omni_play", None), getattr(self, "_omnibar_icon", None)):
                parent_bg = entry_bg
            else:
                parent_bg = surface
            btn.apply_tokens(palette, spec, parent_bg=parent_bg)

        if self._seekbar is not None:
            self._seekbar.apply_tokens(palette, spec, parent_bg=surface)
        if self._vol_slider is not None:
            self._vol_slider.apply_tokens(palette, spec, parent_bg=surface)

    def destroy(self, restore_classic: bool = True) -> None:
        """
        Completely destroy GlassShell widgets, popovers, tooltips, and menus (zero RAM leak),
        and optionally re-pack the classic chrome bars cleanly.
        """
        if self._destroyed:
            return
        self._destroyed = True
        self._mounted = False

        self._close_popover()

        for tip in list(self._tooltips):
            try:
                tip.destroy()
            except Exception:
                pass
        self._tooltips.clear()
        self._pill_buttons.clear()

        if self._unified_menu is not None:
            try:
                self._unified_menu.destroy()
            except Exception:
                pass
            self._unified_menu = None

        for container in (self.header_bar, self.media_dock):
            if container is not None:
                try:
                    if container.winfo_exists():
                        container.destroy()
                except Exception:
                    pass
        self.header_bar = None
        self.media_dock = None

        # Explicitly flush 4x anti-aliased PhotoImage cache for this Tk root (zero RAM leak)
        clear_shape_cache_for(getattr(self.window, "root", None))

        if restore_classic:
            w = self.window
            is_fs = bool(getattr(w, "_is_fullscreen", False))
            is_pip = bool(getattr(w, "_is_pip", False))
            try:
                if (
                    not is_fs
                    and not is_pip
                    and hasattr(w, "menu_bar")
                    and w.menu_bar
                    and w.menu_bar.winfo_exists()
                    and w.menu_bar.winfo_manager() != "pack"
                ):
                    w.menu_bar.pack(side=tk.TOP, fill=tk.X, before=w.main_container)
            except Exception:
                pass
            try:
                if hasattr(w, "url_bar") and w.url_bar and w.url_bar.winfo_exists():
                    if w.url_bar.winfo_manager() != "pack":
                        w.url_bar.pack(fill=tk.BOTH, expand=True)
            except Exception:
                pass
            try:
                if hasattr(w, "bottom_inner") and w.bottom_inner and w.bottom_inner.winfo_exists():
                    if w.bottom_inner.winfo_manager() != "pack":
                        w.bottom_inner.pack(fill=tk.BOTH, expand=True)
            except Exception:
                pass
