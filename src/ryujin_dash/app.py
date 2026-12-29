"""Main ROG Ryujin III 240 interactive multi-page dashboard engine and CLI."""

from __future__ import annotations

import argparse
import ctypes
import json
import logging
from logging.handlers import RotatingFileHandler
import queue
import signal
import sys
import threading
import time
from pathlib import Path

from PIL import Image, ImageDraw

from ryujin_dash.driver.ryujin_usb import MockRyujinDriver, RyujinUsbDriver
from ryujin_dash.engine.transitions import TransitionCompositor
from ryujin_dash.gfx import SCREEN_H, SCREEN_W, load_font
from ryujin_dash.input.keyboard_listener import GlobalKeyboardListener, map_tkinter_keysym
from ryujin_dash.input.tray_icon import TrayIcon
from ryujin_dash.models import DashboardState
from ryujin_dash.pages.ai_usage_page import AiUsagePage
from ryujin_dash.pages.base import PageRenderer
from ryujin_dash.pages.now_playing_page import NowPlayingPage
from ryujin_dash.pages.pc_stats_page import PcStatsPage
from ryujin_dash.pages.weather_page import WeatherPage
from ryujin_dash.providers.ai_usage import AiUsageProvider
from ryujin_dash.providers.media import MediaProvider
from ryujin_dash.providers.pc_stats import PcStatsProvider
from ryujin_dash.providers.weather import WeatherProvider

log = logging.getLogger("ryujin_dash")

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.json"
MEDIA_KEY_FEEDBACK = {
    "media_key_prev": "previous",
    "media_key_next": "next",
    "media_key_play_pause": "play_pause",
}


def load_config(path: Path = DEFAULT_CONFIG_PATH) -> dict:
    candidates = [path]
    example = path.with_name("config.example.json")
    if path == DEFAULT_CONFIG_PATH and example.exists():
        candidates.append(example)
    for candidate in candidates:
        if candidate.exists():
            try:
                return json.loads(candidate.read_text(encoding="utf-8"))
            except Exception as exc:
                log.warning("Failed to parse config %s: %s", candidate, exc)
    return {}


def _acquire_single_instance_mutex(
    name: str = r"Local\RyujinIIIDashboardSingleInstance",
) -> int | None:
    """Acquire a named Win32 mutex; return None if another live instance holds it."""
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        k32.CreateMutexW.restype = ctypes.c_void_p
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.CloseHandle.restype = ctypes.c_int
        handle = k32.CreateMutexW(None, False, name)
        if not handle:
            return None
        if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
            k32.CloseHandle(handle)
            return None
        return int(handle)
    except Exception as exc:
        log.warning("Single-instance mutex unavailable: %s", exc)
        return 0


def _release_mutex(handle: int | None) -> None:
    if not handle:
        return
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.CloseHandle.restype = ctypes.c_int
        k32.CloseHandle(handle)
    except Exception:
        pass


class _PreviewWindow:
    """Optional 2x-scaled 640x480 live desktop preview window (Tkinter)."""

    def __init__(self, event_queue: queue.Queue[str], scale: int = 2) -> None:
        self.event_queue = event_queue
        self.scale = max(1, int(scale))
        self._frame_lock = threading.Lock()
        self._latest: Image.Image | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.closed = threading.Event()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="PreviewWindow", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def push(self, img: Image.Image) -> None:
        with self._frame_lock:
            self._latest = img

    def _run(self) -> None:
        try:
            import tkinter as tk
            from PIL import ImageTk
        except Exception as exc:
            log.warning("Preview window unavailable: %s", exc)
            return

        root = tk.Tk()
        root.title("ROG Ryujin III 240 — Live LCD Preview (Arrows / Space / 1-3 / [ ] / R / Q)")
        root.configure(bg="#05070e")
        root.resizable(False, False)
        w, h = SCREEN_W * self.scale, SCREEN_H * self.scale
        label = tk.Label(root, bg="#05070e", bd=0, highlightthickness=0)
        label.pack(padx=6, pady=6)
        hint = tk.Label(
            root,
            text="Keys: ←/→ Page  •  ↑/↓ Sub-view  •  Space Pulse/Refresh  •  1-3 Jump  •  [ ] Bright  •  R Rotate  •  Q Quit",
            fg="#94a3b8",
            bg="#05070e",
            font=("Segoe UI", 9),
        )
        hint.pack(pady=(0, 6))

        photo_ref = {"img": None}

        def _on_key(ev):
            action = map_tkinter_keysym(ev.keysym)
            if action:
                self.event_queue.put_nowait(action)

        def _on_close():
            self._stop.set()
            self.closed.set()
            self.event_queue.put_nowait("quit")
            root.destroy()

        root.bind("<KeyPress>", _on_key)
        root.protocol("WM_DELETE_WINDOW", _on_close)

        def _tick():
            if self._stop.is_set():
                try:
                    root.destroy()
                except Exception:
                    pass
                return
            with self._frame_lock:
                frame = self._latest
            if frame is not None:
                scaled = frame.resize((w, h), Image.Resampling.NEAREST)
                tk_img = ImageTk.PhotoImage(scaled)
                photo_ref["img"] = tk_img
                label.configure(image=tk_img)
            root.after(33, _tick)

        _tick()
        root.mainloop()


def _burn_in_orbit(radius: int) -> list[tuple[int, int]]:
    """Symmetric, zero-mean 1-px micro-shift returning through centre between directions."""
    r = max(0, int(radius))
    if r == 0:
        return [(0, 0)]
    points: list[tuple[int, int]] = [(0, 0)]
    for step in range(1, r + 1):
        points.extend([
            (0, 0), (-step, 0), (0, 0), (step, 0),
            (0, 0), (0, -step), (0, 0), (0, step),
        ])
    return points[1:]


class RyujinDashboardApp:
    """Orchestrates driver, live telemetry providers, Astra pages, transitions, and hotkeys."""

    def __init__(
        self,
        cfg: dict,
        no_device: bool = False,
        preview: bool = False,
        fps_override: float | None = None,
        brightness_override: int | None = None,
        orientation_override: int | None = None,
        city_override: str | None = None,
        enable_tray: bool | None = None,
    ) -> None:
        self.cfg = cfg
        dev_cfg = cfg.get("device", {})
        w_cfg = cfg.get("weather", {})
        ai_cfg = cfg.get("ai_usage", {})
        pc_cfg = cfg.get("pc_stats", {})
        m_cfg = cfg.get("media", {})
        hk_cfg = cfg.get("hotkeys", {})
        burn_cfg = cfg.get("burn_in_protection", {})
        self.burn_in_enabled = bool(burn_cfg.get("enabled", True))
        self._burn_interval = max(0.001, float(burn_cfg.get("interval_seconds", 45.0)))
        radius = max(0, min(SCREEN_H - 1, int(burn_cfg.get("max_shift_px", 2))))
        self._burn_orbit = _burn_in_orbit(radius)
        self._burn_start: float | None = None

        self.auto_switch_on_play = bool(m_cfg.get("auto_switch_on_play", True))
        self.auto_hide_paused_seconds = max(1.0, float(m_cfg.get("auto_hide_paused_seconds", 15.0)))

        self.target_fps = max(5.0, float(fps_override or dev_cfg.get("target_fps", 20)))
        self.brightness = int(
            brightness_override if brightness_override is not None else dev_cfg.get("brightness", 100)
        )
        self.brightness = max(0, min(100, self.brightness))
        self.orientation = int(
            orientation_override if orientation_override is not None else dev_cfg.get("orientation", 0)
        ) & 3

        if no_device:
            self.driver = MockRyujinDriver(brightness=self.brightness, orientation=self.orientation)
        else:
            self.driver = RyujinUsbDriver(
                vid=int(dev_cfg.get("vid", 0x0B05)),
                pid=int(dev_cfg.get("pid", 0x1AA2)),
                brightness=self.brightness,
                orientation=self.orientation,
            )

        self.weather_provider = WeatherProvider(
            city=city_override if city_override is not None else str(w_cfg.get("city", "")),
            refresh_seconds=float(w_cfg.get("refresh_seconds", 300.0)),
        )
        self.ai_provider = AiUsageProvider(
            agy_cli_path=str(ai_cfg.get("agy_cli_path", "")),
            codex_sessions_dir=str(ai_cfg.get("codex_sessions_dir", "")),
            refresh_seconds=float(ai_cfg.get("refresh_seconds", 45.0)),
        )
        self.pc_provider = PcStatsProvider(
            driver=self.driver,
            refresh_seconds=float(pc_cfg.get("refresh_seconds", 2.5)),
            history_len=int(pc_cfg.get("history_len", 60)),
        )
        self.media_provider = MediaProvider(
            poll_seconds=0.5,
            spotify_cfg=cfg.get("spotify", {}),
            media_cfg=m_cfg,
        )

        self.home_pages: list[PageRenderer] = [WeatherPage(), AiUsagePage(), PcStatsPage()]
        self.home_titles = [p.title for p in self.home_pages]
        # Restrained matte hardware accents (Weather sky, AI sage-teal, PC signal orange, Media rose-coral)
        self.home_accents = [(125, 211, 252), (52, 179, 138), (255, 107, 43)]
        self.now_playing_page = NowPlayingPage()
        self.now_playing_page.smooth_seek = bool(m_cfg.get("smooth_seek", True))
        self.now_playing_accent = (232, 108, 146)

        self._media_visible = False
        self._was_media_playing = False
        self._media_paused_since: float | None = None
        self._return_page_index = 0
        self.pages: list[PageRenderer] = []
        self.page_titles: list[str] = []
        self.page_accents: list[tuple[int, int, int]] = []
        self._set_media_visible(False)

        self.page_index = 0
        self.compositor = TransitionCompositor(SCREEN_W, SCREEN_H)

        self.event_queue: queue.Queue[str] = queue.Queue()
        self.keyboard = GlobalKeyboardListener(self.event_queue, hk_cfg)
        if enable_tray is None:
            enable_tray = not no_device
        self.tray = TrayIcon(self.event_queue, self._tray_status) if enable_tray else None
        self.preview = _PreviewWindow(self.event_queue, scale=2) if preview else None

        self._running = False
        self._last_frame: Image.Image | None = None
        self._state = DashboardState(brightness=self.brightness, orientation=self.orientation)

    def _tray_status(self) -> dict:
        return {
            "page_index": self.page_index,
            "auto_switch_on_play": self.auto_switch_on_play,
            "smooth_seek": self.now_playing_page.smooth_seek,
            "burn_in_enabled": self.burn_in_enabled,
        }

    def _apply_burn_in_shift(self, img: Image.Image, now_t: float) -> Image.Image:
        if not self.burn_in_enabled:
            return img
        if self._burn_start is None:
            self._burn_start = now_t
        step = int((now_t - self._burn_start) / self._burn_interval)
        dx, dy = self._burn_orbit[step % len(self._burn_orbit)]
        if not (dx or dy):
            return img
        w, h = img.size
        shifted = Image.new("RGB", (w, h), (0, 0, 0))
        shifted.paste(img, (dx, dy))
        # Replicate edge strip so shifting never reveals a black seam along the bezel.
        if dx > 0:
            shifted.paste(img.crop((0, 0, 1, h)).resize((dx, h), Image.Resampling.NEAREST), (0, dy))
        elif dx < 0:
            shifted.paste(img.crop((w - 1, 0, w, h)).resize((-dx, h), Image.Resampling.NEAREST), (w + dx, dy))
        if dy > 0:
            shifted.paste(shifted.crop((0, dy, w, dy + 1)).resize((w, dy), Image.Resampling.NEAREST), (0, 0))
        elif dy < 0:
            shifted.paste(shifted.crop((0, h + dy - 1, w, h + dy)).resize((w, -dy), Image.Resampling.NEAREST), (0, h + dy))
        return shifted

    def _snapshot_state(self, fps_actual: float) -> DashboardState:
        self._state.weather = self.weather_provider.get()
        self._state.ai_usage = self.ai_provider.get()
        self._state.pc_stats = self.pc_provider.get()
        self._state.media = self.media_provider.get()
        self._state.brightness = self.brightness
        self._state.orientation = self.orientation
        self._state.fps_actual = fps_actual
        return self._state

    def _set_media_visible(self, visible: bool) -> None:
        self._media_visible = bool(visible)
        if self._media_visible:
            self.pages = [*self.home_pages, self.now_playing_page]
            self.page_titles = [*self.home_titles, self.now_playing_page.title]
            self.page_accents = [*self.home_accents, self.now_playing_accent]
        else:
            self.pages = list(self.home_pages)
            self.page_titles = list(self.home_titles)
            self.page_accents = list(self.home_accents)

    def _hide_media_page(self, now_t: float) -> None:
        self._media_paused_since = None
        on_media = self.page_index >= len(self.home_pages)
        target = self._return_page_index % len(self.home_pages)
        from_frame = self._last_frame
        self._set_media_visible(False)
        if on_media:
            self.page_index = target
            self.pages[target].on_enter()
            if from_frame is not None:
                self.compositor.start_transition(
                    from_frame=from_frame,
                    direction=-1,
                    accent_color=self.page_accents[target],
                    duration=0.26,
                    now_t=now_t,
                )
            else:
                self.compositor.show_hud(now_t=now_t)
            log.info("Media hidden; returned to page %d: %s", target + 1, self.page_titles[target])
        else:
            self.page_index = min(self.page_index, len(self.home_pages) - 1)

    def _update_media_lifecycle(self, media, now_t: float) -> None:
        if media.active and media.is_playing:
            self._media_paused_since = None
            was_visible = self._media_visible
            self._set_media_visible(True)
            if self.auto_switch_on_play and (not self._was_media_playing or not was_visible):
                if self.page_index < len(self.home_pages):
                    self._return_page_index = self.page_index
                self._switch_page(len(self.home_pages), +1, now_t)
            self._was_media_playing = True
        elif media.active and not media.is_playing:
            self._was_media_playing = False
            if self._media_visible:
                if self._media_paused_since is None:
                    self._media_paused_since = now_t
                elif (now_t - self._media_paused_since) >= self.auto_hide_paused_seconds:
                    self._hide_media_page(now_t)
        else:
            self._was_media_playing = False
            self._media_paused_since = None
            if self._media_visible:
                self._hide_media_page(now_t)

    def _switch_page(self, new_idx: int, direction: int, now_t: float) -> None:
        new_idx %= len(self.pages)
        if new_idx == self.page_index:
            self.compositor.show_hud(now_t=now_t)
            return
        from_frame = self._last_frame
        self.page_index = new_idx
        if self.page_index < len(self.home_pages):
            self._return_page_index = self.page_index
        self.pages[self.page_index].on_enter()
        if from_frame is not None:
            self.compositor.start_transition(
                from_frame=from_frame,
                direction=direction,
                accent_color=self.page_accents[new_idx],
                duration=0.26,
                now_t=now_t,
            )
        else:
            self.compositor.show_hud(now_t=now_t)
        log.info("Switched to page %d: %s", new_idx + 1, self.page_titles[new_idx])

    def _handle_action(self, action: str, now_t: float) -> None:
        page = self.pages[self.page_index]
        if action == "next_page":
            self._switch_page(self.page_index + 1, +1, now_t)
        elif action == "prev_page":
            self._switch_page(self.page_index - 1, -1, now_t)
        elif action == "goto_0":
            self._switch_page(0, -1 if 0 < self.page_index else +1, now_t)
        elif action == "goto_1":
            self._switch_page(1, -1 if 1 < self.page_index else +1, now_t)
        elif action == "goto_2":
            self._switch_page(2, -1 if 2 < self.page_index else +1, now_t)
        elif action == "goto_3":
            if self._media_visible:
                self._switch_page(len(self.home_pages), +1, now_t)
            elif self._state.media.active:
                if self.page_index < len(self.home_pages):
                    self._return_page_index = self.page_index
                self._set_media_visible(True)
                self._media_paused_since = now_t if not self._state.media.is_playing else None
                self._switch_page(len(self.home_pages), +1, now_t)
            else:
                self.compositor.show_toast("NO MEDIA", accent_color=self.now_playing_accent, duration=1.0, now_t=now_t)
        elif action == "sub_up":
            page.on_interact("sub_up", now_t)
        elif action == "sub_down":
            page.on_interact("sub_down", now_t)
        elif action in MEDIA_KEY_FEEDBACK:
            log.info("Action: %s", action)
            # Windows already delivers the transport command to the player.
            self.now_playing_page.trigger_button_feedback(MEDIA_KEY_FEEDBACK[action])
        elif action == "media_prev":
            log.info("Action: %s", action)
            self.now_playing_page.trigger_button_feedback("previous")
            self.media_provider.skip_prev()
            self.compositor.show_toast("PREV", accent_color=self.now_playing_accent, duration=0.9, now_t=now_t)
        elif action == "media_next":
            log.info("Action: %s", action)
            self.now_playing_page.trigger_button_feedback("next")
            self.media_provider.skip_next()
            self.compositor.show_toast("NEXT", accent_color=self.now_playing_accent, duration=0.9, now_t=now_t)
        elif action == "media_play_pause":
            log.info("Action: %s", action)
            self.now_playing_page.trigger_button_feedback("play_pause")
            self.media_provider.toggle_play_pause()
            self.compositor.show_toast("PLAY / PAUSE", accent_color=self.now_playing_accent, duration=0.9, now_t=now_t)
        elif action == "action":
            page.on_interact("pulse", now_t)
            if page.page_id == "weather":
                self.weather_provider.trigger_refresh()
                self.compositor.show_toast("SYNC", accent_color=self.page_accents[self.page_index], duration=1.0, now_t=now_t)
            elif page.page_id == "ai_usage":
                self.ai_provider.trigger_refresh()
                self.compositor.show_toast("SYNC", accent_color=self.page_accents[self.page_index], duration=1.0, now_t=now_t)
            elif page.page_id == "pc_stats":
                self.pc_provider.trigger_refresh()
                self.compositor.show_toast("SYNC", accent_color=self.page_accents[self.page_index], duration=1.0, now_t=now_t)
            elif page.page_id == "now_playing":
                self.now_playing_page.trigger_button_feedback("play_pause")
                self.media_provider.toggle_play_pause()
                self.compositor.show_toast("PLAY / PAUSE", accent_color=self.page_accents[self.page_index], duration=0.9, now_t=now_t)
            else:
                self.compositor.show_toast("SYNC", accent_color=self.page_accents[self.page_index], duration=1.0, now_t=now_t)
        elif action in ("toggle_auto_switch", "toggle_smooth_seek", "toggle_burn_in"):
            log.info("Action: %s", action)
            if action == "toggle_auto_switch":
                self.auto_switch_on_play = enabled = not self.auto_switch_on_play
                label = "AUTO-SWITCH"
            elif action == "toggle_smooth_seek":
                self.now_playing_page.smooth_seek = enabled = not self.now_playing_page.smooth_seek
                label = "SMOOTH SEEK"
            else:
                self.burn_in_enabled = enabled = not self.burn_in_enabled
                self._burn_start = None
                label = "PIXEL SHIFT"
            self.compositor.show_toast(
                f"{label} {'ON' if enabled else 'OFF'}", accent_color=self.page_accents[self.page_index],
                duration=1.0, now_t=now_t,
            )
        elif action == "brightness_up":
            self.brightness = min(100, self.brightness + 10)
            self.driver.set_brightness(self.brightness)
            self.compositor.show_toast(
                f"BRIGHT {self.brightness}%", accent_color=(251, 191, 36), duration=1.4, now_t=now_t
            )
        elif action == "brightness_down":
            self.brightness = max(10, self.brightness - 10)
            self.driver.set_brightness(self.brightness)
            self.compositor.show_toast(
                f"BRIGHT {self.brightness}%", accent_color=(251, 191, 36), duration=1.4, now_t=now_t
            )
        elif action == "rotate":
            self.orientation = (self.orientation + 1) & 3
            self.driver.set_orientation(self.orientation)
            self.compositor.show_toast(
                f"ROTATE {self.orientation * 90}°", accent_color=(56, 189, 248), duration=1.4, now_t=now_t
            )
        elif action == "quit":
            log.info("Quit requested.")
            self._running = False

    def run(self) -> None:
        self._running = True

        def _sig_handler(signum, frame):
            self._running = False

        signal.signal(signal.SIGINT, _sig_handler)
        signal.signal(signal.SIGTERM, _sig_handler)

        opened = self.driver.open()
        if opened:
            self.driver.wake_and_init(brightness=self.brightness, orientation=self.orientation)
        else:
            log.warning("Cooler not ready (%s); will keep retrying in background.", self.driver.last_error)

        self.weather_provider.start()
        self.ai_provider.start()
        self.pc_provider.start()
        self.media_provider.start()
        self.keyboard.start()
        if self.preview:
            self.preview.start()

        self.pages[self.page_index].on_enter()
        start_t = time.monotonic()
        prev_t = start_t
        self.compositor.show_hud(duration=3.0, now_t=start_t)
        self.compositor.show_toast("RYUJIN III LIVE", accent_color=self.page_accents[0], duration=2.0, now_t=start_t)

        target_dt = 1.0 / self.target_fps
        fps_smooth = self.target_fps
        last_log_t = start_t
        next_frame_t = start_t

        winmm = None
        try:
            winmm = ctypes.WinDLL("winmm")
            winmm.timeBeginPeriod.argtypes = winmm.timeEndPeriod.argtypes = [ctypes.c_uint]
            winmm.timeBeginPeriod.restype = winmm.timeEndPeriod.restype = ctypes.c_uint
            winmm.timeBeginPeriod(1)
        except Exception:
            winmm = None

        try:
            if self.tray:
                self.tray.start()
            while self._running:
                now_t = time.monotonic()
                dt = max(0.001, min(0.25, now_t - prev_t))
                prev_t = now_t
                fps_smooth = fps_smooth * 0.9 + (1.0 / dt) * 0.1

                while True:
                    try:
                        act = self.event_queue.get_nowait()
                    except queue.Empty:
                        break
                    self._handle_action(act, now_t)
                    if not self._running:
                        break

                if not self._running:
                    break

                state = self._snapshot_state(fps_smooth)
                self._update_media_lifecycle(state.media, now_t)
                active = self.pages[self.page_index]
                try:
                    page_img = active.render(now_t - start_t, dt, state)
                except Exception as exc:
                    log.exception("Page %s render error: %s", active.page_id, exc)
                    page_img = Image.new("RGB", (SCREEN_W, SCREEN_H), (12, 12, 22))
                    ImageDraw.Draw(page_img).text((12, 108), f"Render error: {active.page_id}", fill=(255, 80, 90))

                out_img = self.compositor.composite(
                    page_img,
                    page_index=self.page_index,
                    page_titles=self.page_titles,
                    page_accents=self.page_accents,
                    now_t=now_t,
                )
                self._last_frame = out_img
                out_img = self._apply_burn_in_shift(out_img, now_t)
                self.driver.send_frame(out_img)
                if self.preview:
                    self.preview.push(out_img)

                if now_t - last_log_t >= 10.0:
                    last_log_t = now_t
                    log.info(
                        "Page=%s/%s | FPS=%.1f | Sent=%d Err=%d | CPU=%.0fW/%.0fC GPU=%.0fW/%.0fC LIQ=%.1fC",
                        active.page_id,
                        active.sub_view_names[active.interaction.sub_view % len(active.sub_view_names)],
                        fps_smooth,
                        self.driver.frames_sent,
                        self.driver.frame_errors,
                        state.pc_stats.cpu_power_w,
                        state.pc_stats.cpu_temp_c,
                        state.pc_stats.gpu_power_w,
                        state.pc_stats.gpu_hotspot_temp_c,
                        state.pc_stats.liquid_temp_c,
                    )

                next_frame_t += target_dt
                now_end = time.monotonic()
                if now_end - next_frame_t > target_dt * 1.5:
                    next_frame_t = now_end
                while (rem := next_frame_t - time.monotonic()) > 0.002:
                    time.sleep(rem - 0.0015)
                while time.monotonic() < next_frame_t:
                    pass
        finally:
            if winmm is not None:
                try:
                    winmm.timeEndPeriod(1)
                except Exception:
                    pass
            if self.tray:
                self.tray.stop()
            if self.preview:
                self.preview.stop()
            self.keyboard.stop()
            self.media_provider.stop()
            self.pc_provider.stop()
            self.ai_provider.stop()
            self.weather_provider.stop()
            self.driver.close()
            log.info("Dashboard stopped cleanly.")

    def render_media_samples(self, out_dir: Path) -> None:
        """Render visual QA samples for NowPlayingPage + 3-pip & 4-pip transition checks."""
        import hashlib
        import io
        import numpy as np
        from ryujin_dash.models import MediaData
        from ryujin_dash.pages.now_playing_page import AUDIO, LYRICS, PLAYER
        from ryujin_dash.providers.media import extract_cover_palette

        out_dir.mkdir(parents=True, exist_ok=True)

        def _make_art(w: int, h: int, c1, c2, c3, ring: bool = True) -> bytes:
            yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
            u = xx / max(1.0, w - 1.0)
            v = yy / max(1.0, h - 1.0)
            arr = np.zeros((h, w, 3), dtype=np.float32)
            t = np.clip(0.55 * u + 0.45 * v, 0.0, 1.0)
            for ch in range(3):
                arr[:, :, ch] = c1[ch] * (1.0 - t) + c2[ch] * t
            dist = np.sqrt((u - 0.62) ** 2 + (v - 0.36) ** 2)
            blob = np.clip(1.0 - dist / 0.55, 0.0, 1.0) ** 2.0
            for ch in range(3):
                arr[:, :, ch] = arr[:, :, ch] * (1.0 - blob * 0.72) + c3[ch] * (blob * 0.72)
            img = Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8), mode="RGB")
            dr = ImageDraw.Draw(img)
            if ring:
                cx, cy = w * 0.5, h * 0.5
                r = min(w, h) * 0.28
                dr.ellipse((cx - r, cy - r, cx + r, cy + r), outline=(255, 255, 255), width=3)
                dr.ellipse((cx - r * 0.32, cy - r * 0.32, cx + r * 0.32, cy + r * 0.32), fill=(20, 16, 28))
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            return buf.getvalue()

        def _make_bright_art(w: int = 240, h: int = 240) -> bytes:
            """Bright white sleeve with bold crimson emblem (matching Apple Music Monkees reference)."""
            img = Image.new("RGB", (w, h), (249, 249, 247))
            dr = ImageDraw.Draw(img)
            red = (212, 34, 48)
            dr.rounded_rectangle((36, 92, 204, 152), radius=26, fill=red)
            dr.ellipse((150, 72, 214, 136), fill=red)
            dr.text((120, 122), "POP", fill=(252, 252, 250), font=load_font(34, "bold"), anchor="mm")
            dr.text((68, 72), "BEST OF", fill=red, font=load_font(15, "bold"), anchor="mm")
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            return buf.getvalue()

        music_art = _make_art(240, 240, (28, 18, 58), (222, 62, 134), (255, 198, 92))
        bright_art = _make_bright_art(240, 240)
        book_art = _make_art(240, 240, (44, 28, 18), (196, 128, 56), (242, 224, 184), ring=False)
        video_art = _make_art(320, 180, (12, 34, 64), (36, 152, 198), (255, 124, 72), ring=False)

        def _make_sample(kind: str, art_bytes: bytes, **kw) -> MediaData:
            pal, aspect = extract_cover_palette(art_bytes)
            return MediaData(
                active=kw.get("active", True),
                is_playing=kw.get("is_playing", True),
                playback_status="Playing" if kw.get("is_playing", True) else "Paused",
                media_kind=kind,
                title=kw.get("title", ""),
                artist=kw.get("artist", ""),
                album=kw.get("album", ""),
                subtitle=kw.get("subtitle", ""),
                source_app=kw.get("source_app", "Spotify"),
                position_s=kw.get("pos", 124.0),
                duration_s=kw.get("dur", 232.0),
                playback_rate=kw.get("rate", 1.0),
                is_live=kw.get("is_live", False),
                art_hash=hashlib.md5(art_bytes).hexdigest()[:12] if art_bytes else "",
                art_bytes=art_bytes,
                art_aspect=aspect,
                palette=pal,
                audio_device="AirPods Pro",
                volume_pct=kw.get("vol", 64),
                muted=False,
                audio_peak=kw.get("peak", 0.72),
                audio_bass=kw.get("bass", 0.76),
                audio_mid=kw.get("mid", 0.54),
                audio_treble=kw.get("treble", 0.42),
                spectrum=kw.get("spec", [0.78, 0.86, 0.72, 0.61, 0.54, 0.65, 0.49, 0.42, 0.51, 0.38, 0.28, 0.22]),
                lyrics_lines=kw.get("lyrics_lines", []),
                lyrics_status=kw.get("lyrics_status", "idle"),
                status="ok" if kw.get("active", True) else "idle",
            )

        sample_lyrics = [
            (37.66, "Waiting in a car"),
            (42.39, "Waiting for a ride in the dark"),
            (46.82, "The night city grows"),
            (51.36, "Look at the horizon glow"),
            (74.27, "Waiting in a car"),
            (78.85, "Waiting for a ride in the dark"),
        ]

        scenarios = [
            ("media_music_loud.png", "PLAYER · BEAT", PLAYER, _make_sample(
                "music", music_art, title="Midnight City", artist="M83",
                album="Hurry Up, We're Dreaming", source_app="Spotify", pos=48.0, dur=244.0,
                bass=0.92, mid=0.74, treble=0.62, peak=0.88,
                spec=[0.92, 0.96, 0.84, 0.72, 0.68, 0.78, 0.60, 0.56, 0.64, 0.52, 0.40, 0.32],
                lyrics_lines=sample_lyrics, lyrics_status="ok",
            )),
            ("media_music_quiet.png", "PLAYER · QUIET", PLAYER, _make_sample(
                "music", music_art, title="Midnight City", artist="M83",
                album="Hurry Up, We're Dreaming", source_app="Spotify", pos=48.0, dur=244.0,
                bass=0.07, mid=0.11, treble=0.05, peak=0.09,
                spec=[0.06, 0.08, 0.07, 0.10, 0.12, 0.11, 0.08, 0.07, 0.06, 0.05, 0.04, 0.03],
                lyrics_lines=sample_lyrics, lyrics_status="ok",
            )),
            ("media_bright_cover.png", "BRIGHT COVER", PLAYER, _make_sample(
                "music", bright_art, title="I'm a Believer", artist="The Monkees",
                album="The Best of the Monkees", source_app="Apple Music", pos=92.0, dur=168.0,
                bass=0.76, mid=0.68, treble=0.52, peak=0.74,
            )),
            ("media_audiobook.png", "AUDIOBOOK 1.5×", PLAYER, _make_sample(
                "audiobook", book_art, title="Project Hail Mary", artist="Andy Weir",
                subtitle="Chapter 14 · The Petrova Line", source_app="Audible",
                pos=4462.0, dur=31330.0, rate=1.5,
                bass=0.10, mid=0.78, treble=0.22, peak=0.64,
            )),
            ("media_video.png", "VIDEO 16:9", PLAYER, _make_sample(
                "video", video_art, title="Inside the Porsche Taycan Cluster",
                artist="Hardware Design Lab", source_app="YouTube", pos=512.0, dur=1094.0,
                bass=0.48, mid=0.66, treble=0.44, peak=0.60,
            )),
            ("media_lyrics.png", "LYRICS · SYNCED", LYRICS, _make_sample(
                "music", music_art, title="Midnight City", artist="M83",
                album="Hurry Up, We're Dreaming", source_app="Spotify", pos=48.0, dur=244.0,
                bass=0.80, mid=0.66, treble=0.54, peak=0.78,
                lyrics_lines=sample_lyrics, lyrics_status="ok",
            )),
            ("media_lyrics_empty.png", "LYRICS · NO LYRIC", LYRICS, _make_sample(
                "music", bright_art, title="Intro (Instrumental)", artist="The Monkees",
                album="The Best of the Monkees", source_app="Apple Music", pos=32.0, dur=148.0,
                lyrics_lines=[], lyrics_status="none",
            )),
            ("media_audio.png", "AUDIO · SPECTRUM", AUDIO, _make_sample(
                "music", music_art, title="Midnight City", artist="M83",
                source_app="Spotify", pos=48.0, dur=244.0,
                bass=0.88, mid=0.72, treble=0.54, peak=0.84,
            )),
            ("media_paused.png", "PAUSED · FLAT", PLAYER, _make_sample(
                "music", music_art, is_playing=False, title="Midnight City", artist="M83",
                album="Hurry Up, We're Dreaming", source_app="Spotify", pos=48.0, dur=244.0,
                bass=0.0, mid=0.0, treble=0.0, peak=0.0, spec=[0.0] * 12,
            )),
        ]

        page = NowPlayingPage()
        tiles: list[tuple[str, Image.Image]] = []
        for fname, label, sub, md in scenarios:
            page.on_enter()
            page.interaction.sub_view = sub
            page.interaction.scroll_offset = 0.0
            st = DashboardState(media=md)
            for k in range(24):
                img = page.render(1.0 + k * 0.05, 0.05, st)
            img.save(out_dir / fname)
            tiles.append((label, img))

        # 3x3 contact sheet
        cols, rows, pad = 3, 3, 12
        tw, th = SCREEN_W, SCREEN_H
        sheet = Image.new("RGB", (cols * tw + (cols + 1) * pad, rows * (th + 22) + (rows + 1) * pad), (6, 7, 10))
        sd = ImageDraw.Draw(sheet)
        lf = load_font(12, "din_semi")
        for idx, (lbl, im) in enumerate(tiles):
            r, c = divmod(idx, cols)
            x = pad + c * (tw + pad)
            y = pad + r * (th + 22 + pad)
            sd.text((x + 2, y), lbl, fill=(180, 186, 198), font=lf)
            sheet.paste(im, (x, y + 18))
            sd.rectangle((x - 1, y + 17, x + tw, y + 18 + th), outline=(38, 42, 50), width=1)
        sheet.save(out_dir / "media_contact_sheet.png")

        # 3-pip home carousel transition (Weather -> AI Usage)
        w_frame = self.home_pages[0].render(1.0, 0.05, DashboardState())
        ai_frame = self.home_pages[1].render(1.0, 0.05, DashboardState())
        comp3 = TransitionCompositor(SCREEN_W, SCREEN_H)
        comp3.start_transition(w_frame, direction=+1, accent_color=self.home_accents[1], duration=0.24, now_t=10.0)
        mid3 = comp3.composite(
            ai_frame, page_index=1, page_titles=self.home_titles, page_accents=self.home_accents, now_t=10.12
        )
        mid3.save(out_dir / "transition_home_3pip.png")

        # 4-pip auto-media transition (PC Stats -> auto-opening Now Playing)
        pc_frame = self.home_pages[2].render(1.0, 0.05, DashboardState())
        comp4 = TransitionCompositor(SCREEN_W, SCREEN_H)
        comp4.start_transition(pc_frame, direction=+1, accent_color=self.now_playing_accent, duration=0.24, now_t=10.0)
        titles4 = [*self.home_titles, self.now_playing_page.title]
        accents4 = [*self.home_accents, self.now_playing_accent]
        mid4 = comp4.composite(
            tiles[0][1], page_index=3, page_titles=titles4, page_accents=accents4, now_t=10.12
        )
        mid4.save(out_dir / "transition_auto_media_4pip.png")
        print(
            f"Saved {len(tiles)} media samples + media_contact_sheet.png + "
            "transition_home_3pip.png + transition_auto_media_4pip.png to "
            f"{out_dir}"
        )

    def render_samples(self, out_dir: Path) -> None:
        """Fetch real live data and render PNG snapshots of every page, sub-view, and transition."""
        out_dir.mkdir(parents=True, exist_ok=True)
        opened = self.driver.open()
        log.info("Driver opened for live sensor sample: %s", opened)

        self.weather_provider.fetch_once()
        self.ai_provider.fetch_once()
        self.pc_provider._adl.open()
        # Collect a nice mini history curve (~12 samples over ~2.4s)
        for _ in range(12):
            self.pc_provider.fetch_once()
            time.sleep(0.18)
        self.pc_provider._adl.close()
        self.driver.close()

        state = self._snapshot_state(self.target_fps)
        # Ensure clean multi-point display values even for brief sample run
        print(
            f"Live snapshot: {state.weather.city} {state.weather.temp_c:.1f}C ({state.weather.condition}) | "
            f"ChatGPT 5h={state.ai_usage.chatgpt_5h.remaining_pct:.0f}% 7d={state.ai_usage.chatgpt_weekly.remaining_pct:.0f}% | "
            f"Gemini 5h={state.ai_usage.gemini_5h.remaining_pct:.0f}% 7d={state.ai_usage.gemini_weekly.remaining_pct:.0f}% | "
            f"CPU={state.pc_stats.cpu_power_w:.0f}W/{state.pc_stats.cpu_temp_c:.0f}C "
            f"GPU={state.pc_stats.gpu_power_w:.0f}W/{state.pc_stats.gpu_hotspot_temp_c:.0f}C "
            f"LIQ={state.pc_stats.liquid_temp_c:.1f}C"
        )

        tiles: list[tuple[str, Image.Image]] = []
        base_frames: dict[str, Image.Image] = {}
        for p in self.pages:
            p.on_enter()
            for sub in range(p.sub_view_count):
                p.interaction.sub_view = sub
                p.interaction.scroll_offset = 0.0
                p.interaction.pulse_t = -10.0
                # Warm up damped lerps for accurate settled render
                img = None
                for step in range(25):
                    img = p.render(1.0 + step * 0.05, 0.05, state)
                fname = f"{p.page_id}_sub{sub}.png"
                img.save(out_dir / fname)
                tiles.append((f"{p.title}:{p.sub_view_names[sub]}", img))
                if sub == 0:
                    base_frames[p.page_id] = img

        # Render mid-transition frame (Weather -> AI Usage at 50% of 0.24s, HUD only, zero overlapping toast)
        comp = TransitionCompositor(SCREEN_W, SCREEN_H)
        comp.start_transition(
            base_frames["weather"],
            direction=+1,
            accent_color=self.page_accents[1],
            duration=0.24,
            now_t=10.0,
        )
        mid = comp.composite(
            base_frames["ai_usage"],
            page_index=1,
            page_titles=self.page_titles,
            page_accents=self.page_accents,
            now_t=10.12,
        )
        mid.save(out_dir / "transition_mid.png")
        tiles.append(("TRANSITION:MID", mid))

        # Render clean toast + bottom pips frame (no transition collision)
        comp_t = TransitionCompositor(SCREEN_W, SCREEN_H)
        comp_t.show_hud(duration=2.0, now_t=20.0)
        comp_t.show_toast("BRIGHT 80%", accent_color=(255, 107, 43), duration=1.4, now_t=20.0)
        toast_img = comp_t.composite(
            base_frames["pc_stats"],
            page_index=2,
            page_titles=self.page_titles,
            page_accents=self.page_accents,
            now_t=20.25,
        )
        toast_img.save(out_dir / "transition_toast.png")
        tiles.append(("HUD:TOAST", toast_img))

        # Build crisp 6 cols x 2 rows contact sheet for instant visual review
        cols = 6
        rows = 2
        pad = 12
        tw, th = SCREEN_W, SCREEN_H
        sheet = Image.new("RGB", (cols * tw + (cols + 1) * pad, rows * (th + 22) + (rows + 1) * pad), (6, 7, 10))
        sd = ImageDraw.Draw(sheet)
        lf = load_font(12, "din_semi")
        for idx, (label, img) in enumerate(tiles[: cols * rows]):
            r = idx // cols
            c = idx % cols
            x = pad + c * (tw + pad)
            y = pad + r * (th + 22 + pad)
            sd.text((x + 2, y), label, fill=(180, 186, 198), font=lf)
            sheet.paste(img, (x, y + 18))
            sd.rectangle((x - 1, y + 17, x + tw, y + 18 + th), outline=(38, 42, 50), width=1)
        sheet.save(out_dir / "contact_sheet.png")
        print(f"Saved {len(tiles)} sample frames + contact_sheet.png to {out_dir}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="ROG Ryujin III 240 Interactive Animated Dashboard")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    parser.add_argument("--preview", action="store_true", help="Show 2x desktop preview window")
    parser.add_argument("--no-device", action="store_true", help="Run without USB hardware")
    parser.add_argument("--fps", type=float, default=None, help="Target FPS override")
    parser.add_argument("--brightness", type=int, default=None, help="LCD brightness (10-100)")
    parser.add_argument("--orientation", type=int, default=None, help="Orientation 0..3 (0/90/180/270)")
    parser.add_argument("--city", type=str, default=None, help="Weather city override")
    parser.add_argument("--render-samples", type=Path, default=None, help="Render live PNG samples and exit")
    parser.add_argument("--render-media-samples", type=Path, default=None, help="Render Now Playing QA PNGs and exit")
    parser.add_argument("--spotify-login", action="store_true", help="Authorize Spotify Web API PKCE queue access and exit")
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")
    args = parser.parse_args(argv)

    log_handlers: list[logging.Handler] = []
    log_dir = PROJECT_ROOT / "cache"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        fh = RotatingFileHandler(
            log_dir / "ryujin_dashboard.log",
            maxBytes=1_048_576,
            backupCount=2,
            encoding="utf-8",
        )
        log_handlers.append(fh)
    except Exception:
        pass
    if sys.stderr is not None:
        log_handlers.append(logging.StreamHandler(sys.stderr))

    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=log_handlers or None,
        force=True,
    )

    cfg = load_config(args.config)
    if args.spotify_login:
        from ryujin_dash.providers.spotify_queue import DEFAULT_REDIRECT_URI, run_pkce_login

        sp_cfg = cfg.get("spotify", {})
        ok, msg = run_pkce_login(
            client_id=str(sp_cfg.get("client_id") or ""),
            redirect_uri=str(sp_cfg.get("redirect_uri") or DEFAULT_REDIRECT_URI),
        )
        print(msg, flush=True)
        return 0 if ok else 1

    is_live_run = not (
        args.render_media_samples is not None
        or args.render_samples is not None
        or args.no_device
    )
    mutex_handle: int | None = None
    if is_live_run:
        mutex_handle = _acquire_single_instance_mutex()
        if mutex_handle is None:
            log.info("Another Ryujin III Dashboard instance is already running; exiting.")
            return 0

    try:
        app = RyujinDashboardApp(
            cfg=cfg,
            no_device=args.no_device,
            preview=args.preview,
            fps_override=args.fps,
            brightness_override=args.brightness,
            orientation_override=args.orientation,
            city_override=args.city,
        )

        if args.render_media_samples is not None:
            app.render_media_samples(args.render_media_samples)
            return 0

        if args.render_samples is not None:
            app.render_samples(args.render_samples)
            return 0

        app.run()
        return 0
    finally:
        _release_mutex(mutex_handle)
