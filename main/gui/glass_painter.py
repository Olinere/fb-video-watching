"""
Pure Pillow 4x Supersampled Liquid Glass Material & SF-Style Icon Painter.

Zero Tkinter imports — produces buttery-smooth, Retina-grade anti-aliased RGBA images:
- Curved frosted glass capsules with vertical translucent sheen, continuous top-lit
  specular rim lighting, and soft ambient drop shadow
- Uniform-stroke (1.65px) geometric icons composited at 4x -> LANCZOS downscale
  (zero jagged GDI edges, zero font fallback inconsistencies across Windows builds)
"""

import math
from typing import Optional, Tuple

from PIL import Image, ImageChops, ImageDraw, ImageFilter

SUPERSAMPLE = 4


def hex_to_rgb(hex_col: str) -> Tuple[int, int, int]:
    raw = (hex_col or "#000000").strip().lstrip("#")
    if len(raw) == 3:
        raw = "".join(c * 2 for c in raw)
    if len(raw) != 6:
        return (0, 0, 0)
    return int(raw[0:2], 16), int(raw[2:4], 16), int(raw[4:6], 16)


def _vertical_gradient(w: int, h: int, top_hex: str, bot_hex: str) -> Image.Image:
    r1, g1, b1 = hex_to_rgb(top_hex)
    r2, g2, b2 = hex_to_rgb(bot_hex)
    grad = Image.new("RGBA", (w, h))
    draw = ImageDraw.Draw(grad)
    denom = max(1, h - 1)
    step = 2 if h > 40 else 1
    for y in range(0, h, step):
        t = y / denom
        cr = int(r1 + (r2 - r1) * t)
        cg = int(g1 + (g2 - g1) * t)
        cb = int(b1 + (b2 - b1) * t)
        draw.line([(0, y), (w, y)], fill=(cr, cg, cb, 255), width=step)
    return grad


def render_glass_capsule(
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
    border_px: float = 1.0,
) -> Image.Image:
    """
    Render a 4x supersampled anti-aliased Liquid Glass capsule with:
    - Optional soft ambient drop shadow
    - Smooth vertical frosted glass gradient
    - Continuous curved specular top rim fading into subtle bottom edge
    """
    ss = SUPERSAMPLE
    sw, sh = max(4, w * ss), max(4, h * ss)
    sp = max(0, shadow_pad * ss)

    base = Image.new("RGBA", (sw, sh), hex_to_rgb(parent_bg) + (255,))
    inset = max(ss // 2, sp)
    box = [inset, max(ss // 2, sp // 2), sw - inset - 1, sh - inset - 1]
    bw_px = max(2, box[2] - box[0])
    bh_px = max(2, box[3] - box[1])
    sr = min(radius * ss, bw_px // 2, bh_px // 2)

    # 1. Soft ambient drop shadow beneath floating capsule
    if shadow_color and sp > 0:
        sh_mask = Image.new("L", (sw, sh), 0)
        sh_box = [box[0], box[1] + ss * 2, box[2], min(sh - 1, box[3] + ss * 2)]
        ImageDraw.Draw(sh_mask).rounded_rectangle(sh_box, radius=sr, fill=110)
        sh_mask = sh_mask.filter(ImageFilter.GaussianBlur(radius=max(2, sp // 2)))
        sh_layer = Image.new("RGBA", (sw, sh), hex_to_rgb(shadow_color) + (255,))
        base.paste(sh_layer, (0, 0), sh_mask)

    # 2. Frosted glass body (uniform interior color for 100% invisible widget seams)
    if fill_top:
        mask = Image.new("L", (sw, sh), 0)
        ImageDraw.Draw(mask).rounded_rectangle(box, radius=sr, fill=255)
        solid = Image.new("RGBA", (sw, sh), hex_to_rgb(fill_bottom or fill_top) + (255,))
        base.paste(solid, (0, 0), mask)

    # 3. Subtle top-lip inner glass refraction sheen confined strictly to upper 6px lip
    if fill_top and specular_top:
        inner_mask = Image.new("L", (sw, sh), 0)
        ImageDraw.Draw(inner_mask).rounded_rectangle(box, radius=sr, fill=255)
        sheen_fade = Image.new("L", (sw, sh), 0)
        sdraw = ImageDraw.Draw(sheen_fade)
        sheen_h = min(max(4, int(bh_px * 0.16)), 7 * ss)
        y0 = box[1]
        for dy in range(0, sheen_h, 2):
            a = int(38 * (1.0 - dy / float(sheen_h)) ** 1.55)
            if a > 0:
                sdraw.line([(0, y0 + dy), (sw, y0 + dy)], fill=a, width=2)
        sheen_alpha = ImageChops.multiply(inner_mask, sheen_fade)
        white_layer = Image.new("RGBA", (sw, sh), (255, 255, 255, 255))
        base.paste(white_layer, (0, 0), sheen_alpha)

    # 4. Continuous curved 1px border with bright specular top -> calm bottom rim
    bw = max(1, int(round(border_px * ss)))
    if border_bottom:
        b_mask = Image.new("L", (sw, sh), 0)
        ImageDraw.Draw(b_mask).rounded_rectangle(box, radius=sr, outline=255, width=bw)
        b_layer = Image.new("RGBA", (sw, sh), hex_to_rgb(border_bottom) + (255,))
        base.paste(b_layer, (0, 0), b_mask)

    if specular_top:
        spec_mask = Image.new("L", (sw, sh), 0)
        ImageDraw.Draw(spec_mask).rounded_rectangle(box, radius=sr, outline=255, width=bw)
        fade = Image.new("L", (sw, sh), 0)
        fdraw = ImageDraw.Draw(fade)
        fade_h = max(2, int(bh_px * 0.55))
        y0 = box[1]
        for dy in range(0, fade_h, 2):
            a = int(235 * (1.0 - dy / float(fade_h)) ** 1.35)
            fdraw.line([(0, y0 + dy), (sw, y0 + dy)], fill=a, width=2)
        combined = ImageChops.multiply(spec_mask, fade)
        spec_layer = Image.new("RGBA", (sw, sh), hex_to_rgb(specular_top) + (255,))
        base.paste(spec_layer, (0, 0), combined)

    resample = getattr(Image, "Resampling", Image).LANCZOS
    return base.resize((w, h), resample)


def _draw_rounded_line(
    draw: ImageDraw.ImageDraw,
    p1: Tuple[float, float],
    p2: Tuple[float, float],
    color: Tuple[int, int, int, int],
    width: int,
) -> None:
    draw.line([p1, p2], fill=color, width=width)
    r = width / 2.0
    for px, py in (p1, p2):
        draw.ellipse([px - r, py - r, px + r, py + r], fill=color)


def draw_sf_icon_on_hi_res(
    img: Image.Image,
    icon_name: str,
    cx: float,
    cy: float,
    size_px: float,
    color_hex: str,
) -> None:
    """
    Draw Apple SF-Symbols-inspired uniform-stroke geometric icons directly onto
    a 4x supersampled RGBA Image before LANCZOS downscaling.
    """
    draw = ImageDraw.Draw(img)
    col = hex_to_rgb(color_hex) + (255,)
    s = size_px * SUPERSAMPLE
    r = s / 2.0
    lw = max(4, int(round(1.65 * SUPERSAMPLE)))

    if icon_name == "menu":
        w = r * 0.86
        for dy in (-r * 0.48, 0.0, r * 0.48):
            _draw_rounded_line(draw, (cx - w, cy + dy), (cx + w, cy + dy), col, lw)

    elif icon_name == "play":
        # Smooth rounded-feeling play triangle, optically centered +0.10*r right
        ox = r * 0.12
        pts = [
            (cx - r * 0.46 + ox, cy - r * 0.62),
            (cx - r * 0.46 + ox, cy + r * 0.62),
            (cx + r * 0.66 + ox, cy),
        ]
        draw.polygon(pts, fill=col)

    elif icon_name == "pause":
        bar_w = max(4, int(round(r * 0.28)))
        bar_h = r * 0.62
        gap = r * 0.30
        rad = bar_w // 2
        draw.rounded_rectangle([cx - gap - bar_w / 2, cy - bar_h, cx - gap + bar_w / 2, cy + bar_h], radius=rad, fill=col)
        draw.rounded_rectangle([cx + gap - bar_w / 2, cy - bar_h, cx + gap + bar_w / 2, cy + bar_h], radius=rad, fill=col)

    elif icon_name == "plus":
        arm = r * 0.70
        _draw_rounded_line(draw, (cx - arm, cy), (cx + arm, cy), col, lw)
        _draw_rounded_line(draw, (cx, cy - arm), (cx, cy + arm), col, lw)

    elif icon_name == "queue":
        dot_r = lw * 0.62
        for dy in (-r * 0.50, 0.0, r * 0.50):
            dx_dot = cx - r * 0.72
            draw.ellipse([dx_dot - dot_r, cy + dy - dot_r, dx_dot + dot_r, cy + dy + dot_r], fill=col)
            _draw_rounded_line(draw, (cx - r * 0.30, cy + dy), (cx + r * 0.78, cy + dy), col, lw)

    elif icon_name == "download":
        _draw_rounded_line(draw, (cx, cy - r * 0.72), (cx, cy + r * 0.28), col, lw)
        _draw_rounded_line(draw, (cx - r * 0.42, cy - r * 0.08), (cx, cy + r * 0.32), col, lw)
        _draw_rounded_line(draw, (cx + r * 0.42, cy - r * 0.08), (cx, cy + r * 0.32), col, lw)
        _draw_rounded_line(draw, (cx - r * 0.68, cy + r * 0.72), (cx + r * 0.68, cy + r * 0.72), col, lw)

    elif icon_name == "lock":
        sh_w = r * 0.44
        draw.arc(
            [cx - sh_w, cy - r * 0.85, cx + sh_w, cy + r * 0.05],
            start=180, end=360, fill=col, width=lw,
        )
        draw.rounded_rectangle(
            [cx - r * 0.64, cy - r * 0.22, cx + r * 0.64, cy + r * 0.76],
            radius=int(r * 0.22), outline=col, width=lw,
        )

    elif icon_name == "settings":
        # Clean Apple SF-style gear: crisp ring + short radial teeth + clean hollow center
        ring_r = r * 0.56
        tooth_out = r * 0.78
        tooth_w = max(5, int(round(2.1 * SUPERSAMPLE)))
        for k in range(8):
            ang = k * (math.pi / 4.0)
            x1 = cx + math.cos(ang) * (ring_r * 0.85)
            y1 = cy + math.sin(ang) * (ring_r * 0.85)
            x2 = cx + math.cos(ang) * tooth_out
            y2 = cy + math.sin(ang) * tooth_out
            _draw_rounded_line(draw, (x1, y1), (x2, y2), col, tooth_w)
        draw.ellipse([cx - ring_r, cy - ring_r, cx + ring_r, cy + ring_r], outline=col, width=int(lw * 1.15))

    elif icon_name == "history":
        draw.rounded_rectangle(
            [cx - r * 0.80, cy - r * 0.58, cx + r * 0.80, cy + r * 0.58],
            radius=int(r * 0.24), outline=col, width=lw,
        )
        pts = [
            (cx - r * 0.18, cy - r * 0.28),
            (cx - r * 0.18, cy + r * 0.28),
            (cx + r * 0.30, cy),
        ]
        draw.polygon(pts, fill=col)

    elif icon_name == "volume":
        pts = [
            (cx - r * 0.78, cy - r * 0.24),
            (cx - r * 0.36, cy - r * 0.24),
            (cx + r * 0.08, cy - r * 0.62),
            (cx + r * 0.08, cy + r * 0.62),
            (cx - r * 0.36, cy + r * 0.24),
            (cx - r * 0.78, cy + r * 0.24),
        ]
        draw.polygon(pts, fill=col)
        draw.arc([cx - r * 0.10, cy - r * 0.42, cx + r * 0.52, cy + r * 0.42], start=-48, end=48, fill=col, width=lw)
        draw.arc([cx + r * 0.02, cy - r * 0.68, cx + r * 0.84, cy + r * 0.68], start=-48, end=48, fill=col, width=lw)

    elif icon_name == "mute":
        pts = [
            (cx - r * 0.78, cy - r * 0.24),
            (cx - r * 0.36, cy - r * 0.24),
            (cx + r * 0.08, cy - r * 0.62),
            (cx + r * 0.08, cy + r * 0.62),
            (cx - r * 0.36, cy + r * 0.24),
            (cx - r * 0.78, cy + r * 0.24),
        ]
        draw.polygon(pts, fill=col)
        _draw_rounded_line(draw, (cx + r * 0.30, cy - r * 0.30), (cx + r * 0.80, cy + r * 0.30), col, lw)
        _draw_rounded_line(draw, (cx + r * 0.80, cy - r * 0.30), (cx + r * 0.30, cy + r * 0.30), col, lw)

    elif icon_name == "clock":
        cr = r * 0.76
        draw.ellipse([cx - cr, cy - cr, cx + cr, cy + cr], outline=col, width=lw)
        _draw_rounded_line(draw, (cx, cy - cr * 0.52), (cx, cy), col, lw)
        _draw_rounded_line(draw, (cx, cy), (cx + cr * 0.44, cy + cr * 0.26), col, lw)

    elif icon_name == "loop":
        cr = r * 0.70
        draw.arc([cx - cr, cy - cr, cx + cr, cy + cr], start=35, end=315, fill=col, width=lw)
        # Arrowhead at top-right (~35 deg)
        ax = cx + cr * math.cos(math.radians(-35))
        ay = cy + cr * math.sin(math.radians(-35))
        draw.polygon([
            (ax + r * 0.24, ay - r * 0.08),
            (ax - r * 0.22, ay - r * 0.16),
            (ax + r * 0.06, ay + r * 0.26),
        ], fill=col)

    elif icon_name == "pip":
        draw.rounded_rectangle(
            [cx - r * 0.80, cy - r * 0.58, cx + r * 0.80, cy + r * 0.58],
            radius=int(r * 0.22), outline=col, width=lw,
        )
        draw.rounded_rectangle(
            [cx + r * 0.04, cy + r * 0.02, cx + r * 0.56, cy + r * 0.38],
            radius=int(r * 0.10), fill=col,
        )

    elif icon_name == "fullscreen":
        d = r * 0.72
        leg = r * 0.38
        for sx in (-1, 1):
            for sy in (-1, 1):
                corner = (cx + sx * d, cy + sy * d)
                _draw_rounded_line(draw, (cx + sx * d, cy + sy * (d - leg)), corner, col, lw)
                _draw_rounded_line(draw, corner, (cx + sx * (d - leg), cy + sy * d), col, lw)

    elif icon_name == "link":
        _draw_rounded_line(draw, (cx - r * 0.22, cy), (cx + r * 0.22, cy), col, lw)
        draw.arc([cx - r * 0.78, cy - r * 0.34, cx - r * 0.06, cy + r * 0.34], start=90, end=270, fill=col, width=lw)
        draw.arc([cx + r * 0.06, cy - r * 0.34, cx + r * 0.78, cy + r * 0.34], start=-90, end=90, fill=col, width=lw)


def render_glass_icon_button(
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
) -> Image.Image:
    """
    Composite a 4x supersampled Liquid Glass button pill AND SF-style icon in one
    single Retina-smooth pass before LANCZOS downscaling.
    """
    ss = SUPERSAMPLE
    sw, sh = max(4, w * ss), max(4, h * ss)
    sp = max(0, shadow_pad * ss)

    base = Image.new("RGBA", (sw, sh), hex_to_rgb(parent_bg) + (255,))
    inset = max(ss // 2, sp)
    box = [inset, max(ss // 2, sp // 2), sw - inset - 1, sh - inset - 1]
    bw_px = max(2, box[2] - box[0])
    bh_px = max(2, box[3] - box[1])
    sr = min(radius * ss, bw_px // 2, bh_px // 2)

    if shadow_color and sp > 0 and fill_top:
        sh_mask = Image.new("L", (sw, sh), 0)
        sh_box = [box[0], box[1] + ss, box[2], min(sh - 1, box[3] + ss)]
        ImageDraw.Draw(sh_mask).rounded_rectangle(sh_box, radius=sr, fill=95)
        sh_mask = sh_mask.filter(ImageFilter.GaussianBlur(radius=max(2, sp // 2)))
        sh_layer = Image.new("RGBA", (sw, sh), hex_to_rgb(shadow_color) + (255,))
        base.paste(sh_layer, (0, 0), sh_mask)

    if fill_top:
        mask = Image.new("L", (sw, sh), 0)
        ImageDraw.Draw(mask).rounded_rectangle(box, radius=sr, fill=255)
        if fill_bottom and fill_bottom != fill_top:
            grad = _vertical_gradient(sw, sh, fill_top, fill_bottom)
            base.paste(grad, (0, 0), mask)
        else:
            solid = Image.new("RGBA", (sw, sh), hex_to_rgb(fill_top) + (255,))
            base.paste(solid, (0, 0), mask)

    bw = max(1, ss)
    if border_bottom:
        b_mask = Image.new("L", (sw, sh), 0)
        ImageDraw.Draw(b_mask).rounded_rectangle(box, radius=sr, outline=255, width=bw)
        b_layer = Image.new("RGBA", (sw, sh), hex_to_rgb(border_bottom) + (255,))
        base.paste(b_layer, (0, 0), b_mask)

    if specular_top:
        spec_mask = Image.new("L", (sw, sh), 0)
        ImageDraw.Draw(spec_mask).rounded_rectangle(box, radius=sr, outline=255, width=bw)
        fade = Image.new("L", (sw, sh), 0)
        fdraw = ImageDraw.Draw(fade)
        fade_h = max(2, int(bh_px * 0.55))
        y0 = box[1]
        for dy in range(0, fade_h, 2):
            a = int(225 * (1.0 - dy / float(fade_h)) ** 1.35)
            fdraw.line([(0, y0 + dy), (sw, y0 + dy)], fill=a, width=2)
        combined = ImageChops.multiply(spec_mask, fade)
        spec_layer = Image.new("RGBA", (sw, sh), hex_to_rgb(specular_top) + (255,))
        base.paste(spec_layer, (0, 0), combined)

    if icon_name:
        cx = (box[0] + box[2]) / 2.0
        cy = (box[1] + box[3]) / 2.0
        draw_sf_icon_on_hi_res(base, icon_name, cx, cy, icon_size, icon_color)

    resample = getattr(Image, "Resampling", Image).LANCZOS
    return base.resize((w, h), resample)
