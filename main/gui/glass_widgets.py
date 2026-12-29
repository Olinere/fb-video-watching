"""
Anti-aliased Liquid Glass UI Primitives built on native tk.Canvas + Pillow 4x
supersampled glass capsules and SF-style uniform-stroke icons.

Memory & Lifecycle guarantees:
- _RootShapeCache is scoped per Tk root (WeakKeyDictionary) with a strict LRU cap (96)
  and automatic cleanup on root <Destroy> and GlassShell.destroy().
- Each widget holds a strong reference to its active PhotoImage so LRU eviction never
  blanks visible controls.
- GlassPopover starts withdrawn and only deiconifies when its host window is visible,
  guaranteeing 100% silent unit tests with zero popup flashes.
"""

from collections import OrderedDict
import tkinter as tk
from typing import Callable, Dict, Optional, Tuple
import weakref

from main.design_tokens import ThemeStyleSpec, contrast_text_color
from main.platform_utils import set_windows_backdrop, set_windows_rounded_corners

try:
    from PIL import Image, ImageDraw, ImageTk
    from main.gui.glass_painter import (
        render_glass_capsule,
        render_glass_icon_button,
    )
    _HAS_PIL = True
except Exception:
    _HAS_PIL = False


# ---------------------------------------------------------------------------
# Root-scoped 4x Supersampled Anti-Aliased Shape Cache (Zero Multi-Root TclError)
# ---------------------------------------------------------------------------
class _RootShapeCache:
    """Bounded LRU cache of 4x supersampled anti-aliased PhotoImages for one Tk root."""

    MAX_ENTRIES = 96

    def __init__(self, master: tk.Misc):
        self._master = master
        self._cache: "OrderedDict[Tuple, object]" = OrderedDict()

    def clear(self) -> None:
        self._cache.clear()

    def __len__(self) -> int:
        return len(self._cache)

    def _put(self, key: Tuple, photo: object) -> object:
        self._cache[key] = photo
        while len(self._cache) > self.MAX_ENTRIES:
            self._cache.popitem(last=False)
        return photo

    def get_capsule(
        self,
        w: int,
        h: int,
        radius: int,
        fill_top: str,
        fill_bottom: str,
        specular_top: str,
        border_bottom: str,
        parent_bg: str,
        shadow_color: Optional[str] = None,
        shadow_pad: int = 0,
    ):
        if not _HAS_PIL or w < 6 or h < 6:
            return None
        key = (
            "capsule", w, h, radius, fill_top, fill_bottom,
            specular_top, border_bottom, parent_bg, shadow_color, shadow_pad,
        )
        img = self._cache.get(key)
        if img is not None:
            self._cache.move_to_end(key)
            return img
        try:
            pil_img = render_glass_capsule(
                w, h, radius, fill_top, fill_bottom,
                specular_top, border_bottom, parent_bg,
                shadow_color=shadow_color, shadow_pad=shadow_pad,
            )
            photo = ImageTk.PhotoImage(pil_img, master=self._master)
        except Exception:
            return None
        return self._put(key, photo)

    def get_icon_button(
        self,
        w: int,
        h: int,
        radius: int,
        fill_top: Optional[str],
        fill_bottom: Optional[str],
        specular_top: Optional[str],
        border_bottom: Optional[str],
        parent_bg: str,
        icon_name: Optional[str],
        icon_size: float,
        icon_color: str,
        shadow_color: Optional[str] = None,
        shadow_pad: int = 0,
    ):
        if not _HAS_PIL or w < 4 or h < 4:
            return None
        key = (
            "btn", w, h, radius, fill_top, fill_bottom, specular_top,
            border_bottom, parent_bg, icon_name, icon_size, icon_color,
            shadow_color, shadow_pad,
        )
        img = self._cache.get(key)
        if img is not None:
            self._cache.move_to_end(key)
            return img
        try:
            pil_img = render_glass_icon_button(
                w, h, radius, fill_top, fill_bottom, specular_top,
                border_bottom, parent_bg, icon_name, icon_size, icon_color,
                shadow_color=shadow_color, shadow_pad=shadow_pad,
            )
            photo = ImageTk.PhotoImage(pil_img, master=self._master)
        except Exception:
            return None
        return self._put(key, photo)

    def get_circle(
        self,
        diameter: int,
        fill: str,
        outline: str,
        parent_bg: str,
        border_width: int = 2,
    ):
        if not _HAS_PIL or diameter < 4:
            return None
        key = ("circle", diameter, fill, outline, parent_bg, border_width)
        img = self._cache.get(key)
        if img is not None:
            self._cache.move_to_end(key)
            return img
        ss = 4
        sd = diameter * ss
        bw = max(1, border_width * ss) if outline else 0
        try:
            canvas_img = Image.new("RGBA", (sd, sd), parent_bg)
            draw = ImageDraw.Draw(canvas_img)
            inset = ss // 2
            draw.ellipse(
                [inset, inset, sd - inset - 1, sd - inset - 1],
                fill=fill,
                outline=outline if outline else None,
                width=bw,
            )
            resample = getattr(Image, "Resampling", Image).LANCZOS
            down = canvas_img.resize((diameter, diameter), resample)
            photo = ImageTk.PhotoImage(down, master=self._master)
        except Exception:
            return None
        return self._put(key, photo)


_ROOT_CACHES: "weakref.WeakKeyDictionary[tk.Misc, _RootShapeCache]" = weakref.WeakKeyDictionary()


def get_shape_cache_for(widget: tk.Misc) -> Optional[_RootShapeCache]:
    """Return the root-scoped shape cache for widget's toplevel Tk root."""
    try:
        root = widget.winfo_toplevel()
    except Exception:
        return None
    cache = _ROOT_CACHES.get(root)
    if cache is None:
        cache = _RootShapeCache(root)
        _ROOT_CACHES[root] = cache
        try:
            root.bind("<Destroy>", lambda _e, r=root: clear_shape_cache_for(r), add="+")
        except Exception:
            pass
    return cache


def clear_shape_cache_for(root: Optional[tk.Misc]) -> None:
    """Explicitly clear and release all cached PhotoImages for a Tk root."""
    if root is None:
        return
    try:
        cache = _ROOT_CACHES.pop(root, None)
        if cache is not None:
            cache.clear()
    except Exception:
        pass


def _is_host_visible(widget: tk.Misc) -> bool:
    """Return True only if widget's host toplevel is mapped (not withdrawn in silent tests)."""
    try:
        top = widget.winfo_toplevel()
        return str(top.state()) != "withdrawn"
    except Exception:
        return False


def draw_rounded_rect(
    canvas: tk.Canvas,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    radius: float,
    **kwargs,
) -> int:
    """Fallback rounded rectangle drawn via smooth tk.Canvas polygon."""
    w = max(0.0, x2 - x1)
    h = max(0.0, y2 - y1)
    r = max(0.0, min(radius, w / 2.0, h / 2.0))
    points = [
        x1 + r, y1, x1 + r, y1,
        x2 - r, y1, x2 - r, y1,
        x2, y1, x2, y1 + r, x2, y1 + r,
        x2, y2 - r, x2, y2 - r, x2, y2,
        x2 - r, y2, x2 - r, y2,
        x1 + r, y2, x1 + r, y2,
        x1, y2, x1, y2 - r, x1, y2 - r,
        x1, y1 + r, x1, y1 + r, x1, y1,
    ]
    return canvas.create_polygon(points, smooth=True, **kwargs)


class GlassCapsuleFrame(tk.Canvas):
    """
    True 4x anti-aliased rounded Liquid Glass floating container.
    Eliminates sharp 90-degree tk.Frame borders by rendering a curved frosted
    glass capsule with specular top rim + soft drop shadow behind `self.content`.
    """

    def __init__(
        self,
        master: tk.Widget,
        palette: Dict[str, str],
        radius: int = 19,
        pad_x: int = 12,
        pad_y: int = 6,
        shadow_pad: int = 3,
        parent_bg: Optional[str] = None,
        fill_top_key: str = "glass_capsule_top",
        fill_bottom_key: str = "glass_capsule_bottom",
        content_bg_key: str = "surface",
        height: Optional[int] = None,
        width: Optional[int] = None,
    ):
        self._palette = palette
        self._radius = radius
        self._pad_x = pad_x
        self._pad_y = pad_y
        self._shadow_pad = shadow_pad
        self._parent_bg = parent_bg or palette.get("bg", "#0b0c0e")
        self._fill_top_key = fill_top_key
        self._fill_bottom_key = fill_bottom_key
        self._content_bg_key = content_bg_key
        self._border_override: Optional[str] = None
        self._bg_photo = None
        self._last_size: Tuple[int, int] = (0, 0)

        canvas_kwargs = {
            "bg": self._parent_bg,
            "highlightthickness": 0,
            "bd": 0,
        }
        if height is not None:
            canvas_kwargs["height"] = height
        if width is not None:
            canvas_kwargs["width"] = width

        super().__init__(master, **canvas_kwargs)

        inner_bg = palette.get(content_bg_key, palette.get("surface", "#17191e"))
        self.content = tk.Frame(self, bg=inner_bg, bd=0, highlightthickness=0)
        self._win_id = self.create_window(0, 0, window=self.content, anchor=tk.NW)
        self.bind("<Configure>", self._on_configure)

    def set_border_accent(self, color: Optional[str]) -> None:
        if color != self._border_override:
            self._border_override = color
            self._redraw(force=True)

    def apply_tokens(self, palette: Dict[str, str], parent_bg: Optional[str] = None) -> None:
        self._palette = palette
        self._parent_bg = parent_bg or palette.get("bg", "#0b0c0e")
        inner_bg = palette.get(self._content_bg_key, palette.get("surface", "#17191e"))
        try:
            self.configure(bg=self._parent_bg)
            self.content.configure(bg=inner_bg)
        except Exception:
            pass
        self._redraw(force=True)

    def _on_configure(self, event: tk.Event) -> None:
        w, h = int(event.width), int(event.height)
        if w < 10 or h < 10:
            return
        sp = self._shadow_pad
        ix = sp + self._pad_x
        iy = max(2, sp // 2) + self._pad_y
        cw = max(1, w - 2 * ix)
        ch = max(1, h - (iy + sp + self._pad_y))
        try:
            self.coords(self._win_id, ix, iy)
            self.itemconfigure(self._win_id, width=cw, height=ch)
        except Exception:
            pass
        self._redraw(w=w, h=h)

    def _redraw(self, w: Optional[int] = None, h: Optional[int] = None, force: bool = False) -> None:
        try:
            if not self.winfo_exists():
                return
            rw = w if w is not None else int(self.winfo_width())
            rh = h if h is not None else int(self.winfo_height())
            if rw < 10 or rh < 10:
                return
            if not force and (rw, rh) == self._last_size and self._bg_photo is not None:
                return
            self._last_size = (rw, rh)

            p = self._palette
            f_top = p.get(self._fill_top_key, p.get("surface", "#17191e"))
            f_bot = p.get(self._fill_bottom_key, p.get("surface", "#17191e"))
            spec_top = self._border_override or p.get("glass_specular_top", p.get("border", "#2c303a"))
            b_bot = self._border_override or p.get("glass_specular_bottom", p.get("border", "#2c303a"))
            sh_col = p.get("glass_shadow")

            self.delete("bg_capsule")
            self._bg_photo = None
            cache = get_shape_cache_for(self)
            photo = (
                cache.get_capsule(
                    rw, rh, self._radius,
                    f_top, f_bot, spec_top, b_bot,
                    self._parent_bg,
                    shadow_color=sh_col,
                    shadow_pad=self._shadow_pad,
                )
                if cache is not None
                else None
            )
            if photo is not None:
                self._bg_photo = photo
                self.create_image(0, 0, image=photo, anchor=tk.NW, tags="bg_capsule")
                self.tag_lower("bg_capsule")
            else:
                draw_rounded_rect(
                    self, 1, 1, rw - 1, rh - 1, radius=self._radius,
                    fill=f_top, outline=b_bot, width=1, tags="bg_capsule",
                )
                self.tag_lower("bg_capsule")
        except Exception:
            pass


class GlassPillButton(tk.Canvas):
    """
    Retina-smooth 4x anti-aliased Liquid Glass circular / pill button.

    Variants:
        - 'hero': Iconic luminous circular Play/Pause button (pearl white in dark mode, obsidian in light)
        - 'glass': Standalone floating frosted glass circle with soft drop shadow (e.g. Menu ☰)
        - 'surface': Frosted glass pill with specular rim (e.g. Speed chip 1.0x)
        - 'accent': Sapphire accent pill/circle
        - 'ghost': Translucent mist icon that blooms into a frosted glass circle on hover
    """

    def __init__(
        self,
        master: tk.Widget,
        text: str,
        palette: Dict[str, str],
        spec: ThemeStyleSpec,
        command: Optional[Callable[[], None]] = None,
        variant: str = "ghost",
        width: Optional[int] = None,
        height: Optional[int] = None,
        font: Optional[Tuple] = None,
        parent_bg: Optional[str] = None,
        right_click_command: Optional[Callable[[tk.Event], None]] = None,
        icon: Optional[str] = None,
        icon_size: int = 15,
        icon_font: Optional[Tuple[str, int]] = None,
        anchor: str = tk.CENTER,
        radius: Optional[int] = None,
    ):
        self._text = text
        self._icon = icon
        self._icon_size = float(icon_size)
        self._icon_font = icon_font
        self._anchor = anchor
        self._custom_radius = radius
        self._palette = palette
        self._spec = spec
        self._command = command
        self._right_click_command = right_click_command
        self._variant = variant
        self._font = font or spec.typography.body
        self._parent_bg = parent_bg or palette.get("surface", palette.get("bg", "#17191e"))
        self._hovered = False
        self._pressed = False
        self._active = False
        self._disabled = False
        self._bg_photo = None

        metrics = spec.metrics
        btn_h = height or metrics.icon_btn_size
        btn_w = width or metrics.icon_btn_size

        super().__init__(
            master,
            width=btn_w,
            height=btn_h,
            bg=self._parent_bg,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )

        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<ButtonPress-1>", self._on_press)
        self.bind("<ButtonRelease-1>", self._on_release)
        self.bind("<Configure>", lambda _e: self._redraw())
        if right_click_command is not None:
            self.bind("<Button-3>", self._on_right_click)

        self._redraw()

    def set_text(self, text: str) -> None:
        if text != self._text:
            self._text = text
            self._redraw()

    def set_icon(self, icon: Optional[str]) -> None:
        if icon != self._icon:
            self._icon = icon
            self._redraw()

    def set_active(self, active: bool) -> None:
        if bool(active) != self._active:
            self._active = bool(active)
            self._redraw()

    def set_disabled(self, disabled: bool) -> None:
        if bool(disabled) != self._disabled:
            self._disabled = bool(disabled)
            self.configure(cursor="" if self._disabled else "hand2")
            self._redraw()

    def apply_tokens(
        self,
        palette: Dict[str, str],
        spec: ThemeStyleSpec,
        parent_bg: Optional[str] = None,
    ) -> None:
        self._palette = palette
        self._spec = spec
        if parent_bg is not None:
            self._parent_bg = parent_bg
        else:
            self._parent_bg = palette.get("surface", palette.get("bg", "#17191e"))
        try:
            self.configure(bg=self._parent_bg)
        except Exception:
            pass
        self._redraw()

    def _resolve_colors(self) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[str], str, int]:
        """Return (fill_top, fill_bottom, border_bottom, specular_top, fg, shadow_pad)."""
        p = self._palette
        if self._disabled:
            return None, None, None, None, p.get("disabled", "#5d6370"), 0

        spec_rim = p.get("glass_specular_top")
        border_bot = p.get("glass_specular_bottom", p.get("border", "#2c303a"))

        if self._variant == "hero":
            if self._hovered and not self._pressed:
                f_top = p.get("glass_hero_hover_top", "#ffffff")
                f_bot = p.get("glass_hero_hover_bottom", "#f0f3f8")
            else:
                f_top = p.get("glass_hero_top", "#ffffff")
                f_bot = p.get("glass_hero_bottom", "#e2e6ee")
            fg = p.get("glass_hero_fg", contrast_text_color(f_bot))
            return f_top, f_bot, border_bot, "#ffffff", fg, 2

        if self._variant == "accent":
            f_top = p.get("accent_hover", "#3399ff") if (self._hovered and not self._pressed) else p.get("accent", "#0a84ff")
            f_bot = p.get("accent", "#0a84ff")
            fg = p.get("accent_fg", "#ffffff")
            return f_top, f_bot, f_bot, "#8ac7ff", fg, 1

        if self._active:
            f_top = p.get("glass_pill_hover_top", p.get("surface_variant", "#292d36"))
            f_bot = p.get("glass_pill_hover_bottom", p.get("surface_elevated", "#20232a"))
            accent = p.get("accent", "#0a84ff")
            return f_top, f_bot, accent, p.get("accent_hover", accent), accent, 0

        if self._variant == "glass":
            if self._pressed:
                f_top = p.get("surface_variant", "#292d36")
                f_bot = p.get("surface", "#17191e")
            elif self._hovered:
                f_top = p.get("glass_pill_hover_top", "#343944")
                f_bot = p.get("glass_pill_hover_bottom", "#242830")
            else:
                f_top = p.get("glass_capsule_top", "#21242b")
                f_bot = p.get("glass_capsule_bottom", "#15171c")
            fg = p.get("glass_icon_hover", "#ffffff") if self._hovered else p.get("glass_icon_rest", "#9aa2b1")
            return f_top, f_bot, border_bot, spec_rim, fg, 3

        if self._variant == "surface":
            if self._pressed:
                f_top = p.get("surface_variant", "#292d36")
                f_bot = p.get("surface", "#17191e")
            elif self._hovered:
                f_top = p.get("glass_pill_hover_top", "#343944")
                f_bot = p.get("glass_pill_hover_bottom", "#242830")
            else:
                f_top = p.get("glass_pill_top", "#272b33")
                f_bot = p.get("glass_pill_bottom", "#1b1e24")
            fg = p.get("glass_icon_hover", "#ffffff") if self._hovered else p.get("fg", "#f2f4f8")
            return f_top, f_bot, border_bot, spec_rim, fg, 0

        # Default: 'ghost'
        if self._pressed:
            f_top = p.get("surface_variant", "#292d36")
            f_bot = p.get("surface", "#17191e")
            return f_top, f_bot, border_bot, spec_rim, p.get("glass_icon_hover", "#ffffff"), 0
        if self._hovered:
            f_top = p.get("glass_pill_hover_top", "#343944")
            f_bot = p.get("glass_pill_hover_bottom", "#242830")
            return f_top, f_bot, border_bot, spec_rim, p.get("glass_icon_hover", "#ffffff"), 0

        fg = p.get("glass_icon_rest", p.get("fg_secondary", "#9aa2b1"))
        return None, None, None, None, fg, 0

    def _redraw(self) -> None:
        try:
            if not self.winfo_exists():
                return
            self.delete("all")
            self._bg_photo = None
            w = max(int(self.winfo_width()), int(self.cget("width")))
            h = max(int(self.winfo_height()), int(self.cget("height")))
            fill_top, fill_bot, border_bot, spec_top, fg, sh_pad = self._resolve_colors()
            radius = self._custom_radius if self._custom_radius is not None else min(w, h) // 2

            cache = get_shape_cache_for(self)
            # Composite pill + 4x SF icon in ONE Retina-smooth pass whenever icon is set
            if self._icon and cache is not None:
                photo = cache.get_icon_button(
                    w, h, radius,
                    fill_top, fill_bot, spec_top, border_bot,
                    self._parent_bg,
                    icon_name=self._icon,
                    icon_size=self._icon_size,
                    icon_color=fg,
                    shadow_color=self._palette.get("glass_shadow") if sh_pad > 0 else None,
                    shadow_pad=sh_pad,
                )
                if photo is not None:
                    self._bg_photo = photo
                    self.create_image(0, 0, image=photo, anchor=tk.NW)
                    return

            # Text-based pill (e.g. '1.0x', '-10s', '+10s', 'A-B', menu category labels)
            if (fill_top or border_bot) and cache is not None:
                photo = cache.get_icon_button(
                    w, h, radius,
                    fill_top, fill_bot, spec_top, border_bot,
                    self._parent_bg,
                    icon_name=None,
                    icon_size=0,
                    icon_color=fg,
                    shadow_color=self._palette.get("glass_shadow") if sh_pad > 0 else None,
                    shadow_pad=sh_pad,
                )
                if photo is not None:
                    self._bg_photo = photo
                    self.create_image(0, 0, image=photo, anchor=tk.NW)
            elif fill_top or border_bot:
                draw_rounded_rect(
                    self, 1, 1, w - 1, h - 1, radius=radius,
                    fill=fill_top or "", outline=border_bot or "", width=1 if border_bot else 0,
                )

            tx = 12.0 if self._anchor == tk.W else (w / 2.0)
            self.create_text(
                tx,
                h / 2.0,
                text=self._text,
                fill=fg,
                font=self._font,
                anchor=self._anchor,
            )
        except Exception:
            pass

    def _on_enter(self, _e=None) -> None:
        if not self._disabled:
            self._hovered = True
            self._redraw()

    def _on_leave(self, _e=None) -> None:
        self._hovered = False
        self._pressed = False
        self._redraw()

    def _on_press(self, _e=None) -> None:
        if not self._disabled:
            self._pressed = True
            self._redraw()

    def _on_release(self, _e=None) -> None:
        was_pressed = self._pressed
        self._pressed = False
        self._redraw()
        if was_pressed and self._hovered and not self._disabled and self._command:
            self._command()

    def _on_right_click(self, event: tk.Event) -> None:
        if not self._disabled and self._right_click_command:
            self._right_click_command(event)


class GlassSeekBar(tk.Canvas):
    """Cinema-grade timeline scrub bar with 4x anti-aliased glowing thumb on hover."""

    def __init__(
        self,
        master: tk.Widget,
        palette: Dict[str, str],
        spec: ThemeStyleSpec,
        on_seek: Optional[Callable[[float], None]] = None,
        on_preview: Optional[Callable[[float], None]] = None,
        parent_bg: Optional[str] = None,
    ):
        self._palette = palette
        self._spec = spec
        self._on_seek = on_seek
        self._on_preview = on_preview
        self._parent_bg = parent_bg or palette.get("surface", "#17191e")
        self._fraction: float = 0.0
        self._hovered: bool = False
        self._dragging: bool = False
        self._thumb_photo = None

        super().__init__(
            master,
            height=spec.metrics.seekbar_height,
            bg=self._parent_bg,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )

        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<ButtonPress-1>", self._on_press)
        self.bind("<B1-Motion>", self._on_drag)
        self.bind("<ButtonRelease-1>", self._on_release)
        self.bind("<Configure>", lambda _e: self._redraw())
        self._redraw()

    @property
    def is_dragging(self) -> bool:
        return self._dragging

    def set_progress(self, fraction: float) -> None:
        if self._dragging:
            return
        clamped = max(0.0, min(1.0, float(fraction)))
        if abs(clamped - self._fraction) > 1e-4 or clamped in (0.0, 1.0):
            self._fraction = clamped
            self._redraw()

    def apply_tokens(
        self,
        palette: Dict[str, str],
        spec: ThemeStyleSpec,
        parent_bg: Optional[str] = None,
    ) -> None:
        self._palette = palette
        self._spec = spec
        self._parent_bg = parent_bg or palette.get("surface", "#17191e")
        try:
            self.configure(bg=self._parent_bg)
        except Exception:
            pass
        self._redraw()

    def _x_to_fraction(self, x: float) -> float:
        w = max(1.0, float(self.winfo_width()))
        pad = float(self._spec.metrics.seekbar_thumb_r + 2)
        usable = max(1.0, w - 2.0 * pad)
        return max(0.0, min(1.0, (x - pad) / usable))

    def _redraw(self) -> None:
        try:
            if not self.winfo_exists():
                return
            self.delete("all")
            self._thumb_photo = None
            w = max(20, int(self.winfo_width()))
            h = max(12, int(self.winfo_height()))
            metrics = self._spec.metrics
            pad = metrics.seekbar_thumb_r + 2
            cy = h / 2.0
            track_h = metrics.seekbar_hover_px if (self._hovered or self._dragging) else metrics.seekbar_track_px
            half_t = track_h / 2.0

            x_left = pad
            x_right = max(x_left + 4, w - pad)
            x_fill = x_left + (x_right - x_left) * self._fraction

            track_col = self._palette.get("surface_variant", "#292d36")
            accent_col = self._palette.get("accent", "#0a84ff")
            hover_col = self._palette.get("accent_hover", "#3399ff")

            draw_rounded_rect(
                self, x_left, cy - half_t, x_right, cy + half_t,
                radius=half_t, fill=track_col, outline="",
            )
            if x_fill > x_left + 1:
                draw_rounded_rect(
                    self, x_left, cy - half_t, x_fill, cy + half_t,
                    radius=half_t,
                    fill=hover_col if (self._hovered or self._dragging) else accent_col,
                    outline="",
                )

            if self._hovered or self._dragging:
                r = metrics.seekbar_thumb_r + (1 if self._dragging else 0)
                diam = r * 2 + 2
                cache = get_shape_cache_for(self)
                photo = (
                    cache.get_circle(diam, "#ffffff", accent_col, self._parent_bg, border_width=2)
                    if cache is not None
                    else None
                )
                if photo is not None:
                    self._thumb_photo = photo
                    self.create_image(x_fill, cy, image=photo, anchor=tk.CENTER)
                else:
                    self.create_oval(
                        x_fill - r, cy - r, x_fill + r, cy + r,
                        fill="#ffffff", outline=accent_col, width=2,
                    )
        except Exception:
            pass

    def _on_enter(self, _e=None) -> None:
        self._hovered = True
        self._redraw()

    def _on_leave(self, _e=None) -> None:
        self._hovered = False
        self._redraw()

    def _on_press(self, event: tk.Event) -> None:
        self._dragging = True
        self._fraction = self._x_to_fraction(event.x)
        self._redraw()
        if self._on_preview:
            self._on_preview(self._fraction)

    def _on_drag(self, event: tk.Event) -> None:
        if not self._dragging:
            return
        self._fraction = self._x_to_fraction(event.x)
        self._redraw()
        if self._on_preview:
            self._on_preview(self._fraction)

    def _on_release(self, event: tk.Event) -> None:
        if not self._dragging:
            return
        self._fraction = self._x_to_fraction(event.x)
        self._dragging = False
        self._redraw()
        if self._on_seek:
            self._on_seek(self._fraction)


class GlassVolumeSlider(tk.Canvas):
    """Compact sleek horizontal volume slider (0..150) with 4x anti-aliased thumb."""

    def __init__(
        self,
        master: tk.Widget,
        palette: Dict[str, str],
        spec: ThemeStyleSpec,
        initial_volume: int = 80,
        max_volume: int = 150,
        on_change: Optional[Callable[[int], None]] = None,
        parent_bg: Optional[str] = None,
    ):
        self._palette = palette
        self._spec = spec
        self._max_volume = max(1, int(max_volume))
        self._volume = max(0, min(self._max_volume, int(initial_volume)))
        self._on_change = on_change
        self._parent_bg = parent_bg or palette.get("surface", "#17191e")
        self._hovered = False
        self._dragging = False
        self._thumb_photo = None

        super().__init__(
            master,
            width=spec.metrics.volume_width,
            height=spec.metrics.volume_height,
            bg=self._parent_bg,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )

        self.bind("<Enter>", lambda _e: self._set_hover(True))
        self.bind("<Leave>", lambda _e: self._set_hover(False))
        self.bind("<ButtonPress-1>", self._on_press)
        self.bind("<B1-Motion>", self._on_drag)
        self.bind("<ButtonRelease-1>", self._on_release)
        self.bind("<Configure>", lambda _e: self._redraw())
        self._redraw()

    def set_volume(self, volume: int) -> None:
        if self._dragging:
            return
        clamped = max(0, min(self._max_volume, int(volume)))
        if clamped != self._volume:
            self._volume = clamped
            self._redraw()

    def apply_tokens(
        self,
        palette: Dict[str, str],
        spec: ThemeStyleSpec,
        parent_bg: Optional[str] = None,
    ) -> None:
        self._palette = palette
        self._spec = spec
        self._parent_bg = parent_bg or palette.get("surface", "#17191e")
        try:
            self.configure(bg=self._parent_bg)
        except Exception:
            pass
        self._redraw()

    def _set_hover(self, state: bool) -> None:
        self._hovered = state
        self._redraw()

    def _x_to_volume(self, x: float) -> int:
        w = max(1.0, float(self.winfo_width()))
        pad = 6.0
        usable = max(1.0, w - 2.0 * pad)
        frac = max(0.0, min(1.0, (x - pad) / usable))
        return int(round(frac * self._max_volume))

    def _redraw(self) -> None:
        try:
            if not self.winfo_exists():
                return
            self.delete("all")
            self._thumb_photo = None
            w = max(24, int(self.winfo_width()))
            h = max(12, int(self.winfo_height()))
            pad = 6
            cy = h / 2.0
            half_t = 2.5 if (self._hovered or self._dragging) else 2.0
            frac = self._volume / float(self._max_volume)

            x_left = pad
            x_right = max(x_left + 4, w - pad)
            x_fill = x_left + (x_right - x_left) * frac

            track_col = self._palette.get("surface_variant", "#292d36")
            fill_col = self._palette.get("fg", "#f2f4f8") if not self._hovered else self._palette.get("accent", "#0a84ff")

            draw_rounded_rect(
                self, x_left, cy - half_t, x_right, cy + half_t,
                radius=half_t, fill=track_col, outline="",
            )
            if x_fill > x_left + 1:
                draw_rounded_rect(
                    self, x_left, cy - half_t, x_fill, cy + half_t,
                    radius=half_t, fill=fill_col, outline="",
                )
            diam = 12 if (self._hovered or self._dragging) else 10
            cache = get_shape_cache_for(self)
            photo = (
                cache.get_circle(diam, "#ffffff", fill_col, self._parent_bg, border_width=1)
                if cache is not None
                else None
            )
            if photo is not None:
                self._thumb_photo = photo
                self.create_image(x_fill, cy, image=photo, anchor=tk.CENTER)
            else:
                r = diam // 2
                self.create_oval(
                    x_fill - r, cy - r, x_fill + r, cy + r,
                    fill="#ffffff", outline=fill_col, width=1.5,
                )
        except Exception:
            pass

    def _emit(self, x: float) -> None:
        vol = self._x_to_volume(x)
        if vol != self._volume:
            self._volume = vol
            self._redraw()
            if self._on_change:
                self._on_change(vol)

    def _on_press(self, event: tk.Event) -> None:
        self._dragging = True
        self._emit(event.x)

    def _on_drag(self, event: tk.Event) -> None:
        if self._dragging:
            self._emit(event.x)

    def _on_release(self, event: tk.Event) -> None:
        if self._dragging:
            self._emit(event.x)
            self._dragging = False
            self._redraw()


class GlassPopover:
    """
    Lightweight self-destroying floating popover with native Windows 11 rounded corners,
    frosted translucency (-alpha 0.95), and 100% silent test behavior.
    """

    def __init__(
        self,
        anchor: tk.Widget,
        palette: Dict[str, str],
        on_close: Optional[Callable[[], None]] = None,
        pad_x: int = 10,
        pad_y: int = 8,
    ):
        self.anchor = anchor
        self.on_close = on_close
        self.top = tk.Toplevel(anchor)
        self.top.withdraw()
        self.top.wm_overrideredirect(True)
        try:
            self.top.attributes("-topmost", True)
        except Exception:
            pass

        border_col = palette.get("glass_specular_top", palette.get("border", "#2c303a"))
        surface_col = palette.get("surface_elevated", palette.get("surface", "#20232a"))

        self.outer = tk.Frame(self.top, bg=border_col, padx=1, pady=1)
        self.outer.pack(fill=tk.BOTH, expand=True)
        self.body = tk.Frame(self.outer, bg=surface_col, padx=pad_x, pady=pad_y)
        self.body.pack(fill=tk.BOTH, expand=True)

        self.top.bind("<Escape>", lambda _e: self.destroy())
        self.top.bind("<FocusOut>", self._on_focus_out)

    def _reveal_if_host_visible(self, x: int, y: int) -> None:
        self.top.geometry(f"+{x}+{y}")
        if _is_host_visible(self.anchor):
            try:
                self.top.attributes("-alpha", 0.90)
            except Exception:
                pass
            set_windows_rounded_corners(self.top, rounded=True)
            set_windows_backdrop(self.top, "acrylic")
            self.top.deiconify()
            self.top.lift()
            self.top.focus_force()

    def show_above(self, offset_y: int = 8) -> None:
        try:
            self.top.update_idletasks()
            pw = self.top.winfo_reqwidth()
            ph = self.top.winfo_reqheight()
            ax = self.anchor.winfo_rootx()
            ay = self.anchor.winfo_rooty()
            aw = self.anchor.winfo_width()
            x = max(8, ax + (aw - pw) // 2)
            y = max(8, ay - ph - offset_y)
            self._reveal_if_host_visible(x, y)
        except Exception:
            pass

    def show_below(self, offset_y: int = 6, align_left: bool = True) -> None:
        try:
            self.top.update_idletasks()
            pw = self.top.winfo_reqwidth()
            ax = self.anchor.winfo_rootx()
            ay = self.anchor.winfo_rooty()
            ah = self.anchor.winfo_height()
            aw = self.anchor.winfo_width()
            x = max(8, ax if align_left else ax + (aw - pw) // 2)
            y = max(8, ay + ah + offset_y)
            self._reveal_if_host_visible(x, y)
        except Exception:
            pass

    def _on_focus_out(self, _e=None) -> None:
        try:
            focused = self.top.focus_get()
            if focused is not None and focused.winfo_toplevel() == self.top:
                return
        except Exception:
            pass
        self.destroy()

    def destroy(self) -> None:
        if getattr(self, "_destroyed", False):
            return
        self._destroyed = True
        try:
            if self.top.winfo_exists():
                self.top.destroy()
        except Exception:
            pass
        if self.on_close:
            try:
                self.on_close()
            except Exception:
                pass
