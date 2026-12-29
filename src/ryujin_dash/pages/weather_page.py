"""Weather instruments for the 320 × 240 Ryujin LCD."""

from __future__ import annotations

from functools import lru_cache
from math import acos, atan2, ceil, cos, hypot, isfinite, pi, sin, sqrt, tau

from PIL import Image, ImageDraw

from ryujin_dash.gfx import (
    ACCENT_WEATHER as SKY,
    BG_MATTE,
    HAIRLINE,
    INK_PRIMARY as INK,
    INK_SECONDARY as SECONDARY,
    SCREEN_H,
    SCREEN_W,
    clamp,
    draw_clean_chart,
    draw_hairline,
    draw_tracked_text,
    ease_out_cubic,
    lerp_color,
    load_font,
    make_vertical_gradient,
    measure_tracked_text,
)
from ryujin_dash.models import DashboardState
from ryujin_dash.pages.base import PageRenderer
from ryujin_dash.providers.weather import WMO_MAP, weather_category, weather_condition


VALUE = (229, 231, 235)
UV_HIGH = (234, 179, 8)
UV_VERY_HIGH = (239, 68, 68)
MUTED = (130, 138, 152)
RAIN = (96, 165, 250)
SUN = (248, 213, 149)
TRACK = (42, 47, 58)
CHANCE = (151, 221, 255)
GROUNDS = {
    "clear_day": (13, 18, 25),
    "clear_night": (10, 13, 20),
    "cloudy": (16, 18, 22),
    "rain": (16, 18, 22),
    "snow": (13, 20, 26),
    "storm": (15, 16, 22),
    "fog": (17, 20, 24),
}
LEFT, RIGHT = 18, 302
CONTENT_H = 223  # Rows 223–239 belong to the compositor.
FADE = 0.24
DASH = "—"


def _number(row, name, low=-99, high=99):
    try:
        value = float(getattr(row, name, None))
    except (TypeError, ValueError, OverflowError):
        return None
    return value if isfinite(value) and low <= value <= high else None


def _chance(row):
    value = _number(row, "precip_prob", 0, 100)
    return round(value) if value is not None else None


def _label(value, fallback=DASH):
    if isinstance(value, str):
        return " ".join(value[:64].split()).upper() or fallback
    return fallback


def _value(number, unit="°"):
    # Bahnschrift lacks the U+2212 minus glyph on the target machine.
    return f"{round(number)}{unit}" if number is not None else DASH


def _kind(row, day=True):
    code = _number(row, "weather_code", 0, 99)
    return weather_category(int(code), day) if code in WMO_MAP else "unknown"


def _hour_label(row):
    label = _label(getattr(row, "time_label", None)).split(":")[0].removesuffix("H")
    if label.isdecimal() and int(label) < 24:
        return f"{int(label):02d}h"
    return DASH


def _snapshot(weather, view):
    """Freeze only visible values, including changes to rows updated in place."""
    city = _label(getattr(weather, "city", None), "WEATHER")
    condition = _label(getattr(weather, "condition", None), "")
    if (city == "LOADING..." and condition == "SYNCING" and not getattr(weather, "updated_at", 0)
            and getattr(weather, "status", "") != "ok" and not getattr(weather, "hourly", None)
            and not getattr(weather, "daily", None) and not getattr(weather, "temp_c", None)
            and not getattr(weather, "weather_code", None)):
        failed = str(getattr(weather, "status", "")).startswith("error")
        city, condition, weather = "WEATHER", "UNAVAILABLE" if failed else "SYNCING", None

    kind = _kind(weather, bool(getattr(weather, "is_day", True)))
    if view == 0:
        if not condition or (condition == "SYNCING" and kind != "unknown"):
            code = _number(weather, "weather_code", 0, 99)
            condition = weather_condition(int(code)).upper() if kind != "unknown" else "UNAVAILABLE"
        data = (_number(weather, "temp_c"), condition, _number(weather, "feels_like_c"),
                _number(weather, "wind_kph", 0, 999), _chance(weather),
                _number(weather, "uv_index", 0, float("inf")))
    elif view == 1:
        hours = getattr(weather, "hourly", None)
        data = tuple((_hour_label(h), _number(h, "temp_c"), _chance(h))
                     for h in hours[:10]) if isinstance(hours, (list, tuple)) else ()
    else:
        days = getattr(weather, "daily", None)
        data = tuple((_label(getattr(d, "day_label", None))[:3], _kind(d), _chance(d),
                      _number(d, "temp_min_c"), _number(d, "temp_max_c"))
                     for d in days[:4]) if isinstance(days, (list, tuple)) else ()
    return view, city, kind, data


@lru_cache(maxsize=8)
def _sky_strip(kind):
    # Extra rows allow the shallow falloff to move while the footer stays matte.
    ground = GROUNDS.get(kind, BG_MATTE)
    strip = Image.new("RGB", (1, SCREEN_H + 24), BG_MATTE)
    strip.paste(ground, (0, 0, 1, 60))
    strip.paste(make_vertical_gradient(ground, BG_MATTE, 1, 156), (0, 60))
    return strip


def _background(kind, t):
    offset = round(12 + 12 * sin(t / 4))  # Maximum slope 3 px/s.
    strip = _sky_strip(kind).crop((0, offset, 1, offset + SCREEN_H))
    return strip.resize((SCREEN_W, SCREEN_H), Image.Resampling.NEAREST)


@lru_cache(maxsize=32)
def _glyph(kind, size, step=0):
    """Stroke a 72-unit construction at twice the destination resolution."""
    layer = Image.new("RGBA", (2 * size, 2 * size))
    draw = ImageDraw.Draw(layer)
    scale = 2 * size / 72
    hero = size == 72
    width = 4 if hero else 3
    fine = 3 if hero else 2
    ink = SKY if kind == "snow" else VALUE

    def stroke(points, color=ink, weight=width):
        path = [(round(x * scale), round(y * scale)) for x, y in points]
        draw.line(path, color, weight, joint="curve")

    def arc(x, y, r, start, end):
        return [(x + r * cos(a), y + r * sin(a))
                for a in (start + (end - start) * i / 48 for i in range(49))]

    if kind == "clear_day":
        draw.ellipse(tuple(round(v * scale) for v in (18, 18, 54, 54)), outline=SUN, width=width)
        for i in range(7):
            a = pi + i * pi / 6
            stroke([(36 + r * cos(a), 36 + r * sin(a)) for r in (24, 32)], SUN, fine)
        stroke([(5, 60), (67, 60)], SECONDARY, fine)
    elif kind == "clear_night":
        # Intersect two equal circles. Both arcs terminate at the same tips.
        angle = atan2(-13, 15)
        half = acos(hypot(15, 13) / 52)
        outer = arc(34, 38, 26, angle + half, angle + tau - half)
        inner = arc(49, 25, 26, angle + pi + half, angle + pi - half)
        stroke(outer + inner)
        star = [(49, 9), (50.5, 15.5), (56, 17), (50.5, 18.5),
                (49, 25), (47.5, 18.5), (42, 17), (47.5, 15.5)]
        draw.polygon([(round(x * scale), round(y * scale)) for x, y in star], SKY)
    elif kind in ("cloudy", "rain", "storm"):
        y = 42 if kind == "cloudy" else 33
        # Three lobes meet at (18, y-12) and (54, y-8) on a common flat base.
        contour = arc(18, y, 12, pi / 2, 1.5 * pi)
        contour += arc(35, y - 1, hypot(17, 11), pi + atan2(11, 17), tau - atan2(7, 19))
        contour += arc(54, y + 2, 10, 1.5 * pi, 2.5 * pi)
        if kind == "storm":
            stroke([(25, y + 12)] + contour + [(48, y + 12)])
            stroke([(39, 32), (29, 50), (41, 50), (31, 67)], SKY)
        else:
            stroke(contour + [(18, y + 12)])
        if kind == "rain":
            for i, x in enumerate((25, 37, 49)):
                top = 51 + (step + i) % 4
                stroke([(x, top), (x - 4, top + (12 if hero else 10))], RAIN)
    elif kind == "snow":
        for i in range(6):
            a = i * pi / 3 - pi / 2

            def point(r, side=0):
                return 36 + r * cos(a) - side * sin(a), 35 + r * sin(a) + side * cos(a)

            if hero:  # One side of the hexagonal hub per spoke.
                stroke([point(6), point(3, 3 * sqrt(3))])
            stroke([point(6 if hero else 0), point(29)])
            stroke([point(24, -7), point(17), point(24, 7)])
        if hero:
            for i, x in enumerate((9, 63)):
                y = 56 + (i * 2 + step) % 4
                stroke([(x, y), (x, y + 2)], SECONDARY)
    elif kind == "fog":
        stroke(arc(36, 32, 17, pi, tau), SECONDARY)
        for x, y, end in ((6, 32, 66), (12, 44, 36), (45, 44, 60), (6, 56, 54)):
            stroke([(x, y), (end, y)])
    return layer.resize((size, size), Image.Resampling.LANCZOS)


def _caption(draw, x, y, label, limit, color, tracking, style="din_semi"):
    font = load_font(11, style)
    if measure_tracked_text(draw, label, font, tracking) > limit:
        while label and measure_tracked_text(draw, label + "…", font, tracking) > limit:
            label = label[:-1]
        label += "…"
    return draw_tracked_text(draw, x, y, label, font, color, tracking)


def _header(draw, city, view, hours=()):
    limit = 166 if view == 1 else 223
    font = load_font(10, "din_reg")
    temps = [temp for _, temp, _ in hours if temp is not None]
    if temps:
        summary = f"LO {_value(min(temps))}  ·  HI {_value(max(temps))}"
        draw.text((252, 14), summary, SECONDARY, font, anchor="rt")
        limit = 252 - ceil(font.getlength(summary)) - LEFT - 80
    width = _caption(draw, LEFT, 13, city, limit, SECONDARY, 1.5)
    if view == 1:
        draw_tracked_text(draw, round(LEFT + width + 15), 14, "NEXT 10H", font, MUTED, 1)
    x = RIGHT - 33
    for i in range(3):
        length = 12 if i == view else 6
        draw.rectangle((x, 19, x + length - 1, 20), INK if i == view else (63, 68, 80))
        x += length + 5


def _now(draw, temp, condition, feels, wind, rain, uv):
    font = load_font(64, "din_light")
    if temp is None:
        draw.text((LEFT, 79), DASH, INK, font, anchor="lm")
    else:
        reading = f"{round(temp, 1) or 0.0:.1f}"
        draw.text((LEFT, 56), reading, INK, font, anchor="lt")
        draw.text((LEFT + round(font.getlength(reading)), 57), "°", INK,
                  load_font(38, "din_light"), anchor="lt")
    _caption(draw, LEFT, 122, condition, 201, SKY, 2, "din_reg")
    draw_hairline(draw, LEFT, 158, RIGHT, 158)
    uv_text, uv_color = DASH, VALUE
    if uv is not None:
        uv_text = f"{uv:.1f}" if uv < 10 else f"{uv:.0f}"
        if uv >= 8:
            uv_color = UV_VERY_HIGH
        elif uv >= 6:
            uv_color = UV_HIGH

    metrics = (
        (LEFT, "l", "FEELS", _value(feels), VALUE),
        (123, "m", "WIND", _value(wind, " km/h"), VALUE),
        (218, "m", "RAIN", _value(rain, "%"), VALUE),
        (RIGHT, "r", "UV", uv_text, uv_color),
    )
    for x, align, label, value, color in metrics:
        draw_tracked_text(draw, x, 174, label, load_font(9, "din_semi"), MUTED, 1.3, align + "t")
        draw.text((x, 204), value, color, load_font(15, "din_reg"), anchor=align + "s")


def _chart(layer, hours, axis, xs):
    draw = ImageDraw.Draw(layer)
    points = [(i, temp) for i, (_, temp, _) in enumerate(hours) if temp is not None]
    if not points:
        draw.text((160, 105), "No hourly data", SECONDARY, load_font(14, "din_reg"), anchor="mm")
        return

    cold = min(points, key=lambda p: p[1])
    warm = max(points, key=lambda p: p[1])
    mid = round((cold[1] + warm[1]) / 2)
    span = warm[1] - cold[1]
    step = ceil(max(mid - cold[1], warm[1] - mid) + max(1, span * .17))
    low, high = mid - step, mid + step
    left = xs[0]

    def y(temp):
        return round(160 - (temp - low) * 113 / (high - low))

    for value, row in ((high, 46), (mid, 104), (low, 161)):
        draw.text((left - 7, row), _value(value), MUTED, axis, anchor="rm")
        draw_hairline(draw, left, row, 298, row, HAIRLINE)

    # The shared chart helper packs its samples. Split at gaps to preserve time.
    run = []
    for i, (_, temp, _) in enumerate((*hours, ("", None, None))):
        if temp is not None:
            run.append(temp)
            continue
        if len(run) >= 2:
            box = (xs[i - len(run)], 46, xs[i - 1] + 1, 162)
            draw_clean_chart(layer, box, [(run, VALUE, 2)], low, high, grid_lines=0, fill_alpha=0)
        elif run and i > 1:
            cx, cy = xs[i - 1], y(run[0])
            draw.line((cx - 3, cy, cx + 3, cy), VALUE, 2)
        run.clear()

    if hours[0][1] is not None:
        cy = y(hours[0][1])
        draw.ellipse((left - 2, cy - 2, left + 2, cy + 2), SKY)

    peak_font = load_font(11, "din_semi")
    for (index, value), shift in ((warm, -11), (cold, 11)):
        if shift > 0 and _value(cold[1]) == _value(warm[1]):
            continue
        label = _value(value)
        half = ceil(peak_font.getlength(label) / 2)
        cx = clamp(xs[index], left + half, RIGHT - half)
        if index == 0:
            shift += 4 if shift > 0 else -4
        draw.text((cx, clamp(y(value) + shift, 40, 154)), label, SKY, peak_font, anchor="mm")


def _hourly(layer, hours):
    axis = load_font(10, "din_reg")
    # Share centers across the line, clock ticks and 5 px precipitation bars.
    xs = [round(42 + (296 - 42) * i / 9) for i in range(10)]
    _chart(layer, hours, axis, xs)
    draw = ImageDraw.Draw(layer)
    for i in range(0, len(hours), 2):
        draw_hairline(draw, xs[i], 162, xs[i], 164, MUTED)
        draw.text((xs[i], 174), hours[i][0], SECONDARY, axis, anchor="mm")

    baseline = 217
    draw_hairline(draw, 28, baseline, 298, baseline, (71, 80, 94))
    maximum = None
    for i, (_, _, chance) in enumerate(hours):
        if chance is None:
            continue
        maximum = chance if maximum is None else max(maximum, chance)
        if chance:
            height = max(1, round(chance * .20))
            draw.rectangle((xs[i] - 2, baseline - height, xs[i] + 2, baseline - 1), RAIN)
    label = DASH if maximum is None else f"RAIN MAX {maximum}%" if maximum else "DRY"
    width = draw_tracked_text(draw, RIGHT, 189, label, axis, SECONDARY, .8, "rm")
    draw_hairline(draw, LEFT, 189, RIGHT - width - 10, 189)


def _thermal_color(temp):
    # Keep single-digit temperatures blue, with a neutral transition to amber.
    if temp <= 10:
        return lerp_color((87, 154, 245), (87, 210, 238), temp / 10)
    if temp <= 16:
        return lerp_color((87, 210, 238), (206, 216, 223), (temp - 10) / 6)
    return lerp_color((206, 216, 223), (243, 170, 68), (temp - 16) / 12)


def _outlook(layer, days):
    draw = ImageDraw.Draw(layer)
    if not days:
        draw.text((160, 121), "No daily data", SECONDARY, load_font(14, "din_reg"), anchor="mm")
        return
    temps = [v for row in days for v in row[3:] if v is not None]
    low, high = min(temps, default=0), max(temps, default=0)

    def position(value):
        return 218 if high == low else 178 + round(80 * (value - low) / (high - low))

    for i, (day, kind, chance, minimum, maximum) in enumerate(days):
        cy = 61 + i * 43
        if i:
            draw_hairline(draw, LEFT, cy - 22, RIGHT, cy - 22)
        draw_tracked_text(draw, LEFT, cy, day if i else "TODAY",
                          load_font(11, "din_semi"), INK, 1, "lm")
        layer.alpha_composite(_glyph(kind, 26), (71, cy - 13))
        if chance is not None and chance >= 15:
            draw.text((112, cy), f"{chance}%", CHANCE, load_font(11, "din_semi"), anchor="mm")
        if minimum is not None and maximum is not None and minimum > maximum:
            minimum, maximum = maximum, minimum
        draw.text((166, cy), _value(minimum), SECONDARY, load_font(14, "din_reg"), anchor="rm")
        draw.text((298, cy), _value(maximum), INK, load_font(14, "din_semi"), anchor="rm")
        draw.rectangle((178, cy - 2, 258, cy + 1), TRACK)
        if minimum is not None and maximum is not None:
            start, end = position(minimum), position(maximum)
            for x in range(start, end + 1):
                temp = low + (high - low) * (x - 178) / 80
                draw.line((x, cy - 2, x, cy + 1), _thermal_color(temp))


@lru_cache(maxsize=6)
def _artwork(view, city, data):
    """Keep all static ink physically outside the page indicator reserve."""
    layer = Image.new("RGBA", (SCREEN_W, CONTENT_H))
    draw = ImageDraw.Draw(layer)
    _header(draw, city, view, data if view == 1 else ())
    if view == 0:
        _now(draw, *data)
    elif view == 1:
        _hourly(layer, data)
    else:
        _outlook(layer, data)
    return layer


class WeatherPage(PageRenderer):
    page_id = "weather"
    title = "WEATHER"
    accent_color = SKY
    sub_view_count = 3
    sub_view_names = ["NOW", "HOURLY", "OUTLOOK"]

    def __init__(self):
        super().__init__()
        self.on_enter()

    def on_enter(self) -> None:
        self._key = self._last = self._outgoing = None
        self._fade_start = 0.0
        self._pulse_start = -1.0
        self.interaction.scroll_offset = 0.0

    def on_interact(self, action: str, now_t: float = 0.0) -> None:
        super().on_interact(action, now_t)
        self.interaction.scroll_offset = 0.0
        if action in ("pulse", "action", "refresh"):
            # Actions use absolute monotonic time and render receives elapsed time.
            self._pulse_start = None

    def render(self, t: float, dt: float, state: DashboardState) -> Image.Image:
        view = self.interaction.sub_view % self.sub_view_count
        key = _snapshot(getattr(state, "weather", None), view)
        _, city, kind, data = key
        frame = _background(kind, t)
        layer = _artwork(view, city, data)
        frame.paste(layer, (0, 0), layer)
        if view == 0:
            step = int(t * 4) % 4 if kind in ("rain", "snow") else 0
            glyph = _glyph(kind, 72, step)
            frame.paste(glyph, (225, 43), glyph)

        if key != self._key:
            self._key = key
            self._outgoing = self._last
            self._fade_start = t - clamp(dt, 0, 0.025)
        if self._outgoing is not None:
            progress = (t - self._fade_start) / FADE
            if 0 <= progress < 1:
                frame = Image.blend(self._outgoing, frame, ease_out_cubic(progress))
            else:
                self._outgoing = None
        self._last = frame.copy()

        if self._pulse_start is None:
            self._pulse_start = t
        age = t - self._pulse_start
        if 0 <= age < .48:
            color = lerp_color(SKY, frame.getpixel((0, 0)), ease_out_cubic(age / .48))
            draw_hairline(ImageDraw.Draw(frame), LEFT, 0, RIGHT, 0, color)
        return frame
