"""
Pluggable UI Style Renderer (Strategy Pattern) for MainWindow.

Delegates Classic vs Glass chrome presentation cleanly:
- ClassicStyleRenderer: Restores exact legacy Windows Fluent layout & labels.
- GlassStyleRenderer: Mounts the dedicated pure-vector GlassShell (Unified Cinema Header
  + Floating Omnibar + Single 3-Zone Floating Media Dock) and destroys it cleanly on switch
  or shutdown (0 RAM leak).
"""

from abc import ABC, abstractmethod
import tkinter as tk
from typing import Any, Dict, Optional

from main.design_tokens import ThemeStyleSpec, contrast_text_color
from main.gui.glass_shell import GlassShell


class BaseStyleRenderer(ABC):
    """Abstract Strategy interface for applying a ThemeStyleSpec onto MainWindow."""

    style_id: str = "classic"

    @abstractmethod
    def apply_main_window(
        self,
        window: Any,
        palette: Dict[str, str],
        spec: ThemeStyleSpec,
    ) -> None:
        """Apply chrome, surface styling, padding, and control presentation."""

    def apply_queue_panel(
        self,
        window: Any,
        palette: Dict[str, str],
        spec: ThemeStyleSpec,
    ) -> None:
        """Style queue/chapter Listboxes using active palette."""
        accent = palette.get("accent", "#4cc2ff")
        select_fg = palette.get("accent_fg") or contrast_text_color(accent)
        list_bg = palette.get("surface", palette.get("bg", "#202020"))
        list_fg = palette.get("fg", "#f0f0f0")
        border_col = palette.get("border", "#404040")
        body_font = spec.typography.body

        for attr_name in ("queue_list", "chapter_list"):
            lb = getattr(window, attr_name, None)
            if lb is None:
                continue
            try:
                if lb.winfo_exists():
                    lb.configure(
                        bg=list_bg,
                        fg=list_fg,
                        selectbackground=accent,
                        selectforeground=select_fg,
                        highlightbackground=border_col,
                        highlightcolor=accent,
                        highlightthickness=1 if spec.chrome.show_hairline_borders else 0,
                        bd=0 if spec.chrome.use_floating_cards else 1,
                        relief=tk.FLAT,
                        font=body_font,
                    )
            except Exception:
                pass

    def cleanup(self) -> None:
        """Release all transient resources created by this renderer (zero RAM leak)."""
        pass


class ClassicStyleRenderer(BaseStyleRenderer):
    """Restores exact legacy Windows Fluent layout and ensures classic bars are visible."""

    style_id: str = "classic"

    def apply_main_window(
        self,
        window: Any,
        palette: Dict[str, str],
        spec: ThemeStyleSpec,
    ) -> None:
        # Ensure outer wrappers use classic TFrame with zero outer margin
        for attr in ("main_container", "top_wrapper", "bottom_wrapper", "bottom_inner"):
            w = getattr(window, attr, None)
            if w is not None:
                try:
                    if w.winfo_exists():
                        w.configure(style="TFrame", padding=(0, 0))
                except Exception:
                    pass

        self.apply_queue_panel(window, palette, spec)


class GlassStyleRenderer(BaseStyleRenderer):
    """
    Mounts and manages the complete pure-vector GlassShell on MainWindow.
    Guarantees 0 RAM leak by destroying GlassShell completely on cleanup().
    """

    style_id: str = "glass"

    def __init__(self) -> None:
        self.shell: Optional[GlassShell] = None

    def apply_main_window(
        self,
        window: Any,
        palette: Dict[str, str],
        spec: ThemeStyleSpec,
    ) -> None:
        for attr in ("main_container", "top_wrapper", "bottom_wrapper"):
            w = getattr(window, attr, None)
            if w is not None:
                try:
                    if w.winfo_exists():
                        w.configure(style="Glass.TFrame", padding=(0, 0))
                except Exception:
                    pass

        if self.shell is None or not self.shell.is_mounted:
            self.shell = GlassShell(window, palette, spec)
            self.shell.mount()
        else:
            self.shell.apply_tokens(palette, spec)

        self.apply_queue_panel(window, palette, spec)

    def cleanup(self) -> None:
        """Destroy GlassShell and restore classic chrome bars cleanly."""
        if self.shell is not None:
            shell = self.shell
            self.shell = None
            shell.destroy(restore_classic=True)


def create_style_renderer(style_id: str) -> BaseStyleRenderer:
    """Factory returning the StyleRenderer strategy matching style_id."""
    if (style_id or "").strip().lower() == "glass":
        return GlassStyleRenderer()
    return ClassicStyleRenderer()
