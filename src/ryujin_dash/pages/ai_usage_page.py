"""Matte quota scales for the 320 × 240 Ryujin display."""

from dataclasses import dataclass
from functools import lru_cache
from math import cos, isfinite, pi, sin, sqrt, tau

from PIL import Image, ImageDraw

from ryujin_dash.gfx import (
    ACCENT_AI, BG_MATTE, INK_MUTED, INK_PRIMARY, INK_SECONDARY,
    SCREEN_H, SCREEN_W, clamp, draw_flat_bar, draw_hairline,
    draw_segmented_bar, draw_tracked_text, ease_out_cubic, format_tokens,
    lerp_color, load_font,
)
from ryujin_dash.models import DashboardState, QuotaWindow
from ryujin_dash.pages.base import PageRenderer

COBALT = (107, 158, 255)
AMBER = (234, 179, 8)
RED = (239, 68, 68)
VALUE = (229, 231, 235)
INACTIVE = (63, 68, 80)
OVERVIEW_LABEL = (130, 138, 152)
WEEK_TRACK = (36, 40, 48)
DETAIL_TEXT = (139, 147, 161)
MIDPOINT = (58, 64, 77)
ICON_TOP = 39
HERO_SIZE = 50
WEEK_BOTTOM = 186
SETTLE = 0.32


def _number(value) -> float | None:
    try:
        n = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return n if isfinite(n) else None


def _label(value, limit: int) -> str:
    text = " ".join(value.split()) if isinstance(value, str) else ""
    return text if 0 < len(text) <= limit and text.lower() not in ("nan", "none") else "--"


def _token_count(value, live: bool) -> int | None:
    n = _number(value)
    if n is None or n < 0 or (not live and not n):
        return None
    return int(n)


def _tokens(count: int | None) -> str:
    if count is None:
        return "—"
    text = format_tokens(count)
    return text if len(text) <= 10 else "—"


def _ease(elapsed: float) -> float:
    return 1 - (1 - min(1.0, elapsed / SETTLE)) ** 3


@dataclass
class _Meter:
    """Keep the reported percentage separate from the moving scale."""

    pct: float | None = None
    reset: str = "--"
    fraction: float = 0.0
    start: float = 0.0
    elapsed: float = 0.0

    def update(self, window: QuotaWindow | None, live: bool, dt: float) -> None:
        pct = _number(getattr(window, "remaining_pct", None))
        self.reset = _label(getattr(window, "reset_text", None), 10)
        # Loading windows default to zero. A confirmed zero is an exhausted quota.
        if pct is None or (not live and not pct and self.reset == "--"):
            self.pct = None
            self.fraction = 0.0
            return
        pct = clamp(pct, 0.0, 100.0)
        if pct != self.pct:
            self.pct = pct
            self.start = self.fraction
            self.elapsed = 0.0
        self.elapsed += dt
        self.fraction = self.start + (pct / 100 - self.start) * _ease(self.elapsed)

    @property
    def percent(self) -> str:
        return "--" if self.pct is None else f"{self.pct:.0f}%"

    def color(self, brand):
        # These are discrete quota thresholds, independent of the animated fill.
        if self.pct is not None and self.pct < 40:
            return RED if self.pct < 20 else AMBER
        return brand


@lru_cache(maxsize=2)
def _mark(gemini: bool) -> Image.Image:
    """Rasterise the two 14 px provider marks once at double resolution."""
    mask = Image.new("L", (28, 28))
    draw = ImageDraw.Draw(mask)
    if gemini:
        # Four concave edges between the tips.
        draw.rectangle((0, 0, 27, 27), fill=255)
        for x in (0, 27):
            for y in (0, 27):
                draw.ellipse((x - 12, y - 12, x + 12, y + 12), fill=0)
    else:
        # Six identical folded strands around a clear central hexagon.
        a = 3.75
        strand = [(-a, a / sqrt(3)), (-a, -a * sqrt(3))]
        strand += [(-1 + 6.5 * cos(i * pi / 180), -5.6 + 6.5 * sin(i * pi / 180))
                   for i in range(-180, -39, 10)]
        for i in range(6):
            c, s = cos(i * tau / 6), sin(i * tau / 6)
            points = [(round(13.5 + c*x - s*y), round(13.5 + s*x + c*y))
                      for x, y in strand]
            draw.line(points, fill=255, width=2, joint="curve")
    return mask.resize((14, 14), Image.Resampling.LANCZOS)


def _figure(draw, x: int, baseline: int, meter: _Meter, size: int) -> None:
    font = load_font(size, "din_light")
    digits = meter.percent.removesuffix("%")
    draw.text((x, baseline), digits, font=font, anchor="ls", fill=INK_PRIMARY)
    if meter.pct is not None:
        hero = size == HERO_SIZE
        unit = load_font(29 if hero else 21, "din_light")
        # At zero there is no illuminated segment to carry the warning.
        color = RED if meter.pct == 0 else INK_SECONDARY
        unit_x = x + round(font.getlength(digits)) - (1 if hero else 0)
        draw.text((unit_x, baseline), "%", font=unit, anchor="ls", fill=color)


def _scale(image, x, y, meter, brand, segments):
    width, height = (124, 8) if segments == 12 else (284, 10)
    # Segment widths are 8 1/2 and 9 11/12 px. Rasterise one row in
    # twelfths so rounding either edge never changes the 2 px gaps.
    strip = Image.new("RGB", (width * 12, 1), BG_MATTE)
    # Below one segment, preserve the warning hue at the actual fill length.
    sliver = 0 < meter.fraction < 1 / segments
    color = meter.color(brand)
    draw_segmented_bar(ImageDraw.Draw(strip), (0, 0, strip.width, 0),
                       0 if sliver else meter.fraction, color,
                       segments=segments, gap=2 * 12, radius=0)
    image.paste(strip.resize((width, height), Image.Resampling.NEAREST), (x, y))
    if sliver:
        lit = max(1, round((width - 2 * (segments - 1)) * meter.fraction))
        image.paste(color, (x, y, x + lit, y + height))


def _column(image, draw, x, gemini, short, week):
    brand = COBALT if gemini else ACCENT_AI
    image.paste(brand, (x, ICON_TOP, x + 14, ICON_TOP + 14), _mark(gemini))
    draw_tracked_text(draw, x + 21, ICON_TOP + 7, "GEMINI" if gemini else "CHATGPT",
                      load_font(10, "din_semi"), INK_SECONDARY, 1.25, "lm")
    _figure(draw, x, 106, short, HERO_SIZE)
    _scale(image, x, 120, short, brand, 12)

    font = load_font(11, "din_reg")
    for y, label, value in ((149, "5H", short.reset), (174, "7D", week.percent)):
        draw.text((x, y), label, font=font, fill=OVERVIEW_LABEL, anchor="ls")
        color = RED if label == "7D" and week.pct == 0 else VALUE
        draw.text((x + 124, y), value, font=font, fill=color, anchor="rs")
    draw_flat_bar(draw, (x, WEEK_BOTTOM - 2, x + 123, WEEK_BOTTOM), week.fraction,
                  week.color(brand), track_color=WEEK_TRACK, radius=0)
    if 0 < week.fraction and round(123 * week.fraction) < 2:
        draw_hairline(draw, x, WEEK_BOTTOM - 2, x, WEEK_BOTTOM, week.color(brand))


def _overview_footer(draw, total, chat, gem):
    draw_hairline(draw, 18, 194, 302, 194)
    label = load_font(9, "din_semi")
    # Align the ink at x=18 despite the T's negative left bearing.
    x = 18 - label.getbbox("T")[0]
    width = draw_tracked_text(draw, x, 207, "TODAY", label, OVERVIEW_LABEL, 1.2)
    value = f"{_tokens(total)} TOK" if total is not None else "—"
    draw.text((x + round(width) + 6, 213), value, font=load_font(11, "din_semi"),
              fill=INK_PRIMARY, anchor="ls")
    draw.text((302, 213), f"GPT {_tokens(chat)} · GEM {_tokens(gem)}",
              font=load_font(10, "din_reg"), fill=DETAIL_TEXT, anchor="rs")


def _detail(image, draw, short, week, brand, today, right):
    font = load_font(11, "din_reg")
    # Between header and rule (rows 22..185): two 55 px blocks, three 18 px gaps.
    for y, name, meter in ((40, "5H WINDOW", short), (113, "WEEKLY QUOTA", week)):
        draw_tracked_text(draw, 18, y, name, load_font(11, "din_semi"), INK_SECONDARY, 1.2)
        reset = meter.reset if meter.reset in ("Ready", "--") else f"Reset {meter.reset}"
        draw.text((302, y + 8), reset, font=font, fill=DETAIL_TEXT, anchor="rs")
        _figure(draw, 18, y + 39, meter, 34)
        _scale(image, 18, y + 45, meter, brand, 24)
        draw_hairline(draw, 160, y + 56, 160, y + 58, MIDPOINT)
    draw_hairline(draw, 18, 186, 302, 186)
    draw.text((18 - font.getbbox("T")[0], 208), f"TODAY {_tokens(today)}",
              font=font, fill=DETAIL_TEXT, anchor="ls")
    draw.text((302, 208), right, font=font, fill=DETAIL_TEXT, anchor="rs")


class AiUsagePage(PageRenderer):
    page_id = "ai_usage"
    title = "AI USAGE"
    accent_color = ACCENT_AI
    sub_view_count = 3
    sub_view_names = ["OVERVIEW", "CHATGPT", "GEMINI"]

    def __init__(self):
        super().__init__()
        self.on_enter()

    def on_enter(self) -> None:
        super().on_enter()
        self._meters = {name: _Meter() for name in (
            "chatgpt_5h", "chatgpt_weekly", "gemini_5h", "gemini_weekly",
            "gemini_3p_weekly",
        )}
        self._previous = self.interaction.sub_view
        self._switch = SETTLE
        self._pulse = None
        self._sub_view_prev_idx: int | None = None
        self._sub_view_from_frame: Image.Image | None = None
        self._sub_view_last_frame: Image.Image | None = None
        self._sub_view_fade_t: float = 0.0
        self._sub_view_fade_dur: float = 0.22

    def on_interact(self, action: str, now_t: float = 0.0) -> None:
        previous = self.interaction.sub_view
        super().on_interact(action, now_t)
        if previous != self.interaction.sub_view:
            self._previous = previous
            self._switch = 0.0
        if action in ("pulse", "refresh", "action"):
            # The app sends monotonic action times and relative render times.
            self._pulse = 0.0

    def _header(self, draw, title, live, t, dt):
        width = draw_tracked_text(draw, 18, 18, title, load_font(11, "din_semi"),
                                  INK_SECONDARY, 1.5, "lm")
        if live:
            x = round(18 + width) + 8
            accent = COBALT if self.interaction.sub_view == 2 else ACCENT_AI
            brightness = 0.775 + 0.225 * sin(pi * t)
            color = lerp_color((0, 0, 0), accent, brightness)
            draw.rectangle((x, 17, x + 2, 19), fill=color)

        # Exchange the active tick's width and brightness without moving the text.
        progress = _ease(self._switch)
        x = 302
        for i in reversed(range(3)):
            active = (1 - progress) * (i == self._previous) + progress * (i == self.interaction.sub_view)
            width = 6 + round(6 * active)
            draw.rectangle((x - width, 17, x - 1, 18), fill=lerp_color(INACTIVE, INK_PRIMARY, active))
            x -= width + 5

        if self._pulse is not None:
            x = round(320 * self._pulse / 0.55)
            draw_hairline(draw, max(0, x - 32), 0, min(319, x + 32), 0, INK_MUTED)
            self._pulse += dt
            if self._pulse >= 0.55:
                self._pulse = None

    def render(self, t: float, dt: float, state: DashboardState) -> Image.Image:
        data = getattr(state, "ai_usage", None)
        dt = max(0.0, _number(dt) or 0.0)
        chat_live = getattr(data, "chatgpt_status", None) == "ok"
        gem_live = getattr(data, "gemini_status", None) == "ok"
        chat = _token_count(getattr(data, "chatgpt_today_tokens", None), chat_live)
        gem = _token_count(getattr(data, "gemini_today_tokens", None), gem_live)
        total = _token_count(getattr(data, "combined_today_tokens", None), chat_live or gem_live)
        if not total and (chat is not None or gem is not None):
            total = (chat or 0) + (gem or 0)
        for name, meter in self._meters.items():
            live = chat_live if name.startswith("chatgpt") else gem_live
            meter.update(getattr(data, name, None), live, dt)

        image = Image.new("RGB", (SCREEN_W, SCREEN_H), BG_MATTE)
        draw = ImageDraw.Draw(image)
        view = self.interaction.sub_view
        if self._sub_view_prev_idx is None:
            self._sub_view_prev_idx = view
        elif view != self._sub_view_prev_idx:
            if self._sub_view_last_frame is not None:
                self._sub_view_from_frame = self._sub_view_last_frame
                self._sub_view_fade_t = 0.0
            self._sub_view_prev_idx = view
        m = self._meters
        if view == 0:
            title, live = "AI QUOTA", chat_live or gem_live
            draw_hairline(draw, 160, ICON_TOP, 160, WEEK_BOTTOM)
            _column(image, draw, 18, False, m["chatgpt_5h"], m["chatgpt_weekly"])
            _column(image, draw, 176, True, m["gemini_5h"], m["gemini_weekly"])
            _overview_footer(draw, total, chat, gem)
        elif view == 1:
            plan = _label(getattr(data, "chatgpt_plan", None), 14).upper()
            title, live = f"CHATGPT · {plan}", chat_live
            session = _token_count(getattr(data, "chatgpt_session_tokens", None), live)
            _detail(image, draw, m["chatgpt_5h"], m["chatgpt_weekly"], ACCENT_AI, chat,
                    f"ALL {_tokens(total)} · SESS {_tokens(session)}")
        else:
            title, live = "GEMINI · ANTIGRAVITY", gem_live
            third = m["gemini_3p_weekly"]
            suffix = "" if third.reset == "--" else f" · {third.reset}"
            _detail(image, draw, m["gemini_5h"], m["gemini_weekly"], COBALT, gem,
                    f"3P 7D {third.percent}{suffix}")
        self._switch += dt
        self._header(draw, title, live, _number(t) or 0.0, dt)
        if self._sub_view_from_frame is not None:
            self._sub_view_fade_t += dt
            if self._sub_view_fade_t >= self._sub_view_fade_dur:
                self._sub_view_from_frame = None
                out = image
            else:
                alpha = ease_out_cubic(self._sub_view_fade_t / self._sub_view_fade_dur)
                out = Image.blend(self._sub_view_from_frame, image, alpha)
        else:
            out = image
        self._sub_view_last_frame = out
        return out
