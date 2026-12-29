"""Unified multi-display backends & hardware auto-detection for external screens."""

from __future__ import annotations

import ctypes
import io
import logging
import queue
import socket
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Protocol

import numpy as np
from PIL import Image, ImageEnhance, ImageOps

from ryujin_dash.driver.ryujin_usb import MockRyujinDriver, RyujinUsbDriver
from ryujin_dash.input.keyboard_listener import map_tkinter_keysym

log = logging.getLogger("ryujin_dash.displays")

RYUJIN_VARIANTS: dict[int, str] = {
    0x1AA2: "ROG Ryujin III 240/360",
    0x1ADA: "ROG Ryujin III White",
    0x1ADE: "ROG Ryujin III EVA-02",
}


class DisplayDriver(Protocol):
    frames_sent: int
    frame_errors: int
    last_error: str
    display_info: str

    def open(self) -> bool: ...
    def wake_and_init(self, brightness: int = 100, orientation: int = 0) -> None: ...
    def send_frame(self, img: Image.Image) -> bool: ...
    def set_brightness(self, brightness: int) -> None: ...
    def set_orientation(self, orientation: int) -> None: ...
    def close(self) -> None: ...


@dataclass
class MonitorInfo:
    index: int  # 1-based for user friendliness
    name: str
    x: int
    y: int
    width: int
    height: int
    is_primary: bool


def _transform_image(
    img: Image.Image,
    target_size: tuple[int, int] | None,
    brightness: int,
    orientation: int,
    fit_mode: str = "contain",
) -> Image.Image:
    out = img.convert("RGB")
    rot = int(orientation) & 3
    if rot:
        out = out.rotate(-90 * rot, expand=True)
    if target_size is not None and out.size != target_size:
        tw, th = target_size
        if fit_mode == "cover":
            out = ImageOps.fit(out, (tw, th), Image.Resampling.LANCZOS, centering=(0.5, 0.5))
        else:
            out = ImageOps.pad(out, (tw, th), Image.Resampling.LANCZOS, color=(0, 0, 0))
    bri = max(0, min(100, int(brightness)))
    if bri < 100:
        out = ImageEnhance.Brightness(out).enhance(max(0.05, bri / 100.0))
    return out


def encode_rgb565_le(img: Image.Image) -> bytes:
    """Convert an RGB PIL Image into little-endian RGB565 bytes (Turing/XuanFang)."""
    arr = np.asarray(img.convert("RGB"), dtype=np.uint16)
    r = (arr[:, :, 0] >> 3) << 11
    g = (arr[:, :, 1] >> 2) << 5
    b = arr[:, :, 2] >> 3
    rgb565 = (r | g | b).astype("<u2")
    return rgb565.tobytes()


def enumerate_monitors() -> list[MonitorInfo]:
    """Enumerate live Windows monitors using pure Win32 user32 ctypes."""
    monitors: list[MonitorInfo] = []
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)

        class _RECT(ctypes.Structure):
            _fields_ = [("left", wintypes.LONG), ("top", wintypes.LONG), ("right", wintypes.LONG), ("bottom", wintypes.LONG)]

        class _MONITORINFOEXW(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("rcMonitor", _RECT),
                ("rcWork", _RECT),
                ("dwFlags", wintypes.DWORD),
                ("szDevice", wintypes.WCHAR * 32),
            ]

        MON_CB = ctypes.WINFUNCTYPE(wintypes.BOOL, ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(_RECT), ctypes.c_ssize_t)
        user32.EnumDisplayMonitors.argtypes = [ctypes.c_void_p, ctypes.c_void_p, MON_CB, ctypes.c_ssize_t]
        user32.EnumDisplayMonitors.restype = wintypes.BOOL
        user32.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_MONITORINFOEXW)]
        user32.GetMonitorInfoW.restype = wintypes.BOOL

        raw: list[tuple[bool, int, int, int, int, str]] = []

        def _cb(hmon, hdc, lprc, dwdata):
            info = _MONITORINFOEXW()
            info.cbSize = ctypes.sizeof(info)
            if user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
                r = info.rcMonitor
                raw.append((
                    bool(info.dwFlags & 1),
                    int(r.left), int(r.top),
                    int(r.right - r.left), int(r.bottom - r.top),
                    str(info.szDevice),
                ))
            return True

        cb_fn = MON_CB(_cb)
        user32.EnumDisplayMonitors(None, None, cb_fn, 0)
        raw.sort(key=lambda t: (not t[0], t[1], t[2]))
        for idx, (is_pri, x, y, w, h, name) in enumerate(raw, start=1):
            monitors.append(MonitorInfo(index=idx, name=name, x=x, y=y, width=w, height=h, is_primary=is_pri))
    except Exception as exc:
        log.debug("Monitor enumeration failed: %s", exc)
    return monitors


def detect_serial_ports() -> list[tuple[str, str]]:
    """Return list of (port_name, description), checking pyserial first then Windows registry."""
    try:
        from serial.tools import list_ports  # type: ignore

        found = [(p.device, p.description or "Serial Device") for p in list_ports.comports()]
        if found:
            return sorted(found, key=lambda x: x[0])
    except Exception:
        pass
    ports: list[tuple[str, str]] = []
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DEVICEMAP\SERIALCOMM") as key:
            idx = 0
            while True:
                try:
                    name, val, _ = winreg.EnumValue(key, idx)
                    ports.append((str(val), str(name).split("\\")[-1]))
                    idx += 1
                except OSError:
                    break
    except Exception:
        pass
    return sorted(ports, key=lambda x: x[0])


def detect_ryujin_devices(vid: int = 0x0B05) -> list[tuple[int, str]]:
    """Probe USB device paths for known ROG Ryujin III PIDs without claiming hardware."""
    found: list[tuple[int, str]] = []
    for pid, label in RYUJIN_VARIANTS.items():
        try:
            drv = RyujinUsbDriver(vid=vid, pid=pid)
            if drv.open():
                found.append((pid, label))
                drv.close()
        except Exception:
            continue
    return found


def get_local_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            return sock.getsockname()[0]
    except Exception:
        return "127.0.0.1"


class _TkBaseDisplayDriver:
    """Shared tkinter display loop for fullscreen secondary monitors & floating windows."""

    def __init__(
        self,
        brightness: int = 100,
        orientation: int = 0,
        event_queue: queue.Queue[str] | None = None,
    ) -> None:
        self.brightness = max(0, min(100, int(brightness)))
        self.orientation = int(orientation) & 3
        self.event_queue = event_queue
        self.frames_sent = 0
        self.frame_errors = 0
        self.last_error = ""
        self.display_info = "Display"
        self._lock = threading.Lock()
        self._latest: Image.Image | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def open(self) -> bool:
        self._stop.clear()
        if not self._thread or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._run_tk, name=self.__class__.__name__, daemon=True)
            self._thread.start()
        return True

    def wake_and_init(self, brightness: int = 100, orientation: int = 0) -> None:
        self.set_brightness(brightness)
        self.set_orientation(orientation)

    def send_frame(self, img: Image.Image) -> bool:
        with self._lock:
            self._latest = img
        self.frames_sent += 1
        return True

    def set_brightness(self, brightness: int) -> None:
        self.brightness = max(0, min(100, int(brightness)))

    def set_orientation(self, orientation: int) -> None:
        self.orientation = int(orientation) & 3

    def close(self) -> None:
        self._stop.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=2.0)

    def _run_tk(self) -> None:
        raise NotImplementedError


class MonitorDisplayDriver(_TkBaseDisplayDriver):
    """Borderless fullscreen player pinned to any HDMI / USB-C secondary monitor."""

    def __init__(
        self,
        monitor_index: int = 2,
        fit_mode: str = "contain",
        brightness: int = 100,
        orientation: int = 0,
        event_queue: queue.Queue[str] | None = None,
    ) -> None:
        super().__init__(brightness=brightness, orientation=orientation, event_queue=event_queue)
        self.monitor_index = max(1, int(monitor_index))
        self.fit_mode = fit_mode if fit_mode in ("contain", "cover") else "contain"
        self.display_info = f"monitor#{self.monitor_index}"

    def _pick_monitor(self) -> MonitorInfo:
        mons = enumerate_monitors()
        if not mons:
            return MonitorInfo(index=1, name="Default", x=0, y=0, width=800, height=600, is_primary=True)
        for m in mons:
            if m.index == self.monitor_index:
                return m
        for m in mons:
            if not m.is_primary:
                return m
        return mons[0]

    def _run_tk(self) -> None:
        try:
            import tkinter as tk
            from PIL import ImageTk
        except Exception as exc:
            self.last_error = f"Tkinter unavailable: {exc}"
            self.frame_errors += 1
            log.warning(self.last_error)
            return

        mon = self._pick_monitor()
        self.display_info = f"Monitor {mon.index} ({mon.width}x{mon.height})"
        log.info("Monitor display pinned to %s at (%d, %d)", self.display_info, mon.x, mon.y)

        root = tk.Tk()
        root.title("Ryujin Audio Player")
        root.configure(bg="#000000")
        root.overrideredirect(True)
        root.geometry(f"{mon.width}x{mon.height}+{mon.x}+{mon.y}")
        try:
            root.attributes("-topmost", False)
            root.config(cursor="none")
        except Exception:
            pass

        label = tk.Label(root, bg="#000000", bd=0, highlightthickness=0)
        label.pack(fill="both", expand=True)
        photo_ref = {"img": None}

        def _on_key(ev):
            act = map_tkinter_keysym(ev.keysym)
            if act and self.event_queue is not None:
                self.event_queue.put_nowait(act)

        def _on_close():
            self._stop.set()
            if self.event_queue is not None:
                self.event_queue.put_nowait("quit")
            root.destroy()

        root.bind("<KeyPress>", _on_key)
        if self.event_queue is not None:
            root.bind("<MouseWheel>", lambda e: self.event_queue.put_nowait("sub_up" if e.delta > 0 else "sub_down"))
        root.protocol("WM_DELETE_WINDOW", _on_close)

        def _tick():
            if self._stop.is_set():
                try:
                    root.destroy()
                except Exception:
                    pass
                return
            with self._lock:
                frame = self._latest
            if frame is not None:
                try:
                    out = _transform_image(
                        frame, (mon.width, mon.height), self.brightness, self.orientation, self.fit_mode
                    )
                    tk_img = ImageTk.PhotoImage(out)
                    photo_ref["img"] = tk_img
                    label.configure(image=tk_img)
                except Exception as exc:
                    self.frame_errors += 1
                    self.last_error = str(exc)
            root.after(33, _tick)

        _tick()
        root.mainloop()


class DesktopWindowDriver(_TkBaseDisplayDriver):
    """Draggable floating mini-player window on the desktop."""

    def __init__(
        self,
        window_scale: int = 2,
        always_on_top: bool = True,
        brightness: int = 100,
        orientation: int = 0,
        event_queue: queue.Queue[str] | None = None,
    ) -> None:
        super().__init__(brightness=brightness, orientation=orientation, event_queue=event_queue)
        self.window_scale = max(1, min(4, int(window_scale)))
        self.always_on_top = bool(always_on_top)
        self.display_info = f"Window {320 * self.window_scale}x{240 * self.window_scale}"

    def _run_tk(self) -> None:
        try:
            import tkinter as tk
            from PIL import ImageTk
        except Exception as exc:
            self.last_error = f"Tkinter unavailable: {exc}"
            self.frame_errors += 1
            log.warning(self.last_error)
            return

        w, h = 320 * self.window_scale, 240 * self.window_scale
        root = tk.Tk()
        root.title("Ryujin Audio Player (←/→ View · Space Play/Pause · [ ] Bright · R Rotate · Q Quit)")
        root.configure(bg="#06070a")
        root.resizable(False, False)
        try:
            root.attributes("-topmost", self.always_on_top)
        except Exception:
            pass
        label = tk.Label(root, bg="#06070a", bd=0, highlightthickness=0)
        label.pack()
        photo_ref = {"img": None}

        def _on_key(ev):
            act = map_tkinter_keysym(ev.keysym)
            if act and self.event_queue is not None:
                self.event_queue.put_nowait(act)

        def _on_close():
            self._stop.set()
            if self.event_queue is not None:
                self.event_queue.put_nowait("quit")
            root.destroy()

        root.bind("<KeyPress>", _on_key)
        if self.event_queue is not None:
            root.bind("<MouseWheel>", lambda e: self.event_queue.put_nowait("sub_up" if e.delta > 0 else "sub_down"))
        root.protocol("WM_DELETE_WINDOW", _on_close)

        def _tick():
            if self._stop.is_set():
                try:
                    root.destroy()
                except Exception:
                    pass
                return
            with self._lock:
                frame = self._latest
            if frame is not None:
                try:
                    out = _transform_image(frame, (w, h), self.brightness, self.orientation, "cover")
                    tk_img = ImageTk.PhotoImage(out)
                    photo_ref["img"] = tk_img
                    label.configure(image=tk_img)
                except Exception as exc:
                    self.frame_errors += 1
                    self.last_error = str(exc)
            root.after(33, _tick)

        _tick()
        root.mainloop()


class TuringSerialDriver:
    """Driver for Turing Smart Screen / TURZX / XuanFang 3.5" (480x320) USB-C Serial LCDs."""

    WIDTH = 480
    HEIGHT = 320

    def __init__(
        self,
        serial_port: str = "",
        turing_rev: str = "A",
        fit_mode: str = "contain",
        brightness: int = 100,
        orientation: int = 0,
    ) -> None:
        self.serial_port = str(serial_port or "").strip()
        self.turing_rev = "B" if str(turing_rev).upper() == "B" else "A"
        self.fit_mode = fit_mode if fit_mode in ("contain", "cover") else "contain"
        self.brightness = max(0, min(100, int(brightness)))
        self.orientation = int(orientation) & 3
        self.frames_sent = 0
        self.frame_errors = 0
        self.last_error = ""
        self.display_info = f"Turing Rev {self.turing_rev} ({self.serial_port or 'auto'})"
        self._ser = None
        self._last_retry = 0.0

    @staticmethod
    def _cmd_rev_a(cmd: int, x: int = 0, y: int = 0, ex: int = 0, ey: int = 0) -> bytes:
        buf = bytearray(6)
        buf[0] = x >> 2
        buf[1] = ((x & 3) << 6) | (y >> 4)
        buf[2] = ((y & 15) << 4) | (ex >> 6)
        buf[3] = ((ex & 63) << 2) | (ey >> 8)
        buf[4] = ey & 255
        buf[5] = cmd
        return bytes(buf)

    @staticmethod
    def _cmd_rev_b(cmd: int, x: int = 0, y: int = 0, ex: int = 0, ey: int = 0) -> bytes:
        buf = bytearray(10)
        buf[0] = cmd
        buf[1] = (x >> 8) & 0xFF
        buf[2] = x & 0xFF
        buf[3] = (y >> 8) & 0xFF
        buf[4] = y & 0xFF
        buf[5] = (ex >> 8) & 0xFF
        buf[6] = ex & 0xFF
        buf[7] = (ey >> 8) & 0xFF
        buf[8] = ey & 0xFF
        buf[9] = cmd
        return bytes(buf)

    def encode_frame(self, img: Image.Image) -> bytes:
        """Resize/dim/rotate frame to 480x320 and encode little-endian RGB565 bytes."""
        prepared = _transform_image(img, (self.WIDTH, self.HEIGHT), self.brightness, self.orientation, self.fit_mode)
        return encode_rgb565_le(prepared)

    def open(self) -> bool:
        try:
            import serial  # type: ignore
        except ImportError:
            self.last_error = "pyserial not installed (run: py -3 -m pip install pyserial)"
            log.warning(self.last_error)
            return False

        port = self.serial_port
        if not port:
            ports = detect_serial_ports()
            if not ports:
                self.last_error = "No serial COM ports detected for Turing/TURZX screen"
                return False
            port = ports[0][0]
        try:
            self._ser = serial.Serial(port, baudrate=115200, timeout=1.0, write_timeout=2.0)
            self.display_info = f"Turing Rev {self.turing_rev} ({port})"
            log.info("Connected %s", self.display_info)
            self.last_error = ""
            return True
        except Exception as exc:
            self.last_error = f"Serial open {port} failed: {exc}"
            self._ser = None
            return False

    def wake_and_init(self, brightness: int = 100, orientation: int = 0) -> None:
        self.brightness = max(0, min(100, int(brightness)))
        self.orientation = int(orientation) & 3
        if self._ser is None:
            return
        try:
            if self.turing_rev == "A":
                self._ser.write(self._cmd_rev_a(0x6E))  # SCREEN_ON
                self._ser.write(self._cmd_rev_a(0xC6, 2, self.WIDTH, self.HEIGHT, 0))  # LANDSCAPE
            else:
                self._ser.write(self._cmd_rev_b(0xC1, 0, 0, 0, 0))
            self.set_brightness(self.brightness)
        except Exception as exc:
            self.last_error = str(exc)

    def set_brightness(self, brightness: int) -> None:
        self.brightness = max(0, min(100, int(brightness)))
        if self._ser is None:
            return
        try:
            if self.turing_rev == "A":
                # Rev A level: 0 = brightest, 255 = off
                level = round(255 * (1.0 - self.brightness / 100.0))
                self._ser.write(self._cmd_rev_a(0x6C, level))
        except Exception:
            pass

    def set_orientation(self, orientation: int) -> None:
        self.orientation = int(orientation) & 3

    def send_frame(self, img: Image.Image) -> bool:
        if self._ser is None:
            now = time.monotonic()
            if now - self._last_retry >= 3.0:
                self._last_retry = now
                if self.open():
                    self.wake_and_init(self.brightness, self.orientation)
            return False
        try:
            payload = self.encode_frame(img)
            if self.turing_rev == "A":
                self._ser.write(self._cmd_rev_a(0xC5, 0, 0, self.WIDTH - 1, self.HEIGHT - 1))
            else:
                self._ser.write(self._cmd_rev_b(0xC3, 0, 0, self.WIDTH - 1, self.HEIGHT - 1))
            self._ser.write(payload)
            self.frames_sent += 1
            return True
        except Exception as exc:
            self.frame_errors += 1
            self.last_error = str(exc)
            self.close()
            return False

    def close(self) -> None:
        if self._ser is not None:
            try:
                self._ser.close()
            except Exception:
                pass
            self._ser = None


_WEB_VIEWER_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>Ryujin Audio Player</title>
<style>
  html, body { margin: 0; height: 100%; background: #000; overflow: hidden; cursor: none; }
  body.show-cursor { cursor: default; }
  .stage { width: 100vw; height: 100vh; display: flex; align-items: center; justify-content: center; }
  img { width: 100%; height: 100%; object-fit: contain; display: block; user-select: none; }
</style>
</head>
<body>
  <div class="stage"><img src="/stream.mjpg" alt="Ryujin Audio Player"></div>
  <script>
    let t = null;
    document.addEventListener("mousemove", () => {
      document.body.classList.add("show-cursor");
      clearTimeout(t);
      t = setTimeout(() => document.body.classList.remove("show-cursor"), 1800);
    });
    document.addEventListener("click", () => {
      if (!document.fullscreenElement) document.documentElement.requestFullscreen?.().catch(() => {});
      else document.exitFullscreen?.().catch(() => {});
    });
  </script>
</body>
</html>
"""


class WebStreamDriver:
    """Zero-dependency HTTP MJPEG live stream server (phone, tablet, OBS, Car Thing, NZXT CAM Web)."""

    def __init__(
        self,
        host: str = "0.0.0.0",
        port: int = 8766,
        brightness: int = 100,
        orientation: int = 0,
    ) -> None:
        self.host = str(host or "0.0.0.0")
        self.port = int(port)
        self.brightness = max(0, min(100, int(brightness)))
        self.orientation = int(orientation) & 3
        self.frames_sent = 0
        self.frame_errors = 0
        self.last_error = ""
        self.display_info = f"http://{get_local_ip()}:{self.port}"
        self._cond = threading.Condition()
        self._jpeg = b""
        self._seq = 0
        self._running = False
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def open(self) -> bool:
        driver = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                if self.path in ("/", "/index.html"):
                    body = _WEB_VIEWER_HTML.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path.startswith("/frame.jpg"):
                    with driver._cond:
                        data = driver._jpeg
                    if not data:
                        self.send_response(503)
                        self.end_headers()
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                elif self.path.startswith("/stream.mjpg"):
                    self.send_response(200)
                    self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    last_seq = -1
                    try:
                        while driver._running:
                            with driver._cond:
                                driver._cond.wait_for(lambda: (not driver._running) or driver._seq != last_seq, timeout=1.0)
                                if not driver._running:
                                    break
                                if driver._seq == last_seq or not driver._jpeg:
                                    continue
                                data = driver._jpeg
                                last_seq = driver._seq
                            header = (
                                b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                + str(len(data)).encode("ascii")
                                + b"\r\n\r\n"
                            )
                            self.wfile.write(header + data + b"\r\n")
                            self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass
                else:
                    self.send_response(404)
                    self.end_headers()

        try:
            self._server = ThreadingHTTPServer((self.host, self.port), _Handler)
            self._server.daemon_threads = True
            actual_port = self._server.server_address[1]
            self.port = int(actual_port)
            ip = "127.0.0.1" if self.host == "127.0.0.1" else get_local_ip()
            self.display_info = f"http://{ip}:{self.port}"
            self._running = True
            self._thread = threading.Thread(target=self._server.serve_forever, name="WebStreamServer", daemon=True)
            self._thread.start()
            log.info("Web stream active at %s (OBS / Phone / Tablet / Browser)", self.display_info)
            self.last_error = ""
            return True
        except Exception as exc:
            self.last_error = f"Web stream failed on {self.host}:{self.port}: {exc}"
            log.warning(self.last_error)
            return False

    def wake_and_init(self, brightness: int = 100, orientation: int = 0) -> None:
        self.set_brightness(brightness)
        self.set_orientation(orientation)

    def set_brightness(self, brightness: int) -> None:
        self.brightness = max(0, min(100, int(brightness)))

    def set_orientation(self, orientation: int) -> None:
        self.orientation = int(orientation) & 3

    def send_frame(self, img: Image.Image) -> bool:
        try:
            out = _transform_image(img, None, self.brightness, self.orientation)
            buf = io.BytesIO()
            out.save(buf, format="JPEG", quality=88)
            data = buf.getvalue()
            with self._cond:
                self._jpeg = data
                self._seq += 1
                self._cond.notify_all()
            self.frames_sent += 1
            return True
        except Exception as exc:
            self.frame_errors += 1
            self.last_error = str(exc)
            return False

    def close(self) -> None:
        self._running = False
        with self._cond:
            self._cond.notify_all()
        if self._server is not None:
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:
                pass
            self._server = None
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=2.0)


def create_display_driver(
    cfg: dict,
    display_override: str | None = None,
    monitor_override: int | None = None,
    serial_port_override: str | None = None,
    web_port_override: int | None = None,
    brightness_override: int | None = None,
    orientation_override: int | None = None,
    no_device: bool = False,
    event_queue: queue.Queue[str] | None = None,
):
    """Instantiate the configured external screen backend."""
    d_cfg = dict(cfg.get("display") or {})
    legacy = cfg.get("device") or {}
    # Backward compatibility for older config.json files using "device".
    for k, v in legacy.items():
        d_cfg.setdefault(k, v)

    brightness = max(0, min(100, int(brightness_override if brightness_override is not None else d_cfg.get("brightness", 100))))
    orientation = int(orientation_override if orientation_override is not None else d_cfg.get("orientation", 0)) & 3

    if no_device:
        drv = MockRyujinDriver(brightness=brightness, orientation=orientation)
        drv.display_info = "mock"
        return drv

    dtype = str(display_override or d_cfg.get("type") or "ryujin_iii").strip().lower()
    if dtype in ("ryujin", "ryujin_iii", "ryujin3", "aio"):
        drv = RyujinUsbDriver(
            vid=int(d_cfg.get("vid", 0x0B05)),
            pid=int(d_cfg.get("pid", 0x1AA2)),
            brightness=brightness,
            orientation=orientation,
        )
        drv.display_info = f"Ryujin III (0x{int(d_cfg.get('pid', 0x1AA2)):04X})"
        return drv
    if dtype in ("monitor", "hdmi", "secondary"):
        return MonitorDisplayDriver(
            monitor_index=int(monitor_override if monitor_override is not None else d_cfg.get("monitor_index", 2)),
            fit_mode=str(d_cfg.get("fit_mode", "contain")),
            brightness=brightness,
            orientation=orientation,
            event_queue=event_queue,
        )
    if dtype in ("turing", "turzx", "xuanfang", "serial"):
        return TuringSerialDriver(
            serial_port=str(serial_port_override if serial_port_override is not None else d_cfg.get("serial_port", "")),
            turing_rev=str(d_cfg.get("turing_rev", "A")),
            fit_mode=str(d_cfg.get("fit_mode", "contain")),
            brightness=brightness,
            orientation=orientation,
        )
    if dtype in ("web", "mjpeg", "http", "obs"):
        return WebStreamDriver(
            host=str(d_cfg.get("web_host", "0.0.0.0")),
            port=int(web_port_override if web_port_override is not None else d_cfg.get("web_port", 8766)),
            brightness=brightness,
            orientation=orientation,
        )
    if dtype in ("window", "desktop", "mini"):
        return DesktopWindowDriver(
            window_scale=int(d_cfg.get("window_scale", 2)),
            always_on_top=bool(d_cfg.get("always_on_top", True)),
            brightness=brightness,
            orientation=orientation,
            event_queue=event_queue,
        )
    raise ValueError(f"Unknown display type '{dtype}'. Choose: ryujin_iii, monitor, turing, web, window.")
