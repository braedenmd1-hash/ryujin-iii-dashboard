"""Crisp, fast 320x240 rendering helpers built on Pillow and NumPy.

Provides both matte industrial hardware primitives (variable DIN / Bahnschrift,
hairlines, tracked micro-labels, flat/segmented meters, precision arcs, clean
charts) and backward-compatible helpers for existing callers.
"""

from __future__ import annotations

import math
import os
from functools import lru_cache
from typing import Sequence

import numpy as np
from PIL import Image, ImageDraw, ImageFont

SCREEN_W = 320
SCREEN_H = 240

# Unified matte hardware palette (Instrument Zero)
BG_MATTE = (11, 12, 15)          # #0B0C0F anodized charcoal
INK_PRIMARY = (240, 242, 245)    # #F0F2F5 crisp off-white
INK_SECONDARY = (156, 163, 175)  # #9CA3AF calm cool gray
INK_MUTED = (107, 114, 128)      # #6B7280 quiet caption gray
HAIRLINE = (35, 38, 46)          # #23262E 1px structural divider
TRACK_MATTE = (28, 31, 38)       # #1C1F26 meter track
ACCENT_WEATHER = (125, 211, 252) # matte cool sky
ACCENT_AI = (52, 179, 138)       # matte sage-teal
ACCENT_PC = (255, 107, 43)       # Braun/Polestar signal orange

FONT_SEARCH_ORDER: dict[str, tuple[str, ...]] = {
    "display": ("bahnschrift.ttf", "segoeuib.ttf", "arialbd.ttf"),
    "bold": ("segoeuib.ttf", "bahnschrift.ttf", "arialbd.ttf"),
    "regular": ("segoeui.ttf", "arial.ttf"),
    "light": ("segoeuil.ttf", "segoeui.ttf", "arial.ttf"),
    "semilight": ("segoeuisl.ttf", "segoeui.ttf", "arial.ttf"),
    "mono": ("consolab.ttf", "consola.ttf", "lucon.ttf"),
    "mono_reg": ("consola.ttf", "lucon.ttf"),
    "mono_bold": ("consolab.ttf", "consola.ttf", "lucon.ttf"),
}

# Variable axis presets for Windows Bahnschrift (Weight: 300..700, Width: 75..100)
DIN_AXES: dict[str, tuple[int, int]] = {
    "din_light": (300, 100),
    "din_reg": (400, 100),
    "din_semi": (600, 100),
    "din_bold": (700, 100),
    "din_cond": (400, 84),
    "din_cond_bold": (650, 84),
}

_WIN_FONTS_DIR = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts")


@lru_cache(maxsize=192)
def load_font(size: int, style: str = "regular") -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Load a cached TrueType/variable font from Windows Fonts with safe fallback."""
    px = max(6, int(size))
    if style in DIN_AXES:
        bahn_path = os.path.join(_WIN_FONTS_DIR, "bahnschrift.ttf")
        if os.path.isfile(bahn_path):
            try:
                font = ImageFont.truetype(bahn_path, size=px)
                try:
                    wt, wd = DIN_AXES[style]
                    font.set_variation_by_axes([wt, wd])
                except (OSError, ValueError, AttributeError):
                    pass
                return font
            except OSError:
                pass
        style = "bold" if "bold" in style or "semi" in style else "light" if "light" in style else "regular"

    candidates = FONT_SEARCH_ORDER.get(style, FONT_SEARCH_ORDER["regular"])
    for name in candidates:
        path = os.path.join(_WIN_FONTS_DIR, name)
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size=px)
            except OSError:
                continue
    return ImageFont.load_default()


def clamp(value: float, lo: float, hi: float) -> float:
    return lo if value < lo else hi if value > hi else value


def lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def ease_out_cubic(t: float) -> float:
    t = clamp(t, 0.0, 1.0)
    return 1.0 - (1.0 - t) ** 3


def ease_out_quart(t: float) -> float:
    t = clamp(t, 0.0, 1.0)
    return 1.0 - (1.0 - t) ** 4


def lerp_color(
    c1: tuple[int, int, int],
    c2: tuple[int, int, int],
    t: float,
) -> tuple[int, int, int]:
    t = clamp(t, 0.0, 1.0)
    return (
        int(round(c1[0] + (c2[0] - c1[0]) * t)),
        int(round(c1[1] + (c2[1] - c1[1]) * t)),
        int(round(c1[2] + (c2[2] - c1[2]) * t)),
    )


def instrument_heat_color(temp_c: float) -> tuple[int, int, int]:
    """Calm hardware thermal ramp: silver (<50C) -> amber (50-68C) -> signal orange (68-80C) -> red (>=80C)."""
    if temp_c < 50.0:
        return (224, 228, 236)
    if temp_c < 68.0:
        return lerp_color((224, 228, 236), (234, 179, 8), (temp_c - 50.0) / 18.0)
    if temp_c < 80.0:
        return lerp_color((234, 179, 8), (255, 107, 43), (temp_c - 68.0) / 12.0)
    return lerp_color((255, 107, 43), (239, 68, 68), min(1.0, (temp_c - 80.0) / 10.0))


def heat_color(temp_c: float) -> tuple[int, int, int]:
    """Cool cyan (<45C) -> electric indigo (55C) -> amber (72C) -> crimson (>=85C)."""
    if temp_c <= 42.0:
        return (56, 224, 255)
    if temp_c <= 58.0:
        return lerp_color((56, 224, 255), (122, 130, 255), (temp_c - 42.0) / 16.0)
    if temp_c <= 74.0:
        return lerp_color((122, 130, 255), (255, 174, 52), (temp_c - 58.0) / 16.0)
    return lerp_color((255, 174, 52), (255, 68, 92), (temp_c - 74.0) / 14.0)


def quota_color(remaining_pct: float) -> tuple[int, int, int]:
    """Restrained sage-teal (>=50%) -> amber (25-50%) -> muted signal red (<25%)."""
    if remaining_pct >= 50.0:
        return (52, 179, 138)
    if remaining_pct >= 25.0:
        return lerp_color((234, 179, 8), (52, 179, 138), (remaining_pct - 25.0) / 25.0)
    return lerp_color((239, 68, 68), (234, 179, 8), remaining_pct / 25.0)


def make_vertical_gradient(
    top: tuple[int, int, int],
    bottom: tuple[int, int, int],
    w: int = SCREEN_W,
    h: int = SCREEN_H,
) -> Image.Image:
    """Fast NumPy vertical RGB gradient background."""
    t = np.linspace(0.0, 1.0, h, dtype=np.float32)[:, None]
    arr = np.empty((h, w, 3), dtype=np.uint8)
    for ch in range(3):
        arr[:, :, ch] = (top[ch] * (1.0 - t) + bottom[ch] * t).astype(np.uint8)
    return Image.fromarray(arr, mode="RGB")


def draw_hairline(
    draw: ImageDraw.ImageDraw,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    color: tuple[int, int, int] = HAIRLINE,
) -> None:
    """Draw a crisp 1px structural divider."""
    draw.line((int(round(x0)), int(round(y0)), int(round(x1)), int(round(y1))), fill=color, width=1)


def measure_tracked_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    tracking: float = 1.0,
) -> float:
    if not text:
        return 0.0
    total = 0.0
    for i, ch in enumerate(text):
        total += draw.textlength(ch, font=font)
        if i < len(text) - 1:
            total += tracking
    return total


def draw_tracked_text(
    draw: ImageDraw.ImageDraw,
    x: float,
    y: float,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    fill: tuple[int, int, int] | tuple[int, int, int, int],
    tracking: float = 1.0,
    anchor: str = "lt",
) -> float:
    """Draw letter-spaced text cleanly. Anchor supports horizontal l/m/r and vertical t/m/b."""
    if not text:
        return 0.0
    tw = measure_tracked_text(draw, text, font, tracking)
    bbox = draw.textbbox((0, 0), text, font=font)
    th = bbox[3] - bbox[1]
    h_anc = anchor[0] if anchor else "l"
    v_anc = anchor[1] if len(anchor) > 1 else "t"

    if h_anc == "m":
        cx = x - tw / 2.0
    elif h_anc == "r":
        cx = x - tw
    else:
        cx = x

    if v_anc == "m":
        cy = y - th / 2.0 - bbox[1]
    elif v_anc == "b":
        cy = y - th - bbox[1]
    else:
        cy = y - bbox[1]

    cur = cx
    for i, ch in enumerate(text):
        draw.text((cur, cy), ch, font=font, fill=fill)
        cur += draw.textlength(ch, font=font)
        if i < len(text) - 1:
            cur += tracking
    return tw


def draw_flat_bar(
    draw: ImageDraw.ImageDraw,
    box: tuple[int, int, int, int],
    fraction: float,
    fill_color: tuple[int, int, int],
    track_color: tuple[int, int, int] = TRACK_MATTE,
    radius: int = 2,
    ticks: int = 0,
    tick_color: tuple[int, int, int] = (54, 59, 70),
) -> None:
    """Matte flat precision meter bar with optional subtle hairline tick marks (no glow)."""
    x0, y0, x1, y1 = int(box[0]), int(box[1]), int(box[2]), int(box[3])
    w = max(1, x1 - x0)
    frac = clamp(fraction, 0.0, 1.0)
    r = max(0, min(radius, (y1 - y0) // 2))
    draw.rounded_rectangle((x0, y0, x1, y1), radius=r, fill=track_color)
    fw = int(round(w * frac))
    if fw >= 2:
        draw.rounded_rectangle((x0, y0, x0 + fw, y1), radius=min(r, fw // 2), fill=fill_color)
    if ticks and ticks >= 2:
        for i in range(1, ticks):
            tx = int(round(x0 + (w * i) / float(ticks)))
            draw.line((tx, y1 + 2, tx, y1 + 5), fill=tick_color, width=1)


def draw_segmented_bar(
    draw: ImageDraw.ImageDraw,
    box: tuple[int, int, int, int],
    fraction: float,
    fill_color: tuple[int, int, int],
    track_color: tuple[int, int, int] = TRACK_MATTE,
    segments: int = 20,
    gap: int = 2,
    radius: int = 1,
) -> None:
    """Discrete Braun / Teenage Engineering style LED-bar meter ideal for low-Hz LCDs."""
    x0, y0, x1, y1 = int(box[0]), int(box[1]), int(box[2]), int(box[3])
    n = max(2, int(segments))
    g = max(1, int(gap))
    total_w = x1 - x0
    seg_w = (total_w - g * (n - 1)) / float(n)
    if seg_w < 1.5:
        draw_flat_bar(draw, box, fraction, fill_color, track_color, radius=radius)
        return
    frac = clamp(fraction, 0.0, 1.0)
    lit_exact = frac * n
    lit_full = int(math.floor(lit_exact))
    partial = lit_exact - lit_full

    for i in range(n):
        sx0 = int(round(x0 + i * (seg_w + g)))
        sx1 = int(round(sx0 + seg_w)) - 1
        if sx1 <= sx0:
            sx1 = sx0 + 1
        if i < lit_full:
            col = fill_color
        elif i == lit_full and partial > 0.25:
            col = lerp_color(track_color, fill_color, partial)
        else:
            col = track_color
        if radius > 0:
            draw.rounded_rectangle((sx0, y0, sx1, y1), radius=radius, fill=col)
        else:
            draw.rectangle((sx0, y0, sx1, y1), fill=col)


def draw_precision_arc(
    base: Image.Image,
    cx: float,
    cy: float,
    radius: float,
    thickness: float,
    fraction: float,
    color: tuple[int, int, int],
    track_color: tuple[int, int, int, int] = (36, 40, 48, 255),
    start_deg: float = -225.0,
    sweep_deg: float = 270.0,
) -> None:
    """2x supersampled crisp thin hardware ring with flat caps and ZERO glow/headlight dot."""
    frac = clamp(fraction, 0.0, 1.0)
    scale = 2
    pad = int(math.ceil(thickness + 4))
    half = int(math.ceil(radius + pad))
    size = half * 2
    hi = size * scale
    hcx = half * scale
    hcy = half * scale
    hr = radius * scale
    hw = max(2, int(round(thickness * scale)))

    layer = Image.new("RGBA", (hi, hi), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    bbox = (hcx - hr, hcy - hr, hcx + hr, hcy + hr)
    d.arc(bbox, start=start_deg, end=start_deg + sweep_deg, fill=track_color, width=hw)
    if frac > 0.004:
        fg = (color[0], color[1], color[2], 255)
        d.arc(bbox, start=start_deg, end=start_deg + sweep_deg * frac, fill=fg, width=hw)

    lo = layer.resize((size, size), Image.Resampling.LANCZOS)
    ox = int(round(cx)) - half
    oy = int(round(cy)) - half
    if base.mode == "RGBA":
        base.alpha_composite(lo, dest=(ox, oy))
    else:
        x0 = max(0, ox)
        y0 = max(0, oy)
        x1 = min(base.width, ox + lo.width)
        y1 = min(base.height, oy + lo.height)
        if x1 <= x0 or y1 <= y0:
            return
        sc = lo.crop((x0 - ox, y0 - oy, x1 - ox, y1 - oy))
        bg = base.crop((x0, y0, x1, y1)).convert("RGBA")
        bg.alpha_composite(sc)
        base.paste(bg.convert("RGB"), (x0, y0))


def draw_clean_chart(
    base: Image.Image,
    box: tuple[int, int, int, int],
    series: Sequence[tuple[Sequence[float], tuple[int, int, int], float]],
    v_min: float,
    v_max: float,
    grid_color: tuple[int, int, int] = (30, 34, 42),
    grid_lines: int = 3,
    fill_alpha: int = 24,
) -> None:
    """Clean matte multi-series oscilloscope/trend chart with hairline grid and zero glow."""
    x0, y0, x1, y1 = int(box[0]), int(box[1]), int(box[2]), int(box[3])
    w = max(4, x1 - x0)
    h = max(4, y1 - y0)
    lo = float(v_min)
    hi = float(v_max)
    if hi - lo < 1e-4:
        hi = lo + 1.0

    # Render at 2x vertical/horizontal resolution for crisp anti-aliased strokes
    scale = 2
    layer = Image.new("RGBA", (w * scale, h * scale), (0, 0, 0, 0))
    ld = ImageDraw.Draw(layer)

    if grid_lines >= 1:
        for i in range(grid_lines + 1):
            gy = int(round((h * scale - 2) * (i / float(grid_lines))))
            if gy >= h * scale:
                gy = h * scale - 1
            ld.line((0, gy, w * scale - 1, gy), fill=(grid_color[0], grid_color[1], grid_color[2], 255), width=scale)

    for s_idx, (raw_vals, col, lw) in enumerate(series):
        vals = [float(v) for v in raw_vals if isinstance(v, (int, float)) and math.isfinite(v)]
        if len(vals) < 2:
            continue
        n = len(vals)
        pts: list[tuple[float, float]] = []
        for i, v in enumerate(vals):
            px = (i / float(n - 1)) * (w * scale - 1)
            py = (h * scale - 2) - clamp((v - lo) / (hi - lo), 0.0, 1.0) * (h * scale - 6) - 2
            pts.append((px, py))

        if s_idx == 0 and fill_alpha > 0:
            poly = [(0.0, float(h * scale))] + pts + [(float(w * scale - 1), float(h * scale))]
            ld.polygon(poly, fill=(col[0], col[1], col[2], int(clamp(fill_alpha, 0, 255))))

        ld.line(
            pts,
            fill=(col[0], col[1], col[2], 255),
            width=max(2, int(round(lw * scale))),
            joint="curve",
        )

    out = layer.resize((w, h), Image.Resampling.LANCZOS)
    if base.mode == "RGBA":
        base.alpha_composite(out, dest=(x0, y0))
    else:
        bg = base.crop((x0, y0, x0 + w, y0 + h)).convert("RGBA")
        bg.alpha_composite(out)
        base.paste(bg.convert("RGB"), (x0, y0))


def draw_glass_card(
    base: Image.Image,
    box: tuple[int, int, int, int],
    radius: int = 10,
    fill: tuple[int, int, int, int] = (14, 20, 34, 175),
    outline: tuple[int, int, int, int] = (255, 255, 255, 34),
    width: int = 1,
) -> None:
    """Legacy helper retained for compatibility."""
    x0, y0, x1, y1 = int(box[0]), int(box[1]), int(box[2]), int(box[3])
    cw, ch = max(1, x1 - x0 + 1), max(1, y1 - y0 + 1)
    overlay = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    od.rounded_rectangle((0, 0, cw - 1, ch - 1), radius=radius, fill=fill, outline=outline, width=width)
    od.line((radius, 1, cw - radius - 1, 1), fill=(255, 255, 255, 48), width=1)
    if base.mode == "RGBA":
        base.alpha_composite(overlay, dest=(x0, y0))
    else:
        crop = base.crop((x0, y0, x0 + cw, y0 + ch)).convert("RGBA")
        crop.alpha_composite(overlay)
        base.paste(crop.convert("RGB"), (x0, y0))


@lru_cache(maxsize=64)
def _glow_sprite(radius: int, color: tuple[int, int, int], alpha: int) -> Image.Image:
    r = max(2, int(radius))
    size = r * 2 + 1
    yy, xx = np.ogrid[-r : r + 1, -r : r + 1]
    dist = np.sqrt(xx * xx + yy * yy) / float(r)
    falloff = np.clip(1.0 - dist, 0.0, 1.0) ** 2.2
    rgba = np.zeros((size, size, 4), dtype=np.uint8)
    rgba[:, :, 0] = color[0]
    rgba[:, :, 1] = color[1]
    rgba[:, :, 2] = color[2]
    rgba[:, :, 3] = (falloff * alpha).astype(np.uint8)
    return Image.fromarray(rgba, mode="RGBA")


def paste_glow(
    base: Image.Image,
    cx: float,
    cy: float,
    radius: int,
    color: tuple[int, int, int],
    alpha: int = 110,
) -> None:
    """Legacy cached radial bloom retained for compatibility."""
    sprite = _glow_sprite(int(radius), color, int(clamp(alpha, 0, 255)))
    x = int(round(cx)) - sprite.width // 2
    y = int(round(cy)) - sprite.height // 2
    if base.mode == "RGBA":
        base.alpha_composite(sprite, dest=(x, y))
    else:
        x0 = max(0, x)
        y0 = max(0, y)
        x1 = min(base.width, x + sprite.width)
        y1 = min(base.height, y + sprite.height)
        if x1 <= x0 or y1 <= y0:
            return
        sc = sprite.crop((x0 - x, y0 - y, x1 - x, y1 - y))
        bg = base.crop((x0, y0, x1, y1)).convert("RGBA")
        bg.alpha_composite(sc)
        base.paste(bg.convert("RGB"), (x0, y0))


def draw_aa_ring_gauge(
    base: Image.Image,
    cx: float,
    cy: float,
    radius: float,
    thickness: float,
    fraction: float,
    color: tuple[int, int, int],
    track_color: tuple[int, int, int, int] = (255, 255, 255, 28),
    start_deg: float = -225.0,
    sweep_deg: float = 270.0,
    glow_tip: bool = True,
    comet_phase: float | None = None,
) -> None:
    """Legacy helper retained for compatibility."""
    if not glow_tip and comet_phase is None:
        draw_precision_arc(base, cx, cy, radius, thickness, fraction, color, track_color, start_deg, sweep_deg)
        return
    frac = clamp(fraction, 0.0, 1.0)
    scale = 2
    pad = int(thickness + 8)
    half = int(math.ceil(radius + pad))
    size = half * 2
    hi_size = size * scale
    hi_cx = half * scale
    hi_cy = half * scale
    hi_r = radius * scale
    hi_w = max(2, int(round(thickness * scale)))

    layer = Image.new("RGBA", (hi_size, hi_size), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    bbox = (hi_cx - hi_r, hi_cy - hi_r, hi_cx + hi_r, hi_cy + hi_r)
    d.arc(bbox, start=start_deg, end=start_deg + sweep_deg, fill=track_color, width=hi_w)
    if frac > 0.004:
        end_val = start_deg + sweep_deg * frac
        fg = (color[0], color[1], color[2], 255)
        d.arc(bbox, start=start_deg, end=end_val, fill=fg, width=hi_w)

    lo = layer.resize((size, size), Image.Resampling.LANCZOS)
    ox = int(round(cx)) - half
    oy = int(round(cy)) - half
    if base.mode == "RGBA":
        base.alpha_composite(lo, dest=(ox, oy))
    else:
        x0 = max(0, ox)
        y0 = max(0, oy)
        x1 = min(base.width, ox + lo.width)
        y1 = min(base.height, oy + lo.height)
        if x1 <= x0 or y1 <= y0:
            return
        sc = lo.crop((x0 - ox, y0 - oy, x1 - ox, y1 - oy))
        bg = base.crop((x0, y0, x1, y1)).convert("RGBA")
        bg.alpha_composite(sc)
        base.paste(bg.convert("RGB"), (x0, y0))


def draw_sparkline(
    base: Image.Image,
    box: tuple[int, int, int, int],
    values: Sequence[float],
    color: tuple[int, int, int],
    v_min: float | None = None,
    v_max: float | None = None,
    fill_alpha: int = 75,
    line_width: int = 2,
    glow: bool = True,
) -> None:
    """Legacy sparkline helper delegated to clean matte chart."""
    if len(values) < 2:
        return
    vals = list(values)
    lo = min(vals) if v_min is None else v_min
    hi = max(vals) if v_max is None else v_max
    draw_clean_chart(
        base,
        box,
        [(vals, color, float(line_width))],
        lo,
        hi,
        grid_color=(30, 34, 42),
        grid_lines=0,
        fill_alpha=min(fill_alpha, 32),
    )


def truncate_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: int,
) -> str:
    """Truncate text cleanly with an ellipsis so it fits inside max_width pixels."""
    if not text:
        return ""
    if draw.textlength(text, font=font) <= max_width:
        return text
    ell = "…"
    s = text
    while s and draw.textlength(s + ell, font=font) > max_width:
        s = s[:-1]
    return (s + ell) if s else ""


def draw_centered_text(
    draw: ImageDraw.ImageDraw,
    cx: float,
    cy: float,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    fill: tuple[int, int, int] | tuple[int, int, int, int],
) -> None:
    """Draw text centered both horizontally and vertically at (cx, cy)."""
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    draw.text((cx - tw / 2.0 - bbox[0], cy - th / 2.0 - bbox[1]), text, font=font, fill=fill)


def format_tokens(n: int) -> str:
    if n >= 1_000_000_000:
        return f"{n / 1_000_000_000:.2f}B"
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(max(0, int(n)))
