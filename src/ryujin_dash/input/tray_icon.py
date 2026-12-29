"""Native notification-area icon. The window and its resources belong to one thread."""

from __future__ import annotations

import ctypes as ct
import logging
import os
import queue
import threading
from collections.abc import Callable
from ctypes import wintypes as wt
from pathlib import Path

log = logging.getLogger("ryujin_dash.tray")
ROOT = Path(__file__).resolve().parents[3]
TITLE = "Ryujin Audio Player"
WM_NULL, WM_CLOSE, WM_CANCELMODE, WM_CONTEXTMENU = 0, 0x10, 0x1F, 0x7B
WM_LBUTTONUP, WM_RBUTTONUP, WM_TRAY = 0x202, 0x205, 0x8001
NIM_ADD, NIM_DELETE = 0, 2
NIF_MESSAGE, NIF_ICON, NIF_TIP = 1, 2, 4
MF_GRAYED, MF_CHECKED, MF_SEPARATOR = 1, 8, 0x800
TPM_RIGHTBUTTON, TPM_RETURNCMD = 2, 0x100

HWND = HICON = HMENU = HINSTANCE = HANDLE = HBITMAP = HDC = ct.c_void_p
WPARAM = ct.c_size_t
LPARAM = LRESULT = ct.c_ssize_t
WNDPROC = ct.WINFUNCTYPE(LRESULT, HWND, wt.UINT, WPARAM, LPARAM)


class _WindowClass(ct.Structure):
    _fields_ = [
        ("cbSize", wt.UINT), ("style", wt.UINT), ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ct.c_int), ("cbWndExtra", ct.c_int), ("hInstance", HINSTANCE),
        ("hIcon", HICON), ("hCursor", HANDLE), ("hbrBackground", HANDLE),
        ("lpszMenuName", wt.LPCWSTR), ("lpszClassName", wt.LPCWSTR), ("hIconSm", HICON),
    ]


class _NotifyIconData(ct.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD), ("hWnd", HWND), ("uID", wt.UINT), ("uFlags", wt.UINT),
        ("uCallbackMessage", wt.UINT), ("hIcon", HICON), ("szTip", ct.c_wchar * 128),
        ("dwState", wt.DWORD), ("dwStateMask", wt.DWORD), ("szInfo", ct.c_wchar * 256),
        ("uVersion", wt.UINT), ("szInfoTitle", ct.c_wchar * 64), ("dwInfoFlags", wt.DWORD),
        ("guidItem", ct.c_byte * 16), ("hBalloonIcon", HICON),
    ]


class _Message(ct.Structure):
    _fields_ = [
        ("hwnd", HWND), ("message", wt.UINT), ("wParam", WPARAM), ("lParam", LPARAM),
        ("time", wt.DWORD), ("pt", wt.POINT), ("lPrivate", wt.DWORD),
    ]


class _BitmapInfo(ct.Structure):
    # BITMAPINFOHEADER with no palette for a 32-bit BI_RGB DIB.
    _fields_ = [
        ("size", wt.DWORD), ("width", wt.LONG), ("height", wt.LONG),
        ("planes", wt.WORD), ("bits", wt.WORD), ("compression", wt.DWORD),
        ("imageSize", wt.DWORD), ("xPels", wt.LONG), ("yPels", wt.LONG),
        ("used", wt.DWORD), ("important", wt.DWORD),
    ]


class _IconInfo(ct.Structure):
    _fields_ = [
        ("fIcon", wt.BOOL), ("xHotspot", wt.DWORD), ("yHotspot", wt.DWORD),
        ("mask", HBITMAP), ("color", HBITMAP),
    ]


def _bind(dll, name, result, *args):
    fn = getattr(dll, name)
    fn.argtypes = list(args)
    fn.restype = result
    return fn


_user = ct.WinDLL("user32", use_last_error=True)
_gdi = ct.WinDLL("gdi32", use_last_error=True)
_kernel = ct.WinDLL("kernel32", use_last_error=True)
_shell = ct.WinDLL("shell32", use_last_error=True)
_module = _bind(_kernel, "GetModuleHandleW", HINSTANCE, wt.LPCWSTR)
_register = _bind(_user, "RegisterClassExW", wt.WORD, ct.POINTER(_WindowClass))
_unregister = _bind(_user, "UnregisterClassW", wt.BOOL, wt.LPCWSTR, HINSTANCE)
_create_window = _bind(_user, "CreateWindowExW", HWND, wt.DWORD, wt.LPCWSTR, wt.LPCWSTR,
                       wt.DWORD, ct.c_int, ct.c_int, ct.c_int, ct.c_int, HWND, HMENU, HINSTANCE, HANDLE)
_destroy_window = _bind(_user, "DestroyWindow", wt.BOOL, HWND)
_default_proc = _bind(_user, "DefWindowProcW", LRESULT, HWND, wt.UINT, WPARAM, LPARAM)
_get_message = _bind(_user, "GetMessageW", ct.c_int, ct.POINTER(_Message), HWND, wt.UINT, wt.UINT)
_translate = _bind(_user, "TranslateMessage", wt.BOOL, ct.POINTER(_Message))
_dispatch = _bind(_user, "DispatchMessageW", LRESULT, ct.POINTER(_Message))
_post = _bind(_user, "PostMessageW", wt.BOOL, HWND, wt.UINT, WPARAM, LPARAM)
_quit = _bind(_user, "PostQuitMessage", None, ct.c_int)
_notify = _bind(_shell, "Shell_NotifyIconW", wt.BOOL, wt.DWORD, ct.POINTER(_NotifyIconData))
_create_dib = _bind(_gdi, "CreateDIBSection", HBITMAP, HDC, ct.POINTER(_BitmapInfo), wt.UINT,
                    ct.POINTER(ct.c_void_p), HANDLE, wt.DWORD)
_bitmap = _bind(_gdi, "CreateBitmap", HBITMAP, ct.c_int, ct.c_int, wt.UINT, wt.UINT, ct.c_void_p)
_delete = _bind(_gdi, "DeleteObject", wt.BOOL, HANDLE)
_create_icon = _bind(_user, "CreateIconIndirect", HICON, ct.POINTER(_IconInfo))
_destroy_icon = _bind(_user, "DestroyIcon", wt.BOOL, HICON)
_cursor = _bind(_user, "GetCursorPos", wt.BOOL, ct.POINTER(wt.POINT))
_foreground = _bind(_user, "SetForegroundWindow", wt.BOOL, HWND)
_create_menu = _bind(_user, "CreatePopupMenu", HMENU)
_append = _bind(_user, "AppendMenuW", wt.BOOL, HMENU, wt.UINT, ct.c_size_t, wt.LPCWSTR)
_popup = _bind(_user, "TrackPopupMenu", wt.UINT, HMENU, wt.UINT, ct.c_int, ct.c_int,
               ct.c_int, HWND, ct.POINTER(wt.RECT))
_destroy_menu = _bind(_user, "DestroyMenu", wt.BOOL, HMENU)


def _checked(value, operation):
    if not value:
        raise OSError(f"{operation} failed (Win32 error {ct.get_last_error()})")
    return value


def _pixels() -> bytes:
    """Premultiplied BGRA, with four samples per pixel along the rounded edges."""
    pixels = bytearray()
    for y in range(32):
        for x in range(32):
            count = 0
            for u in (x + .25, x + .75):
                for v in (y + .25, y + .75):
                    if max(abs(u - 16) - 9, 0)**2 + max(abs(v - 16) - 9, 0)**2 <= 36:
                        count += 1
            bgr = (33, 23, 18)
            # Two offset, forward-leaning bars.
            if 8 <= y <= 14 and 10 <= x + (y - 12) * .55 <= 25:
                bgr = (247, 215, 52)
            elif 17 <= y <= 23 and 6 <= x + (y - 19) * .55 <= 21:
                bgr = (87, 53, 242)
            pixels.extend(c * count // 4 for c in (*bgr, 255))
    return bytes(pixels)


def _make_icon():
    info = _BitmapInfo(ct.sizeof(_BitmapInfo), 32, -32, 1, 32)
    bits = ct.c_void_p()
    color = _checked(_create_dib(None, ct.byref(info), 0, ct.byref(bits), None, 0), "CreateDIBSection")
    mask = None
    try:
        ct.memmove(bits, _pixels(), 32 * 32 * 4)
        mask = _checked(_bitmap(32, 32, 1, 1, bytes(128)), "CreateBitmap")
        icon = _IconInfo(True, 0, 0, mask, color)
        return _checked(_create_icon(ct.byref(icon)), "CreateIconIndirect")
    finally:
        if mask:
            _delete(mask)
        _delete(color)


class TrayIcon:
    def __init__(self, event_queue: queue.Queue[str], get_status: Callable[[], dict]):
        self.event_queue = event_queue
        self.get_status = get_status
        self._proc = WNDPROC(self._window_proc)
        self._hwnd = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._stopping = threading.Event()
        self._active = False
        self.last_error = ""

    def start(self) -> bool:
        if self._thread and self._thread.is_alive():
            return self._active
        self._ready.clear()
        self._stopping.clear()
        self.last_error = ""
        self._thread = threading.Thread(target=self._run, name="RyujinTray", daemon=True)
        self._thread.start()
        if not self._ready.wait(5.0):
            self.last_error = "Tray startup timed out"
            log.warning(self.last_error)
            self.stop()
        return self._active

    def stop(self) -> None:
        self._stopping.set()
        hwnd = self._hwnd
        if hwnd:
            _post(hwnd, WM_CANCELMODE, 0, 0)
            _post(hwnd, WM_CLOSE, 0, 0)
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=5.0)
            if self._thread.is_alive():
                log.warning("Tray thread is still shutting down")

    def _run(self) -> None:
        name = f"RyujinTray_{id(self):x}"
        instance = _module(None)
        registered = False
        icon = None
        data = _NotifyIconData()
        try:
            wc = _WindowClass(cbSize=ct.sizeof(_WindowClass), lpfnWndProc=self._proc,
                              hInstance=instance, lpszClassName=name)
            registered = _checked(_register(ct.byref(wc)), "RegisterClassExW")
            self._hwnd = _checked(_create_window(0, name, TITLE, 0, 0, 0, 0, 0,
                                                 None, None, instance, None), "CreateWindowExW")
            icon = _make_icon()
            data.cbSize, data.hWnd, data.uID = ct.sizeof(data), self._hwnd, 1
            data.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
            data.uCallbackMessage, data.hIcon, data.szTip = WM_TRAY, icon, TITLE
            _checked(_notify(NIM_ADD, ct.byref(data)), "Shell_NotifyIconW(NIM_ADD)")
            self._active = True
            log.info("Dashboard tray icon started")
            self._ready.set()
            msg = _Message()
            while not self._stopping.is_set():
                status = _get_message(ct.byref(msg), None, 0, 0)
                if status < 0:
                    raise ct.WinError(ct.get_last_error())
                if status == 0:
                    break
                _translate(ct.byref(msg))
                _dispatch(ct.byref(msg))
        except Exception as exc:
            self.last_error = str(exc)
            log.warning("Dashboard tray unavailable: %s", exc)
        finally:
            if self._active:
                _notify(NIM_DELETE, ct.byref(data))
                self._active = False
            if self._hwnd:
                _destroy_window(self._hwnd)
                self._hwnd = None
            if icon:
                _destroy_icon(icon)
            if registered:
                _unregister(name, instance)
            self._ready.set()
            log.info("Dashboard tray stopped")

    def _window_proc(self, hwnd, message, wparam, lparam):
        try:
            if message == WM_CLOSE:
                _quit(0)
                return 0
            if message == WM_TRAY:
                evt = lparam & 0xFFFF
                if evt in (WM_RBUTTONUP, WM_LBUTTONUP, WM_CONTEXTMENU):
                    self._menu(hwnd)
                return 0
            if message == WM_CONTEXTMENU:
                self._menu(hwnd)
                return 0
        except Exception:
            log.exception("Tray event failed")
            return 0
        return _default_proc(hwnd, message, wparam, lparam)

    def _menu(self, hwnd):
        status = self.get_status()
        menu = _checked(_create_menu(), "CreatePopupMenu")
        actions = {}

        def item(label, action, checked=False):
            key = len(actions) + 1
            actions[key] = action
            _checked(_append(menu, MF_CHECKED if checked else 0, key, label), "AppendMenuW")

        try:
            _append(menu, MF_GRAYED, 0, TITLE)
            if not status.get("player_only"):
                for index, title in enumerate(("Player", "Lyrics", "Audio Spectrum")):
                    item(title, f"goto_{index}", status.get("sub_view") == index)
            _append(menu, MF_SEPARATOR, 0, None)
            item("Play / Pause", "media_play_pause")
            item("Next Track", "media_next")
            item("Previous Track", "media_prev")
            shuf_flags = MF_CHECKED if status.get("is_shuffle") else 0
            if not status.get("shuffle_enabled", False):
                shuf_flags |= MF_GRAYED
            key = len(actions) + 1
            actions[key] = "media_toggle_shuffle"
            _checked(_append(menu, shuf_flags, key, "Toggle Shuffle"), "AppendMenuW")
            _append(menu, MF_SEPARATOR, 0, None)
            item("Brightness +10%", "brightness_up")
            item("Brightness -10%", "brightness_down")
            item("Rotate 90°", "rotate")
            item("Smooth Seek Slide", "toggle_smooth_seek", status.get("smooth_seek"))
            item("Burn-In Pixel Shift", "toggle_burn_in", status.get("burn_in_enabled"))
            _append(menu, MF_SEPARATOR, 0, None)
            item("Open config.json", ROOT / "config.json")
            item("Open Log", ROOT / "cache" / "ryujin_audio_player.log")
            item("Quit", "quit")
            pt = wt.POINT()
            _checked(_cursor(ct.byref(pt)), "GetCursorPos")
            _foreground(hwnd)
            choice = _popup(menu, TPM_RIGHTBUTTON | TPM_RETURNCMD, pt.x, pt.y, 0, hwnd, None)
            _post(hwnd, WM_NULL, 0, 0)
        finally:
            _destroy_menu(menu)
        action = actions.get(choice)
        if isinstance(action, Path):
            os.startfile(action)
        elif action:
            self.event_queue.put_nowait(action)
