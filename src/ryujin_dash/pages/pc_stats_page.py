"""PC power and cooling instruments for the 320 × 240 Ryujin LCD."""

from dataclasses import dataclass
from functools import lru_cache
from math import ceil, isfinite, sin, tau

from PIL import Image, ImageDraw

from ryujin_dash.gfx import (
    ACCENT_PC, BG_MATTE, INK_MUTED, INK_PRIMARY, INK_SECONDARY,
    SCREEN_H, SCREEN_W, TRACK_MATTE, clamp, draw_clean_chart,
    draw_hairline, draw_tracked_text, ease_out_cubic,
    instrument_heat_color, lerp, lerp_color, load_font,
)
from ryujin_dash.models import DashboardState, PcStatsData
from ryujin_dash.pages.base import PageRenderer


SILVER = (224, 228, 236)
CAPTION = (134, 142, 156)
DIM = (63, 68, 80)
TITLES = ("SYSTEM", "THERMALS", "POWER")
THERMALS = (("CPU", "cpu_temp_c"), ("GPU", "gpu_edge_temp_c"),
            ("HOTSPOT", "gpu_hotspot_temp_c"), ("LIQUID", "liquid_temp_c"))
FIELDS = tuple(key for _, key in THERMALS) + (
    "cpu_power_w", "gpu_power_w", "total_power_w", "cpu_load_pct", "gpu_load_pct",
    "pump_rpm", "vrm_fan_rpm", "gpu_fan_rpm",
)
HISTORY = 60
SETTLE = 0.35
PULSE = 0.4


def _number(value) -> float | None:
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if isfinite(value) and value >= 0 else None


@dataclass
class _Reading:
    value: float
    start: float
    target: float
    elapsed: float = SETTLE

    def advance(self, target: float, dt: float) -> float:
        if target != self.target:
            self.start, self.target, self.elapsed = self.value, target, 0.0
        self.elapsed = min(SETTLE, self.elapsed + dt)
        self.value = lerp(self.start, target, ease_out_cubic(self.elapsed / SETTLE))
        return self.value


def _format(value, unit="", decimals=0):
    return "—" if value is None else f"{value:.{decimals}f}{unit}"


def _fraction(temp):
    return 0.0 if temp is None else clamp((temp - 20) / 75, 0, 1)


def _heat(temp):
    return INK_MUTED if temp is None else instrument_heat_color(temp)


def _label(draw, x, y, text, size=9, color=INK_MUTED, tracking=1.0, anchor="lt"):
    font = load_font(size, "din_semi" if size >= 11 else "din_reg")
    return draw_tracked_text(draw, x, y, text, font, color, tracking, anchor)


def _readout(draw, x, baseline, text, size, color, style="din_semi", right=False):
    draw.text((x, baseline), text, color, load_font(size, style), anchor="rs" if right else "ls")


def _meter(draw, box, fraction, color, segments):
    """Round shared boundaries so every gap is 2 px and both ends stay flush."""
    left, top, right, bottom = box
    gap = 2
    pitch = (right - left + 1 + gap) / segments
    lit = fraction * segments
    x0 = left
    for i in range(segments):
        next_x = left + round((i + 1) * pitch)
        amount = lit - i
        fill = color if amount >= 1 else TRACK_MATTE
        if 0.25 < amount < 1:
            fill = lerp_color(TRACK_MATTE, color, amount)
        draw.rectangle((x0, top, next_x - gap - 1, bottom), fill)
        x0 = next_x


@lru_cache(maxsize=3)
def _face(view):
    """Only the immutable dial printing is shared between frames."""
    image = Image.new("RGB", (SCREEN_W, SCREEN_H), BG_MATTE)
    draw = ImageDraw.Draw(image)
    title_width = _label(draw, 18, 13, TITLES[view], 11, INK_SECONDARY, 1.5)
    x = 302
    for i in (2, 1, 0):
        width = 12 if view == i else 6
        draw.rectangle((x - width + 1, 16, x, 17), INK_PRIMARY if view == i else DIM)
        x -= width + 5

    if view == 0:
        draw_hairline(draw, 160, 38, 160, 146)
        draw_hairline(draw, 18, 158, 302, 158)
        for x, label in ((18, "CPU"), (176, "GPU")):
            _label(draw, x, 39, label, 11, INK_PRIMARY)
        _label(draw, 18, 203, "TOTAL DRAW", color=CAPTION)
    elif view == 1:
        for i, (label, _) in enumerate(THERMALS):
            _label(draw, 18, 53 + i * 34, label, 11, INK_SECONDARY, anchor="lm")
        draw_hairline(draw, 92, 176, 242, 176, (46, 52, 64))
        for mark in (30, 50, 70, 90):
            tx = 92 + round(150 * _fraction(mark))
            draw_hairline(draw, tx, 173, tx, 175, DIM)
            draw.text((tx, 180), f"{mark}°", INK_MUTED, load_font(9, "din_reg"), anchor="mt")
        draw_hairline(draw, 18, 190, 302, 190)
    else:
        _label(draw, 18, 77, "TOTAL")
        draw_hairline(draw, 18, 92, 302, 92)
        for x, label, color in ((80, "TOTAL", ACCENT_PC), (149, "CPU", SILVER),
                                (206, "GPU", CAPTION)):
            draw_hairline(draw, x, 216, x + 10, 216, color)
            _label(draw, x + 16, 213, label, color=CAPTION)
    return image, round(18 + title_width + 8)


def _overview(draw, readings):
    gpu = readings["gpu_edge_temp_c"] if readings["gpu_edge_temp_c"] is not None else readings["gpu_hotspot_temp_c"]
    for x, device, temp in ((18, "cpu", readings["cpu_temp_c"]), (176, "gpu", gpu)):
        color = _heat(temp)
        _readout(draw, x, 99, _format(temp, "°"), 52, color, "din_light")
        _meter(draw, (x, 113, x + 126, 118), _fraction(temp), color, segments=14)
        watts = readings[device + "_power_w"]
        _readout(draw, x, 143, _format(watts, "W"), 16, INK_SECONDARY)
        load = readings[device + "_load_pct"]
        if load is not None:
            _readout(draw, x + 126, 143, _format(load, "%"), 13, INK_MUTED, "din_reg", right=True)

    baseline = 193
    _readout(draw, 18, baseline, _format(readings["total_power_w"], "W"), 28, ACCENT_PC)
    liquid = readings["liquid_temp_c"]
    _readout(draw, 176, baseline, _format(liquid, "°", 1), 28, _heat(liquid))
    caption = f"LIQUID · {_format(readings['pump_rpm'])} RPM"
    draw.text((176, 203), caption, CAPTION, load_font(9, "din_reg"), anchor="lt")


def _thermals(draw, readings):
    for i, (_, key) in enumerate(THERMALS):
        y = 53 + 34 * i
        temp = readings[key]
        color = _heat(temp)
        _meter(draw, (92, y - 4, 242, y + 3), _fraction(temp), color, segments=20)
        value = _format(temp, "°", 1 if key == "liquid_temp_c" else 0)
        _readout(draw, 302, y + 5, value, 15, color, right=True)
    pump, vrm, gpu = (_format(readings[key]) for key in ("pump_rpm", "vrm_fan_rpm", "gpu_fan_rpm"))
    footer = f"PUMP {pump}  ·  VRM {vrm}  ·  GPU {gpu} RPM"
    draw.text((160, 206), footer, CAPTION, load_font(10, "din_reg"), anchor="mm")


def _history(data, device):
    if getattr(data, "status", None) == "no adl":
        return ()
    samples = getattr(data, f"history_{device}_w", None)
    if isinstance(samples, (list, tuple)) and samples:
        return tuple(_number(v) for v in samples[-HISTORY:])
    # A single live sample can set the scale, but cannot form a trace.
    return (_number(getattr(data, f"{device}_power_w", None)),)


@lru_cache(maxsize=2)
def _scope(total, cpu, gpu):
    """Keep a fixed sample pitch, including at startup and across missing readings."""
    plot = Image.new("RGB", (SCREEN_W, 108), BG_MATTE)
    draw = ImageDraw.Draw(plot)
    peak = max((v for row in (total, cpu, gpu) for v in row if v is not None), default=0)
    ceiling = next((w for w in (120, 180, 240, 360, 480, 600) if peak <= w), None)
    if ceiling is None:
        ceiling = 60 * ceil(peak / 60)
    for x in (110, 174, 238):
        draw_hairline(draw, x, 4, x, 105, (26, 30, 38))
    for y, watts in ((4, ceiling), (55, ceiling // 2), (105, 0)):
        draw_hairline(draw, 46, y, 301, y, (30, 34, 42))
        draw.text((40, y), f"{watts}W", CAPTION, load_font(9, "din_reg"), anchor="rm")

    # Group coincident runs so normal telemetry takes one antialiased chart pass.
    runs = {}
    for row, color, width in ((total, ACCENT_PC, 2.0), (cpu, SILVER, 1.2), (gpu, INK_MUTED, 1.2)):
        start = 0
        for end, value in enumerate((*row, None)):
            if value is not None:
                continue
            if end - start >= 2:
                step = 256 / (HISTORY - 1)
                left = 302 - round((len(row) - 1 - start) * step)
                right = 302 - round((len(row) - end) * step)
                runs.setdefault((left, right), []).append((row[start:end], color, width))
            start = end + 1
    for (left, right), series in runs.items():
        draw_clean_chart(plot, (left, 4, right, 106), series, 0, ceiling, grid_lines=0,
                         fill_alpha=26 if series[0][1] == ACCENT_PC else 0)
    return plot


def _power(image, draw, readings, data):
    _readout(draw, 18, 68, _format(readings["total_power_w"], "W"), 46, INK_PRIMARY, "din_light")
    cpu, gpu = readings["cpu_power_w"], readings["gpu_power_w"]
    draw.rectangle((166, 44, 301, 49), TRACK_MATTE)
    if cpu is not None and gpu is not None and cpu + gpu > 0:
        split = 166 + round(136 * cpu / (cpu + gpu))
        if split > 166:
            draw.rectangle((166, 44, split - 1, 49), SILVER)
        if split < 302:
            draw.rectangle((split, 44, 301, 49), ACCENT_PC)
    font = load_font(11, "din_semi")
    draw.text((166, 70), f"CPU {_format(cpu, 'W')}", SILVER, font, anchor="ls")
    draw.text((302, 70), f"GPU {_format(gpu, 'W')}", ACCENT_PC, font, anchor="rs")
    chart = _scope(*(_history(data, device) for device in ("total", "cpu", "gpu")))
    image.paste(chart, (0, 100))


class PcStatsPage(PageRenderer):
    page_id = "pc_stats"
    title = "PC STATS"
    accent_color = ACCENT_PC
    sub_view_count = 3
    sub_view_names = ["OVERVIEW", "THERMALS", "POWER"]

    def __init__(self):
        super().__init__()
        self._meters: dict[str, _Reading] = {}
        self.on_enter()

    def on_enter(self) -> None:
        self._meters.clear()
        self._pulse_age = PULSE
        self._sub_view_prev_idx: int | None = None
        self._sub_view_from_frame: Image.Image | None = None
        self._sub_view_last_frame: Image.Image | None = None
        self._sub_view_fade_t: float = 0.0
        self._sub_view_fade_dur: float = 0.22

    def on_interact(self, action: str, now_t: float = 0.0) -> None:
        super().on_interact(action, now_t)
        if action == "pulse":
            # The app sends monotonic action times but renders in session time.
            self._pulse_age = 0.0

    def _sample(self, data: PcStatsData | None, dt: float):
        values = {key: _number(getattr(data, key, None)) for key in FIELDS}
        status = getattr(data, "status", None)
        if status == "loading" and not any(values.values()):
            self._meters.clear()
            return dict.fromkeys(FIELDS)
        if status == "no adl":
            # Win32 CPU load and the cooler's own readings remain available.
            for key in ("cpu_power_w", "gpu_power_w", "total_power_w", "gpu_fan_rpm", "gpu_load_pct"):
                values[key] = None
        if not any((values["liquid_temp_c"], values["pump_rpm"], values["vrm_fan_rpm"])):
            values["pump_rpm"] = values["vrm_fan_rpm"] = None
        cpu, gpu = values["cpu_power_w"], values["gpu_power_w"]
        if not values["total_power_w"] and cpu is not None and gpu is not None:
            values["total_power_w"] = cpu + gpu
        for key, value in values.items():
            # The provider uses zero for unavailable temperature sensors.
            if value is None or (key.endswith("_temp_c") and value == 0):
                self._meters.pop(key, None)
                values[key] = None
                continue
            if key.endswith("_load_pct"):
                value = min(value, 100)
            if key not in self._meters:
                self._meters[key] = _Reading(value, value, value)
            values[key] = self._meters[key].advance(value, dt)
        return values

    def render(self, t: float, dt: float, state: DashboardState) -> Image.Image:
        data = getattr(state, "pc_stats", None)
        dt = max(0.0, _number(dt) or 0.0)
        readings = self._sample(data, dt)
        view = self.interaction.sub_view % self.sub_view_count
        if self._sub_view_prev_idx is None:
            self._sub_view_prev_idx = view
        elif view != self._sub_view_prev_idx:
            if self._sub_view_last_frame is not None:
                self._sub_view_from_frame = self._sub_view_last_frame
                self._sub_view_fade_t = 0.0
            self._sub_view_prev_idx = view
        face, x = _face(view)
        image = face.copy()
        draw = ImageDraw.Draw(image)
        live = getattr(data, "status", None) == "ok"
        phase = 0.5 + 0.5 * sin(tau * 0.75 * (_number(t) or 0.0))
        signal = lerp_color(BG_MATTE, ACCENT_PC, 0.55 + 0.45 * phase) if live else DIM
        draw.rectangle((x, 15, x + 2, 17), signal)
        if self._pulse_age < PULSE:
            color = lerp_color(ACCENT_PC, BG_MATTE, ease_out_cubic(self._pulse_age / PULSE))
            draw_hairline(draw, 0, 0, SCREEN_W - 1, 0, color)
            self._pulse_age += dt

        if view == 0:
            _overview(draw, readings)
        elif view == 1:
            _thermals(draw, readings)
        else:
            _power(image, draw, readings, data)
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
