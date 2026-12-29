"""Standalone audio-reactive media player engine for ROG Ryujin III & external screens."""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import io
import json
import logging
import queue
import signal
import sys
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

from ryujin_dash.driver.displays import create_display_driver
from ryujin_dash.engine.transitions import TransitionCompositor
from ryujin_dash.gfx import SCREEN_H, SCREEN_W, load_font
from ryujin_dash.input.keyboard_listener import GlobalKeyboardListener, map_tkinter_keysym
from ryujin_dash.input.tray_icon import TrayIcon
from ryujin_dash.models import DashboardState, MediaData
from ryujin_dash.pages.now_playing_page import AUDIO, LYRICS, PLAYER, NowPlayingPage
from ryujin_dash.providers.media import MediaProvider, extract_cover_palette
from ryujin_dash.setup_wizard import print_detected_displays, run_setup_wizard

log = logging.getLogger("ryujin_dash")

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.json"
VIEW_TITLES = ["PLAYER", "LYRICS", "AUDIO"]
VIEW_ACCENTS = [(232, 108, 146), (125, 211, 252), (52, 179, 138)]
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
    name: str = r"Local\RyujinAudioPlayerSingleInstance",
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
        root.title("Ryujin Audio Player — Preview (Space Play/Pause · [ ] Bright · R Rotate · Q Quit)")
        root.configure(bg="#05070e")
        root.resizable(False, False)
        w, h = SCREEN_W * self.scale, SCREEN_H * self.scale
        label = tk.Label(root, bg="#05070e", bd=0, highlightthickness=0)
        label.pack(padx=6, pady=6)
        hint = tk.Label(
            root,
            text="Keys: Space Play/Pause  •  ,/. Track  •  [ ] Bright  •  R Rotate  •  Q Quit",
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
            self.event_queue.put_nowait("quit")
            root.destroy()

        root.bind("<KeyPress>", _on_key)
        root.bind("<MouseWheel>", lambda e: self.event_queue.put_nowait("sub_up" if e.delta > 0 else "sub_down"))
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


class RyujinAudioPlayerApp:
    """Orchestrates external display backend, SMTC/WASAPI audio provider, player views, and hotkeys."""

    def __init__(
        self,
        cfg: dict,
        no_device: bool = False,
        preview: bool = False,
        display_override: str | None = None,
        monitor_override: int | None = None,
        serial_port_override: str | None = None,
        web_port_override: int | None = None,
        fps_override: float | None = None,
        brightness_override: int | None = None,
        orientation_override: int | None = None,
        enable_tray: bool | None = None,
    ) -> None:
        self.cfg = cfg
        d_cfg = dict(cfg.get("display") or {})
        legacy = cfg.get("device") or {}
        for k, v in legacy.items():
            d_cfg.setdefault(k, v)
        m_cfg = cfg.get("media", {})
        hk_cfg = cfg.get("hotkeys", {})
        burn_cfg = cfg.get("burn_in_protection", {})

        self.burn_in_enabled = bool(burn_cfg.get("enabled", True))
        self._burn_interval = max(0.001, float(burn_cfg.get("interval_seconds", 45.0)))
        radius = max(0, min(SCREEN_H - 1, int(burn_cfg.get("max_shift_px", 1))))
        self._burn_orbit = _burn_in_orbit(radius)
        self._burn_start: float | None = None

        self.target_fps = max(5.0, float(fps_override or d_cfg.get("target_fps", 20)))
        self.brightness = max(0, min(100, int(
            brightness_override if brightness_override is not None else d_cfg.get("brightness", 100)
        )))
        self.orientation = int(
            orientation_override if orientation_override is not None else d_cfg.get("orientation", 0)
        ) & 3

        self.event_queue: queue.Queue[str] = queue.Queue()
        self.driver = create_display_driver(
            cfg,
            display_override=display_override,
            monitor_override=monitor_override,
            serial_port_override=serial_port_override,
            web_port_override=web_port_override,
            brightness_override=self.brightness,
            orientation_override=self.orientation,
            no_device=no_device,
            event_queue=self.event_queue,
        )

        self.media_provider = MediaProvider(media_cfg=m_cfg, events=self.event_queue)
        self.now_playing_page = NowPlayingPage()
        self.player_only = bool(m_cfg.get("player_only", False))
        if self.player_only:
            self.now_playing_page.sub_view_count = 1
            self.now_playing_page.sub_view_names = ["PLAYER"]
        self.now_playing_page.smooth_seek = bool(m_cfg.get("smooth_seek", True))
        self.accent_color = VIEW_ACCENTS[0]

        self.compositor = TransitionCompositor(SCREEN_W, SCREEN_H)
        if self.player_only:
            hk_cfg = dict(hk_cfg)
            for key in ("next_page", "prev_page", "sub_up", "sub_down", "page_1", "page_2", "page_3", "page_4"):
                hk_cfg[key] = ""
        self.keyboard = GlobalKeyboardListener(self.event_queue, hk_cfg)
        if enable_tray is None:
            enable_tray = not no_device
        self.tray = TrayIcon(self.event_queue, self._tray_status) if enable_tray else None
        self.preview = _PreviewWindow(self.event_queue, scale=2) if preview else None

        self._running = False
        self._state = DashboardState(brightness=self.brightness, orientation=self.orientation)

    def _tray_status(self) -> dict:
        return {
            "player_only": self.player_only,
            "sub_view": self.now_playing_page.interaction.sub_view % self.now_playing_page.sub_view_count,
            "is_shuffle": self._state.media.is_shuffle,
            "shuffle_enabled": self._state.media.shuffle_enabled,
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
        if dx > 0:
            shifted.paste(img.crop((0, 0, 1, h)).resize((dx, h), Image.Resampling.NEAREST), (0, dy))
        elif dx < 0:
            shifted.paste(img.crop((w - 1, 0, w, h)).resize((-dx, h), Image.Resampling.NEAREST), (w + dx, dy))
        if dy > 0:
            shifted.paste(shifted.crop((0, dy, w, dy + 1)).resize((w, dy), Image.Resampling.NEAREST), (0, 0))
        elif dy < 0:
            shifted.paste(shifted.crop((0, h + dy - 1, w, h + dy)).resize((w, -dy), Image.Resampling.NEAREST), (0, h + dy))
        return shifted

    def _set_view(self, new_view: int, now_t: float) -> None:
        if self.player_only:
            return
        new_view %= self.now_playing_page.sub_view_count
        self.now_playing_page.interaction.sub_view = new_view
        self.compositor.show_toast(
            VIEW_TITLES[new_view], accent_color=VIEW_ACCENTS[new_view], duration=0.8, now_t=now_t
        )
        log.info("Switched view: %s", VIEW_TITLES[new_view])

    def _handle_action(self, action: str, now_t: float) -> None:
        cur = self.now_playing_page.interaction.sub_view % self.now_playing_page.sub_view_count
        if action.startswith("spotify_press_"):
            self.now_playing_page.trigger_button_feedback(action.removeprefix("spotify_press_"))
        elif action in ("next_page", "sub_down"):
            self._set_view(cur + 1, now_t)
        elif action in ("prev_page", "sub_up"):
            self._set_view(cur - 1, now_t)
        elif action == "goto_0":
            self._set_view(PLAYER, now_t)
        elif action == "goto_1":
            self._set_view(LYRICS, now_t)
        elif action == "goto_2":
            self._set_view(AUDIO, now_t)
        elif action in MEDIA_KEY_FEEDBACK:
            log.info("Action: %s", action)
            self.now_playing_page.trigger_button_feedback(MEDIA_KEY_FEEDBACK[action])
        elif action == "media_prev":
            log.info("Action: %s", action)
            self.now_playing_page.trigger_button_feedback("previous")
            self.media_provider.skip_prev()
            self.compositor.show_toast("PREV", accent_color=self.accent_color, duration=0.9, now_t=now_t)
        elif action == "media_next":
            log.info("Action: %s", action)
            self.now_playing_page.trigger_button_feedback("next")
            self.media_provider.skip_next()
            self.compositor.show_toast("NEXT", accent_color=self.accent_color, duration=0.9, now_t=now_t)
        elif action in ("media_play_pause", "action"):
            log.info("Action: %s", action)
            self.now_playing_page.trigger_button_feedback("play_pause")
            self.media_provider.toggle_play_pause()
            self.compositor.show_toast("PLAY / PAUSE", accent_color=self.accent_color, duration=0.9, now_t=now_t)
        elif action == "media_toggle_shuffle":
            log.info("Action: %s", action)
            if self._state.media.shuffle_enabled:
                self.now_playing_page.trigger_button_feedback("shuffle")
                self.media_provider.toggle_shuffle()
                self.compositor.show_toast("SHUFFLE", accent_color=self.accent_color, duration=0.9, now_t=now_t)
            else:
                self.compositor.show_toast("NO SHUFFLE", accent_color=(148, 163, 184), duration=0.9, now_t=now_t)
        elif action == "toggle_smooth_seek":
            self.now_playing_page.smooth_seek = enabled = not self.now_playing_page.smooth_seek
            self.compositor.show_toast(
                f"SMOOTH SEEK {'ON' if enabled else 'OFF'}",
                accent_color=self.accent_color, duration=1.0, now_t=now_t,
            )
        elif action == "toggle_burn_in":
            self.burn_in_enabled = enabled = not self.burn_in_enabled
            self._burn_start = None
            self.compositor.show_toast(
                f"PIXEL SHIFT {'ON' if enabled else 'OFF'}",
                accent_color=self.accent_color, duration=1.0, now_t=now_t,
            )
        elif action == "brightness_up":
            self.brightness = min(100, self.brightness + 10)
            self.driver.set_brightness(self.brightness)
            self.compositor.show_toast(f"BRIGHT {self.brightness}%", accent_color=(251, 191, 36), duration=1.2, now_t=now_t)
        elif action == "brightness_down":
            self.brightness = max(10, self.brightness - 10)
            self.driver.set_brightness(self.brightness)
            self.compositor.show_toast(f"BRIGHT {self.brightness}%", accent_color=(251, 191, 36), duration=1.2, now_t=now_t)
        elif action == "rotate":
            self.orientation = (self.orientation + 1) & 3
            self.driver.set_orientation(self.orientation)
            self.compositor.show_toast(f"ROTATE {self.orientation * 90}°", accent_color=(56, 189, 248), duration=1.2, now_t=now_t)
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
            log.warning("Display not ready (%s); will keep retrying in background.", self.driver.last_error)

        self.media_provider.start()
        self.keyboard.start()
        if self.preview:
            self.preview.start()

        self.now_playing_page.on_enter()
        start_t = time.monotonic()
        prev_t = start_t
        self.compositor.show_toast("PLAYER READY", accent_color=self.accent_color, duration=1.6, now_t=start_t)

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

                self._state.media = self.media_provider.get()
                self._state.brightness = self.brightness
                self._state.orientation = self.orientation
                self._state.fps_actual = fps_smooth

                try:
                    page_img = self.now_playing_page.render(now_t - start_t, dt, self._state)
                except Exception as exc:
                    log.exception("Player render error: %s", exc)
                    page_img = Image.new("RGB", (SCREEN_W, SCREEN_H), (12, 12, 22))
                    ImageDraw.Draw(page_img).text((12, 108), f"Render error: {exc}", fill=(255, 80, 90))

                cur_view = self.now_playing_page.interaction.sub_view % self.now_playing_page.sub_view_count
                out_img = self.compositor.composite(
                    page_img,
                    page_index=cur_view,
                    page_titles=VIEW_TITLES,
                    page_accents=VIEW_ACCENTS,
                    now_t=now_t,
                )
                out_img = self._apply_burn_in_shift(out_img, now_t)
                self.driver.send_frame(out_img)
                if self.preview:
                    self.preview.push(out_img)

                if now_t - last_log_t >= 10.0:
                    last_log_t = now_t
                    info = getattr(self.driver, "display_info", self.driver.__class__.__name__)
                    track = self._state.media.title if self._state.media.active else "idle"
                    log.info(
                        "Display=%s | View=%s | FPS=%.1f | Sent=%d Err=%d | Track=%s",
                        info, VIEW_TITLES[cur_view], fps_smooth,
                        self.driver.frames_sent, self.driver.frame_errors, track,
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
            self.driver.close()
            log.info("Audio player stopped cleanly.")

    def render_media_samples(self, out_dir: Path) -> None:
        """Render visual QA samples for all three NowPlayingPage views."""
        out_dir.mkdir(parents=True, exist_ok=True)

        def _make_art(w: int, h: int, c1, c2, c3) -> bytes:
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
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            return buf.getvalue()

        art = _make_art(240, 240, (28, 18, 58), (222, 62, 134), (255, 198, 92))
        pal, aspect = extract_cover_palette(art)
        sample_lyrics = [
            (37.66, "Waiting in a car"),
            (42.39, "Waiting for a ride in the dark"),
            (46.82, "The night city grows"),
            (51.36, "Look at the horizon glow"),
        ]
        md = MediaData(
            active=True, is_playing=True, playback_status="Playing", media_kind="music",
            title="Midnight City", artist="M83", source_app="Spotify",
            position_s=48.0, duration_s=244.0,
            art_hash=hashlib.md5(art).hexdigest()[:12], art_bytes=art, art_aspect=aspect,
            palette=pal, audio_device="This PC", volume_pct=68,
            audio_peak=0.88, audio_bass=0.92, audio_mid=0.74, audio_treble=0.62,
            spectrum=[0.92, 0.96, 0.84, 0.72, 0.68, 0.78, 0.60, 0.56, 0.64, 0.52, 0.40, 0.32],
            lyrics_lines=sample_lyrics, lyrics_status="ok", status="ok",
        )
        page = NowPlayingPage()
        for name, sub in (("player.png", PLAYER), ("lyrics.png", LYRICS), ("audio.png", AUDIO)):
            page.on_enter()
            page.interaction.sub_view = sub
            st = DashboardState(media=md)
            for k in range(24):
                img = page.render(1.0 + k * 0.05, 0.05, st)
            img.save(out_dir / name)
        print(f"Saved player.png, lyrics.png, audio.png to {out_dir}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Audio-Reactive Media Player for ROG Ryujin III & External Screens")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    parser.add_argument("--setup", action="store_true", help="Run interactive external screen setup wizard")
    parser.add_argument("--list-displays", action="store_true", help="Detect and list available external screens")
    parser.add_argument("--display", type=str, default=None, choices=["ryujin_iii", "monitor", "turing", "web", "window"], help="Display backend override")
    parser.add_argument("--monitor", type=int, default=None, help="Monitor index (1-based) for --display monitor")
    parser.add_argument("--serial-port", type=str, default=None, help="COM port for --display turing (e.g. COM4)")
    parser.add_argument("--web-port", type=int, default=None, help="HTTP port for --display web (default 8766)")
    parser.add_argument("--preview", action="store_true", help="Show extra 2x desktop preview window")
    parser.add_argument("--no-device", action="store_true", help="Run without hardware output")
    parser.add_argument("--fps", type=float, default=None, help="Target FPS override")
    parser.add_argument("--brightness", type=int, default=None, help="LCD brightness (10-100)")
    parser.add_argument("--orientation", type=int, default=None, help="Orientation 0..3 (0/90/180/270)")
    parser.add_argument("--render-media-samples", type=Path, default=None, help="Render Player/Lyrics/Audio PNGs and exit")
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")
    args = parser.parse_args(argv)

    if args.list_displays:
        print_detected_displays()
        return 0

    if args.setup:
        return run_setup_wizard(args.config)

    log_handlers: list[logging.Handler] = []
    log_dir = PROJECT_ROOT / "cache"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        fh = RotatingFileHandler(
            log_dir / "ryujin_audio_player.log",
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
    is_live_run = not (args.render_media_samples is not None or args.no_device)
    mutex_handle: int | None = None
    if is_live_run:
        mutex_handle = _acquire_single_instance_mutex()
        if mutex_handle is None:
            log.info("Another Ryujin Audio Player instance is already running; exiting.")
            return 0

    try:
        app = RyujinAudioPlayerApp(
            cfg=cfg,
            no_device=args.no_device,
            preview=args.preview,
            display_override=args.display,
            monitor_override=args.monitor,
            serial_port_override=args.serial_port,
            web_port_override=args.web_port,
            fps_override=args.fps,
            brightness_override=args.brightness,
            orientation_override=args.orientation,
        )
        if args.render_media_samples is not None:
            app.render_media_samples(args.render_media_samples)
            return 0
        app.run()
        return 0
    finally:
        _release_mutex(mutex_handle)
