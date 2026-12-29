"""Cover-first media player for the 320 x 240 Ryujin panel."""

from __future__ import annotations

import colorsys
import hashlib
import math
import random
import time
from dataclasses import fields
from functools import lru_cache
from io import BytesIO

from PIL import Image, ImageChops, ImageDraw, ImageOps

from ryujin_dash.gfx import (
    BG_MATTE, SCREEN_H, SCREEN_W, clamp, draw_flat_bar, ease_out_cubic,
    lerp_color, load_font,
)
from ryujin_dash.models import DashboardState, MediaData
from ryujin_dash.pages.base import PageRenderer
from ryujin_dash.providers.lyrics import find_active_lyric_index


SIZE = SCREEN_W, SCREEN_H
LEFT, RIGHT = 22, SCREEN_W - 22
TITLE_X = LEFT + 24
TITLE_W = RIGHT - TITLE_X - 8
BUTTONS = {
    "shuffle": (45, 20),
    "previous": (101, 21),
    "center": (160, 23),
    "next": (219, 21),
    "like": (275, 20),
}
RAIL_Y, TIME_Y, CONTROL_Y = 116, 140, 190
PLAYER, LYRICS, AUDIO = range(3)
WHITE = (255, 255, 255)
MUTED = (184, 187, 195)
DEFAULT_PALETTE = MediaData().palette
BANDS = tuple(LEFT + round(i * (RIGHT - LEFT - 19) / 11) for i in range(12))
LYRIC_BOX = (12, 60, 308, 222)


def _number(value, default=0.0):
    try:
        n = float(value)
        return n if math.isfinite(n) else default
    except (TypeError, ValueError, OverflowError):
        return default


def _level(value):
    return clamp(_number(value), 0, 1)


def _clean(value):
    return " ".join(value[:512].split()) if isinstance(value, str) else ""


def _device(name):
    name = _clean(name)
    if not name or name.casefold() == "audio output":
        return "This PC"
    # Keep the manufacturer's spelling for product names such as AirPods Pro.
    return " ".join(
        word.title() if word.isalpha() and (word.islower() or len(word) > 4 and word.isupper())
        else word for word in name.split()
    )


def _clock(seconds):
    minutes, sec = divmod(int(seconds), 60)
    hours, minute = divmod(minutes, 60)
    return f"{hours}:{minute:02}:{sec:02}" if hours else f"{minute:02}:{sec:02}"


def _width(text, font):
    left, _, right, _ = font.getbbox(text)
    return right - left


def _prefix(text, font, width, suffix=""):
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _width(text[:mid] + suffix, font) <= width:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo].rstrip()


@lru_cache(maxsize=256)
def _fit(text, font, width):
    if _width(text, font) <= width:
        return text
    return _prefix(text, font, width, "…") + "…"


@lru_cache(maxsize=64)
def _wrap(text, font, width):
    first = _prefix(text, font, width)
    if first == text:
        return (first,)
    if " " in first and text[len(first)] != " ":
        first = first.rsplit(" ", 1)[0]
    return first, _fit(text[len(first):].lstrip(), font, width)


@lru_cache(maxsize=256)
def _ink(text, font):
    """Tight glyph bounds keep the badge and visible title centred as one unit."""
    x, y, right, bottom = font.getbbox(text)
    mask = Image.new("L", (max(1, right - x), max(1, bottom - y)))
    ImageDraw.Draw(mask).text((-x, -y), text, font=font, fill=255)
    return mask, mask.point(lambda a: a * .58)


def _stamp(image, mask, x, y, color=WHITE):
    image.paste(color, (x, y, x + mask.width, y + mask.height), mask)


def _label(image, x, y, text, font, align="l", color=WHITE, shadow=False):
    if not text:
        return
    mask, shade = _ink(text, font)
    x -= mask.width if align == "r" else mask.width // 2 if align == "m" else 0
    y -= mask.height // 2
    if shadow:
        _stamp(image, shade, x, y + 1, (0, 0, 0))
    _stamp(image, mask, x, y, color)


def _rgb(value, fallback):
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        return fallback
    return tuple(round(clamp(_number(c, f), 0, 255)) for c, f in zip(value, fallback))


def _hue_dist(a: float, b: float) -> float:
    return abs(((a - b + 0.5) % 1.0) - 0.5)


_PLATINUM_COMBOS = (
    # (analog_h, analog_s, counter_h, counter_s, spark_h, spark_s, side_h, side_s)
    (215 / 360.0, 0.14, 220 / 360.0, 0.30, 210 / 360.0, 0.08, 238 / 360.0, 0.34),  # Platinum & Cool Slate
    (34 / 360.0,  0.16, 32 / 360.0,  0.30, 38 / 360.0,  0.10, 14 / 360.0,  0.32),  # Pearl & Warm Champagne
    (256 / 360.0, 0.14, 262 / 360.0, 0.30, 250 / 360.0, 0.08, 282 / 360.0, 0.32),  # Silver & Soft Lavender
    (202 / 360.0, 0.14, 206 / 360.0, 0.28, 196 / 360.0, 0.08, 226 / 360.0, 0.32),  # Frost & Mist Glacier
)

# 8 hue families -> 31 curated combos: (analog_deg, counter_deg, side_deg, cnt_sat_scale, side_sat_scale)
_COLOR_COMBOS = {
    "red": (
        (15, -44, -58, 1.04, 1.08),
        (-14, 28, 38, 1.00, 0.96),
        (-16, 42, -40, 0.84, 0.96),
        (16, -64, -50, 1.00, 1.06),
    ),
    "orange": (
        (14, -48, -64, 1.04, 1.08),
        (16, -32, -46, 1.04, 1.06),
        (-14, -88, -72, 0.90, 0.96),
        (-16, 18, -42, 0.90, 1.00),
    ),
    "amber": (
        (-16, -42, -58, 1.02, 1.06),
        (-18, -84, -102, 0.96, 1.02),
        (-14, 172, 154, 0.86, 0.90),
    ),
    "green": (
        (18, 46, 62, 1.02, 1.06),
        (16, -58, -42, 0.92, 0.96),
        (-16, 82, 64, 0.98, 1.02),
        (14, 185, 50, 0.84, 1.00),
    ),
    "teal": (
        (16, 44, 58, 1.04, 1.08),
        (18, 84, 68, 0.98, 1.02),
        (14, 186, 172, 0.88, 0.92),
        (20, 56, 96, 1.00, 1.04),
    ),
    "blue": (
        (-14, 48, 64, 1.04, 1.08),
        (16, -30, 38, 0.92, 1.02),
        (-12, 88, 70, 0.92, 0.98),
        (14, 164, 52, 0.82, 1.00),
    ),
    "violet": (
        (16, 48, 62, 1.04, 1.08),
        (-16, -48, -64, 1.02, 1.06),
        (16, 92, 74, 0.90, 0.96),
        (-14, -74, 46, 0.90, 1.02),
    ),
    "magenta": (
        (16, -46, -62, 1.04, 1.08),
        (-16, 46, 58, 1.00, 0.96),
        (14, 72, -44, 0.86, 1.00),
        (-16, -84, -68, 0.92, 0.98),
    ),
}


def _combo_family(hd: float) -> tuple:
    if hd >= 338.0 or hd < 12.0:
        return _COLOR_COMBOS["red"]
    if hd < 38.0:
        return _COLOR_COMBOS["orange"]
    if hd < 65.0:
        return _COLOR_COMBOS["amber"]
    if hd < 162.0:
        return _COLOR_COMBOS["green"]
    if hd < 202.0:
        return _COLOR_COMBOS["teal"]
    if hd < 246.0:
        return _COLOR_COMBOS["blue"]
    if hd < 288.0:
        return _COLOR_COMBOS["violet"]
    return _COLOR_COMBOS["magenta"]


@lru_cache(maxsize=64)
def _colors(primary, secondary, scheme_idx=0):
    """Build a background-faithful 5-color harmony (accent, analog, counter, spark, beat_side)."""
    hue, saturation, value = colorsys.rgb_to_hsv(primary[0] / 255.0, primary[1] / 255.0, primary[2] / 255.0)
    other, sat2, _ = colorsys.rgb_to_hsv(secondary[0] / 255.0, secondary[1] / 255.0, secondary[2] / 255.0)

    def _hsv_rgb(h: float, s: float, v: float):
        return tuple(round(c * 255) for c in colorsys.hsv_to_rgb(h % 1.0, clamp(s, 0.0, 1.0), clamp(v, 0.0, 1.0)))

    def _clean_hue(h: float, allow_green: bool) -> float:
        h %= 1.0
        # Strictly forbid wandering into acid/neon green unless the cover itself is green.
        if (not allow_green) and (0.17 < h < 0.42):
            return 0.135 if h < 0.29 else 0.515
        return h

    # Pure neutral B&W / charcoal covers: pearl silver/platinum pointer + subtle neutral combo.
    if saturation < 0.06:
        ah, a_s, ch, cs, sh, ss, side_h, side_s = _PLATINUM_COMBOS[scheme_idx % len(_PLATINUM_COMBOS)]
        acc_v = clamp(value * 0.30 + 0.66, 0.80, 0.92)
        return (
            _hsv_rgb(hue, 0.06, acc_v),
            _hsv_rgb(ah, a_s, 0.90),
            _hsv_rgb(ch, cs, 0.86),
            _hsv_rgb(sh, ss, 0.94),
            _hsv_rgb(side_h, side_s, 0.88),
        )

    # Tinted muted neutrals (warm sepia, dusty slate, muted taupe) keep the exact background hue.
    if saturation < 0.20:
        acc_s = clamp(saturation * 1.25, 0.16, 0.34)
        acc_v = clamp(value * 0.45 + 0.50, 0.78, 0.92)
        cover_is_green = 0.18 <= hue <= 0.45
        family = _combo_family((hue * 360.0) % 360.0)
        analog_deg, counter_deg, side_deg, _, _ = family[scheme_idx % len(family)]
        h_analog = _clean_hue(hue + analog_deg / 360.0, cover_is_green)
        h_counter = _clean_hue(hue + counter_deg / 360.0, cover_is_green)
        h_spark = _clean_hue(hue + (analog_deg * 0.72) / 360.0, cover_is_green)
        h_side = _clean_hue(hue + side_deg / 360.0, cover_is_green)
        if _hue_dist(h_side, _clean_hue(hue, cover_is_green)) < 0.08:
            h_side = _clean_hue(hue - counter_deg / 360.0, cover_is_green)
        return (
            _hsv_rgb(_clean_hue(hue, cover_is_green), acc_s, acc_v),
            _hsv_rgb(h_analog, clamp(acc_s * 0.90, 0.14, 0.32), min(1.0, acc_v + 0.04)),
            _hsv_rgb(h_counter, clamp(acc_s + 0.12, 0.24, 0.46), clamp(acc_v * 0.96, 0.74, 0.94)),
            _hsv_rgb(h_spark, clamp(acc_s * 0.65, 0.10, 0.24), min(1.0, acc_v + 0.08)),
            _hsv_rgb(h_side, clamp(acc_s + 0.16, 0.28, 0.50), min(1.0, acc_v + 0.04)),
        )

    # Gentle yellow LCD guard only — keep true gold golden.
    if 0.145 < hue < 0.178:
        hue -= 0.015

    cover_is_green = 0.18 <= hue <= 0.45
    acc_h = _clean_hue(hue, cover_is_green)
    acc_s = clamp(saturation * 1.06, 0.34, 0.88)
    acc_v = clamp(value * 0.45 + 0.55, 0.76, 0.98)

    # Honor genuine dual-color covers directly (blue+gold, teal+coral, purple+amber, etc.).
    sec_green_bad = (not cover_is_green) and (0.175 < other < 0.415)
    use_secondary = (sat2 >= 0.24) and (0.07 <= _hue_dist(other, hue) <= 0.50) and (not sec_green_bad)
    if use_secondary:
        raw_diff = ((other - hue + 0.5) % 1.0) - 0.5
        d_sec = 1.0 if raw_diff >= 0.0 else -1.0
        h_analog = _clean_hue(hue + d_sec * 0.045, cover_is_green)
        h_counter = _clean_hue(other, True)
        h_spark = _clean_hue(hue + d_sec * 0.032, cover_is_green)
        h_side = _clean_hue(other + d_sec * 0.035, cover_is_green)
        if _hue_dist(h_side, acc_h) < 0.08:
            h_side = _clean_hue(other, True)
        cnt_s = clamp(sat2 * 1.08, 0.44, 0.88)
        side_s = clamp(sat2 * 1.12, 0.48, 0.90)
    else:
        family = _combo_family((hue * 360.0) % 360.0)
        analog_deg, counter_deg, side_deg, cnt_sat_scale, side_sat_scale = family[scheme_idx % len(family)]
        h_analog = _clean_hue(hue + analog_deg / 360.0, cover_is_green)
        h_counter = _clean_hue(hue + counter_deg / 360.0, cover_is_green)
        h_spark = _clean_hue(hue + (analog_deg * 0.72) / 360.0, cover_is_green)
        h_side = _clean_hue(hue + side_deg / 360.0, cover_is_green)
        if _hue_dist(h_side, acc_h) < 0.08:
            h_side = _clean_hue(hue - counter_deg / 360.0, cover_is_green)
        cnt_s = clamp(acc_s * cnt_sat_scale, 0.36, 0.88)
        side_s = clamp(acc_s * side_sat_scale, 0.38, 0.90)

    analog_s = clamp(acc_s * 0.92, 0.30, 0.82)
    spark_s = clamp(acc_s * 0.66, 0.22, 0.62)

    accent = _hsv_rgb(acc_h, acc_s, acc_v)
    analog = _hsv_rgb(h_analog, analog_s, min(1.0, acc_v + 0.04))
    counter = _hsv_rgb(h_counter, cnt_s, clamp(acc_v * 0.96, 0.74, 0.96))
    spark = _hsv_rgb(h_spark, spark_s, min(1.0, acc_v + 0.08))
    beat_side = _hsv_rgb(h_side, side_s, min(1.0, acc_v + 0.04))
    return accent, analog, counter, spark, beat_side


def _smoothstep(lo, hi, x):
    u = clamp((x - lo) / (hi - lo), 0, 1)
    return u * u * (3 - 2 * u)


@lru_cache(maxsize=2)
def _scrim(deep):
    # A clear upper-middle window, darker corners, and an uninterrupted falloff
    # under the rail. Build once per layout, independent of the cover.
    edge = [1 - .34 * ((x - 159.5) / 160) ** 2 for x in range(SCREEN_W)]
    data = bytearray()
    for y in range(SCREEN_H):
        light = .39 + .25 * _smoothstep(0, 51, y)
        light *= 1 - .93 * _smoothstep(48, 204, y)
        if deep:
            light *= .48
        data.extend(round(255 * (1 - light * factor)) for factor in edge)
    return Image.frombytes("L", SIZE, bytes(data))


@lru_cache(maxsize=1)
def _grain():
    # Fixed, shared noise in all channels avoids both colour speckle and shimmer.
    noise = random.Random(240).randbytes(SCREEN_W * SCREEN_H)
    return Image.frombytes("L", SIZE, noise).point(lambda a: round(a * 4 / 255)).convert("RGB")


@lru_cache(maxsize=4)
def _art(raw, accent):
    if raw:
        try:
            with Image.open(BytesIO(raw)) as source:
                if source.width * source.height <= 24_000_000:
                    source.draft("RGB", (640, 480))
                    art = ImageOps.exif_transpose(source)
                    if "A" in art.getbands() or "transparency" in art.info:
                        rgba = art.convert("RGBA")
                        art = Image.new("RGB", rgba.size, BG_MATTE)
                        art.paste(rgba, mask=rgba.getchannel("A"))
                    return art.convert("RGB")
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
            # A thumbnail may still be arriving from the Windows media session.
            pass
    return Image.new("RGB", SIZE, lerp_color(BG_MATTE, accent, .32))


@lru_cache(maxsize=8)
def _backdrop(raw, accent, view):
    art = _art(raw, accent)
    image = ImageOps.fit(art, SIZE, Image.Resampling.LANCZOS, centering=(.5, .56))
    image.paste((2, 3, 6), (0, 0, *SIZE), _scrim(view != PLAYER))
    image = ImageChops.add(image, _grain(), offset=-2)
    if view == LYRICS:
        mini = ImageOps.fit(art, (34, 34), Image.Resampling.LANCZOS)
        mask = Image.new("L", (136, 136))
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, 135, 135), 24, 255)
        image.paste(mini, (LEFT, 13), mask.resize(mini.size, Image.Resampling.LANCZOS))
        ImageDraw.Draw(image, "RGBA").line((LEFT, 55, RIGHT, 55), (*WHITE, 65))
    elif view == AUDIO:
        draw = ImageDraw.Draw(image, "RGBA")
        for x in BANDS:
            for row in range(12):
                y = 152 - 9 * row
                draw.rounded_rectangle((x, y, x + 18, y + 5), 2, (*WHITE, 24))
    return image


@lru_cache(maxsize=4)
def _badge(kind):
    disc = Image.new("RGBA", (68, 68))
    d = ImageDraw.Draw(disc)
    d.ellipse((0, 0, 67, 67), fill=WHITE)
    dark = (21, 22, 26)
    if kind == "spotify":
        for i, weight in enumerate((7, 6, 5)):
            y = 21 + 12 * i
            pts = [(x, round(y + .011 * (x - 27) ** 2)) for x in range(12 + 2*i, 55 - 2*i)]
            d.line(pts, dark, weight, joint="curve")
            for x, cy in (pts[0], pts[-1]):
                r = weight // 2
                d.ellipse((x-r, cy-r, x+r, cy+r), dark)
    elif kind == "video":
        d.polygon(((25, 16), (25, 52), (53, 34)), dark)
    elif kind == "audiobook":
        d.arc((13, 13, 54, 55), 180, 360, dark, 7)
        for x in (13, 43):
            d.rounded_rectangle((x, 31, x + 11, 50), 4, dark)
    else:
        d.polygon(((22, 20), (50, 14), (50, 23), (22, 29)), dark)
        for x, y in ((22, 47), (44, 42)):
            d.rectangle((x, y - 24, x + 6, y), dark)
            d.ellipse((x - 10, y - 6, x + 6, y + 7), dark)
    return disc.resize((17, 17), Image.Resampling.LANCZOS)


@lru_cache(maxsize=12)
def _icon(name):
    """Single-channel 4x coverage masks, including the three flat button fills."""
    mask = Image.new("L", (96, 96))
    d = ImageDraw.Draw(mask)
    if name == "output":
        d.arc((4, 5, 89, 90), -107, 107, 255, 8)
        d.arc((23, 24, 70, 71), -96, 96, 255, 8)
        d.polygon(((12, 25), (12, 71), (47, 48)), 255)
    elif name == "plus":
        d.ellipse((5, 5, 90, 90), outline=255, width=8)
        d.rounded_rectangle((24, 44, 71, 51), 4, 255)
        d.rounded_rectangle((44, 24, 51, 71), 4, 255)
    elif name == "liked_disc":
        d.ellipse((5, 5, 90, 90), fill=255)
    elif name == "liked_check":
        d.line(((26, 51), (42, 67), (70, 33)), 255, 10, joint="curve")
        for cx, cy in ((26, 51), (42, 67), (70, 33)):
            d.ellipse((cx - 5, cy - 5, cx + 5, cy + 5), fill=255)
    elif name == "shuffle_dot":
        dm = Image.new("L", (24, 24))
        ImageDraw.Draw(dm).ellipse((4, 4, 19, 19), fill=255)
        return dm.resize((6, 6), Image.Resampling.LANCZOS)
    elif name == "shuffle":
        for y, points in ((72, [(6, 23), (17, 23), (25, 26), (34, 36)]),
                          (23, [(6, 72), (17, 72), (25, 69), (32, 63),
                                (57, 32), (65, 26), (74, 23), (87, 23)])):
            d.line(points, 255, 8, joint="curve")
            d.line(((73, y - 14), (88, y), (73, y + 14)), 255, 8, joint="curve")
        d.line(((57, 63), (65, 69), (74, 72), (87, 72)), 255, 8, joint="curve")
    elif name in ("speaker", "muted"):
        d.polygon(((4, 33), (23, 33), (50, 11), (50, 85), (23, 63), (4, 63)), 255)
        if name == "muted":
            d.line((13, 9, 85, 84), 0, 21)
            d.line((13, 9, 85, 84), 255, 9)
        else:
            for r in (24, 42):
                d.arc((48-r, 48-r, 48+r, 48+r), -43, 43, 255, 9)
        return mask.resize((17, 17), Image.Resampling.LANCZOS)
    else:
        center = name in ("pause", "play")
        size = 46 if center else 42
        mask = Image.new("L", (size * 4, size * 4))
        d = ImageDraw.Draw(mask)
        d.ellipse((0, 0, mask.width - 1, mask.height - 1), 42 if center else 34)
        c = size * 2
        if name == "pause":
            for x in (c - 25, c + 9):
                d.rounded_rectangle((x, c - 34, x + 15, c + 33), 5, 255)
        elif name == "play":
            d.polygon(((c - 22, c - 37), (c - 22, c + 37), (c + 38, c)), 255)
        else:
            d.rounded_rectangle((c - 27, c - 29, c - 17, c + 28), 3, 255)
            d.polygon(((c - 20, c), (c + 26, c - 29), (c + 26, c + 29)), 255)
            if name == "next":
                mask = ImageOps.mirror(mask)
        return mask.resize((size, size), Image.Resampling.LANCZOS)
    return mask.resize((24, 24), Image.Resampling.LANCZOS)


def _header(image, device, volume=""):
    font = load_font(14, "bold")
    limit = RIGHT - (80 if volume else 38)
    _label(image, LEFT, 25, _fit(device, font, limit - LEFT), font, shadow=True)
    if volume:
        _label(image, RIGHT - 34, 25, volume, load_font(13, "bold"), "r", shadow=True)
    _stamp(image, _icon("output"), RIGHT - 24, 13)


@lru_cache(maxsize=64)
def _title_overflow(title):
    return max(0, _width(title, load_font(18, "bold")) - TITLE_W)


@lru_cache(maxsize=24)
def _title_fade(height, left, right):
    row = bytes(
        round(255 * _smoothstep(0, 10, min(x if left else 10, TITLE_W - 1 - x if right else 10)))
        for x in range(TITLE_W)
    )
    return Image.frombytes("L", (TITLE_W, 1), row).resize((TITLE_W, height), Image.Resampling.NEAREST)


_MARQUEE_SEP = "•"


@lru_cache(maxsize=32)
def _marquee_strip(title):
    """Build a seamless circular loop strip: title + padded bullet + title."""
    font = load_font(18, "bold")
    mask, shade = _ink(title, font)
    sep_mask, sep_shade = _ink(_MARQUEE_SEP, font)
    gap = 18
    sep_w = sep_mask.width + 2 * gap
    cycle_px = mask.width + sep_w
    total_w = cycle_px + TITLE_W + 2
    h = max(mask.height, sep_mask.height)
    my = (h - mask.height) // 2
    sy = (h - sep_mask.height) // 2

    def build(src_t, src_s):
        strip = Image.new("L", (total_w, h))
        strip.paste(src_t, (0, my))
        strip.paste(src_s, (mask.width + gap, sy))
        strip.paste(src_t, (cycle_px, my))
        return strip

    return build(mask, sep_mask), build(shade, sep_shade), cycle_px, h


def _marquee_offset(t, cycle_px):
    if cycle_px <= 0:
        return 0.0
    if t <= 1.0:
        return 0.0
    return ((t - 1.0) * 34.0) % cycle_px


def _marquee(image, title, t):
    mask_strip, shade_strip, cycle_px, h = _marquee_strip(title)
    offset = _marquee_offset(t, cycle_px)
    x = int(offset)
    fade = _title_fade(h, offset > 0.5, True)
    y = 71 - h // 2
    for layer, row, color in ((shade_strip, y + 1, (0, 0, 0)), (mask_strip, y, WHITE)):
        window = layer.crop((x, 0, x + TITLE_W, h))
        if offset > x:
            adjacent = layer.crop((x + 1, 0, x + TITLE_W + 1, h))
            window = Image.blend(window, adjacent, offset - x)
        _stamp(image, ImageChops.multiply(window, fade), TITLE_X, row, color)


@lru_cache(maxsize=6)
def _player(raw, accent, device, title, badge, playing, draw_title=True):
    image = _backdrop(raw, accent, PLAYER).copy()
    _header(image, device)
    font = load_font(18, "bold")
    x = (SCREEN_W - 24 - _width(title, font)) // 2 if draw_title else LEFT
    disc = _badge(badge)
    _stamp(image, disc.getchannel("A").point(lambda a: a * .55), x, 64, (0, 0, 0))
    image.paste(disc, (x, 63), disc)
    if draw_title:
        _label(image, x + 24, 71, title, font, shadow=True)

    icons = ("previous", "pause" if playing else "play", "next")
    for x, name in zip((101, 160, 219), icons):
        icon = _icon(name)
        _stamp(image, icon, x - icon.width // 2, CONTROL_Y - icon.height // 2)
    return image


def _rel_luma(rgb):
    def _lin(c):
        x = c / 255.0
        return x / 12.92 if x <= 0.04045 else ((x + 0.055) / 1.055) ** 2.4
    return 0.2126 * _lin(rgb[0]) + 0.7152 * _lin(rgb[1]) + 0.0722 * _lin(rgb[2])


def _best_check_ink(bg_rgb):
    dark = (14, 16, 22)
    l_bg = _rel_luma(bg_rgb)
    l_dark = _rel_luma(dark)
    c_dark = (max(l_bg, l_dark) + 0.05) / (min(l_bg, l_dark) + 0.05)
    c_white = (1.0 + 0.05) / (l_bg + 0.05)
    return dark if c_dark >= c_white else WHITE


def _side_controls(image, accent, is_shuffle: bool, is_liked: bool):
    """Draw reactive Shuffle and Like buttons tinted to the active cover accent."""
    hi = lerp_color(accent, WHITE, 0.18)
    luma = _rel_luma(hi)
    if luma < 0.22:
        hi = lerp_color(hi, WHITE, 0.28)

    shuf_icon = _icon("shuffle")
    shuf_color = hi if is_shuffle else (174, 180, 192)
    _stamp(image, shuf_icon, 45 - shuf_icon.width // 2, CONTROL_Y - shuf_icon.height // 2, shuf_color)
    if is_shuffle:
        dot = _icon("shuffle_dot")
        _stamp(image, dot, 45 - dot.width // 2, CONTROL_Y + 15 - dot.height // 2, hi)

    if is_liked:
        disc = _icon("liked_disc")
        chk = _icon("liked_check")
        _stamp(image, disc, 275 - disc.width // 2, CONTROL_Y - disc.height // 2, hi)
        _stamp(image, chk, 275 - chk.width // 2, CONTROL_Y - chk.height // 2, _best_check_ink(hi))
    else:
        plus = _icon("plus")
        _stamp(image, plus, 275 - plus.width // 2, CONTROL_Y - plus.height // 2, (178, 184, 196))


# Sample a compact bell in packet coordinates. Each side can stretch independently
# without changing crest height. Outside its support the played rail is untouched.
_BELL = tuple((i / 40, (1 - (i / 40) ** 2) ** 3) for i in range(-40, 41))
WAVE_H = 31


def _track_personality(title: str, artist: str) -> tuple[float, bool]:
    """Stable per-track (anchor_bias in [-0.10, +0.10], flip_order) for rich static variety."""
    key = f"{title.strip().casefold()}\x1f{artist.strip().casefold()}".encode("utf-8")
    digest = hashlib.blake2b(key, digest_size=4).digest()
    anchor_bias = (digest[0] / 255.0) * 0.20 - 0.10
    flip_order = bool(digest[1] & 1)
    return anchor_bias, flip_order


def _track_scheme(title: str, artist: str) -> int:
    """Deterministic per-track color-theory chord index."""
    key = f"{title.strip().casefold()}\x1f{artist.strip().casefold()}".encode("utf-8")
    digest = hashlib.blake2b(key, digest_size=4).digest()
    return digest[2]


_BASE_CENTERS = (0.21, 0.41, 0.60, 0.79)


def _spring(pos: float, vel: float, target: float, omega: float, dt: float) -> tuple[float, float]:
    """Exact critically damped spring step (C1-smooth, zero overshoot, stable for any dt)."""
    e = math.exp(-omega * dt)
    diff = pos - target
    new_pos = target + (diff + (vel + omega * diff) * dt) * e
    new_vel = (vel - (vel + omega * diff) * omega * dt) * e
    return new_pos, new_vel


def _peak_bin_pos(bins) -> tuple[float, float, float]:
    """Return (normalized_pos_in_0_1, peak_val, prominence_above_mean) with parabolic peak interpolation."""
    n = len(bins)
    if n == 0:
        return 0.5, 0.0, 0.0
    idx = max(range(n), key=lambda k: bins[k])
    peak_v = bins[idx]
    mean_v = sum(bins) / n
    prom = max(0.0, peak_v - mean_v)
    if n == 1:
        return 0.5, peak_v, prom
    # Parabolic sub-bin interpolation for smooth pitch tracking.
    pos = float(idx)
    if 0 < idx < n - 1:
        y0, y1, y2 = bins[idx - 1], bins[idx], bins[idx + 1]
        denom = y0 - 2.0 * y1 + y2
        if abs(denom) > 1e-5:
            pos += clamp(0.5 * (y0 - y2) / denom, -0.5, 0.5)
    return clamp(pos / (n - 1), 0.0, 1.0), peak_v, prom


def _packet(width, phase, anchor_bias=0.0):
    # Span almost the entire played rail up to the ring edge; horizontal motion is driven by audio springs.
    room = max(0, width - 9)
    travel = clamp(0.50 + anchor_bias * 0.5, 0.15, 0.85)
    span = room * 0.96
    start = (room - span) * travel
    return start, span, 0.50


def _wave(
    image, width, phase, breath, heights, colors,
    anchor_bias=0.0, flip_order=False, centers=None, core=None,
    center_vels=None, beat_side=None,
):
    start, span, _ = _packet(width, phase, anchor_bias)
    if span < 8 or max(heights) < 0.5:
        return
    x = LEFT + math.floor(start)
    w = math.ceil(LEFT + start + span) - x
    box = x, RAIL_Y - WAVE_H, x + w, RAIL_Y
    strip = image.crop(box).resize((4 * w, 4 * WAVE_H), Image.Resampling.NEAREST)
    draw = ImageDraw.Draw(strip, "RGBA")
    origin = (LEFT + start - x) * 4
    scale = 4 * min(1.0, (width - 9) / 74.0)
    base = WAVE_H * 4
    if len(colors) >= 5:
        accent, analog, counter, spark, side_rgb = colors[:5]
    else:
        accent, analog, counter = colors[:3]
        spark = lerp_color(accent, counter, 0.45)
        side_rgb = lerp_color(accent, counter, 0.50)
    # Harmonious arc: analog bridges counter & accent; spark sits adjacent to accent.
    palette = (counter, analog, accent, spark) if not flip_order else (spark, accent, analog, counter)

    def silk(center, left, right, height, rgb, alpha):
        cx = origin + center * span * 4
        l = max(2.0, (center - left) * span * 4)
        r = max(2.0, (right - center) * span * 4)
        h = height * scale
        points = [(round(cx + u * (l if u < 0 else r)), base - round(h * v))
                  for u, v in _BELL]
        draw.polygon(points, (*rgb, alpha))

    h0, h1, h2, h3 = (heights[0], heights[1], heights[2], heights[3]) if len(heights) >= 4 else (
        heights[0], heights[1], heights[2], heights[2] * 0.65
    )
    h_vals = (h0, h1, h2, h3)
    if centers is not None and len(centers) >= 4:
        c_vals = tuple(clamp(c, 0.10, 0.90) for c in centers[:4])
    else:
        bias = anchor_bias * 0.35
        c_vals = tuple(clamp(c + bias, 0.12, 0.88) for c in _BASE_CENTERS)

    def _deep_tint(rgb, val_scale=0.66):
        h, s, v = colorsys.rgb_to_hsv(rgb[0] / 255.0, rgb[1] / 255.0, rgb[2] / 255.0)
        return tuple(round(c * 255) for c in colorsys.hsv_to_rgb(h, min(1.0, s * 1.12), v * val_scale))

    # Plane 1: Deep translucent rear silhouettes strictly reusing the 2 signature hues.
    back_l_src, back_r_src = (counter, accent) if not flip_order else (accent, counter)
    back_l_rgb = _deep_tint(back_l_src, 0.66)
    back_r_rgb = _deep_tint(back_r_src, 0.68)
    back_l_h = clamp(0.72 * max(h0, h1 * 0.80) + 0.20 * h1, 0.0, 25.0)
    back_r_h = clamp(0.72 * max(h2 * 0.85, h3) + 0.20 * h2, 0.0, 25.0)
    bl_c = clamp(0.28 + 0.35 * (c_vals[0] - _BASE_CENTERS[0]), 0.15, 0.44)
    br_c = clamp(0.72 + 0.35 * (c_vals[3] - _BASE_CENTERS[3]), 0.56, 0.85)
    if back_l_h >= 0.8:
        silk(bl_c, max(0.0, bl_c - 0.30), min(1.0, bl_c + 0.36), back_l_h, back_l_rgb, 114)
    if back_r_h >= 0.8:
        silk(br_c, max(0.0, br_c - 0.36), min(1.0, br_c + 0.30), back_r_h, back_r_rgb, 110)

    # Plane 2: Crisp midground/foreground silk — role-aware so background accent always leads.
    if not flip_order:
        widths_alpha = (
            (0.27, 0.31, 174, 0),
            (0.28, 0.29, 204, 1),
            (0.27, 0.26, 228, 2),
            (0.24, 0.23, 158, 3),
        )
    else:
        widths_alpha = (
            (0.27, 0.31, 158, 0),
            (0.28, 0.29, 228, 1),
            (0.27, 0.26, 204, 2),
            (0.24, 0.23, 174, 3),
        )

    # Fixed canonical paint order (outer flanks behind inner crests) avoids Z-order popping.
    for idx in (0, 3, 1, 2):
        hv = h_vals[idx]
        if hv < 0.5:
            continue
        cen = c_vals[idx]
        wl_base, wr_base, alpha, ci = widths_alpha[idx]
        neighbor_l = h_vals[idx - 1] if idx > 0 else 0.0
        neighbor_r = h_vals[idx + 1] if idx < 3 else 0.0
        vel = center_vels[idx] if (center_vels is not None and idx < len(center_vels)) else 0.0
        lean = clamp(vel * 0.11, -0.09, 0.09)
        skew_mod = 0.045 * math.sin(breath * (0.67 + 0.19 * idx) + idx * 1.7)
        # Trailing shoulder stretches and leading face steepens as colors glide across the rail.
        wl = clamp(wl_base + skew_mod + lean + 0.003 * (neighbor_l - hv), 0.12, 0.44)
        wr = clamp(wr_base - skew_mod - lean + 0.003 * (neighbor_r - hv), 0.12, 0.44)
        h_fade = clamp((hv - 0.5) / 5.5, 0.35, 1.0) if idx in (0, 3) else clamp((hv - 0.5) / 3.5, 0.55, 1.0)
        silk(cen, max(0.0, cen - wl), min(1.0, cen + wr), hv, palette[ci], round(alpha * h_fade))
        if idx in (1, 2) and hv >= 4.0:
            sheen_rgb = lerp_color(palette[ci], WHITE, 0.26)
            silk(
                cen,
                max(0.0, cen - wl * 0.72),
                min(1.0, cen + wr * 0.72),
                hv * 0.96,
                sheen_rgb,
                round(50 * h_fade),
            )

    # Plane 3: Translucent companion color flanking the detected main beat.
    if beat_side is not None and len(beat_side) == 3:
        sx, sh, sdir = beat_side
        if sh >= 1.2:
            sx = clamp(sx, 0.11, 0.89)
            if sdir >= 0.0:
                wl_s, wr_s = 0.14, 0.24
            else:
                wl_s, wr_s = 0.24, 0.14
            s_alpha = round(184 * clamp((sh - 1.0) / 5.0, 0.35, 1.0))
            silk(sx, max(0.0, sx - wl_s), min(1.0, sx + wr_s), sh, side_rgb, s_alpha)

    # Plane 4: Tight pastel bridge rim + continuous nested luminous white root core.
    if core is not None and len(core) == 4:
        core_center, c_left, c_right, core_h = core
        core_center = clamp(core_center, 0.10, 0.90)
        c_left = clamp(c_left, 0.0, core_center - 0.04)
        c_right = clamp(c_right, core_center + 0.04, 1.0)
    else:
        weights = [max(0.0, hv) ** 2.2 for hv in h_vals]
        w_sum = sum(weights)
        if w_sum > 1e-3:
            core_center = sum(c * w for c, w in zip(c_vals, weights)) / w_sum
            var = sum(w * (c - core_center) ** 2 for c, w in zip(c_vals, weights)) / w_sum
            spread = max(0.20, math.sqrt(var) + 0.16)
            c_left = max(0.0, core_center - spread)
            c_right = min(1.0, core_center + spread)
            core_h = min(20.5, 0.66 * max(h_vals) + 0.14 * (sum(h_vals) / 4.0))
        else:
            core_center, c_left, c_right, core_h = 0.50, 0.24, 0.76, 0.0
    if core_h >= 0.8:
        veil_rgb = lerp_color(accent, WHITE, 0.58)
        silk(
            core_center,
            max(0.0, min(core_center - 0.05, c_left - 0.015)),
            min(1.0, max(core_center + 0.05, c_right + 0.015)),
            min(22.0, core_h * 1.08),
            veil_rgb,
            72,
        )
        for i, opacity in enumerate((44, 62, 86, 122, 166, 214)):
            silk(
                core_center,
                min(core_center - 0.04, c_left + 0.008 * i),
                max(core_center + 0.04, c_right - 0.008 * i),
                core_h * (1.0 - 0.10 * i),
                WHITE,
                opacity,
            )

    image.paste(strip.resize((w, WAVE_H), Image.Resampling.BOX), box)


@lru_cache(maxsize=1)
def _bloom():
    # Continuous radial falloff. The broad outer lobe and compact inner lobe
    # share a single coverage mask, with no stepped rings at low brightness.
    data = bytearray()
    for y in range(-38, 39):
        for x in range(-38, 39):
            r2 = x*x + y*y
            data.append(min(255, round(92 * math.exp(-r2 / 110) + 52 * math.exp(-r2 / 240))))
    return Image.frombytes("L", (77, 77), bytes(data))


@lru_cache(maxsize=64)
def _halo(level):
    return _bloom().point(lambda a: round(a * level / 63))


@lru_cache(maxsize=32)
def _ring(accent, quarter):
    sprite = Image.new("RGBA", (88, 88))
    d = ImageDraw.Draw(sprite)
    d.ellipse((6 + quarter, 6, 81 + quarter, 81), WHITE)
    d.ellipse((14 + quarter, 14, 73 + quarter, 73), accent)
    return sprite.resize((22, 22), Image.Resampling.LANCZOS)


def _rail(
    image, fraction, colors, phase, breath, heights, halo,
    anchor_bias=0.0, flip_order=False, centers=None, core=None,
    center_vels=None, beat_side=None, fading=False,
):
    width = fraction * (RIGHT - LEFT)
    head, quarter = divmod(round(width * 4), 4)
    head += LEFT
    y = RAIL_Y
    draw = ImageDraw.Draw(image, "RGBA")
    if head < RIGHT:
        draw.rounded_rectangle((head, y - 1, RIGHT, y + 1), 1, (*WHITE, 86))
    if head > LEFT:
        for offset, alpha in ((4, 8), (3, 17), (2, 42)):
            for row in (y - offset, y + offset):
                draw.line((LEFT, row, head, row), (*WHITE, alpha))
        _wave(
            image, width, phase, breath, heights, colors,
            anchor_bias=anchor_bias, flip_order=flip_order,
            centers=centers, core=core, center_vels=center_vels, beat_side=beat_side,
        )
        draw.rounded_rectangle((LEFT, y - 1, head, y + 1), 1, WHITE)
    if halo > .008:
        _stamp(image, _halo(round(63 * halo)), head - 38, y - 38, colors[0])
    accent = colors[0]
    if fading:
        accent = tuple(min(252, round(channel / 4) * 4) for channel in accent)
    ring = _ring(accent, quarter)
    image.paste(ring, (head - 11, y - 11), ring)


def _times(image, pos, duration, live, playing, rate):
    font = load_font(13, "regular")
    if not live:
        _label(image, LEFT, TIME_Y, _clock(pos), font, color=MUTED)
        _label(image, RIGHT, TIME_Y, _clock(duration) if duration else "––:––", font, "r", MUTED)
    status = "PAUSED" if not playing else "LIVE" if live else rate
    if status:
        x = 160
        if live and playing:
            ImageDraw.Draw(image).ellipse((140, TIME_Y - 3, 146, TIME_Y + 3), (255, 79, 88))
            x += 6
        _label(image, x, TIME_Y, status, load_font(11, "bold"), "m", (223, 225, 233))


def _volume(image, x, y, width, muted, percent):
    _stamp(image, _icon("muted" if muted else "speaker"), x, y - 8)
    draw_flat_bar(ImageDraw.Draw(image, "RGBA"), (x + 24, y - 2, x + width, y + 1),
                  0 if muted else percent / 100, WHITE, (*WHITE, 76))


def _standby(device, muted, percent, height, phase):
    image = Image.new("RGB", SIZE, BG_MATTE)
    _label(image, 160, 70, "NO MEDIA", load_font(25, "light"), "m")
    font = load_font(14, "regular")
    _label(image, 160, 101, _fit(device, font, 250), font, "m", MUTED)
    points = [(x, round(137 + height * math.sin(.066 * x - phase))) for x in range(42, 279)]
    ImageDraw.Draw(image).line(points, lerp_color((81, 84, 94), WHITE, height / 10))
    _volume(image, 64, 181, 192, muted, percent)
    return image


def _sanitize_lyrics(raw):
    lines = []
    if isinstance(raw, (list, tuple)):
        for pair in raw:
            if isinstance(pair, (tuple, list)) and len(pair) == 2:
                ts, text = _number(pair[0], -1), _clean(pair[1])
                if ts >= 0 and text:
                    lines.append((ts, text))
    lines.sort(key=lambda pair: pair[0])
    return lines


@lru_cache(maxsize=1)
def _lyrics_fade():
    x, y, right, bottom = LYRIC_BOX
    w, h = right - x, bottom - y
    ramp = bytes(round(255 * _smoothstep(0, 29, min(row, h - 1 - row))) for row in range(h))
    return Image.frombytes("L", (1, h), ramp).resize((w, h), Image.Resampling.NEAREST)


def _lyric_lines(image, lines, index, offset):
    fade = _lyrics_fade()
    stage = Image.new("L", fade.size)
    active = load_font(16, "bold")
    context = load_font(14, "regular")
    current = _wrap(lines[index][1], active, 264) if index >= 0 else ("•  •  •",)
    cy = stage.height // 2 + round(offset)
    half = 18 if len(current) == 1 else 28
    ImageDraw.Draw(stage).rounded_rectangle((2, cy - half, stage.width - 3, cy + half), 15, 31)
    for j, text in enumerate(current):
        _label(stage, 16, cy + j * 20 - half + 18, text, active, color=255)
    for direction in (-1, 1):
        for step in range(1, 4):
            n = index + direction * step
            if 0 <= n < len(lines):
                row = cy + direction * (half + 17 + 29 * (step - 1))
                if -12 <= row <= stage.height + 12:
                    _label(stage, 16, row, _fit(lines[n][1], context, 264), context,
                           color=170 if direction > 0 else 134)
    image.paste(WHITE, LYRIC_BOX, ImageChops.multiply(stage, fade))


def _track_info(image, title, artist, left, right, y):
    font, small = load_font(14, "bold"), load_font(12, "regular")
    _label(image, left, y - 8 if artist else y, _fit(title, font, right - left), font)
    if artist:
        _label(image, left, y + 10, _fit(artist, small, right - left), small, color=MUTED)


@lru_cache(maxsize=6)
def _lit_meter(colors):
    # Crop a pre-lit column at each band level instead of redrawing up to 144
    # rounded segments in the render loop.
    meter = Image.new("RGBA", (RIGHT - LEFT, 108))
    draw = ImageDraw.Draw(meter)
    for i, x in enumerate(BANDS):
        hue = lerp_color(colors[0], colors[1], i / 11)
        for j in range(12):
            y = 99 - 9 * j
            tint = lerp_color(hue, WHITE, .08 + .32 * j / 11)
            draw.rounded_rectangle((x - LEFT, y, x - LEFT + 18, y + 5), 2, tint)
    return meter


class NowPlayingPage(PageRenderer):
    page_id = "now_playing"
    title = "NOW PLAYING"
    accent_color = (232, 108, 146)
    sub_view_count = 3
    sub_view_names = ["PLAYER", "LYRICS", "AUDIO"]

    def __init__(self):
        super().__init__()
        self.smooth_seek: bool = True
        self.on_enter()

    def on_enter(self):
        self._wave_phase = 0.0
        self._breath = 0.0
        self._heights = [0.0] * 4
        self._height_vels = [0.0] * 4
        self._centers = list(_BASE_CENTERS)
        self._center_vels = [0.0] * 4
        self._voice_targets_x = list(_BASE_CENTERS)
        self._shift_pos = 0.0
        self._shift_vel = 0.0
        self._beat_nudge = 0.0
        self._beat_dir = 1.0
        self._core_center = 0.50
        self._core_c_vel = 0.0
        self._core_left = 0.24
        self._core_l_vel = 0.0
        self._core_right = 0.76
        self._core_r_vel = 0.0
        self._core_h = 0.0
        self._core_h_vel = 0.0
        self._core_hold = 0.0
        self._sim_time = 0.0
        self._onset_mean = 0.04
        self._onset_times = []
        self._beat_period = 0.50
        self._last_main_beat_t = -10.0
        self._main_beat_pulse = 0.0
        self._main_beat_x = 0.21
        self._side_x = 0.36
        self._side_x_vel = 0.0
        self._side_h = 0.0
        self._side_h_vel = 0.0
        self._side_dir = 1.0
        self._bass_env = 0.0
        self._mid_env = 0.0
        self._snare_env = 0.0
        self._treble_env = 0.0
        self._energy_env = 0.0
        self._flatness_env = 0.5
        self._kick_slot = 0.22
        self._snare_slot = 0.72
        self._shimmer_phase = 0.0
        self._vocal_drift = 0.0
        self._kick_cd = 0.0
        self._snare_cd = 0.0
        self._beat_pulse = 0.0
        self._beat_cd = 0.0
        self._big_jump_cd = 0.0
        self._jump_boost = 0.0
        self._halo_level = 0.0
        self._idle_height = 0.0
        self._levels = [0.0] * 12
        self._lyric_idx = None
        self._lyric_scroll_y = 0.0
        self._last_frame = None
        self._last_view = None
        self._track = None
        self._marquee_title = None
        self._marquee_t = 0.0
        self._display_colors = None
        self._color_floats = None
        keep_flash = (
            getattr(self, "_btn_flash_name", None)
            and (time.monotonic() - getattr(self, "_btn_flash_ts", 0.0)) < 0.35
        )
        if not keep_flash:
            self._btn_flash_name = None
            self._btn_flash = 0.0
            self._btn_flash_ts = 0.0
        self._last_playing = None
        self._last_title_key = None
        self._prior_title_key = None
        self._last_position = 0.0
        self._slide_direction = 0
        self._last_shuffle = None
        self._last_liked = None
        self._btn_suppress_until: dict[str, float] = {}
        self._display_fraction = None
        self._fraction_vel = 0.0
        self._seek_boost = 0.0
        self._seeking = False
        self._fade_from = None
        self._fade_t = self._fade_duration = 0.0

    def trigger_button_feedback(self, button: str) -> None:
        if button in ("play_pause", "pause", "play"):
            button = "center"
        elif button == "prev":
            button = "previous"
        if button in BUTTONS:
            self._btn_flash_name = button
            self._btn_flash = 1.0
            self._btn_flash_ts = time.monotonic()
            self._btn_suppress_until[button] = self._btn_flash_ts + 0.6
            if button in ("previous", "next"):
                # One skip may also change playback state, title, and position.
                for key in ("previous", "next", "center"):
                    self._btn_suppress_until[key] = self._btn_flash_ts + 0.85

    def _update_colors(self, target_colors, dt):
        if self._display_colors == target_colors:
            return
        if self._display_colors is None:
            self._display_colors = self._color_floats = target_colors
            return
        # Keep fractional channels between frames so rounding never stalls a slow fade.
        alpha = 1.0 - math.exp(-dt / 0.13)
        self._color_floats = tuple(
            tuple(a + (b - a) * alpha for a, b in zip(old, new))
            for old, new in zip(self._color_floats, target_colors)
        )
        colors = tuple(tuple(map(round, rgb)) for rgb in self._color_floats)
        if max(abs(a - b) for old, new in zip(colors, target_colors)
               for a, b in zip(old, new)) <= 1:
            self._display_colors = self._color_floats = target_colors
        else:
            self._display_colors = colors

    def _update_fraction(self, fraction, changed, live, dt):
        if changed or self._display_fraction is None or not self.smooth_seek or live:
            self._display_fraction = fraction
            self._fraction_vel = self._seek_boost = 0.0
            self._seeking = False
            return
        if self._seeking or abs(fraction - self._display_fraction) >= 0.035:
            self._seeking = True
            pos, self._fraction_vel = _spring(self._display_fraction, self._fraction_vel, fraction, 16.0, dt)
            self._display_fraction = clamp(pos, 0.0, 1.0)
            gap = abs(fraction - self._display_fraction)
            self._seek_boost = max(self._seek_boost, clamp(gap * 2.2, 0.0, 0.45))
            if gap < 0.002 and abs(self._fraction_vel) < 0.02:
                self._seeking = False
                self._fraction_vel = 0.0
        if not self._seeking:
            self._display_fraction = fraction
        self._seek_boost *= math.exp(-dt / 0.14)

    def _motion(self, media, playing, dt, anchor_bias=0.0, end_factor=1.0):
        self._sim_time += dt
        self._main_beat_pulse *= math.exp(-dt / 0.105)
        self._beat_cd = max(0.0, self._beat_cd - dt)
        self._kick_cd = max(0.0, self._kick_cd - dt)
        self._snare_cd = max(0.0, self._snare_cd - dt)
        self._big_jump_cd = max(0.0, self._big_jump_cd - dt)
        self._core_hold = max(0.0, self._core_hold - dt)
        self._jump_boost *= math.exp(-dt / 0.14)
        self._beat_pulse *= math.exp(-dt / 0.075)
        peak = _level(media.audio_peak)

        if playing:
            bass, mid, treble = map(_level, (media.audio_bass, media.audio_mid, media.audio_treble))
            raw_spec = getattr(media, "spectrum", ())
            if hasattr(raw_spec, "ravel"):
                raw_spec = raw_spec.ravel()
            elif not isinstance(raw_spec, (tuple, list)):
                raw_spec = ()
            if len(raw_spec) >= 12:
                s = tuple(_level(v) for v in raw_spec[:12])
            else:
                s = (
                    bass, bass,
                    clamp(0.75 * bass + 0.25 * mid, 0.0, 1.0),
                    clamp(0.45 * bass + 0.55 * mid, 0.0, 1.0),
                    mid, mid,
                    clamp(0.70 * mid + 0.30 * treble, 0.0, 1.0),
                    clamp(0.45 * mid + 0.55 * treble, 0.0, 1.0),
                    clamp(0.25 * mid + 0.75 * treble, 0.0, 1.0),
                    treble, treble, treble,
                )

            # Wiener spectral flatness dampens random jumps during continuous white/pink noise.
            s_mean = sum(s) / 12.0
            if s_mean > 0.04:
                s_geo = math.exp(sum(math.log(max(1e-3, v)) for v in s) / 12.0)
                flatness = clamp(s_geo / s_mean, 0.0, 1.0)
            else:
                flatness = 0.0
            flat_tau = 0.35 if flatness > self._flatness_env else 0.85
            self._flatness_env += (flatness - self._flatness_env) * (1.0 - math.exp(-dt / flat_tau))
            noise_damp = 1.0 - 0.85 * _smoothstep(0.90, 0.97, self._flatness_env)

            # 4 specialized musical voice signals with deadbands + flatness damping.
            kick_lvl = 0.65 * (sum(s[0:2]) / 2.0) + 0.35 * bass
            bass_flux = max(0.0, kick_lvl - self._bass_env - 0.055) * noise_damp

            vocal_pos, vocal_peak, vocal_prom = _peak_bin_pos(s[2:8])
            vocal_lvl = 0.55 * vocal_peak + 0.45 * mid
            mid_flux = max(0.0, vocal_lvl - self._mid_env - 0.055) * noise_damp

            snare_lvl = 0.65 * (sum(s[4:9]) / 5.0) + 0.35 * max(s[5:9])
            snare_flux = max(0.0, snare_lvl - self._snare_env - 0.060) * noise_damp

            shim_pos, shim_peak, shim_prom = _peak_bin_pos(s[8:12])
            shim_lvl = 0.65 * shim_peak + 0.35 * treble
            treble_flux = max(0.0, shim_lvl - self._treble_env - 0.065) * noise_damp

            energy = 0.35 * kick_lvl + 0.30 * vocal_lvl + 0.20 * snare_lvl + 0.15 * shim_lvl
            beat_flux = max(0.0, energy - self._energy_env - 0.055) * noise_damp

            # Noise-aware asymmetric baseline adaptation: fast valley recovery on music, steady on flat noise.
            alpha_up = 1.0 - math.exp(-dt / 0.46)
            tau_down = 0.17 + 0.25 * (1.0 - noise_damp)
            alpha_down = 1.0 - math.exp(-dt / tau_down)
            self._bass_env += (kick_lvl - self._bass_env) * (alpha_up if kick_lvl > self._bass_env else alpha_down)
            self._mid_env += (vocal_lvl - self._mid_env) * (alpha_up if vocal_lvl > self._mid_env else alpha_down)
            self._snare_env += (snare_lvl - self._snare_env) * (alpha_up if snare_lvl > self._snare_env else alpha_down)
            self._treble_env += (shim_lvl - self._treble_env) * (alpha_up if shim_lvl > self._treble_env else alpha_down)
            self._energy_env += (energy - self._energy_env) * (alpha_up if energy > self._energy_env else alpha_down)

            # Individual prominent voice hits migrate colors via complementary golden-ratio steps.
            if bass_flux > 0.085 and self._kick_cd <= 0.0:
                self._kick_cd = 0.09
                self._kick_slot = (self._kick_slot + 0.381966) % 1.0
                self._beat_pulse = max(self._beat_pulse, clamp(0.45 + bass_flux * 2.8, 0.0, 1.0))

            if snare_flux > 0.085 and self._snare_cd <= 0.0:
                self._snare_cd = 0.09
                self._snare_slot = (self._snare_slot + 0.618034) % 1.0
                self._beat_pulse = max(self._beat_pulse, clamp(0.35 + snare_flux * 2.6, 0.0, 1.0))

            if beat_flux > 0.090 and self._beat_cd <= 0.0:
                self._beat_cd = 0.07
                self._beat_pulse = max(self._beat_pulse, clamp(0.35 + beat_flux * 2.8, 0.0, 1.0))

            self._vocal_drift = (self._vocal_drift + dt * (0.28 + 0.40 * vocal_lvl)) % math.tau
            self._shimmer_phase = (self._shimmer_phase + dt * (0.45 + 0.75 * shim_lvl)) % math.tau
            self._breath += dt * (1.45 + 0.85 * vocal_lvl + 0.65 * shim_lvl + 0.90 * self._beat_pulse)
            self._wave_phase = (self._wave_phase + dt * (0.35 + 0.10 * self._halo_level)) % math.tau

            # Non-uniform specialized target heights: no shared blanket pulse.
            gate = clamp(energy / 0.07, 0.0, 1.0)
            rates = (0.83, 1.17, 0.97, 1.31)
            offsets = (0.0, 1.9, 3.7, 5.1)
            raw_targets = (
                0.6 * gate + 7.8 * (kick_lvl ** 1.75) + 42.0 * bass_flux + 12.5 * self._beat_pulse * clamp(kick_lvl * 1.4, 0.0, 1.0),
                1.2 * gate + 13.5 * (vocal_lvl ** 1.35) + 18.0 * vocal_prom + 22.0 * mid_flux,
                0.4 * gate + 5.5 * (snare_lvl ** 1.9) + 44.0 * snare_flux + 11.0 * beat_flux,
                0.5 * gate + 8.0 * (shim_lvl ** 1.5) + 16.0 * shim_prom + 34.0 * treble_flux,
            )
            target_h = [
                clamp(raw_targets[i] * (0.90 + 0.16 * math.sin(self._breath * rates[i] + offsets[i])), 0.0, 29.5)
                for i in range(4)
            ]

            if end_factor < 1.0:
                target_h = [height * end_factor for height in target_h]

            # Keep each color anchored near its home spot with only subtle musical breathing/pitch lean.
            bias = anchor_bias * 0.30
            target_x = (
                clamp(0.21 + bias + 0.022 * math.sin(self._breath * 0.45) - 0.015 * bass_flux, 0.12, 0.88),
                clamp(0.41 + bias + 0.060 * (vocal_pos - 0.5) + 0.014 * math.sin(self._vocal_drift), 0.12, 0.88),
                clamp(0.60 + bias + 0.024 * math.sin(self._breath * 0.62 + 1.4), 0.12, 0.88),
                clamp(0.79 + bias + 0.050 * (shim_pos - 0.5) + 0.014 * math.cos(self._shimmer_phase), 0.12, 0.88),
            )
            self._voice_targets_x = list(target_x)

            # Strictly rare crisp jump on genuine drops (2.2s cooldown, blocked on flat noise).
            max_delta = max(target_h[i] - self._heights[i] for i in range(4))
            transient = clamp(max(bass_flux, snare_flux, treble_flux, beat_flux) * 3.4, 0.0, 1.0)
            if (
                (bass_flux > 0.30 or snare_flux > 0.30 or beat_flux > 0.28)
                and max_delta > 11.0
                and (energy > self._energy_env * 1.35 or kick_lvl > self._bass_env * 1.55)
                and self._flatness_env < 0.95
                and flatness < 0.94
                and self._big_jump_cd <= 0.0
            ):
                self._jump_boost = 1.0
                self._big_jump_cd = 2.20
                for i in range(4):
                    if target_h[i] > self._heights[i] + 5.0:
                        self._height_vels[i] += 24.0 * clamp((target_h[i] - self._heights[i]) / 16.0, 0.0, 1.0)

            halo_target = clamp(0.24 + 0.26 * peak + 0.28 * self._beat_pulse, 0.0, 0.78)
            halo_target = min(0.78, halo_target + 0.5 * self._seek_boost) * end_factor
            self._halo_level += (halo_target - self._halo_level) * (1.0 - math.exp(-dt / 0.055))

            omega_c = 7.5 + 3.0 * transient
            for i in range(4):
                nc, nv = _spring(self._centers[i], self._center_vels[i], target_x[i], omega_c, dt)
                if nc <= 0.11:
                    nc, nv = 0.11, max(0.0, nv)
                elif nc >= 0.89:
                    nc, nv = 0.89, min(0.0, nv)
                self._centers[i], self._center_vels[i] = nc, nv

            base_attack = 12.0 + 17.0 * noise_damp
            release_omegas = (17.0, 12.5, 20.0, 19.0)
            for i in range(4):
                rising = target_h[i] > self._heights[i]
                omega_h = (
                    (base_attack + 18.0 * transient + 14.0 * self._jump_boost)
                    if rising
                    else (release_omegas[i] + 3.0 * self._jump_boost)
                )
                nh, nv = _spring(self._heights[i], self._height_vels[i], target_h[i], omega_h, dt)
                if nh <= 0.0:
                    nh, nv = 0.0, 0.0
                elif nh >= 29.5:
                    nh, nv = 29.5, min(0.0, nv)
                self._heights[i], self._height_vels[i] = nh, nv

            weights = [max(0.0, h) ** 1.6 for h in self._heights]
            w_sum = sum(weights)
            if w_sum > 1e-3:
                weighted_c = sum(c * w for c, w in zip(self._centers, weights)) / w_sum
                tc_core = 0.78 * weighted_c + 0.22 * 0.50
                var = sum(w * (c - weighted_c) ** 2 for c, w in zip(self._centers, weights)) / w_sum
                spread = max(0.22, math.sqrt(var) + 0.16)
                tl_core = max(0.0, tc_core - spread)
                tr_core = min(1.0, tc_core + spread)
                th_core = min(20.5, 0.66 * max(self._heights) + 0.12 * (sum(self._heights) / 4.0))
            else:
                tc_core, tl_core, tr_core, th_core = 0.50, 0.24, 0.76, 0.0

            dist_now = abs(self._core_center - 0.50)
            dist_tgt = abs(tc_core - 0.50)
            same_side = (self._core_center - 0.50) * (tc_core - 0.50) >= 0.0
            returning_to_center = (dist_tgt < dist_now - 0.01) and (same_side or dist_tgt < 0.09)

            if max(self._heights) > 13.0 and dist_tgt > 0.07:
                self._core_hold = max(self._core_hold, 0.60)

            if returning_to_center:
                # Hold steady during inter-beat gaps; drift lazily back to center only during longer breaks.
                omega_core_x = 1.1 if self._core_hold > 0.0 else 2.2
            else:
                omega_core_x = 6.5 + 3.5 * transient

            omega_core_h = (24.0 + 14.0 * transient + 10.0 * self._jump_boost) if th_core > self._core_h else 15.0
            nc, ncv = _spring(self._core_center, self._core_c_vel, tc_core, omega_core_x, dt)
            self._core_center, self._core_c_vel = clamp(nc, 0.10, 0.90), (0.0 if nc <= 0.10 or nc >= 0.90 else ncv)
            nl, nlv = _spring(self._core_left, self._core_l_vel, tl_core, omega_core_x, dt)
            max_l = self._core_center - 0.05
            self._core_left, self._core_l_vel = clamp(nl, 0.0, max_l), (0.0 if nl <= 0.0 or nl >= max_l else nlv)
            nr, nrv = _spring(self._core_right, self._core_r_vel, tr_core, omega_core_x, dt)
            min_r = self._core_center + 0.05
            self._core_right, self._core_r_vel = clamp(nr, min_r, 1.0), (0.0 if nr <= min_r or nr >= 1.0 else nrv)
            nh, nhv = _spring(self._core_h, self._core_h_vel, th_core, omega_core_h, dt)
            self._core_h, self._core_h_vel = clamp(nh, 0.0, 20.5), (0.0 if nh <= 0.0 or nh >= 20.5 else nhv)

            # Tempo-aware main-beat detector + companion color off to the side of the main beat.
            onset = 0.62 * bass_flux + 0.23 * beat_flux + 0.15 * snare_flux
            self._onset_mean += (onset - self._onset_mean) * (1.0 - math.exp(-dt / 1.2))
            last_onset_t = self._onset_times[-1] if self._onset_times else -10.0
            if (
                self._flatness_env < 0.96
                and onset > max(0.095, 1.85 * self._onset_mean)
                and (self._sim_time - last_onset_t) >= 0.16
            ):
                self._onset_times.append(self._sim_time)
                cutoff = self._sim_time - 10.0
                self._onset_times = [ts for ts in self._onset_times if ts >= cutoff][-16:]
                if len(self._onset_times) >= 3:
                    # Weighted near-neighbor consensus tempo estimate folded into [0.28, 0.85]s.
                    intervals = []
                    n_ts = len(self._onset_times)
                    for a_i in range(n_ts):
                        for b_i in range(a_i + 1, min(n_ts, a_i + 3)):
                            iv = self._onset_times[b_i] - self._onset_times[a_i]
                            if iv < 0.16:
                                continue
                            lag = b_i - a_i
                            w = 2.0 if lag == 1 else 1.0
                            while iv > 0.85:
                                iv *= 0.5
                            while iv < 0.28:
                                iv *= 2.0
                            intervals.append((iv, w))
                    if intervals:
                        best_iv, best_score = self._beat_period, -1.0
                        for cand, _ in intervals:
                            score = sum(w for other_iv, w in intervals if abs(other_iv - cand) <= 0.055)
                            if score > best_score:
                                best_score = score
                                best_iv = cand
                        if best_iv > 0.58 and best_iv * 0.5 >= 0.29:
                            half_iv = best_iv * 0.5
                            half_score = sum(w for other_iv, w in intervals if abs(other_iv - half_iv) <= 0.055)
                            if half_score >= best_score * 0.65:
                                best_iv, best_score = half_iv, half_score
                        if best_score >= 3.0:
                            self._beat_period += (best_iv - self._beat_period) * 0.32

                elapsed = self._sim_time - self._last_main_beat_t
                rem = elapsed % self._beat_period
                phase_err = min(rem, self._beat_period - rem)
                on_grid = (elapsed >= self._beat_period * 0.72) and (phase_err <= self._beat_period * 0.24)
                strong_accent = (bass_flux > 0.15 or onset > max(0.16, 2.2 * self._onset_mean)) and (elapsed >= 0.24)
                cold_start = elapsed >= 1.5
                if on_grid or strong_accent or cold_start:
                    self._last_main_beat_t = self._sim_time
                    self._main_beat_pulse = max(self._main_beat_pulse, clamp(0.62 + onset * 2.4, 0.0, 1.0))
                    is_snare_main = snare_flux > bass_flux * 1.15 and snare_flux > 0.09
                    self._main_beat_x = self._centers[2] if is_snare_main else self._centers[0]
                    self._side_dir = 1.0 if self._main_beat_x < 0.50 else -1.0

            target_side_x = clamp(self._main_beat_x + self._side_dir * 0.155, 0.12, 0.88)
            sx, sxv = _spring(self._side_x, self._side_x_vel, target_side_x, 7.0, dt)
            self._side_x = clamp(sx, 0.11, 0.89)
            self._side_x_vel = 0.0 if (sx <= 0.11 or sx >= 0.89) else sxv

            target_side_h = clamp(22.5 * (self._main_beat_pulse ** 0.85) * gate, 0.0, 24.5)
            target_side_h *= end_factor
            omega_sh = 28.0 if target_side_h > self._side_h else 14.0
            sh, shv = _spring(self._side_h, self._side_h_vel, target_side_h, omega_sh, dt)
            self._side_h = clamp(sh, 0.0, 24.5)
            self._side_h_vel = 0.0 if (sh <= 0.0 or sh >= 24.5) else shv
        else:
            env_decay = math.exp(-dt / 0.22)
            self._bass_env *= env_decay
            self._mid_env *= env_decay
            self._snare_env *= env_decay
            self._treble_env *= env_decay
            self._energy_env *= env_decay
            self._flatness_env += (0.5 - self._flatness_env) * (1.0 - math.exp(-dt / 0.5))
            self._halo_level *= math.exp(-dt / 0.06)
            self._core_hold = 0.0
            self._main_beat_pulse = 0.0

            for i in range(4):
                nh, nv = _spring(self._heights[i], self._height_vels[i], 0.0, 13.5, dt)
                if nh < 0.25 and abs(nv) < 0.5:
                    nh, nv = 0.0, 0.0
                self._heights[i], self._height_vels[i] = max(0.0, nh), nv

            nh, nhv = _spring(self._core_h, self._core_h_vel, 0.0, 13.5, dt)
            if nh < 0.25 and abs(nhv) < 0.5:
                nh, nhv = 0.0, 0.0
            self._core_h, self._core_h_vel = max(0.0, nh), nhv

            sh, shv = _spring(self._side_h, self._side_h_vel, 0.0, 13.5, dt)
            if sh < 0.25 and abs(shv) < 0.5:
                sh, shv = 0.0, 0.0
            self._side_h, self._side_h_vel = max(0.0, sh), shv

    def _lyrics(self, image, media, title, artist, pos, fraction, live, dt):
        clock = "LIVE" if live else _clock(pos)
        font = load_font(13, "regular")
        _track_info(image, title, artist, 66, RIGHT - _ink(clock, font)[0].width - 10, 29)
        _label(image, RIGHT, 29, clock, font, "r", MUTED)
        if fraction > 0:
            end = LEFT + round(fraction * (RIGHT - LEFT))
            ImageDraw.Draw(image).line((LEFT, 55, end, 55), WHITE)

        lines = _sanitize_lyrics(media.lyrics_lines)
        if not lines:
            self._lyric_idx = None
            self._lyric_scroll_y = 0
            message = "Syncing lyrics…" if media.lyrics_status == "loading" else "No synced lyrics"
            _label(image, 160, 137, message, load_font(16, "bold"), "m", MUTED)
            return
        idx = find_active_lyric_index(lines, pos)
        if self._lyric_idx is not None and idx != self._lyric_idx:
            shift = (idx - self._lyric_idx) * 35
            self._lyric_scroll_y = clamp(self._lyric_scroll_y + shift, -45, 45)
        self._lyric_idx = idx
        self._lyric_scroll_y *= math.exp(-dt / .13)
        _lyric_lines(image, lines, idx, self._lyric_scroll_y)

    def _spectrum(self, image, spectrum, colors, dt):
        meter = _lit_meter(colors)
        if hasattr(spectrum, "ravel"):
            spectrum = spectrum.ravel()
        elif not isinstance(spectrum, (tuple, list)):
            spectrum = ()
        for i, x in enumerate(BANDS):
            sample = _level(spectrum[i]) if i < len(spectrum) else 0
            old = self._levels[i]
            self._levels[i] += (sample - old) * (1 - math.exp(-dt / (.065 if sample > old else .20)))
            count = round(self._levels[i] * 12)
            if count:
                top = 108 - 9 * count
                column = meter.crop((x - LEFT, top, x - LEFT + 19, 108))
                image.paste(column, (x, 53 + top), column)

    def _transition(self, view, track, frame, dt):
        if self._last_frame is not None and (view != self._last_view or track != self._track):
            self._slide_direction = 0
            if view != self._last_view:
                self._slide_direction = 1 if (view - self._last_view) % self.sub_view_count == 1 else -1
            self._fade_duration = .20 if self._slide_direction else .16
            self._fade_from = self._last_frame
            self._fade_t = 0
        self._last_view, self._track = view, track
        if self._fade_from is not None:
            self._fade_t += dt
            if self._fade_t >= self._fade_duration:
                self._fade_from = None
            else:
                alpha = ease_out_cubic(self._fade_t / self._fade_duration)
                if self._slide_direction:
                    dy = self._slide_direction * round(alpha * frame.height)
                    canvas = Image.new("RGB", frame.size)
                    canvas.paste(self._fade_from, (0, -dy))
                    canvas.paste(frame, (0, self._slide_direction * frame.height - dy))
                    frame = canvas
                else:
                    frame = Image.blend(self._fade_from, frame, alpha)
        self._last_frame = frame
        return frame

    def render(self, t: float, dt: float, state: DashboardState) -> Image.Image:
        media = getattr(state, "media", None)
        if not isinstance(media, MediaData):
            media = MediaData(**{f.name: getattr(media, f.name) for f in fields(MediaData)
                                 if hasattr(media, f.name)})
        dt = clamp(_number(dt, .05), 0, .25)
        device = _device(media.audio_device)
        muted = bool(_level(media.muted))
        percent = round(clamp(_number(media.volume_pct), 0, 100))
        if not _level(media.active):
            if self._last_frame is not None:
                self.on_enter()
            height = 10 * _level(media.audio_peak)
            self._idle_height += (height - self._idle_height) * (1 - math.exp(-dt / .12))
            self._breath += dt * 2.4
            return _standby(device, muted, percent, self._idle_height, self._breath)

        view = self.interaction.sub_view % self.sub_view_count
        playing = bool(_level(media.is_playing))
        source = _clean(media.source_app) or "Media"
        title = _clean(media.title) or source
        artist = _clean(media.artist) or _clean(media.subtitle)
        anchor_bias, flip_order = _track_personality(title, artist)
        kind = _clean(media.media_kind).lower()
        live = kind == "live" or bool(_level(media.is_live))
        rate = ""
        if live or kind == "video":
            badge = "video"
        elif kind in ("audiobook", "podcast"):
            badge = "audiobook"
            speed = _number(media.playback_rate, 1)
            rate = f"{speed:g}×" if speed > 0 else "1×"
            artist = artist.removesuffix(rate).rstrip(" ·")
        else:
            badge = "spotify" if "spotify" in source.casefold() else "music"

        # The provider already interpolates position using the playback rate.
        duration = clamp(_number(media.duration_s), 0, 35999999)
        pos = clamp(_number(media.position_s), 0, duration or 35999999)
        fraction = 1 if live else (pos / duration if duration else 0)
        raw = media.art_bytes if isinstance(media.art_bytes, bytes) else b""
        palette = media.palette
        if not isinstance(palette, (tuple, list)) or len(palette) < 2:
            palette = DEFAULT_PALETTE
        target_colors = _colors(
            _rgb(palette[0], DEFAULT_PALETTE[0]),
            _rgb(palette[1], DEFAULT_PALETTE[1]),
            _track_scheme(title, artist),
        )
        track = (title, artist, badge, _clean(media.art_hash), raw)
        changed = track != self._track
        if view != self._last_view or changed:
            self._lyric_idx = None
            self._lyric_scroll_y = 0
        # Keep marquee running smoothly even when art_hash/thumbnail updates asynchronously.
        if title != self._marquee_title:
            self._marquee_title = title
            self._marquee_t = 0.0
        else:
            self._marquee_t += dt
        # Auto-highlight transport buttons when playback state, track, shuffle, or like changes.
        is_shuffle = bool(getattr(media, "is_shuffle", False))
        is_liked = bool(getattr(media, "is_liked", False))
        now_m = time.monotonic()
        title_key = (source, title, artist, _clean(media.album))
        same_track = self._last_title_key == title_key
        # Direct presses take precedence over delayed metadata. Never send a
        # second transport command when Spotify itself handled the click.
        inferred = None
        if self._last_title_key is not None and not same_track:
            inferred = "previous" if title_key == self._prior_title_key else "next"
            self._prior_title_key = self._last_title_key
        elif same_track:
            if playing != self._last_playing:
                inferred = "center"
            elif is_shuffle != self._last_shuffle:
                inferred = "shuffle"
            elif is_liked != self._last_liked:
                inferred = "like"
            elif not live and abs(pos - self._last_position) >= 2.5:
                inferred = "previous" if pos < self._last_position else "next"
        if (inferred and now_m >= self._btn_suppress_until.get(inferred, 0.0)
                and now_m - self._btn_flash_ts > 0.28):
            self.trigger_button_feedback(inferred)
        self._last_position = pos
        self._last_playing = playing
        self._last_title_key = title_key
        self._last_shuffle = is_shuffle
        self._last_liked = is_liked
        self._update_colors(target_colors, dt)
        self._update_fraction(fraction, changed, live, dt)
        remaining = duration - pos
        end_factor = 1.0
        if playing and not live and duration >= 15.0 and 0.0 <= remaining <= 2.5:
            end_factor = 0.72 + 0.28 * clamp(remaining / 2.5, 0.0, 1.0)
        self._motion(media, playing, dt, anchor_bias=anchor_bias, end_factor=end_factor)

        if view == PLAYER:
            overflow = _title_overflow(title)
            frame = _player(raw, target_colors[0], device, title, badge, playing, draw_title=not overflow).copy()
            if overflow:
                _marquee(frame, title, self._marquee_t)
            _rail(
                frame, self._display_fraction, self._display_colors, self._wave_phase, self._breath,
                self._heights, self._halo_level,
                fading=self._display_colors != target_colors,
                anchor_bias=anchor_bias, flip_order=flip_order,
                centers=tuple(self._centers),
                core=(self._core_center, self._core_left, self._core_right, self._core_h),
                center_vels=tuple(self._center_vels),
                beat_side=(self._side_x, self._side_h, self._side_dir),
            )
            _times(frame, pos, duration, live, playing, rate)
            _side_controls(frame, self._display_colors[0], is_shuffle, is_liked)
        elif view == LYRICS:
            frame = _backdrop(raw, target_colors[0], LYRICS).copy()
            self._lyrics(frame, media, title, artist, pos, self._display_fraction, live, dt)
        else:
            frame = _backdrop(raw, target_colors[0], AUDIO).copy()
            _header(frame, device, f"{0 if muted else percent}%")
            self._spectrum(frame, media.spectrum, self._display_colors, dt)
            _track_info(frame, title, artist, LEFT, 184, 191)
            _volume(frame, 196, 191, RIGHT - 196, muted, percent)

        frame = self._transition(view, track, frame, dt)
        if view == PLAYER and self._btn_flash_name:
            f = self._btn_flash
            x, r = BUTTONS[self._btn_flash_name]
            d = ImageDraw.Draw(frame, "RGBA")
            rr = r + 2 + round(3 * (1.0 - f))
            d.ellipse(
                (x - rr, CONTROL_Y - rr, x + rr - 1, CONTROL_Y + rr - 1),
                outline=(*self._display_colors[0], round(165 * f)),
                width=2,
            )
            fill_alpha = 52 if self._btn_flash_name in ("like", "shuffle") else 86
            d.ellipse(
                (x - r, CONTROL_Y - r, x + r - 1, CONTROL_Y + r - 1),
                fill=(*WHITE, round(fill_alpha * f)),
                outline=(*WHITE, round(240 * f)),
                width=2,
            )
        if self._btn_flash_name:
            self._btn_flash *= math.exp(-dt / 0.22)
            if self._btn_flash < 0.03:
                self._btn_flash_name = None
                self._btn_flash = 0.0
        return frame
