"""YesPlayMusic 3.2 Record Shelf adapted to Apple Liquid Glass for the 320x240 Ryujin LCD."""

from __future__ import annotations

import math
from dataclasses import dataclass
from functools import lru_cache
from io import BytesIO
from typing import Sequence

import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageOps

from ryujin_dash.gfx import SCREEN_H, SCREEN_W, clamp, lerp_color, load_font

# YesPlayMusic + Apple Liquid Glass tokens
GROUND = (18, 18, 24)
INK = (255, 255, 255)
MUTED_A = 215
HEART_ROSE = (255, 107, 119)
LUMA = np.array([0.2126, 0.7152, 0.0722], dtype=np.float32)

# Shelf geometry directly below top status header (y = 0..22)
SHELF_TOP = 26
SHELF_BASE = 168            # exclusive bottom rail (y = 26..167 inclusive -> 142 px tall)
SHELF_TALL = 142            # pulled-out card height
SHELF_SPINE_H = 130         # closed spine height (y = 38..167 inclusive)
SHELF_OPEN_W = 118
SHELF_SPACING = 3
SHELF_EXTRA_PAD = 6         # 3px breathing gap each side of the open card
SHELF_OVERSCAN = 40
SHELF_EDGE_FADE = 26        # smooth alpha feather into ambient backdrop (no black bars!)

# Timeline tick ruler (y = 172..185)
TICK_START_X = 16
TICK_STEP = 5
TICK_COUNT = 58             # x = 16, 21, ..., 301
TICK_W = 2
TICK_BASE_Y = 185           # bottom edge of ticks (height 2..8 -> top 178..184 / 177..185)
TICK_SIGMA = 13.0

# Slimmed-down 2-capsule Apple Liquid Glass bar (y = 189..216, h = 28, strictly clear of y=223..239)
BAR_TOP = 189
BAR_H = 28
BAR_BOT = BAR_TOP + BAR_H - 1   # 216
BAR_RADIUS = 10
PROG_BOX = (10, BAR_TOP, 235, BAR_BOT)     # w = 226
TRANS_BOX = (242, BAR_TOP, 309, BAR_BOT)   # w = 68

# HUD protection line
HUD_Y = 223

# Exact critically-damped harmonic spring (calm, zero-overshoot ~0.48s glide at 20 Hz)
SPRING_OMEGA = 9.0
SPRING_ZETA = 1.0
_MAX_SPRING_STEP = 0.005


def _clean_text(value: object) -> str:
    return " ".join(str(value)[:256].split()) if isinstance(value, str) else ""


def _num(value: object, default: float = 0.0) -> float:
    try:
        n = float(value)  # type: ignore[arg-type]
        return n if math.isfinite(n) else default
    except (TypeError, ValueError, OverflowError):
        return default


def _rgb(value: object, fallback: tuple[int, int, int]) -> tuple[int, int, int]:
    if isinstance(value, (tuple, list)) and len(value) == 3:
        return (
            round(clamp(_num(value[0], fallback[0]), 0, 255)),
            round(clamp(_num(value[1], fallback[1]), 0, 255)),
            round(clamp(_num(value[2], fallback[2]), 0, 255)),
        )
    return fallback


def _luma(c: tuple[int, int, int]) -> float:
    return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]


def _smoothstep(start: float, end: float, x: np.ndarray) -> np.ndarray:
    u = np.clip((x - start) / (end - start), 0.0, 1.0)
    return u * u * (3.0 - 2.0 * u)


def _clock(seconds: float) -> str:
    total = max(0, int(seconds))
    minutes, sec = divmod(total, 60)
    hours, minute = divmod(minutes, 60)
    return f"{hours}:{minute:02}:{sec:02}" if hours else f"{minute}:{sec:02}"


def _fit_text(text: str, font, max_w: float) -> str:
    if not text or max_w <= 0:
        return ""
    if font.getbbox(text)[2] <= max_w:
        return text
    ell = "…"
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if font.getbbox(text[:mid] + ell)[2] <= max_w:
            lo = mid
        else:
            hi = mid - 1
    return (text[:lo].rstrip() + ell) if lo > 0 else ""


@dataclass(frozen=True)
class _AlbumKey:
    """Immutable cacheable snapshot of a single album entry."""

    album_id: str
    title: str
    artist: str
    year: int
    art_hash: str
    art_bytes: bytes
    card_color: tuple[int, int, int]
    on_card_color: tuple[int, int, int]
    deep_color: tuple[int, int, int]
    dark_text: bool
    track_count: int
    is_blank: bool = False
    is_video: bool = False


def spine_width(track_count: int) -> int:
    """Thickness of a closed record spine in pixels (18..22 px)."""
    return 18 + min(max(int(track_count), 1), 22) * 4 // 22


def shelf_open(i: int, pos: float) -> float:
    """How far record i is pulled out at shelf position pos (0..1)."""
    return clamp(1.0 - abs(float(i) - float(pos)), 0.0, 1.0)


class ShelfGeometry:
    """Precomputed closed-shelf layout coordinates matching ypm3_shelf.go."""

    def __init__(self, albums: Sequence[_AlbumKey]) -> None:
        self.albums = tuple(albums)
        self.spines: list[float] = []
        self.lefts: list[float] = []
        x = 0.0
        for a in self.albums:
            sw = 18.0 if a.is_blank else float(spine_width(a.track_count))
            self.spines.append(sw)
            self.lefts.append(x)
            x += sw + SHELF_SPACING

    def frame(self, pos: float, width: float = float(SCREEN_W)) -> "ShelfFrame":
        return ShelfFrame(self, pos, width)


class ShelfFrame:
    """Per-position geometry snapshot with at most two neighboring records expanded."""

    def __init__(self, g: ShelfGeometry, pos: float, width: float) -> None:
        self.g = g
        self.pos = float(pos)
        self.width = float(width)
        self.affected: list[tuple[int, float]] = []
        n = len(g.spines)
        floor = math.floor(self.pos)
        for i in range(floor - 1, floor + 3):
            if 0 <= i < n:
                o = shelf_open(i, self.pos)
                if o > 0.0:
                    extra = (SHELF_OPEN_W + SHELF_EXTRA_PAD - g.spines[i]) * o
                    self.affected.append((i, extra))
        if n == 0:
            self.shift = 0.0
            return
        if n == 1:
            anchor = self.center_at(0) + self.pos * 18.0
        else:
            lo = min(max(floor, 0), n - 2)
            a = self.center_at(lo)
            b = self.center_at(lo + 1)
            anchor = a + (b - a) * (self.pos - float(lo))
        self.shift = (self.width * 0.5) - anchor

    def extra_at(self, i: int) -> float:
        for idx, extra in self.affected:
            if idx == i:
                return extra
        return 0.0

    def extra_before(self, i: int) -> float:
        out = 0.0
        for idx, extra in self.affected:
            if idx < i:
                out += extra
        return out

    def width_at(self, i: int) -> float:
        return self.g.spines[i] + self.extra_at(i)

    def left_at(self, i: int) -> float:
        return self.g.lefts[i] + self.extra_before(i)

    def right_at(self, i: int) -> float:
        return self.left_at(i) + self.width_at(i)

    def center_at(self, i: int) -> float:
        return self.left_at(i) + self.width_at(i) * 0.5

    def visible(self) -> tuple[int, int]:
        n = len(self.g.spines)
        if n == 0 or self.width <= 0:
            return 0, 0
        first = n
        end = n
        for i in range(n):
            if self.shift + self.right_at(i) > -SHELF_OVERSCAN:
                first = i
                break
        for i in range(first, n):
            if self.shift + self.left_at(i) >= self.width + SHELF_OVERSCAN:
                end = i
                break
        return first, end


# ---------------------------------------------------------------------------
# Cached Liquid Glass masks, edge feather, shadows & sprites
# ---------------------------------------------------------------------------

@lru_cache(maxsize=128)
def _rounded_mask(size: tuple[int, int], radius: int) -> Image.Image:
    w, h = size
    scale = 4
    hi = Image.new("L", (w * scale, h * scale), 0)
    ImageDraw.Draw(hi).rounded_rectangle(
        (0, 0, w * scale - 1, h * scale - 1), radius=max(0, radius * scale), fill=255
    )
    return hi.resize((w, h), Image.Resampling.BOX)


@lru_cache(maxsize=128)
def _rounded_rim(size: tuple[int, int], radius: int) -> Image.Image:
    w, h = size
    scale = 4
    hi = Image.new("L", (w * scale, h * scale), 0)
    d = ImageDraw.Draw(hi)
    r = max(0, radius * scale)
    d.rounded_rectangle((0, 0, w * scale - 1, h * scale - 1), radius=r, fill=255)
    d.rounded_rectangle((scale, scale, w * scale - scale - 1, h * scale - scale - 1),
                        radius=max(0, r - scale), fill=0)
    return hi.resize((w, h), Image.Resampling.BOX)


@lru_cache(maxsize=96)
def _liquid_rim_overlay(size: tuple[int, int], radius: int, strength_scale: float = 1.0) -> Image.Image:
    """Quiet uniform matte frosted hairline border (no top sheen or specular corner flares)."""
    rim = _rounded_rim(size, radius)
    edge_alpha = round(clamp(46.0 * strength_scale, 0.0, 255.0))
    edge_a = rim.point(lambda a: round(a * edge_alpha / 255.0))
    out = Image.new("RGBA", size, (*INK, 0))
    out.putalpha(edge_a)
    return out


@lru_cache(maxsize=1)
def _shelf_edge_alpha_mask() -> Image.Image:
    """Seamless horizontal alpha feather so outer spines breathe into the ambient canvas."""
    h = SHELF_BASE - SHELF_TOP + 8  # covers [SHELF_TOP - 4 .. SHELF_BASE + 4) -> y=22..171 inclusive
    x = np.arange(SCREEN_W, dtype=np.float32)
    left = _smoothstep(0.0, float(SHELF_EDGE_FADE), x)
    right = 1.0 - _smoothstep(float(SCREEN_W - 1 - SHELF_EDGE_FADE), float(SCREEN_W - 1), x)
    ramp = np.clip(np.rint(left * right * 255.0), 0, 255).astype(np.uint8)
    return Image.fromarray(np.broadcast_to(ramp[None, :], (h, SCREEN_W)).copy(), mode="L")


@lru_cache(maxsize=1)
def _card_shadow() -> Image.Image:
    """Tight Apple Liquid Glass drop shadow with smooth 2D border feathering (zero cutoff cliffs)."""
    pad_x = 12
    pad_top = 4
    pad_bot = 4
    sw = SHELF_OPEN_W + pad_x * 2   # 142
    sh = SHELF_TALL + pad_top + pad_bot  # 150 (fits cleanly inside strip y=22..171)

    tmp_pad = 14
    tmp_w = SHELF_OPEN_W + tmp_pad * 2
    tmp_h = SHELF_TALL + tmp_pad * 2
    mask = Image.new("L", (tmp_w, tmp_h), 0)
    card_mask = _rounded_mask((SHELF_OPEN_W, SHELF_TALL), 12)
    mask.paste(card_mask, (tmp_pad, tmp_pad + 1))
    blurred = mask.filter(ImageFilter.GaussianBlur(4.5)).crop(
        (tmp_pad - pad_x, tmp_pad - pad_top, tmp_pad + SHELF_OPEN_W + pad_x, tmp_pad + SHELF_TALL + pad_bot)
    )

    arr = np.asarray(blurred, dtype=np.float32)
    y = np.arange(sh, dtype=np.float32)[:, None]
    x = np.arange(sw, dtype=np.float32)[None, :]
    top_f = _smoothstep(0.0, 4.0, y)
    bot_f = 1.0 - _smoothstep(float(pad_top + SHELF_TALL - 2), float(sh - 1), y)
    lr_f = _smoothstep(0.0, 4.0, x) * (1.0 - _smoothstep(float(sw - 5), float(sw - 1), x))
    feathered = np.clip(np.rint(arr * top_f * bot_f * lr_f), 0, 255).astype(np.uint8)
    rgba = Image.new("RGBA", (sw, sh), (10, 8, 16, 0))
    rgba.putalpha(Image.fromarray(feathered, mode="L"))
    return rgba


@lru_cache(maxsize=4)
def _play_circle_sprite(is_pause: bool) -> Image.Image:
    """Crisp 18x18 white circular Play/Pause badge with dark glyph + soft bottom contact shadow."""
    sz = 18
    scale = 4
    hi = Image.new("RGBA", (sz * scale, sz * scale), (0, 0, 0, 0))
    d = ImageDraw.Draw(hi)
    d.ellipse((1, 2, sz * scale - 2, sz * scale - 1), fill=(12, 10, 18, 72))
    d.ellipse((0, 0, sz * scale - 1, sz * scale - 3), fill=(*INK, 255))
    glyph = (20, 20, 26, 255)
    if is_pause:
        d.rounded_rectangle((23, 20, 32, 50), radius=3, fill=glyph)
        d.rounded_rectangle((40, 20, 49, 50), radius=3, fill=glyph)
    else:
        d.polygon([(27, 19), (27, 51), (52, 35)], fill=glyph)
    return hi.resize((sz, sz), Image.Resampling.LANCZOS)


@lru_cache(maxsize=8)
def _transport_icon(kind: str) -> Image.Image:
    """Crisp 4x-supersampled white transport icon (14x14) with tight 1px drop shadow."""
    sz = 14
    scale = 4
    mask_hi = Image.new("L", (sz * scale, sz * scale), 0)
    d = ImageDraw.Draw(mask_hi)
    if kind == "prev":
        d.rectangle((9, 14, 15, 42), fill=255)
        d.polygon([(45, 14), (45, 42), (18, 28)], fill=255)
    elif kind == "next":
        d.polygon([(11, 14), (11, 42), (38, 28)], fill=255)
        d.rectangle((41, 14, 47, 42), fill=255)
    elif kind == "pause":
        d.rounded_rectangle((15, 11, 24, 45), radius=3, fill=255)
        d.rounded_rectangle((32, 11, 41, 45), radius=3, fill=255)
    else:  # play
        d.polygon([(17, 11), (17, 45), (44, 28)], fill=255)
    mask = mask_hi.resize((sz, sz), Image.Resampling.LANCZOS)
    sh = Image.new("RGBA", (sz, sz), (0, 0, 0, 0))
    sh_a = mask.point(lambda a: round(a * 0.38))
    sh.paste((0, 0, 0, 255), (0, 1), sh_a)
    fg = Image.new("RGBA", (sz, sz), (*INK, 255))
    fg.putalpha(mask)
    sh.alpha_composite(fg)
    return sh


@lru_cache(maxsize=128)
def _label_rgba(text: str, font, color: tuple[int, int, int], alpha: int = 255, shadow_a: int = 92) -> Image.Image:
    """Cached RGBA text sprite with tight subtle drop shadow for crisp legibility over glass."""
    if not text:
        return Image.new("RGBA", (1, 1), (0, 0, 0, 0))
    dx, dy, right, bottom = font.getbbox(text, anchor="lt")
    w = max(1, right - dx + 2)
    h = max(1, bottom - dy + 3)
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).text((-dx, -dy), text, font=font, fill=255, anchor="lt")
    out = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    if shadow_a > 0:
        sh = Image.new("RGBA", (w, h), (0, 0, 0, 255))
        sh.putalpha(mask.point(lambda a: round(a * shadow_a * (alpha / 255.0) / 255.0)))
        out.alpha_composite(sh, dest=(0, 1))
    fg = Image.new("RGBA", (w, h), (*color, 255))
    fg.putalpha(mask.point(lambda a: round(a * alpha / 255.0)))
    out.alpha_composite(fg)
    return out


def _placeholder_art(color: tuple[int, int, int], on_color: tuple[int, int, int]) -> Image.Image:
    img = Image.new("RGB", (128, 128), lerp_color(GROUND, color, 0.45))
    d = ImageDraw.Draw(img)
    ring_col = lerp_color(color, on_color, 0.45)
    for r in (46, 36, 26):
        d.ellipse((64 - r, 64 - r, 64 + r, 64 + r), outline=ring_col, width=2)
    d.ellipse((46, 46, 82, 82), fill=color)
    d.ellipse((60, 60, 68, 68), fill=GROUND)
    return img


@lru_cache(maxsize=96)
def _decode_art(
    art_hash: str,
    raw: bytes,
    card_color: tuple[int, int, int],
    on_color: tuple[int, int, int],
) -> Image.Image:
    if raw:
        try:
            with Image.open(BytesIO(raw)) as src:
                if src.width * src.height <= 24_000_000:
                    src.draft("RGB", (256, 256))
                    art = ImageOps.exif_transpose(src)
                    if art.has_transparency_data:
                        rgba = art.convert("RGBA")
                        bg = Image.new("RGB", rgba.size, GROUND)
                        bg.paste(rgba, mask=rgba.getchannel("A"))
                        return bg
                    return art.convert("RGB")
        except Exception:
            pass
    return _placeholder_art(card_color, on_color)


@lru_cache(maxsize=128)
def _cover_thumb(
    art_hash: str,
    raw: bytes,
    card_color: tuple[int, int, int],
    on_color: tuple[int, int, int],
    size: int,
    radius: int,
    is_video: bool,
) -> Image.Image:
    """Rounded crisp cover thumbnail with top-lit specular edge catch-light."""
    art = _decode_art(art_hash, raw, card_color, on_color)
    if is_video and size >= 48:
        frame = Image.new("RGB", (size, size), (16, 16, 22))
        vh = max(1, round(size * 54 / 94))
        fitted = ImageOps.fit(art, (size, vh), Image.Resampling.LANCZOS)
        frame.paste(fitted, (0, (size - vh) // 2))
        thumb = frame
    else:
        thumb = ImageOps.fit(art, (size, size), Image.Resampling.LANCZOS)
    mask = _rounded_mask((size, size), radius)
    rim = _rounded_rim((size, size), radius)
    out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    out.paste(thumb, (0, 0), mask)
    edge_a = rim.point(lambda a: round(a * 26 / 255.0))
    edge_layer = Image.new("RGBA", (size, size), (*INK, 255))
    edge_layer.putalpha(edge_a)
    out.alpha_composite(edge_layer)
    return out


@lru_cache(maxsize=48)
def _cover_glow_shadow(
    art_hash: str,
    raw: bytes,
    card_color: tuple[int, int, int],
    on_color: tuple[int, int, int],
    size: int,
    radius: int,
    is_video: bool,
) -> Image.Image:
    """YesPlayMusic coloured blurred cover-art glow shadow matching _cover in now_playing_page."""
    art = _decode_art(art_hash, raw, card_color, on_color)
    if is_video:
        vh = max(1, round(size * 54 / 94))
        thumb = Image.new("RGB", (size, size), (16, 16, 22))
        thumb.paste(ImageOps.fit(art, (size, vh), Image.Resampling.LANCZOS), (0, (size - vh) // 2))
    else:
        thumb = ImageOps.fit(art, (size, size), Image.Resampling.LANCZOS)
    mask = _rounded_mask((size, size), radius)
    blur = 6
    pad = 12
    sleeve = thumb.copy()
    sleeve.putalpha(mask.point(lambda a: round(a * 0.58)))
    scaled = sleeve.convert("RGBa").resize((round(0.92 * size), round(0.96 * size)), Image.Resampling.LANCZOS)
    glow = Image.new("RGBa", (size + 2 * pad, size + 2 * pad), (0, 0, 0, 0))
    glow.paste(scaled, (pad + (size - scaled.width) // 2, pad + (size - scaled.height) // 2))
    return glow.filter(ImageFilter.GaussianBlur(blur)).convert("RGBA")


def _fallback_ambient(palette: tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]]) -> Image.Image:
    """Lightweight ambient gradient fallback when ShelfViewRenderer is invoked standalone."""
    yy, xx = np.mgrid[0:SCREEN_H, 0:SCREEN_W].astype(np.float32)
    u = xx / max(1, SCREEN_W - 1)
    v = yy / max(1, SCREEN_H - 1)
    mix = np.clip(0.65 * u + 0.35 * v, 0.0, 1.0)[..., None]
    c0 = np.asarray(palette[0], dtype=np.float32)
    c1 = np.asarray(palette[1], dtype=np.float32)
    arr = 0.42 * (c0 + mix * (c1 - c0)) + 28.0
    return Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8), mode="RGB")


def _glass_tone(rgb: np.ndarray, ceiling: float) -> np.ndarray:
    """Gentle highlight roll-off matching now_playing_page._glass_tone for white text readability."""
    srgb = np.clip(rgb / 255.0, 0.0, 1.0)
    linear = np.where(srgb <= 0.04045, srgb / 12.92, ((srgb + 0.055) / 1.055) ** 2.4)
    light = linear @ LUMA
    limit = ((ceiling / 255.0 + 0.055) / 1.055) ** 2.4
    excess = np.maximum(0.0, light - 0.7 * limit)
    mapped = np.minimum(light, 0.7 * limit) + excess / (1.0 + excess / (0.3 * limit))
    linear *= (mapped / np.maximum(light, 1e-8))[..., None]
    return 255.0 * np.where(linear <= 0.0031308, 12.92 * linear, 1.055 * np.power(np.maximum(linear, 0.0), 1.0 / 2.4) - 0.055)


# ---------------------------------------------------------------------------
# LRU-cached Spine, Blank Sleeve & Liquid Glass Card surfaces
# ---------------------------------------------------------------------------

@lru_cache(maxsize=16)
def _render_blank_spine(spine_w: int, dist_level: int) -> Image.Image:
    """Whisper-light translucent frosted glass sleeve silhouette (zero text, zero mini cover)."""
    h = SHELF_SPINE_H
    fade = clamp(1.0 - dist_level * 0.16, 0.34, 1.0)
    mask = _rounded_mask((spine_w, h), 5)
    body = Image.new("RGBA", (spine_w, h), (0, 0, 0, 0))
    body_a = round(26 * fade)
    body.paste((*INK, body_a), (0, 0), mask)
    rim = _liquid_rim_overlay((spine_w, h), 5, strength_scale=0.58 * fade)
    # Slightly strengthen top/corner delicate specular edge near rgba(255,255,255,72)
    body.alpha_composite(rim)
    return body


@lru_cache(maxsize=64)
def _render_spine_layers(
    album_id: str,
    title: str,
    artist: str,
    art_hash: str,
    art_bytes: bytes,
    card_color: tuple[int, int, int],
    on_card_color: tuple[int, int, int],
    dark_text: bool,
    spine_w: int,
) -> tuple[Image.Image, Image.Image]:
    """Translucent 72%-tinted Liquid Glass spine with rotated 90-deg CW real text & mini cover."""
    h = SHELF_SPINE_H
    mask = _rounded_mask((spine_w, h), 5)
    base = Image.new("RGBA", (spine_w, h), (0, 0, 0, 0))
    # 72% album card_color keeps YesPlayMusic chromatic spine identity while harmonizing softly
    tint_rgb = lerp_color(card_color, INK, 0.06) if not dark_text else card_color
    base.paste((*tint_rgb, round(255 * 0.72)), (0, 0), mask)
    base.alpha_composite(_liquid_rim_overlay((spine_w, h), 5, strength_scale=0.72 if dark_text else 0.88))

    content = Image.new("RGBA", (spine_w, h), (0, 0, 0, 0))

    # Crisp rounded bottom mini cover (spine_w - 4, r=3, 2px from bottom edge)
    mini_sz = spine_w - 4
    mini = _cover_thumb(art_hash, art_bytes, card_color, on_card_color, mini_sz, 3, False)
    content.alpha_composite(mini, (2, h - 2 - mini_sz))

    # Rotated 90 deg clockwise text reading top-to-bottom
    top_pad = 7
    bot_gap = 6
    avail_len = max(12, h - mini_sz - 2 - top_pad - bot_gap)

    f_title = load_font(9, "bold")
    f_artist = load_font(8, "regular")
    gap_px = 5

    t_full_w = f_title.getbbox(title)[2] if title else 0
    a_full_w = f_artist.getbbox(artist)[2] if artist else 0
    if artist and t_full_w + gap_px + a_full_w <= avail_len:
        t_str, a_str = title, artist
    elif artist:
        t_budget = max(int(avail_len * 0.60), min(t_full_w, avail_len - 20))
        t_str = _fit_text(title, f_title, t_budget)
        t_w_used = f_title.getbbox(t_str)[2] if t_str else 0
        rem = avail_len - t_w_used - gap_px
        a_str = _fit_text(artist, f_artist, rem) if rem >= 14 else ""
    else:
        t_str = _fit_text(title, f_title, avail_len)
        a_str = ""

    if t_str:
        t_bbox = f_title.getbbox(t_str, anchor="ls")
        a_bbox = f_artist.getbbox(a_str, anchor="ls") if a_str else (0, 0, 0, 0)
        ascent = max(-t_bbox[1], -a_bbox[1], 7)
        descent = max(t_bbox[3], a_bbox[3], 2)
        strip_h = ascent + descent + 2
        strip_w = max(1, (t_bbox[2] if t_str else 0) + (gap_px + a_bbox[2] if a_str else 0) + 2)
        strip = Image.new("RGBA", (strip_w, strip_h), (0, 0, 0, 0))
        baseline = ascent + 1
        sd = ImageDraw.Draw(strip)
        sd.text((0, baseline), t_str, font=f_title, fill=(*on_card_color, 255), anchor="ls")
        t_adv = round(f_title.getlength(t_str))
        if a_str:
            sd.text((t_adv + gap_px, baseline), a_str, font=f_artist,
                    fill=(*on_card_color, round(255 * 0.74)), anchor="ls")
        rotated = strip.rotate(-90, expand=True)
        tx = (spine_w - rotated.width) // 2
        content.alpha_composite(rotated, (tx, top_pad))

    full = base.copy()
    full.alpha_composite(content)
    return full, content


def _find_album_index(album_ids: tuple[str, ...], target_id: str | None) -> int:
    """Locate target_id in album_ids, matching queue-prefixed aliases (q-<n>-<id>)."""
    if not target_id:
        return -1
    try:
        return album_ids.index(target_id)
    except ValueError:
        pass
    suffix = f"-{target_id}"
    for idx, aid in enumerate(album_ids):
        if aid.startswith("q-") and aid.endswith(suffix):
            return idx
    if target_id.startswith("q-"):
        parts = target_id.split("-", 2)
        if len(parts) == 3:
            try:
                return album_ids.index(parts[2])
            except ValueError:
                pass
    return -1


def _make_glass_card_body(
    backdrop_crop: Image.Image,
    w: int,
    h: int,
    radius: int,
    card_color: tuple[int, int, int],
    fast: bool = False,
) -> Image.Image:
    """Airy Apple Liquid Glass body tinted ~32% with the album's card_color + uniform half-res blur."""
    del fast  # uniform quality across animating and settled states (no settlement blur pop)
    hw, hh = max(4, (w + 1) // 2), max(4, (h + 1) // 2)
    sample = backdrop_crop.resize((hw, hh), Image.Resampling.BILINEAR).filter(
        ImageFilter.GaussianBlur(4)
    )
    rgb = np.asarray(sample, dtype=np.float32)
    tint = np.asarray(card_color, dtype=np.float32)
    rgb = rgb * 0.68 + tint * 0.32
    grey = (rgb @ LUMA)[..., None]
    rgb = np.clip(grey + 1.24 * (rgb - grey), 0.0, 255.0)
    y = np.arange(hh, dtype=np.float32)[:, None]
    frost = 0.22
    rgb = rgb + (255.0 - rgb) * frost
    scale_y = hh / max(1, h)
    clear = 1.0 - _smoothstep(94.0 * scale_y, 114.0 * scale_y, y)
    ceiling = 132.0 + (152.0 - 132.0) * clear
    pane = Image.fromarray(
        np.clip(np.rint(_glass_tone(rgb, ceiling)), 0, 255).astype(np.uint8), mode="RGB"
    ).resize((w, h), Image.Resampling.BILINEAR)

    mask = _rounded_mask((w, h), radius)
    out = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    out.paste(pane, (0, 0), mask)
    out.alpha_composite(_liquid_rim_overlay((w, h), radius, strength_scale=0.90))
    return out


@lru_cache(maxsize=32)
def _render_card_meta(
    album_id: str,
    title: str,
    artist: str,
    show_pause: bool,
    is_blank: bool,
) -> Image.Image:
    """118x38 bottom metadata strip (title, artist, and circular Play/Pause badge)."""
    del album_id
    strip = Image.new("RGBA", (SHELF_OPEN_W, 38), (0, 0, 0, 0))
    if is_blank:
        return strip

    # Circular white Play/Pause badge (18x18) centered vertically in metadata row at (92, 9)
    btn = _play_circle_sprite(show_pause)
    strip.alpha_composite(btn, (92, 9))

    # Crisp pure-white title + airy translucent white artist (left column x=10..90, max_w=80)
    max_w = 80
    f_title = load_font(11, "bold")
    f_artist = load_font(9, "regular")

    t_str = _fit_text(title or "Untitled", f_title, max_w)
    if t_str:
        t_spr = _label_rgba(t_str, f_title, INK, alpha=255, shadow_a=110)
        strip.alpha_composite(t_spr, (10, 4))

    a_str = _fit_text(artist, f_artist, max_w) if artist else ""
    if a_str:
        a_spr = _label_rgba(a_str, f_artist, INK, alpha=215, shadow_a=90)
        strip.alpha_composite(a_spr, (10, 19))

    return strip


@lru_cache(maxsize=32)
def _render_card_content(
    album_id: str,
    title: str,
    artist: str,
    art_hash: str,
    art_bytes: bytes,
    card_color: tuple[int, int, int],
    on_card_color: tuple[int, int, int],
    is_video: bool,
    show_pause: bool,
    is_blank: bool,
) -> Image.Image:
    """118x142 card content overlay (cover + glow shadow + white title/artist + Play/Pause badge)."""
    w, h = SHELF_OPEN_W, SHELF_TALL
    content = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    if is_blank:
        return content

    # Coloured blurred cover-art glow shadow behind the 94x94 cover at (12, 8)
    glow = _cover_glow_shadow(art_hash, art_bytes, card_color, on_card_color, 94, 8, is_video)
    content.alpha_composite(glow, (12 - 12, 8 + 4 - 12))

    # Crisp 94x94 rounded cover (r=8) centered horizontally inside 118px card
    cover = _cover_thumb(art_hash, art_bytes, card_color, on_card_color, 94, 8, is_video)
    content.alpha_composite(cover, (12, 8))

    content.alpha_composite(_render_card_meta(album_id, title, artist, show_pause, is_blank), (0, 104))
    return content


@lru_cache(maxsize=65)
def _alpha_lut(step: int) -> tuple[int, ...]:
    scale = step / 64.0
    return tuple(round(v * scale) for v in range(256))


def _alpha_scale(img: Image.Image, opacity: float) -> Image.Image:
    if opacity >= 0.995:
        return img
    if opacity <= 0.005:
        return Image.new("RGBA", img.size, (0, 0, 0, 0))
    out = img.copy()
    lut = _alpha_lut(round(clamp(opacity, 0.0, 1.0) * 64))
    out.putalpha(out.getchannel("A").point(lut))
    return out


# ---------------------------------------------------------------------------
# Public Renderer
# ---------------------------------------------------------------------------

class ShelfViewRenderer:
    """Animated YesPlayMusic 3.2 Record Shelf unified with Apple Liquid Glass."""

    def __init__(self) -> None:
        self._pos = 0.0
        self._vel = 0.0
        self._target = 0
        self._initialized = False
        self._last_count = 0
        self._last_active_idx = -1
        self._last_active_id: str | None = None
        self._last_album_ids: tuple[str, ...] = ()
        self._manual_override = False
        self._geom: ShelfGeometry | None = None
        self._geom_sig: tuple | None = None
        self._shelf_cache_key: tuple | None = None
        self._shelf_cache_img: Image.Image | None = None
        self._card_body_cache_key: tuple | None = None
        self._card_body_cache_img: Image.Image | None = None
        self._settled_body_cache: dict[tuple[str, tuple[int, int, int]], Image.Image] = {}

    def reset(self) -> None:
        self._initialized = False
        self._last_count = 0
        self._last_active_idx = -1
        self._last_active_id = None
        self._last_album_ids = ()
        self._manual_override = False
        self._vel = 0.0
        self._shelf_cache_key = None
        self._shelf_cache_img = None
        self._card_body_cache_key = None
        self._card_body_cache_img = None
        self._settled_body_cache.clear()

    def set_target(self, idx: int, immediate: bool = False) -> None:
        self._target = int(idx)
        self._last_active_idx = int(idx)
        self._last_active_id = None
        self._manual_override = True
        self._initialized = True
        if immediate:
            self._pos = float(idx)
            self._vel = 0.0
        self._shelf_cache_key = None

    def set_position(self, pos: float, target: int | None = None) -> None:
        self._pos = float(pos)
        self._vel = 0.0
        if target is not None:
            self._target = int(target)
            self._last_active_idx = int(target)
        self._last_active_id = None
        self._manual_override = True
        self._initialized = True
        self._shelf_cache_key = None

    def _step_spring(self, dt: float) -> None:
        if dt <= 0.0:
            return
        if abs(self._pos - self._target) < 0.004 and abs(self._vel) < 0.01:
            self._pos = float(self._target)
            self._vel = 0.0
            return
        remaining = clamp(dt, 0.0, 0.25)
        w2 = SPRING_OMEGA * SPRING_OMEGA
        two_zw = 2.0 * SPRING_ZETA * SPRING_OMEGA
        target = float(self._target)
        pos = self._pos
        vel = self._vel
        while remaining > 0.0:
            h = min(remaining, _MAX_SPRING_STEP)
            acc = w2 * (target - pos) - two_zw * vel
            vel += acc * h
            pos += vel * h
            remaining -= h
        if abs(pos - target) < 0.004 and abs(vel) < 0.01:
            pos = target
            vel = 0.0
        self._pos = pos
        self._vel = vel

    def _extract_albums(self, media, primary_fallback: tuple[int, int, int]) -> tuple[list[_AlbumKey], int]:
        raw_albums = getattr(media, "shelf_albums", None) or ()
        active_idx = int(_num(getattr(media, "shelf_active_index", 0), 0))
        media_kind = _clean_text(getattr(media, "media_kind", "")).lower()
        is_media_video = media_kind in ("video", "live") or bool(getattr(media, "is_live", False))
        media_title = _clean_text(getattr(media, "title", ""))
        media_artist = _clean_text(getattr(media, "artist", ""))
        media_album = _clean_text(getattr(media, "album", ""))

        albums: list[_AlbumKey] = []
        for idx, item in enumerate(raw_albums):
            if item is None:
                continue
            title = _clean_text(getattr(item, "title", ""))
            is_seed = bool(getattr(item, "is_seed", False))
            is_blank = is_seed or not title
            card_c = _rgb(getattr(item, "card_color", None), primary_fallback)
            dark_t = bool(getattr(item, "dark_text", _luma(card_c) > 158))
            default_on = (18, 18, 24) if dark_t else INK
            on_c = _rgb(getattr(item, "on_card_color", None), default_on)
            deep_c = _rgb(getattr(item, "deep_color", None), lerp_color(card_c, GROUND, 0.45))
            raw_bytes = getattr(item, "art_bytes", b"")
            raw_bytes = bytes(raw_bytes) if isinstance(raw_bytes, (bytes, bytearray)) else b""
            artist = _clean_text(getattr(item, "artist", ""))
            is_vid = (not is_blank) and is_media_video and idx == active_idx and (
                title == media_album or title == media_title or artist == media_artist
            )
            albums.append(_AlbumKey(
                album_id=_clean_text(getattr(item, "album_id", f"alb_{idx}")),
                title="" if is_blank else title,
                artist="" if is_blank else artist,
                year=0 if is_blank else int(_num(getattr(item, "year", 0), 0)),
                art_hash="" if is_blank else _clean_text(getattr(item, "art_hash", "")),
                art_bytes=b"" if is_blank else raw_bytes,
                card_color=card_c,
                on_card_color=on_c,
                deep_color=deep_c,
                dark_text=dark_t,
                track_count=10 if is_blank else int(_num(getattr(item, "track_count", 10), 10)),
                is_blank=is_blank,
                is_video=is_vid,
            ))

        if not albums:
            raw_bytes = getattr(media, "art_bytes", b"")
            raw_bytes = bytes(raw_bytes) if isinstance(raw_bytes, (bytes, bytearray)) else b""
            title = media_album or media_title or _clean_text(getattr(media, "source_app", "")) or "Now Playing"
            artist = media_artist or _clean_text(getattr(media, "subtitle", ""))
            albums.append(_AlbumKey(
                album_id="fallback_active",
                title=title,
                artist=artist,
                year=0,
                art_hash=_clean_text(getattr(media, "art_hash", "")),
                art_bytes=raw_bytes,
                card_color=primary_fallback,
                on_card_color=INK,
                deep_color=lerp_color(primary_fallback, GROUND, 0.45),
                dark_text=False,
                track_count=12,
                is_blank=False,
                is_video=is_media_video,
            ))
            active_idx = 0

        active_idx = max(0, min(active_idx, len(albums) - 1))
        return albums, active_idx

    def _get_geometry(self, albums: list[_AlbumKey]) -> ShelfGeometry:
        sig = tuple((a.album_id, a.track_count, a.is_blank) for a in albums)
        if self._geom is None or sig != self._geom_sig:
            self._geom = ShelfGeometry(albums)
            self._geom_sig = sig
        return self._geom

    def _get_glass_card_body(
        self,
        backdrop: Image.Image,
        art_hash: str,
        ix: int,
        iy: int,
        iw: int,
        ih: int,
        radius: int,
        card_color: tuple[int, int, int],
        settled: bool,
    ) -> Image.Image:
        key = (art_hash, ix, iy, iw, ih, radius, card_color)
        if settled and self._card_body_cache_key == key and self._card_body_cache_img is not None:
            return self._card_body_cache_img
        x0 = max(0, min(SCREEN_W - 1, ix))
        y0 = max(0, min(SCREEN_H - 1, iy))
        x1 = max(x0 + 1, min(SCREEN_W, ix + iw))
        y1 = max(y0 + 1, min(SCREEN_H, iy + ih))
        crop = backdrop.crop((x0, y0, x1, y1))
        body = _make_glass_card_body(crop, iw, ih, radius, card_color, fast=not settled)
        if settled:
            self._card_body_cache_key = key
            self._card_body_cache_img = body
        return body

    def _get_settled_body(
        self,
        backdrop: Image.Image,
        bg_sig: str,
        card_color: tuple[int, int, int],
    ) -> Image.Image:
        key = (bg_sig, card_color)
        cached = self._settled_body_cache.get(key)
        if cached is not None:
            return cached
        crop = backdrop.crop((101, SHELF_TOP, 101 + SHELF_OPEN_W, SHELF_TOP + SHELF_TALL))
        body = _make_glass_card_body(crop, SHELF_OPEN_W, SHELF_TALL, 12, card_color)
        if len(self._settled_body_cache) >= 8:
            self._settled_body_cache.pop(next(iter(self._settled_body_cache)))
        self._settled_body_cache[key] = body
        return body

    def _draw_shelf(
        self,
        image: Image.Image,
        backdrop: Image.Image,
        bg_sig: str,
        albums: list[_AlbumKey],
        active_idx: int,
        playing: bool,
    ) -> None:
        pos_q = round(self._pos, 3)
        cache_key = (
            bg_sig,
            tuple((a.album_id, a.art_hash, a.title, a.card_color, a.is_blank, a.is_video) for a in albums),
            pos_q,
            active_idx,
            playing,
        )
        strip_y0 = SHELF_TOP - 4
        strip_h = SHELF_BASE - SHELF_TOP + 8  # 150 px -> covers y = 22..171 inclusive
        if self._shelf_cache_key == cache_key and self._shelf_cache_img is not None:
            image.paste(self._shelf_cache_img, (0, strip_y0), self._shelf_cache_img)
            return

        strip = Image.new("RGBA", (SCREEN_W, strip_h), (0, 0, 0, 0))
        geom = self._get_geometry(albums)
        frame = geom.frame(self._pos, float(SCREEN_W))
        first, end = frame.visible()
        order = sorted(range(first, end), key=lambda i: shelf_open(i, self._pos))
        shadow_sprite = _card_shadow()

        for i in order:
            a = albums[i]
            o = shelf_open(i, self._pos)
            sw = int(geom.spines[i])
            slot_x = frame.shift + frame.left_at(i)
            inner_x = slot_x + 3.0 * o
            inner_w = max(1.0, geom.spines[i] + (SHELF_OPEN_W - geom.spines[i]) * o)
            inner_h = SHELF_SPINE_H + (SHELF_TALL - SHELF_SPINE_H) * o
            inner_y = SHELF_BASE - inner_h

            ix = round(inner_x)
            iy = round(inner_y)
            iw = max(1, round(inner_w))
            ih = max(1, round(inner_h))
            local_y = iy - strip_y0

            if o <= 0.005:
                if ix + sw < 0 or ix >= SCREEN_W:
                    continue
                if a.is_blank:
                    dist_lvl = min(5, max(0, round(abs(float(i) - self._pos)) - 1))
                    sp_img = _render_blank_spine(sw, dist_lvl)
                else:
                    sp_img, _ = _render_spine_layers(
                        a.album_id, a.title, a.artist, a.art_hash, a.art_bytes,
                        a.card_color, a.on_card_color, a.dark_text, sw,
                    )
                strip.alpha_composite(sp_img, dest=(ix, SHELF_BASE - SHELF_SPINE_H - strip_y0))
            elif o >= 0.995:
                show_pause = bool(playing and i == active_idx)
                sh_a = _alpha_scale(shadow_sprite, 0.18 if a.is_blank else 0.26)
                strip.alpha_composite(sh_a, dest=(ix - 12, local_y - 4))
                if a.is_blank:
                    body = _render_blank_spine(iw, 0).resize((iw, ih), Image.Resampling.BILINEAR)
                    strip.alpha_composite(body, dest=(ix, local_y))
                else:
                    body = self._get_glass_card_body(
                        backdrop, bg_sig, ix, iy, iw, ih, 12, a.card_color, settled=True
                    )
                    content = _render_card_content(
                        a.album_id, a.title, a.artist, a.art_hash, a.art_bytes,
                        a.card_color, a.on_card_color, a.is_video, show_pause, a.is_blank,
                    )
                    card = body.copy()
                    card.alpha_composite(content)
                    strip.alpha_composite(card, dest=(ix, local_y))
            else:
                if o > 0.50:
                    sh_a = _alpha_scale(shadow_sprite, 0.26 * (o - 0.50) / 0.50)
                    sh_res = sh_a.resize((iw + 24, ih + 8), Image.Resampling.BILINEAR)
                    strip.alpha_composite(sh_res, dest=(ix - 12, local_y - 4))

                if a.is_blank:
                    rad = round(5.0 + 7.0 * o)
                    blank_bg = Image.new("RGBA", (iw, ih), (0, 0, 0, 0))
                    blank_bg.paste((*INK, round(26 + 18 * o)), (0, 0), _rounded_mask((iw, ih), rad))
                    blank_bg.alpha_composite(_liquid_rim_overlay((iw, ih), rad, strength_scale=0.62))
                    strip.alpha_composite(blank_bg, dest=(ix, local_y))
                    continue

                # Resize the cached settled 118x142 glass body directly (zero per-frame blur/mask rebuilds).
                settled_body = self._get_settled_body(backdrop, bg_sig, a.card_color)
                card_bg = settled_body.resize((iw, ih), Image.Resampling.BILINEAR)
                card_mask = card_bg.getchannel("A")
                overlay = Image.new("RGBA", (iw, ih), (0, 0, 0, 0))

                if o < 0.30:
                    sp_op = clamp(1.0 - o / 0.30, 0.0, 1.0)
                    _, sp_content = _render_spine_layers(
                        a.album_id, a.title, a.artist, a.art_hash, a.art_bytes,
                        a.card_color, a.on_card_color, a.dark_text, sw,
                    )
                    sp_a = _alpha_scale(sp_content, sp_op)
                    sp_x = max(0, (iw - sw) // 2)
                    overlay.alpha_composite(sp_a, dest=(sp_x, max(0, ih - SHELF_SPINE_H)))

                if o > 0.28:
                    cov_op = clamp((o - 0.28) / 0.44, 0.0, 1.0)
                    cw = max(12, min(94, round(iw - max(8.0, iw * 0.20))))
                    cover = _cover_thumb(
                        a.art_hash, a.art_bytes, a.card_color, a.on_card_color, 94, 8, a.is_video
                    )
                    if cw != 94:
                        cover = cover.resize((cw, cw), Image.Resampling.BILINEAR)
                    cov_a = _alpha_scale(cover, cov_op)
                    overlay.alpha_composite(cov_a, dest=((iw - cw) // 2, 8))

                if o > 0.72:
                    meta_op = clamp((o - 0.72) / 0.28, 0.0, 1.0)
                    show_pause = bool(playing and i == active_idx)
                    meta = _render_card_meta(a.album_id, a.title, a.artist, show_pause, a.is_blank)
                    meta_a = _alpha_scale(meta, meta_op)
                    crop_w = min(iw, SHELF_OPEN_W)
                    meta_crop = meta_a.crop((0, 0, crop_w, 38)) if crop_w < SHELF_OPEN_W else meta_a
                    overlay.alpha_composite(meta_crop, dest=(max(0, (iw - crop_w) // 2), max(0, ih - 38)))

                overlay.putalpha(ImageChops.multiply(overlay.getchannel("A"), card_mask))
                card_bg.alpha_composite(overlay)
                strip.alpha_composite(card_bg, dest=(ix, local_y))

        # Seamless horizontal edge feathering into the luminous ambient canvas (NO black bars)
        edge_mask = _shelf_edge_alpha_mask()
        strip.putalpha(ImageChops.multiply(strip.getchannel("A"), edge_mask))

        self._shelf_cache_key = cache_key
        self._shelf_cache_img = strip
        image.paste(strip, (0, strip_y0), strip)

    def _draw_timeline(self, image: Image.Image, n_albums: int) -> None:
        """Luminous frosted Gaussian-bump tick ruler + crisp downward pointer (y = 172..185)."""
        draw = ImageDraw.Draw(image, "RGBA")
        span_px = (TICK_COUNT - 1) * TICK_STEP  # 285 px (x = 16..301)
        if n_albums > 1:
            frac = clamp(self._pos / float(n_albums - 1), 0.0, 1.0)
            cur_x = TICK_START_X + frac * span_px
        else:
            cur_x = TICK_START_X + span_px * 0.5
        inv_2s2 = 1.0 / (2.0 * TICK_SIGMA * TICK_SIGMA)
        inv_2a2 = 1.0 / (2.0 * 4.5 * 4.5)

        for i in range(TICK_COUNT):
            x = TICK_START_X + i * TICK_STEP
            d = float(x) - cur_x
            d2 = d * d
            h = 2.0 + 6.0 * math.exp(-d2 * inv_2s2)
            a_falloff = math.exp(-d2 * inv_2a2)
            a = 0.32 + 0.68 * a_falloff
            top_y = round(TICK_BASE_Y - h + 1)
            if a_falloff > 0.05:
                draw.rectangle(
                    (x, top_y + 1, x + TICK_W - 1, TICK_BASE_Y + 1),
                    fill=(0, 0, 0, round(72 * a_falloff)),
                )
            draw.rectangle((x, top_y, x + TICK_W - 1, TICK_BASE_Y), fill=(*INK, round(a * 255)))

        ptr_cx = round(cur_x + 0.5)
        draw.polygon([(ptr_cx - 2, 173), (ptr_cx + 2, 173), (ptr_cx, 176)], fill=(0, 0, 0, 76))
        draw.polygon([(ptr_cx - 2, 172), (ptr_cx + 2, 172), (ptr_cx, 175)], fill=(*INK, 255))

    def _draw_player_bar(
        self,
        image: Image.Image,
        pos: float,
        duration: float,
        live: bool,
        playing: bool,
        primary: tuple[int, int, int],
        peak: float,
    ) -> None:
        """Dynamic contents inside the 2 baked Apple Liquid Glass bottom capsules (y = 189..216)."""
        # 1. Wide Progress Capsule (x = 10..235, w = 226)
        px0, py0, px1, py1 = PROG_BOX
        pw = px1 - px0 + 1
        cap_mask = _rounded_mask((pw, BAR_H), BAR_RADIUS)
        frac = 1.0 if live else (clamp(pos / duration, 0.0, 1.0) if duration > 0 else 0.0)
        fill_w = round(pw * frac)
        if fill_w > 0:
            fill_layer = Image.new("RGBA", (pw, BAR_H), (0, 0, 0, 0))
            fd = ImageDraw.Draw(fill_layer)
            fill_rgb = lerp_color(INK, primary, 0.22)
            fd.rectangle((0, 0, min(pw - 1, fill_w - 1), BAR_H - 1), fill=(*fill_rgb, 68))
            if playing and 1 < fill_w < pw - 2:
                pulse_a = round(165 + 85 * clamp(peak, 0.0, 1.0))
                glow_a = round(48 + 52 * clamp(peak, 0.0, 1.0))
                fd.rectangle((max(0, fill_w - 4), 2, min(pw - 1, fill_w + 2), BAR_H - 3), fill=(*INK, glow_a))
                fd.rectangle((fill_w - 1, 2, fill_w, BAR_H - 3), fill=(*INK, pulse_a))
            fill_layer.putalpha(ImageChops.multiply(fill_layer.getchannel("A"), cap_mask))
            image.paste(fill_layer, (px0, py0), fill_layer)

        # Subtle matte hairline rim above the translucent played fill
        rim_ov = _liquid_rim_overlay((pw, BAR_H), BAR_RADIUS, strength_scale=0.55)
        image.paste(rim_ov, (px0, py0), rim_ov)

        f_time = load_font(10, "din_reg")
        if live:
            d = ImageDraw.Draw(image, "RGBA")
            d.ellipse((px0 + 10, py0 + 11, px0 + 15, py0 + 16), fill=(*HEART_ROSE, 255))
            live_spr = _label_rgba("LIVE", f_time, INK, alpha=255, shadow_a=96)
            image.paste(live_spr, (px0 + 20, py0 + (BAR_H - live_spr.height) // 2 + 1), live_spr)
        else:
            el_spr = _label_rgba(_clock(pos), f_time, INK, alpha=255, shadow_a=96)
            image.paste(el_spr, (px0 + 10, py0 + (BAR_H - el_spr.height) // 2 + 1), el_spr)
            dur_txt = _clock(duration) if duration > 0 else "–:––"
            tot_spr = _label_rgba(dur_txt, f_time, INK, alpha=230, shadow_a=90)
            image.paste(tot_spr, (px1 - 9 - tot_spr.width, py0 + (BAR_H - tot_spr.height) // 2 + 1), tot_spr)
            if not playing:
                p_spr = _label_rgba("P A U S E D", load_font(8, "din_semi"), INK, alpha=215, shadow_a=90)
                image.paste(p_spr, (px0 + (pw - p_spr.width) // 2, py0 + (BAR_H - p_spr.height) // 2 + 1), p_spr)

        # 2. Transport Capsule (x = 242..309, w = 68)
        tx0, ty0, tx1, ty1 = TRANS_BOX
        tw = tx1 - tx0 + 1
        prev_ic = _transport_icon("prev")
        mid_ic = _transport_icon("pause" if playing else "play")
        next_ic = _transport_icon("next")
        iy = ty0 + (BAR_H - 14) // 2
        image.paste(prev_ic, (tx0 + 8, iy), prev_ic)
        image.paste(mid_ic, (tx0 + (tw - 14) // 2, iy), mid_ic)
        image.paste(next_ic, (tx1 - 8 - 14 + 1, iy), next_ic)

    def render(
        self,
        t: float,
        dt: float,
        media,
        pos: float,
        duration: float,
        live: bool,
        playing: bool,
        backdrop: Image.Image | None = None,
        palette: tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]] | None = None,
        peak: float = 0.0,
        refract_backdrop: Image.Image | None = None,
        bg_sig_override: str | None = None,
    ) -> Image.Image:
        """Render a full 320x240 RGB frame of the unified Liquid Glass Record Shelf view."""
        if palette is None:
            raw_pal = getattr(media, "palette", None)
            if isinstance(raw_pal, (tuple, list)) and len(raw_pal) == 3:
                palette = (
                    _rgb(raw_pal[0], (110, 128, 245)),
                    _rgb(raw_pal[1], (218, 92, 168)),
                    _rgb(raw_pal[2], (244, 246, 250)),
                )
            else:
                palette = ((110, 128, 245), (218, 92, 168), (244, 246, 250))

        primary = palette[0]
        albums, active_idx = self._extract_albums(media, primary)
        active_id = albums[active_idx].album_id
        album_ids = tuple(a.album_id for a in albums)
        max_i = float(max(0, len(albums) - 1))

        if not self._initialized:
            self._pos = float(active_idx)
            self._vel = 0.0
            self._target = active_idx
            self._last_active_idx = active_idx
            self._last_active_id = active_id
            self._last_album_ids = album_ids
            self._last_count = len(albums)
            self._manual_override = False
            self._initialized = True
        elif self._manual_override and (self._last_active_id is None or active_id == self._last_active_id):
            # Preserve QA set_target() / set_position() scrub state while recording the active identity.
            self._last_active_id = active_id
            self._last_active_idx = active_idx
            self._last_album_ids = album_ids
            self._last_count = len(albums)
        else:
            self._manual_override = False
            if active_id == self._last_active_id:
                # Same track: shift position/target in lockstep if history trimmed or queue updated (zero bounce).
                delta = active_idx - self._last_active_idx
                if delta != 0:
                    self._pos = clamp(self._pos + float(delta), 0.0, max_i)
                    self._target = max(0, min(self._target + delta, len(albums) - 1))
                    self._shelf_cache_key = None
                elif len(albums) != self._last_count or album_ids != self._last_album_ids:
                    self._pos = clamp(self._pos, 0.0, max_i)
                    self._target = max(0, min(self._target, len(albums) - 1))
                    self._shelf_cache_key = None
            else:
                # Genuine track change: locate previous track in the new list so shifting windows still slide!
                prev_in_new = _find_album_index(album_ids, self._last_active_id)
                if prev_in_new >= 0:
                    offset = self._pos - float(self._last_active_idx)
                    self._pos = clamp(float(prev_in_new) + offset, 0.0, max_i)
                else:
                    self._pos = clamp(self._pos, 0.0, max_i)
                self._target = active_idx
                self._shelf_cache_key = None
            self._last_active_id = active_id
            self._last_active_idx = active_idx
            self._last_album_ids = album_ids
            self._last_count = len(albums)

        self._step_spring(dt)

        if backdrop is None:
            image = _fallback_ambient(palette)
            bg_sig = f"fb_{palette[0]}_{palette[1]}"
            # Provide clean frosted capsule shells for standalone unit tests
            for bx0, by0, bx1, by1 in (PROG_BOX, TRANS_BOX):
                bw, bh = bx1 - bx0 + 1, by1 - by0 + 1
                image.paste(
                    _make_glass_card_body(image.crop((bx0, by0, bx1 + 1, by1 + 1)), bw, bh, BAR_RADIUS, primary),
                    (bx0, by0),
                    _rounded_mask((bw, bh), BAR_RADIUS),
                )
        else:
            image = backdrop
            bg_sig = bg_sig_override or f"{_clean_text(getattr(media, 'art_hash', ''))}_{palette[0]}_{palette[1]}"

        # Refract from the clean target plate when provided so crossfading backgrounds keep caches warm.
        refract_src = refract_backdrop if refract_backdrop is not None else image
        self._draw_shelf(image, refract_src, bg_sig, albums, active_idx, bool(playing))
        self._draw_timeline(image, len(albums))
        self._draw_player_bar(
            image, _num(pos, 0.0), _num(duration, 0.0), bool(live), bool(playing), primary, _num(peak, 0.0)
        )
        return image
