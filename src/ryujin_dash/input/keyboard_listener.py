"""Non-blocking pure Win32 WH_KEYBOARD_LL global hotkey listener.

Always calls CallNextHookEx immediately so typing and gaming are never blocked.
"""

from __future__ import annotations

import ctypes
import logging
import queue
import threading
import time
from ctypes import wintypes

log = logging.getLogger("ryujin_dash.keyboard")

WH_KEYBOARD_LL = 13
WM_KEYDOWN = 0x0100
WM_SYSKEYDOWN = 0x0104
WM_QUIT = 0x0012

VK_CONTROL = 0x11
VK_LCONTROL = 0xA2
VK_RCONTROL = 0xA3
VK_MENU = 0x12  # Alt
VK_LMENU = 0xA4
VK_RMENU = 0xA5
VK_SHIFT = 0x10
VK_MEDIA_NEXT_TRACK = 0xB0
VK_MEDIA_PREV_TRACK = 0xB1
VK_MEDIA_STOP = 0xB2
VK_MEDIA_PLAY_PAUSE = 0xB3
MEDIA_KEYS = {
    VK_MEDIA_NEXT_TRACK: "media_key_next",
    VK_MEDIA_PREV_TRACK: "media_key_prev",
    VK_MEDIA_STOP: "media_key_play_pause",
    VK_MEDIA_PLAY_PAUSE: "media_key_play_pause",
}

# Virtual-key code lookup
VK_MAP: dict[str, int] = {
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "space": 0x20,
    "enter": 0x0D,
    "tab": 0x09,
    "esc": 0x1B,
    "escape": 0x1B,
    "pgup": 0x21,
    "pgdn": 0x22,
    "page_up": 0x21,
    "page_down": 0x22,
    "home": 0x24,
    "end": 0x23,
    "[": 0xDB,
    "]": 0xDD,
    "-": 0xBD,
    "=": 0xBB,
    ",": 0xBC,
    ".": 0xBE,
    "/": 0xBF,
    ";": 0xBA,
}
for _c in "0123456789":
    VK_MAP[_c] = ord(_c)
for _c in "abcdefghijklmnopqrstuvwxyz":
    VK_MAP[_c] = ord(_c.upper())


class _KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", ctypes.c_void_p),
        ("message", wintypes.UINT),
        ("wParam", ctypes.c_size_t),
        ("lParam", ctypes.c_ssize_t),
        ("time", wintypes.DWORD),
        ("pt", wintypes.POINT),
    ]


HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, ctypes.c_size_t, ctypes.c_void_p)


def _setup_user32():
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, ctypes.c_void_p, wintypes.DWORD]
    user32.SetWindowsHookExW.restype = ctypes.c_void_p

    user32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
    user32.UnhookWindowsHookEx.restype = wintypes.BOOL

    user32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_size_t, ctypes.c_void_p]
    user32.CallNextHookEx.restype = ctypes.c_ssize_t

    user32.GetMessageW.argtypes = [ctypes.POINTER(_MSG), ctypes.c_void_p, wintypes.UINT, wintypes.UINT]
    user32.GetMessageW.restype = ctypes.c_int

    user32.TranslateMessage.argtypes = [ctypes.POINTER(_MSG)]
    user32.TranslateMessage.restype = wintypes.BOOL

    user32.DispatchMessageW.argtypes = [ctypes.POINTER(_MSG)]
    user32.DispatchMessageW.restype = ctypes.c_ssize_t

    user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, ctypes.c_size_t, ctypes.c_ssize_t]
    user32.PostThreadMessageW.restype = wintypes.BOOL

    user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    user32.GetAsyncKeyState.restype = ctypes.c_short

    kernel32.GetCurrentThreadId.argtypes = []
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD

    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = ctypes.c_void_p

    return user32, kernel32


_USER32, _KERNEL32 = _setup_user32()


def build_hotkey_map(cfg_hotkeys: dict | None = None) -> tuple[str, dict[int, str]]:
    """Build (modifier_spec, {vk_code: semantic_action}) from config.json."""
    h = cfg_hotkeys or {}
    modifier = str(h.get("modifier", "ctrl+alt")).lower().strip()
    pairs = {
        "next_page": h.get("next_page", "right"),
        "prev_page": h.get("prev_page", "left"),
        "sub_up": h.get("sub_up", "up"),
        "sub_down": h.get("sub_down", "down"),
        "action": h.get("action", "space"),
        "goto_0": h.get("page_1", "1"),
        "goto_1": h.get("page_2", "2"),
        "goto_2": h.get("page_3", "3"),
        "goto_3": h.get("page_4", "4"),
        "media_prev": h.get("media_prev", ","),
        "media_next": h.get("media_next", "."),
        "brightness_down": h.get("brightness_down", "["),
        "brightness_up": h.get("brightness_up", "]"),
        "rotate": h.get("rotate", "r"),
        "quit": h.get("quit", "q"),
    }
    vk_to_action: dict[int, str] = {}
    for action, key_name in pairs.items():
        vk = VK_MAP.get(str(key_name).lower().strip())
        if vk is not None:
            vk_to_action[vk] = action
    return modifier, vk_to_action


def map_tkinter_keysym(keysym: str) -> str | None:
    """Direct preview-window keys (no Ctrl+Alt needed when preview is focused)."""
    k = keysym.lower()
    mapping = {
        "right": "next_page",
        "left": "prev_page",
        "up": "sub_up",
        "down": "sub_down",
        "space": "action",
        "1": "goto_0",
        "2": "goto_1",
        "3": "goto_2",
        "4": "goto_3",
        "comma": "media_prev",
        "period": "media_next",
        "bracketleft": "brightness_down",
        "bracketright": "brightness_up",
        "r": "rotate",
        "q": "quit",
        "escape": "quit",
    }
    return mapping.get(k)


class GlobalKeyboardListener:
    """Listens globally for configured hotkey combos and pushes actions to a thread-safe queue."""

    def __init__(self, event_queue: queue.Queue[str], cfg_hotkeys: dict | None = None) -> None:
        self.event_queue = event_queue
        self.modifier, self.vk_to_action = build_hotkey_map(cfg_hotkeys)
        self._need_ctrl = "ctrl" in self.modifier
        self._need_alt = "alt" in self.modifier
        self._need_shift = "shift" in self.modifier

        self._thread: threading.Thread | None = None
        self._thread_id: int = 0
        self._hook_handle: int | None = None
        self._hook_proc: HOOKPROC | None = None
        self._started = threading.Event()
        self._last_fire: dict[str, float] = {}
        self._debounce_s = 0.09

    def _modifiers_active(self) -> bool:
        if self._need_ctrl:
            ctrl_down = (
                (_USER32.GetAsyncKeyState(VK_CONTROL) & 0x8000)
                or (_USER32.GetAsyncKeyState(VK_LCONTROL) & 0x8000)
                or (_USER32.GetAsyncKeyState(VK_RCONTROL) & 0x8000)
            )
            if not ctrl_down:
                return False
        if self._need_alt:
            alt_down = (
                (_USER32.GetAsyncKeyState(VK_MENU) & 0x8000)
                or (_USER32.GetAsyncKeyState(VK_LMENU) & 0x8000)
                or (_USER32.GetAsyncKeyState(VK_RMENU) & 0x8000)
            )
            if not alt_down:
                return False
        if self._need_shift:
            if not (_USER32.GetAsyncKeyState(VK_SHIFT) & 0x8000):
                return False
        return True

    def start(self) -> bool:
        if self._thread and self._thread.is_alive():
            return True
        self._started.clear()
        self._thread = threading.Thread(target=self._run, name="GlobalKeyboardHook", daemon=True)
        self._thread.start()
        self._started.wait(timeout=2.0)
        return self._hook_handle is not None

    def stop(self) -> None:
        if self._thread_id:
            _USER32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def _on_key(self, ncode: int, wparam: int, lparam: int) -> int:
        if ncode >= 0 and wparam in (WM_KEYDOWN, WM_SYSKEYDOWN) and lparam:
            try:
                kb = ctypes.cast(lparam, ctypes.POINTER(_KBDLLHOOKSTRUCT)).contents
                vk = int(kb.vkCode)
                action = MEDIA_KEYS.get(vk) or self.vk_to_action.get(vk)
                if action and (vk in MEDIA_KEYS or self._modifiers_active()):
                    now = time.monotonic()
                    last = self._last_fire.get(action, 0.0)
                    if now - last >= self._debounce_s:
                        self._last_fire[action] = now
                        self.event_queue.put_nowait(action)
            except Exception:
                pass
        return _USER32.CallNextHookEx(self._hook_handle, ncode, wparam, lparam)

    def _run(self) -> None:
        self._thread_id = _KERNEL32.GetCurrentThreadId()
        self._hook_proc = HOOKPROC(self._on_key)
        self._hook_handle = _USER32.SetWindowsHookExW(WH_KEYBOARD_LL, self._hook_proc, None, 0)
        if not self._hook_handle:
            log.warning("SetWindowsHookExW failed: err=%d", ctypes.get_last_error())
            self._started.set()
            return
        log.info("Global hotkey listener active (modifier=%s)", self.modifier.upper())
        self._started.set()
        msg = _MSG()
        try:
            while _USER32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                _USER32.TranslateMessage(ctypes.byref(msg))
                _USER32.DispatchMessageW(ctypes.byref(msg))
        finally:
            if self._hook_handle:
                _USER32.UnhookWindowsHookEx(self._hook_handle)
                self._hook_handle = None
