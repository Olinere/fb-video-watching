"""
Themed MenuBar for FB Video Watcher.
Provides a modern in-window desktop Menu Bar that harmonizes completely
with Dark and Light themes across pluggable UI styles ('classic', 'glass'),
eliminating the glaring white Win32 non-client menubar.
"""

import tkinter as tk
from typing import Optional, Dict, List

from main.design_tokens import (
    DEFAULT_STYLE_ID,
    ThemeStyleSpec,
    contrast_text_color,
    get_style_spec,
    is_light_palette,
)


class ThemedMenuBar(tk.Frame):
    """
    Sleek themed menu bar rendered in the window client area.
    Eliminates the glaring white Windows Win32 non-client menubar strip
    by drawing directly with the active design tokens.
    """

    def __init__(
        self,
        master: tk.Tk,
        colors: Dict[str, str],
        style_spec: Optional[ThemeStyleSpec] = None,
        **kwargs,
    ):
        self._style_spec: ThemeStyleSpec = style_spec or get_style_spec(DEFAULT_STYLE_ID)
        self.colors: Dict[str, str] = colors
        surface_col, _, border_col = self._resolve_chrome_colors(colors)
        metrics = self._style_spec.metrics

        super().__init__(master, bg=surface_col, bd=0, height=metrics.menubar_height, **kwargs)
        self._buttons: List[tk.Label] = []
        self._menus: Dict[tk.Label, tk.Menu] = {}
        self._btn_by_menu: Dict[tk.Menu, tk.Label] = {}
        self._active_btn: Optional[tk.Label] = None
        self._menu_open: bool = False

        # Bottom separator border
        self._sep = tk.Frame(self, bg=border_col, height=metrics.hairline_px)
        self._sep.pack(side=tk.BOTTOM, fill=tk.X)

        # Container for menu buttons
        self._btn_container = tk.Frame(self, bg=surface_col)
        self._btn_container.pack(side=tk.LEFT, fill=tk.Y)

        # Global click to close
        try:
            self._root_bind_id = master.bind("<Button-1>", self._on_root_click, add="+")
            self._esc_bind_id = master.bind("<Escape>", lambda e: self.close_active_menu(), add="+")
        except Exception:
            pass

    def _resolve_chrome_colors(self, colors: Dict[str, str]):
        """Resolve (surface, fg, border) with luminance-aware fallback from active style."""
        fallback_mode = "light" if is_light_palette(colors) else "dark"
        fallback = self._style_spec.palettes[fallback_mode]
        surface_col = colors.get("surface", fallback["surface"])
        fg_col = colors.get("fg", fallback["fg"])
        border_col = colors.get("separator", colors.get("border", fallback["border"]))
        return surface_col, fg_col, border_col

    def add_cascade(self, label: str, menu: tk.Menu, **kwargs) -> tk.Label:
        """Add a top-level cascade menu button to the menu bar."""
        surface_col, fg_col, _ = self._resolve_chrome_colors(self.colors)
        metrics = self._style_spec.metrics
        body_font = self._style_spec.typography.body

        btn = tk.Label(
            self._btn_container,
            text=f" {label} ",
            bg=surface_col,
            fg=fg_col,
            font=body_font,
            padx=metrics.menubar_pad_x,
            pady=metrics.menubar_pad_y,
            cursor="hand2",
        )
        btn.pack(side=tk.LEFT)
        self._buttons.append(btn)
        self._menus[btn] = menu
        self._btn_by_menu[menu] = btn

        self.style_menu(menu)

        btn.bind("<Enter>", lambda e, b=btn: self._on_btn_enter(b))
        btn.bind("<Leave>", lambda e, b=btn: self._on_btn_leave(b))
        btn.bind("<Button-1>", lambda e, b=btn: self._on_btn_click(b))
        return btn

    def style_menu(self, menu: tk.Menu) -> None:
        """Apply active theme palette and typography to a dropdown menu and its cascades."""
        if not menu or not isinstance(menu, tk.Menu):
            return
        try:
            fallback_mode = "light" if is_light_palette(self.colors) else "dark"
            fallback = self._style_spec.palettes[fallback_mode]
            accent = self.colors.get("accent", fallback["accent"])
            active_fg = self.colors.get("accent_fg") or contrast_text_color(accent)
            surface_col, fg_col, _ = self._resolve_chrome_colors(self.colors)
            menu.configure(
                bg=surface_col,
                fg=fg_col,
                activebackground=accent,
                activeforeground=active_fg,
                activeborderwidth=0,
                bd=1,
                relief=tk.SOLID,
                font=self._style_spec.typography.body,
            )
            last = menu.index("end")
            if last is not None:
                for i in range(last + 1):
                    try:
                        if menu.type(i) == "cascade":
                            sub_name = menu.entrycget(i, "menu")
                            if sub_name:
                                sub_menu = menu.nametowidget(sub_name)
                                self.style_menu(sub_menu)
                    except Exception:
                        pass
        except Exception:
            pass

    def _on_btn_enter(self, btn: tk.Label) -> None:
        if self._menu_open:
            if self._active_btn != btn:
                self._open_menu(btn)
        else:
            fallback_mode = "light" if is_light_palette(self.colors) else "dark"
            fallback = self._style_spec.palettes[fallback_mode]
            btn.configure(bg=self.colors.get("surface_variant", fallback["surface_variant"]))

    def _on_btn_leave(self, btn: tk.Label) -> None:
        if not self._menu_open or self._active_btn != btn:
            surface_col, fg_col, _ = self._resolve_chrome_colors(self.colors)
            btn.configure(bg=surface_col, fg=fg_col)

    def _on_btn_click(self, btn: tk.Label) -> None:
        if self._menu_open and self._active_btn == btn:
            self.close_active_menu()
        else:
            self._open_menu(btn)

    def _open_menu(self, btn: tk.Label) -> None:
        self.close_active_menu()
        menu = self._menus.get(btn)
        if not menu:
            return

        fallback_mode = "light" if is_light_palette(self.colors) else "dark"
        fallback = self._style_spec.palettes[fallback_mode]
        self._active_btn = btn
        self._menu_open = True
        btn.configure(
            bg=self.colors.get("surface_variant", fallback["surface_variant"]),
            fg=self.colors.get("accent", fallback["accent"]),
        )

        # Position right beneath the button
        try:
            x = btn.winfo_rootx()
            y = btn.winfo_rooty() + btn.winfo_height()
            menu.post(x, y)
        except Exception:
            pass

    def close_active_menu(self) -> None:
        """Close any currently open dropdown menu."""
        if self._active_btn:
            menu = self._menus.get(self._active_btn)
            if menu:
                try:
                    menu.unpost()
                except Exception:
                    pass
            surface_col, fg_col, _ = self._resolve_chrome_colors(self.colors)
            self._active_btn.configure(bg=surface_col, fg=fg_col)
            self._active_btn = None
        self._menu_open = False

    def _on_root_click(self, event) -> None:
        if self._menu_open:
            w = event.widget
            if w not in self._buttons and w != self and w != self._btn_container:
                self.close_active_menu()

    def apply_theme(
        self,
        colors: Dict[str, str],
        style_spec: Optional[ThemeStyleSpec] = None,
    ) -> None:
        """Dynamically re-theme menu bar, metrics, and all cascade dropdown menus."""
        if style_spec is not None:
            self._style_spec = style_spec
        self.colors = colors
        surface_col, fg_col, border_col = self._resolve_chrome_colors(colors)
        metrics = self._style_spec.metrics
        body_font = self._style_spec.typography.body

        self.configure(bg=surface_col, height=metrics.menubar_height)
        self._sep.configure(bg=border_col, height=metrics.hairline_px)
        self._btn_container.configure(bg=surface_col)
        for b in self._buttons:
            b.configure(
                bg=surface_col,
                fg=fg_col,
                font=body_font,
                padx=metrics.menubar_pad_x,
                pady=metrics.menubar_pad_y,
            )
            m = self._menus.get(b)
            if m:
                self.style_menu(m)

    def entryconfigure(self, *args, **kwargs) -> None:
        """Adapter method for menu entry configuration compatibility."""
        pass
