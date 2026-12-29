"""
Design Tokens & Theme Style Registry for FB Video Watcher.

Pure Python module (zero tkinter imports) acting as the Single Source of Truth
for color palettes, spacing scale, typography roles, control metrics, and
minimal chrome configuration across UI theme styles.
"""

from dataclasses import dataclass
from typing import Dict, Tuple, Mapping, List


@dataclass(frozen=True)
class SpacingTokens:
    """4px-based spacing scale."""
    xs: int = 4
    sm: int = 8
    md: int = 12
    lg: int = 16
    xl: int = 24


@dataclass(frozen=True)
class TypographyTokens:
    """Semantic font tuples (family, size[, weight/slant]) + preferred family fallbacks."""
    family: str = "Segoe UI"
    mono_family: str = "Consolas"
    family_candidates: Tuple[str, ...] = ("Segoe UI",)
    mono_candidates: Tuple[str, ...] = ("Consolas",)
    icon_font_candidates: Tuple[str, ...] = ("Segoe Fluent Icons", "Segoe MDL2 Assets")
    display: Tuple = ("Segoe UI", 14, "bold")
    title: Tuple = ("Segoe UI", 11, "bold")
    section: Tuple = ("Segoe UI", 10, "bold")
    body: Tuple = ("Segoe UI", 9)
    body_bold: Tuple = ("Segoe UI", 9, "bold")
    caption: Tuple = ("Segoe UI", 8)
    status: Tuple = ("Segoe UI", 9, "italic")
    mono: Tuple = ("Consolas", 9)


@dataclass(frozen=True)
class ControlMetrics:
    """Sizing and padding metrics for chrome bars and controls."""
    menubar_height: int = 28
    menubar_pad_x: int = 8
    menubar_pad_y: int = 3
    bar_outer_pad_x: int = 0
    bar_outer_pad_y: int = 0
    bar_inner_pad_x: int = 8
    bar_inner_pad_y: int = 6
    transport_pad_x: int = 8
    transport_pad_y: int = 4
    bottom_pad_x: int = 8
    bottom_pad_y: int = 4
    button_pad_x: int = 8
    button_pad_y: int = 4
    accent_button_pad_x: int = 10
    accent_button_pad_y: int = 4
    entry_pad: int = 4
    combo_pad: int = 3
    tooltip_pad_x: int = 6
    tooltip_pad_y: int = 3
    hairline_px: int = 1
    # Pure-vector Glass Shell geometry metrics
    pill_radius: int = 16
    card_radius: int = 12
    icon_btn_size: int = 32
    play_btn_size: int = 42
    seekbar_height: int = 20
    seekbar_track_px: int = 4
    seekbar_hover_px: int = 6
    seekbar_thumb_r: int = 6
    volume_width: int = 84
    volume_height: int = 18


@dataclass(frozen=True)
class ChromeTokens:
    """Visual chrome & progressive-disclosure behavior for a style."""
    use_floating_cards: bool = False
    show_hairline_borders: bool = False
    show_url_prefix_label: bool = True
    style_prefix: str = ""
    # Maps MainWindow widget attribute name -> (compact_text, tooltip_text)
    compact_controls: Tuple[Tuple[str, str, str], ...] = ()


@dataclass(frozen=True)
class ThemeStyleSpec:
    """Complete immutable specification for a UI theme style."""
    id: str
    label: str
    description: str
    palettes: Dict[str, Dict[str, str]]
    spacing: SpacingTokens
    typography: TypographyTokens
    metrics: ControlMetrics
    chrome: ChromeTokens


def contrast_text_color(
    bg_hex: str,
    dark_text: str = "#000000",
    light_text: str = "#ffffff",
) -> str:
    """
    Compute accessible foreground color (dark or light) for a given hex background
    using WCAG 2.1 relative luminance.
    """
    if not isinstance(bg_hex, str):
        return light_text
    raw = bg_hex.strip().lstrip("#")
    if len(raw) == 3:
        raw = "".join(ch * 2 for ch in raw)
    if len(raw) != 6:
        return light_text
    try:
        r = int(raw[0:2], 16) / 255.0
        g = int(raw[2:4], 16) / 255.0
        b = int(raw[4:6], 16) / 255.0
    except ValueError:
        return light_text

    def _linearize(channel: float) -> float:
        return channel / 12.92 if channel <= 0.03928 else ((channel + 0.055) / 1.055) ** 2.4

    luminance = 0.2126 * _linearize(r) + 0.7152 * _linearize(g) + 0.0722 * _linearize(b)
    return dark_text if luminance > 0.42 else light_text


# ---------------------------------------------------------------------------
# Style 1: Classic (Default — preserves 100% legacy Windows Fluent values)
# ---------------------------------------------------------------------------
CLASSIC_PALETTES: Dict[str, Dict[str, str]] = {
    "light": {
        "bg": "#f3f3f3",
        "fg": "#1a1a1a",
        "fg_secondary": "#5c5c5c",
        "surface": "#ffffff",
        "surface_elevated": "#ffffff",
        "surface_variant": "#e5e5e5",
        "accent": "#0067c0",
        "accent_hover": "#1878d6",
        "accent_fg": "#ffffff",
        "border": "#d1d1d1",
        "separator": "#d1d1d1",
        "disabled": "#8a8a8a",
        "video_surface": "#000000",
        "entry_bg": "#ffffff",
        "entry_fg": "#000000",
        "status_success": "#107c10",
        "status_warning": "#c57b00",
        "status_error": "#c42b1c",
        "osd_bg": "#202124",
        "osd_fg": "#ffffff",
        "osd_border": "#333333",
        "osd_progress_track": "#333333",
        "osd_progress_fill": "#0078d4",
        "pip_bg": "#1a1a1a",
        "pip_fill": "#ff0033",
        "tooltip_bg": "#ffffe0",
        "tooltip_fg": "#000000",
        "tooltip_border": "#999999",
    },
    "dark": {
        "bg": "#202020",
        "fg": "#f0f0f0",
        "fg_secondary": "#a0a0a0",
        "surface": "#2c2c2c",
        "surface_elevated": "#323232",
        "surface_variant": "#383838",
        "accent": "#4cc2ff",
        "accent_hover": "#60cdff",
        "accent_fg": "#000000",
        "border": "#404040",
        "separator": "#404040",
        "disabled": "#6e6e6e",
        "video_surface": "#000000",
        "entry_bg": "#2d2d2d",
        "entry_fg": "#ffffff",
        "status_success": "#6ccb5f",
        "status_warning": "#fce100",
        "status_error": "#ff99a4",
        "osd_bg": "#202124",
        "osd_fg": "#ffffff",
        "osd_border": "#333333",
        "osd_progress_track": "#333333",
        "osd_progress_fill": "#0078d4",
        "pip_bg": "#1a1a1a",
        "pip_fill": "#ff0033",
        "tooltip_bg": "#252526",
        "tooltip_fg": "#ffffff",
        "tooltip_border": "#454545",
    },
}

# ---------------------------------------------------------------------------
# Style 2: Glass (Modern Minimal — layered tonal depth, airy chrome, icon-first)
# ---------------------------------------------------------------------------
GLASS_PALETTES: Dict[str, Dict[str, str]] = {
    "light": {
        "bg": "#eceef2",
        "fg": "#111318",
        "fg_secondary": "#5c6473",
        "surface": "#f9fafc",
        "surface_elevated": "#ffffff",
        "surface_variant": "#e3e7ef",
        "accent": "#0071e3",
        "accent_hover": "#1482f0",
        "accent_fg": "#ffffff",
        "border": "#d2d8e3",
        "separator": "#dce1ea",
        "disabled": "#9098a7",
        "video_surface": "#050608",
        "entry_bg": "#f5f7fa",
        "entry_fg": "#111318",
        "status_success": "#1e8e3e",
        "status_warning": "#b26a00",
        "status_error": "#d93025",
        "osd_bg": "#16181d",
        "osd_fg": "#f5f7fb",
        "osd_border": "#2d313a",
        "osd_progress_track": "#2a2e37",
        "osd_progress_fill": "#0071e3",
        "pip_bg": "#121418",
        "pip_fill": "#0071e3",
        "tooltip_bg": "#ffffff",
        "tooltip_fg": "#111318",
        "tooltip_border": "#d2d8e3",
        # Neutral-first Liquid Glass optical tokens
        "glass_capsule_top": "#ffffff",
        "glass_capsule_bottom": "#f9fafc",
        "glass_specular_top": "#ffffff",
        "glass_specular_bottom": "#cbd2df",
        "glass_shadow": "#d7dce6",
        "glass_pill_top": "#ffffff",
        "glass_pill_bottom": "#eceff5",
        "glass_pill_hover_top": "#ffffff",
        "glass_pill_hover_bottom": "#e2e7f0",
        "glass_hero_top": "#23262d",
        "glass_hero_bottom": "#111318",
        "glass_hero_hover_top": "#323640",
        "glass_hero_hover_bottom": "#1c1f26",
        "glass_hero_fg": "#ffffff",
        "glass_icon_rest": "#555d6b",
        "glass_icon_hover": "#0f1116",
    },
    "dark": {
        "bg": "#0b0c0e",
        "fg": "#f2f4f8",
        "fg_secondary": "#949ba8",
        "surface": "#17191e",
        "surface_elevated": "#20232a",
        "surface_variant": "#292d36",
        "accent": "#0a84ff",
        "accent_hover": "#3399ff",
        "accent_fg": "#ffffff",
        "border": "#2c303a",
        "separator": "#242730",
        "disabled": "#5d6370",
        "video_surface": "#000000",
        "entry_bg": "#16181d",
        "entry_fg": "#f2f4f8",
        "status_success": "#30d158",
        "status_warning": "#ffd60a",
        "status_error": "#ff453a",
        "osd_bg": "#17191e",
        "osd_fg": "#f5f7fb",
        "osd_border": "#303540",
        "osd_progress_track": "#282c34",
        "osd_progress_fill": "#0a84ff",
        "pip_bg": "#111317",
        "pip_fill": "#0a84ff",
        "tooltip_bg": "#1d2026",
        "tooltip_fg": "#f2f4f8",
        "tooltip_border": "#323742",
        # Neutral-first Liquid Glass optical tokens (Obsidian Smoke + Luminous Pearl Hero)
        "glass_capsule_top": "#252933",
        "glass_capsule_bottom": "#17191e",
        "glass_specular_top": "#737d94",
        "glass_specular_bottom": "#282d38",
        "glass_shadow": "#050608",
        "glass_pill_top": "#272b33",
        "glass_pill_bottom": "#1b1e24",
        "glass_pill_hover_top": "#343944",
        "glass_pill_hover_bottom": "#242830",
        "glass_hero_top": "#ffffff",
        "glass_hero_bottom": "#e2e6ee",
        "glass_hero_hover_top": "#ffffff",
        "glass_hero_hover_bottom": "#f0f3f8",
        "glass_hero_fg": "#0b0c0e",
        "glass_icon_rest": "#9aa2b1",
        "glass_icon_hover": "#ffffff",
    },
}

GLASS_COMPACT_CONTROLS: Tuple[Tuple[str, str, str], ...] = (
    ("btn_play", "▶ Phát", "Phát URL đang nhập (Enter)"),
    ("btn_youtube_history", "📺", "Mở lịch sử xem YouTube"),
    ("btn_add_queue", "＋", "Thêm URL vào hàng đợi phát"),
    ("btn_toggle_queue", "☰", "Ẩn / hiện bảng hàng đợi (Queue)"),
    ("btn_download", "⬇", "Tải video (Chuột phải để chọn MP4 / MP3)"),
    ("btn_privacy", "🔒", "Bật / tắt phiên riêng tư"),
    ("btn_fs", "⛶", "Toàn màn hình (F / Double-click)"),
    ("btn_pip", "⧉", "Chế độ cửa sổ nổi (PiP)"),
    ("btn_loop", "↻", "Bật / tắt lặp lại video"),
    ("btn_ab_repeat", "A-B", "Lặp đoạn A-B"),
)

# Native Windows ClearType vector icon glyphs (Segoe Fluent Icons / Segoe MDL2 Assets)
FLUENT_ICON_GLYPHS: Dict[str, str] = {
    "menu": "\uE700",
    "play": "\uE768",
    "pause": "\uE769",
    "plus": "\uE710",
    "queue": "\uE8FD",
    "download": "\uE896",
    "lock": "\uE72E",
    "settings": "\uE713",
    "history": "\uE81C",
    "volume": "\uE767",
    "mute": "\uE74F",
    "clock": "\uE823",
    "loop": "\uE8EE",
    "pip": "\uE8A7",
    "fullscreen": "\uE740",
    "chevron_right": "\uE76C",
    "chevron_left": "\uE76B",
    "check": "\uE73E",
}

DEFAULT_STYLE_ID = "classic"

THEME_STYLES: Dict[str, ThemeStyleSpec] = {
    "classic": ThemeStyleSpec(
        id="classic",
        label="Cổ điển",
        description="Giao diện tiêu chuẩn gọn nhẹ, quen thuộc.",
        palettes=CLASSIC_PALETTES,
        spacing=SpacingTokens(xs=4, sm=8, md=12, lg=16, xl=24),
        typography=TypographyTokens(),
        metrics=ControlMetrics(),
        chrome=ChromeTokens(
            use_floating_cards=False,
            show_hairline_borders=False,
            show_url_prefix_label=True,
            style_prefix="",
            compact_controls=(),
        ),
    ),
    "glass": ThemeStyleSpec(
        id="glass",
        label="Glass (Hiện đại)",
        description="Tối giản, phân tầng bề mặt sâu, thanh điều khiển nổi tinh gọn.",
        palettes=GLASS_PALETTES,
        spacing=SpacingTokens(xs=4, sm=8, md=12, lg=16, xl=24),
        typography=TypographyTokens(
            family="Segoe UI Semibold",
            mono_family="Cascadia Mono SemiBold",
            family_candidates=(
                "Segoe UI Variable Text Semibold",
                "Segoe UI Semibold",
                "Segoe UI Variable Text",
                "Segoe UI",
            ),
            mono_candidates=(
                "Cascadia Mono SemiBold",
                "Cascadia Mono",
                "Consolas",
            ),
            display=("Segoe UI Semibold", 14, "bold"),
            title=("Segoe UI Semibold", 11, "bold"),
            section=("Segoe UI Semibold", 10, "bold"),
            body=("Segoe UI Semibold", 10),
            body_bold=("Segoe UI Semibold", 10, "bold"),
            caption=("Segoe UI Semibold", 9),
            status=("Segoe UI Semibold", 9),
            mono=("Cascadia Mono SemiBold", 10),
        ),
        metrics=ControlMetrics(
            menubar_height=32,
            menubar_pad_x=10,
            menubar_pad_y=5,
            bar_outer_pad_x=10,
            bar_outer_pad_y=6,
            bar_inner_pad_x=12,
            bar_inner_pad_y=8,
            transport_pad_x=12,
            transport_pad_y=8,
            bottom_pad_x=12,
            bottom_pad_y=6,
            button_pad_x=10,
            button_pad_y=5,
            accent_button_pad_x=14,
            accent_button_pad_y=5,
            entry_pad=6,
            combo_pad=5,
            tooltip_pad_x=10,
            tooltip_pad_y=5,
            hairline_px=1,
        ),
        chrome=ChromeTokens(
            use_floating_cards=True,
            show_hairline_borders=True,
            show_url_prefix_label=False,
            style_prefix="Glass.",
            compact_controls=GLASS_COMPACT_CONTROLS,
        ),
    ),
}


def get_style_spec(style_id: str) -> ThemeStyleSpec:
    """Resolve a ThemeStyleSpec by ID, falling back safely to DEFAULT_STYLE_ID."""
    key = (style_id or DEFAULT_STYLE_ID).strip().lower()
    return THEME_STYLES.get(key, THEME_STYLES[DEFAULT_STYLE_ID])


def get_available_styles() -> List[Tuple[str, str]]:
    """Return ordered list of (style_id, display_label) pairs for Settings UI."""
    return [(spec.id, spec.label) for spec in THEME_STYLES.values()]


def resolve_palette(style_id: str, mode: str) -> Dict[str, str]:
    """Return the active palette dict for (style_id, 'dark'|'light')."""
    spec = get_style_spec(style_id)
    resolved_mode = "light" if (mode or "").lower() == "light" else "dark"
    return spec.palettes[resolved_mode]


def is_light_palette(colors: Mapping[str, str]) -> bool:
    """Determine whether a color mapping represents a light theme via luminance."""
    bg = colors.get("bg") or colors.get("surface") or "#202020"
    return contrast_text_color(bg) == "#000000"


def resolve_font_family(
    candidates: Tuple[str, ...],
    available_families: Mapping[str, str],
    fallback: str = "Segoe UI",
) -> str:
    """
    Pick the highest-priority installed font family (case-insensitive)
    without hardcoding a single OS-specific font.
    """
    for cand in candidates:
        match = available_families.get(cand.lower())
        if match:
            return match
    return available_families.get(fallback.lower(), fallback)


def resolve_typography_tuple(
    spec: ThemeStyleSpec,
    role: str,
    available_families: Mapping[str, str],
) -> Tuple:
    """Resolve a semantic typography tuple using the best installed font family."""
    typo = spec.typography
    base = getattr(typo, role, typo.body)
    if not isinstance(base, tuple) or len(base) < 2:
        return base
    if role == "mono":
        fam = resolve_font_family(typo.mono_candidates, available_families, fallback=typo.mono_family)
    else:
        fam = resolve_font_family(typo.family_candidates, available_families, fallback=typo.family)
    return (fam,) + base[1:]
