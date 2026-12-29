"""Integer-pixel page pushes and screen-fixed indicators for the Ryujin LCD."""

from __future__ import annotations

import time
from functools import lru_cache

import numpy as np
from PIL import Image, ImageDraw

from ryujin_dash.gfx import (
    ACCENT_PC,
    ACCENT_WEATHER,
    INK_PRIMARY,
    SCREEN_H,
    SCREEN_W,
    draw_tracked_text,
    ease_out_cubic,
    load_font,
)

Color = tuple[int, int, int]
_DIVIDER = (60, 67, 82)
_INACTIVE = (90, 99, 117)
_TOAST_Y = 6


def _now(now_t: float | None) -> float:
    return time.monotonic() if now_t is None else now_t


def _opacity(age: float, duration: float, attack: float, release: float) -> float:
    """Smooth both ends, shortening the fades together for short notifications."""
    if age <= 0 or age >= duration:
        return 0.0
    scale = min(1.0, duration / (attack + release))
    t = min(1.0, age / (attack * scale), (duration - age) / (release * scale))
    return t * t * (3 - 2 * t)


def _draw_pips(frame: Image.Image, count: int, index: int, accent: Color, alpha: int) -> None:
    gap = 8
    if count > 1:
        gap = max(0, min(gap, (frame.width - 22) // (count - 1) - 10))
    x = (frame.width - 22 - (count - 1) * (10 + gap)) // 2
    y = frame.height - 10
    draw = ImageDraw.Draw(frame, "RGBA")
    for i in range(count):
        if i == index:
            draw.rounded_rectangle((x, y, x + 21, y + 2), 1, (*accent, alpha))
            x += 22 + gap
        else:
            draw.rectangle((x, y + 1, x + 9, y + 2), (*_INACTIVE, alpha))
            x += 10 + gap


@lru_cache(maxsize=24)
def _toast_tile(text: str, accent: Color, width: int) -> Image.Image:
    font = load_font(10, "din_semi")
    height = 21
    left, square, gap, right = 10, 4, 6, 11
    text_x = left + square + gap
    available = width - text_x - right
    span = 0.0
    for i, char in enumerate(text):
        advance = font.getlength(char) + (1 if i else 0)
        if span + advance > available:
            text = text[:i]
            break
        span += advance

    # Measure the actual ink once per cached label, excluding glyph bearings.
    label = Image.new("RGBA", (max(1, available), height))
    draw_tracked_text(
        ImageDraw.Draw(label), 0, height / 2, text, font, INK_PRIMARY, tracking=1, anchor="lm"
    )
    mask = label.getchannel("A")
    bounds = mask.getbbox()
    ink_width = bounds[2] - bounds[0] if bounds else 0
    tile_w = text_x + ink_width + right
    radius = 6

    # 4x supersampled anti-aliased 6 px rounded pill body and crisp 1 px perimeter rim.
    scale = 4
    hi = Image.new("L", (tile_w * scale, height * scale), 0)
    hd = ImageDraw.Draw(hi)
    hd.rounded_rectangle(
        (0, 0, tile_w * scale - 1, height * scale - 1),
        radius=radius * scale, fill=255,
    )
    outer_mask = hi.resize((tile_w, height), Image.Resampling.BOX)
    hd.rounded_rectangle(
        (scale, scale, tile_w * scale - scale - 1, height * scale - scale - 1),
        radius=max(0, (radius - 1) * scale), fill=0,
    )
    rim_mask = hi.resize((tile_w, height), Image.Resampling.BOX)

    tile = Image.new("RGBA", (tile_w, height), (0, 0, 0, 0))
    tile.paste((21, 24, 31, 244), (0, 0), outer_mask)
    tile.paste((58, 65, 80, 244), (0, 0), rim_mask)
    # Even-sized marks round toward the top by half a pixel on an odd-height tile.
    top = (height - square) // 2
    tile.paste((*accent, 255), (left, top, left + square, top + square))
    if bounds:
        ink = mask.crop(bounds)
        tile.paste((*INK_PRIMARY, 255), (text_x, (height - ink.height) // 2), ink)
    return tile


def _toast_left(page: Image.Image, tile: Image.Image) -> int:
    """Prefer dead center, clearing longer header labels when space permits."""
    center = (page.width - tile.width) // 2
    band = page.crop((0, _TOAST_Y, page.width, _TOAST_Y + tile.height)).convert("L")
    # Vertical contrast distinguishes type and status ticks from the matte field.
    ink = np.ptp(np.asarray(band), axis=0) >= 16
    edges = np.flatnonzero(np.diff(np.r_[True, ink, True]))
    candidates = []
    for start, end in edges.reshape(-1, 2):
        low, high = int(start) + 5, int(end) - tile.width - 5
        if low <= high:
            candidates.append(max(low, min(center, high)))
    return min(candidates, key=lambda x: abs(x - center), default=center)


class TransitionCompositor:
    """Advance all three clocks on composite(), including with injected times."""

    def __init__(self, width: int = SCREEN_W, height: int = SCREEN_H) -> None:
        self._size = (width, height)
        self._source: Image.Image | None = None
        self._last_output: Image.Image | None = None
        self._last_base: Image.Image | None = None
        self._accent = ACCENT_WEATHER
        self._hud_start = self._hud_duration = 0.0
        self._toast_start = self._toast_duration = 0.0
        self._toast: Image.Image | None = None
        self._toast_x: int | None = None

    @property
    def is_transitioning(self) -> bool:
        return self._source is not None

    def _rgb(self, frame: Image.Image) -> Image.Image:
        """Borrow matching RGB inputs until an owned copy is needed."""
        if frame.size != self._size:
            frame = frame.resize(self._size, Image.Resampling.BILINEAR)
        return frame if frame.mode == "RGB" else frame.convert("RGB")

    def start_transition(
        self,
        from_frame: Image.Image,
        direction: int,
        accent_color: Color = ACCENT_WEATHER,
        duration: float = 0.26,
        now_t: float | None = None,
    ) -> None:
        now = _now(now_t)
        self._start = (now - 0.028) if duration > 0.08 else now
        self._duration = duration
        self._direction = 1 if direction > 0 else -1
        self._accent = accent_color
        # app.py passes the last output back on a page change. Keep transient
        # overlays out of the moving snapshot, even if a push is interrupted.
        if from_frame is self._last_output and self._last_base is not None:
            from_frame = self._last_base
        self._source = self._rgb(from_frame).copy() if duration > 0 else None
        self.show_hud(now_t=now)

    def show_hud(self, duration: float = 2.0, now_t: float | None = None) -> None:
        self._hud_start = _now(now_t)
        self._hud_duration = duration

    def show_toast(
        self,
        text: str,
        accent_color: Color = ACCENT_PC,
        duration: float = 1.4,
        now_t: float | None = None,
    ) -> None:
        self._toast_start = _now(now_t)
        self._toast_duration = duration
        label = " ".join(text.upper().split())
        self._toast = _toast_tile(label, tuple(accent_color), self._size[0]) if label else None
        self._toast_x = None

    def _push(self, source: Image.Image, incoming: Image.Image, progress: float) -> Image.Image:
        """Silky directional parallax dissolve (20 px max shift, zero strobe/edge bars)."""
        w, h = self._size
        eased = ease_out_cubic(progress)
        if eased <= 0.0:
            return source.copy()
        if eased >= 1.0:
            return incoming

        in_dx = self._direction * round(20 * (1.0 - eased))
        if in_dx == 0:
            shifted_in = incoming
        else:
            shifted_in = Image.new("RGB", (w, h))
            shifted_in.paste(incoming, (in_dx, 0))
            if in_dx > 0:
                edge = incoming.crop((0, 0, 1, h)).resize((in_dx, h), Image.Resampling.NEAREST)
                shifted_in.paste(edge, (0, 0))
            else:
                edge = incoming.crop((w - 1, 0, w, h)).resize((-in_dx, h), Image.Resampling.NEAREST)
                shifted_in.paste(edge, (w + in_dx, 0))
        return Image.blend(source, shifted_in, eased)

    def composite(
        self,
        to_frame: Image.Image,
        page_index: int,
        page_titles: list[str],
        page_accents: list[Color],
        now_t: float | None = None,
    ) -> Image.Image:
        now = _now(now_t)
        frame = self._rgb(to_frame)
        toast = _opacity(now - self._toast_start, self._toast_duration, 0.12, 0.25)
        if toast and self._toast is not None and self._toast_x is None:
            # Measure the destination once, before its pixels start moving.
            self._toast_x = _toast_left(frame, self._toast)

        if self._source is not None:
            if now >= self._start + self._duration:
                self._source = None
            else:
                progress = (now - self._start) / self._duration
                frame = self._push(self._source, frame, progress)

        if frame is to_frame:
            frame = frame.copy()
        hud = _opacity(now - self._hud_start, self._hud_duration, 0.10, 0.35)
        if not (hud and page_titles) and not (toast and self._toast):
            self._last_output = self._last_base = None
            return frame

        self._last_base = frame
        frame = frame.copy()
        if hud and page_titles:
            count = len(page_titles)
            index = page_index % count
            color = page_accents[index] if index < len(page_accents) else self._accent
            _draw_pips(frame, count, index, color, round(255 * hud))

        if toast and self._toast is not None and self._toast_x is not None:
            tile = self._toast
            mask = tile.getchannel("A")
            if toast < 1:
                mask = mask.point(lambda value: value * toast)
            frame.paste(tile, (self._toast_x, _TOAST_Y), mask)

        self._last_output = frame
        return frame
