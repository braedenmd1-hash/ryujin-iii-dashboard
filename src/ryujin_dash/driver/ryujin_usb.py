"""Pure Win32 ctypes WinUSB + Overlapped HID driver for ASUS ROG Ryujin III 240.

Verified hardware:
  VID = 0x0B05, PID = 0x1AA2, FW = AURJ2-S750-0108
  MI_00: WinUSB {53E99217-6A72-4B4F-8385-07C455B7B7A8}, Bulk OUT 0x01, Bulk IN 0x81
  MI_01: HID vendor-defined, 65-byte reports prefixed with 0xEC

IMPORTANT: Never sends EC 1A (pump/fan duty) so FanControl remains untouched.
"""

from __future__ import annotations

import ctypes
import logging
import threading
import time
from ctypes import wintypes

from PIL import Image

log = logging.getLogger("ryujin_dash.usb")

SCREEN_W = 320
SCREEN_H = 240
FRAME_SIZE = SCREEN_W * SCREEN_H * 3  # 230,400 bytes BGR888

DEFAULT_VID = 0x0B05
DEFAULT_PID = 0x1AA2
REPORT_LEN = 65
PREFIX = 0xEC

# Display opcodes
CMD_SWITCH_DISPLAY_MODE = 0x51
CMD_SET_DISPLAY_OPTION = 0x5C
CMD_FLUSH_FRAMEBUFFER = 0x7F
CMD_GET_COOLER_STATUS = 0x99
CMD_GET_FIRMWARE = 0x82
CMD_GET_DISPLAY_MODE = 0xD0

DISPLAY_MODE_FRAMEBUFFER = 0x20

# Win32 constants
DIGCF_PRESENT = 0x00000002
DIGCF_DEVICEINTERFACE = 0x00000010
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
OPEN_EXISTING = 3
FILE_ATTRIBUTE_NORMAL = 0x00000080
FILE_FLAG_OVERLAPPED = 0x40000000
ERROR_IO_PENDING = 997
WAIT_OBJECT_0 = 0
WAIT_TIMEOUT = 0x00000102
PIPE_TRANSFER_TIMEOUT = 0x03
INVALID_HANDLE = ctypes.c_void_p(-1).value


class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _SP_DEVICE_INTERFACE_DATA(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("InterfaceClassGuid", _GUID),
        ("Flags", wintypes.DWORD),
        ("Reserved", ctypes.POINTER(wintypes.ULONG)),
    ]


class _WINUSB_PIPE_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PipeType", ctypes.c_int),
        ("PipeId", ctypes.c_ubyte),
        ("MaximumPacketSize", wintypes.USHORT),
        ("Interval", ctypes.c_ubyte),
    ]


class _USB_INTERFACE_DESCRIPTOR(ctypes.Structure):
    _fields_ = [
        ("bLength", ctypes.c_ubyte),
        ("bDescriptorType", ctypes.c_ubyte),
        ("bInterfaceNumber", ctypes.c_ubyte),
        ("bAlternateSetting", ctypes.c_ubyte),
        ("bNumEndpoints", ctypes.c_ubyte),
        ("bInterfaceClass", ctypes.c_ubyte),
        ("bInterfaceSubClass", ctypes.c_ubyte),
        ("bInterfaceProtocol", ctypes.c_ubyte),
        ("iInterface", ctypes.c_ubyte),
    ]


class _OVERLAPPED(ctypes.Structure):
    _fields_ = [
        ("Internal", ctypes.c_void_p),
        ("InternalHigh", ctypes.c_void_p),
        ("Offset", wintypes.DWORD),
        ("OffsetHigh", wintypes.DWORD),
        ("hEvent", ctypes.c_void_p),
    ]


# {53E99217-6A72-4B4F-8385-07C455B7B7A8}
RYUJIN_WINUSB_GUID = _GUID(
    0x53E99217,
    0x6A72,
    0x4B4F,
    (ctypes.c_ubyte * 8)(0x83, 0x85, 0x07, 0xC4, 0x55, 0xB7, 0xB7, 0xA8),
)


def _setup_win32_apis():
    setupapi = ctypes.WinDLL("setupapi", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    winusb = ctypes.WinDLL("winusb", use_last_error=True)
    hid = ctypes.WinDLL("hid", use_last_error=True)

    setupapi.SetupDiGetClassDevsW.argtypes = [
        ctypes.POINTER(_GUID),
        wintypes.LPCWSTR,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    setupapi.SetupDiGetClassDevsW.restype = ctypes.c_void_p

    setupapi.SetupDiEnumDeviceInterfaces.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.POINTER(_GUID),
        wintypes.DWORD,
        ctypes.POINTER(_SP_DEVICE_INTERFACE_DATA),
    ]
    setupapi.SetupDiEnumDeviceInterfaces.restype = wintypes.BOOL

    setupapi.SetupDiGetDeviceInterfaceDetailW.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(_SP_DEVICE_INTERFACE_DATA),
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    setupapi.SetupDiGetDeviceInterfaceDetailW.restype = wintypes.BOOL

    setupapi.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]
    setupapi.SetupDiDestroyDeviceInfoList.restype = wintypes.BOOL

    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    kernel32.CreateFileW.restype = ctypes.c_void_p

    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = wintypes.BOOL

    kernel32.CreateEventW.argtypes = [
        ctypes.c_void_p,
        wintypes.BOOL,
        wintypes.BOOL,
        wintypes.LPCWSTR,
    ]
    kernel32.CreateEventW.restype = ctypes.c_void_p

    kernel32.ResetEvent.argtypes = [ctypes.c_void_p]
    kernel32.ResetEvent.restype = wintypes.BOOL

    kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD

    kernel32.GetOverlappedResult.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(_OVERLAPPED),
        ctypes.POINTER(wintypes.DWORD),
        wintypes.BOOL,
    ]
    kernel32.GetOverlappedResult.restype = wintypes.BOOL

    kernel32.CancelIo.argtypes = [ctypes.c_void_p]
    kernel32.CancelIo.restype = wintypes.BOOL

    kernel32.WriteFile.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(_OVERLAPPED),
    ]
    kernel32.WriteFile.restype = wintypes.BOOL

    kernel32.ReadFile.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(_OVERLAPPED),
    ]
    kernel32.ReadFile.restype = wintypes.BOOL

    winusb.WinUsb_Initialize.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    winusb.WinUsb_Initialize.restype = wintypes.BOOL

    winusb.WinUsb_Free.argtypes = [ctypes.c_void_p]
    winusb.WinUsb_Free.restype = wintypes.BOOL

    winusb.WinUsb_QueryInterfaceSettings.argtypes = [
        ctypes.c_void_p,
        ctypes.c_ubyte,
        ctypes.POINTER(_USB_INTERFACE_DESCRIPTOR),
    ]
    winusb.WinUsb_QueryInterfaceSettings.restype = wintypes.BOOL

    winusb.WinUsb_QueryPipe.argtypes = [
        ctypes.c_void_p,
        ctypes.c_ubyte,
        ctypes.c_ubyte,
        ctypes.POINTER(_WINUSB_PIPE_INFORMATION),
    ]
    winusb.WinUsb_QueryPipe.restype = wintypes.BOOL

    winusb.WinUsb_SetPipePolicy.argtypes = [
        ctypes.c_void_p,
        ctypes.c_ubyte,
        wintypes.ULONG,
        wintypes.ULONG,
        ctypes.c_void_p,
    ]
    winusb.WinUsb_SetPipePolicy.restype = wintypes.BOOL

    winusb.WinUsb_WritePipe.argtypes = [
        ctypes.c_void_p,
        ctypes.c_ubyte,
        ctypes.c_void_p,
        wintypes.ULONG,
        ctypes.POINTER(wintypes.ULONG),
        ctypes.c_void_p,
    ]
    winusb.WinUsb_WritePipe.restype = wintypes.BOOL

    hid.HidD_GetHidGuid.argtypes = [ctypes.POINTER(_GUID)]
    hid.HidD_GetHidGuid.restype = None

    return setupapi, kernel32, winusb, hid


_SETUPAPI, _KERNEL32, _WINUSB, _HID = _setup_win32_apis()


def _enum_interface_paths(guid: _GUID) -> list[str]:
    paths: list[str] = []
    hdev = _SETUPAPI.SetupDiGetClassDevsW(
        ctypes.byref(guid), None, None, DIGCF_PRESENT | DIGCF_DEVICEINTERFACE
    )
    if not hdev or hdev == INVALID_HANDLE:
        return paths
    try:
        cb_detail = 8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6
        idx = 0
        while True:
            ifdata = _SP_DEVICE_INTERFACE_DATA()
            ifdata.cbSize = ctypes.sizeof(ifdata)
            if not _SETUPAPI.SetupDiEnumDeviceInterfaces(
                hdev, None, ctypes.byref(guid), idx, ctypes.byref(ifdata)
            ):
                break
            idx += 1
            req = wintypes.DWORD(0)
            _SETUPAPI.SetupDiGetDeviceInterfaceDetailW(
                hdev, ctypes.byref(ifdata), None, 0, ctypes.byref(req), None
            )
            if req.value == 0:
                continue
            buf = ctypes.create_string_buffer(req.value)
            ctypes.cast(buf, ctypes.POINTER(wintypes.DWORD))[0] = cb_detail
            if _SETUPAPI.SetupDiGetDeviceInterfaceDetailW(
                hdev, ctypes.byref(ifdata), buf, req.value, None, None
            ):
                paths.append(ctypes.wstring_at(ctypes.addressof(buf) + 4))
    finally:
        _SETUPAPI.SetupDiDestroyDeviceInfoList(hdev)
    return paths


class RyujinUsbDriver:
    """Thread-safe WinUSB + overlapped HID driver for ROG Ryujin III 240."""

    def __init__(
        self,
        vid: int = DEFAULT_VID,
        pid: int = DEFAULT_PID,
        protocol_mode: str = "announce_then_bulk",
        brightness: int = 100,
        orientation: int = 0,
    ) -> None:
        self.vid = vid
        self.pid = pid
        self.protocol_mode = protocol_mode  # "bulk_then_flush" or "announce_then_bulk"
        self.brightness = max(0, min(100, int(brightness)))
        self.orientation = int(orientation) & 3

        self._lock = threading.Lock()
        self._winusb_file: int | None = None
        self._winusb_handle: int | None = None
        self._bulk_out_pipe: int = 0x01
        self._hid_file: int | None = None
        self._hid_read_event: int | None = None
        self._hid_write_event: int | None = None
        self._connected = False
        self._firmware = ""
        self._in_framebuffer_mode = False
        self._last_error = ""
        self._last_reconnect_attempt = 0.0
        self.frames_sent = 0
        self.frame_errors = 0
        self._consecutive_errors = 0

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def firmware(self) -> str:
        return self._firmware

    @property
    def last_error(self) -> str:
        return self._last_error

    def _find_paths(self) -> tuple[str | None, str | None]:
        vid_s = f"vid_{self.vid:04x}"
        pid_s = f"pid_{self.pid:04x}"

        winusb_path = None
        for p in _enum_interface_paths(RYUJIN_WINUSB_GUID):
            pl = p.lower()
            if vid_s in pl and pid_s in pl:
                winusb_path = p
                break

        hid_guid = _GUID()
        _HID.HidD_GetHidGuid(ctypes.byref(hid_guid))
        hid_path = None
        for p in _enum_interface_paths(hid_guid):
            pl = p.lower()
            if vid_s in pl and pid_s in pl:
                hid_path = p
                break

        return winusb_path, hid_path

    def open(self) -> bool:
        with self._lock:
            return self._open_unlocked()

    def _open_unlocked(self) -> bool:
        self._close_unlocked()
        winusb_path, hid_path = self._find_paths()
        if not winusb_path or not hid_path:
            self._last_error = f"Device paths not found (winusb={bool(winusb_path)}, hid={bool(hid_path)})"
            return False

        fh = _KERNEL32.CreateFileW(
            winusb_path,
            GENERIC_READ | GENERIC_WRITE,
            FILE_SHARE_READ | FILE_SHARE_WRITE,
            None,
            OPEN_EXISTING,
            FILE_ATTRIBUTE_NORMAL | FILE_FLAG_OVERLAPPED,
            None,
        )
        if not fh or fh == INVALID_HANDLE:
            self._last_error = f"CreateFileW WinUSB failed: err={ctypes.get_last_error()}"
            return False

        wh = ctypes.c_void_p()
        if not _WINUSB.WinUsb_Initialize(fh, ctypes.byref(wh)):
            self._last_error = f"WinUsb_Initialize failed: err={ctypes.get_last_error()}"
            _KERNEL32.CloseHandle(fh)
            return False

        # Discover Bulk OUT endpoint dynamically
        desc = _USB_INTERFACE_DESCRIPTOR()
        if _WINUSB.WinUsb_QueryInterfaceSettings(wh.value, 0, ctypes.byref(desc)):
            for i in range(desc.bNumEndpoints):
                pi = _WINUSB_PIPE_INFORMATION()
                if _WINUSB.WinUsb_QueryPipe(wh.value, 0, i, ctypes.byref(pi)):
                    # PipeType 2 = UsbdPipeTypeBulk, OUT has bit 7 == 0
                    if pi.PipeType == 2 and (pi.PipeId & 0x80) == 0:
                        self._bulk_out_pipe = pi.PipeId
                        break

        timeout_ms = wintypes.ULONG(1000)
        _WINUSB.WinUsb_SetPipePolicy(
            wh.value, self._bulk_out_pipe, PIPE_TRANSFER_TIMEOUT, 4, ctypes.byref(timeout_ms)
        )

        hh = _KERNEL32.CreateFileW(
            hid_path,
            GENERIC_READ | GENERIC_WRITE,
            FILE_SHARE_READ | FILE_SHARE_WRITE,
            None,
            OPEN_EXISTING,
            FILE_FLAG_OVERLAPPED,
            None,
        )
        if not hh or hh == INVALID_HANDLE:
            self._last_error = f"CreateFileW HID failed: err={ctypes.get_last_error()}"
            _WINUSB.WinUsb_Free(wh.value)
            _KERNEL32.CloseHandle(fh)
            return False

        self._winusb_file = fh
        self._winusb_handle = wh.value
        self._hid_file = hh
        self._hid_read_event = _KERNEL32.CreateEventW(None, True, False, None)
        self._hid_write_event = _KERNEL32.CreateEventW(None, True, False, None)
        self._connected = True
        self._in_framebuffer_mode = False
        self._last_error = ""

        # Read firmware version once
        self._hid_write_unlocked([CMD_GET_FIRMWARE])
        resp = self._hid_read_match_unlocked(0x02, timeout_ms=250)
        if resp and len(resp) >= 18:
            self._firmware = bytes(resp[3:18]).split(b"\x00", 1)[0].decode("ascii", "ignore")

        log.info(
            "Connected ROG Ryujin III (VID=0x%04x PID=0x%04x FW=%s bulk_out=0x%02x mode=%s)",
            self.vid,
            self.pid,
            self._firmware or "unknown",
            self._bulk_out_pipe,
            self.protocol_mode,
        )
        return True

    def close(self) -> None:
        with self._lock:
            self._close_unlocked()

    def _close_unlocked(self) -> None:
        self._connected = False
        self._in_framebuffer_mode = False
        if self._hid_read_event:
            _KERNEL32.CloseHandle(self._hid_read_event)
            self._hid_read_event = None
        if self._hid_write_event:
            _KERNEL32.CloseHandle(self._hid_write_event)
            self._hid_write_event = None
        if self._hid_file:
            _KERNEL32.CloseHandle(self._hid_file)
            self._hid_file = None
        if self._winusb_handle:
            _WINUSB.WinUsb_Free(self._winusb_handle)
            self._winusb_handle = None
        if self._winusb_file:
            _KERNEL32.CloseHandle(self._winusb_file)
            self._winusb_file = None

    def _hid_write_unlocked(self, cmd: list[int], timeout_ms: int = 250) -> bool:
        if not self._hid_file or not self._hid_write_event:
            return False
        buf = (ctypes.c_ubyte * REPORT_LEN)()
        buf[0] = PREFIX
        for i, b in enumerate(cmd[: REPORT_LEN - 1]):
            buf[i + 1] = b & 0xFF

        _KERNEL32.ResetEvent(self._hid_write_event)
        ov = _OVERLAPPED()
        ov.hEvent = self._hid_write_event
        written = wintypes.DWORD(0)

        ok = _KERNEL32.WriteFile(self._hid_file, buf, REPORT_LEN, ctypes.byref(written), ctypes.byref(ov))
        if not ok:
            err = ctypes.get_last_error()
            if err != ERROR_IO_PENDING:
                self._last_error = f"HID WriteFile err={err}"
                return False
            wait = _KERNEL32.WaitForSingleObject(self._hid_write_event, timeout_ms)
            if wait != WAIT_OBJECT_0:
                _KERNEL32.CancelIo(self._hid_file)
                self._last_error = f"HID Write timeout ({wait})"
                return False
            if not _KERNEL32.GetOverlappedResult(self._hid_file, ctypes.byref(ov), ctypes.byref(written), False):
                self._last_error = f"HID Write GetOverlappedResult err={ctypes.get_last_error()}"
                return False
        return written.value == REPORT_LEN

    def _hid_read_unlocked(self, timeout_ms: int = 120) -> bytes | None:
        if not self._hid_file or not self._hid_read_event:
            return None
        buf = (ctypes.c_ubyte * REPORT_LEN)()
        _KERNEL32.ResetEvent(self._hid_read_event)
        ov = _OVERLAPPED()
        ov.hEvent = self._hid_read_event
        nread = wintypes.DWORD(0)

        ok = _KERNEL32.ReadFile(self._hid_file, buf, REPORT_LEN, ctypes.byref(nread), ctypes.byref(ov))
        if not ok:
            err = ctypes.get_last_error()
            if err != ERROR_IO_PENDING:
                self._last_error = f"HID ReadFile err={err}"
                return None
            wait = _KERNEL32.WaitForSingleObject(self._hid_read_event, timeout_ms)
            if wait == WAIT_TIMEOUT:
                _KERNEL32.CancelIo(self._hid_file)
                return None
            if wait != WAIT_OBJECT_0:
                _KERNEL32.CancelIo(self._hid_file)
                return None
            if not _KERNEL32.GetOverlappedResult(self._hid_file, ctypes.byref(ov), ctypes.byref(nread), False):
                return None
        return bytes(buf[: nread.value])

    def _hid_read_match_unlocked(self, expected_resp: int, timeout_ms: int = 250) -> bytes | None:
        deadline = time.monotonic() + timeout_ms / 1000.0
        while True:
            rem = int((deadline - time.monotonic()) * 1000)
            if rem <= 0:
                return None
            data = self._hid_read_unlocked(timeout_ms=min(rem, 120))
            if not data:
                return None
            if len(data) >= 2 and data[0] == PREFIX and data[1] == expected_resp:
                return data

    def _drain_hid_unlocked(self, max_packets: int = 8) -> None:
        for _ in range(max_packets):
            if self._hid_read_unlocked(timeout_ms=4) is None:
                break

    def _write_bulk_unlocked(self, payload: bytes) -> bool:
        if not self._winusb_handle:
            return False
        transferred = wintypes.ULONG(0)
        buf = (ctypes.c_ubyte * len(payload)).from_buffer_copy(payload)
        ok = _WINUSB.WinUsb_WritePipe(
            self._winusb_handle,
            self._bulk_out_pipe,
            buf,
            len(payload),
            ctypes.byref(transferred),
            None,
        )
        if not ok:
            self._last_error = f"WinUsb_WritePipe err={ctypes.get_last_error()}"
            return False
        if transferred.value != len(payload):
            self._last_error = f"Short bulk write: {transferred.value}/{len(payload)}"
            return False
        return True

    def wake_and_init(self, brightness: int | None = None, orientation: int | None = None) -> bool:
        if brightness is not None:
            self.brightness = max(0, min(100, int(brightness)))
        if orientation is not None:
            self.orientation = int(orientation) & 3
        with self._lock:
            if not self._connected and not self._open_unlocked():
                return False
            self._drain_hid_unlocked()
            # 1. Wake panel from standby
            self._hid_write_unlocked([CMD_SET_DISPLAY_OPTION, 0x10])
            time.sleep(0.05)
            # 2. Apply orientation & brightness BEFORE framebuffer mode switch
            self._hid_write_unlocked(
                [CMD_SET_DISPLAY_OPTION, 0x01, 0x00, 0x00, self.orientation, 0x00, self.brightness]
            )
            time.sleep(0.05)
            # 3. Switch to volatile framebuffer mode
            ok = self._hid_write_unlocked([CMD_SWITCH_DISPLAY_MODE, DISPLAY_MODE_FRAMEBUFFER])
            time.sleep(0.12)
            self._drain_hid_unlocked()
            self._in_framebuffer_mode = ok
            return ok

    def set_brightness(self, brightness: int) -> bool:
        self.brightness = max(0, min(100, int(brightness)))
        with self._lock:
            if not self._connected:
                return False
            return self._hid_write_unlocked(
                [CMD_SET_DISPLAY_OPTION, 0x01, 0x00, 0x00, self.orientation, 0x00, self.brightness]
            )

    def set_orientation(self, orientation: int) -> bool:
        self.orientation = int(orientation) & 3
        with self._lock:
            if not self._connected:
                return False
            return self._hid_write_unlocked(
                [CMD_SET_DISPLAY_OPTION, 0x01, 0x00, 0x00, self.orientation, 0x00, self.brightness]
            )

    def read_sensors(self) -> tuple[float | None, int | None, int | None]:
        """Read (liquid_temp_c, pump_rpm, vrm_fan_rpm) via EC 99."""
        with self._lock:
            if not self._connected:
                return None, None, None
            if not self._hid_write_unlocked([CMD_GET_COOLER_STATUS]):
                return None, None, None
            rx = self._hid_read_match_unlocked(0x19, timeout_ms=160)
            if not rx or len(rx) < 12:
                return None, None, None
            liquid_temp = rx[5] + rx[6] / 10.0
            pump_rpm = rx[7] | (rx[8] << 8)
            vrm_fan_rpm = rx[10] | (rx[11] << 8)
            return liquid_temp, pump_rpm, vrm_fan_rpm

    def send_frame(self, img: Image.Image) -> bool:
        """Convert 320x240 RGB image to BGR888 and stream to the LCD."""
        if img.size != (SCREEN_W, SCREEN_H):
            img = img.resize((SCREEN_W, SCREEN_H), Image.Resampling.LANCZOS)
        if img.mode != "RGB":
            img = img.convert("RGB")
        bgr = img.tobytes("raw", "BGR")
        return self.send_bgr_bytes(bgr)

    def send_bgr_bytes(self, bgr: bytes) -> bool:
        if len(bgr) != FRAME_SIZE:
            raise ValueError(f"Expected {FRAME_SIZE} BGR bytes, got {len(bgr)}")
        with self._lock:
            if not self._connected:
                now = time.monotonic()
                if now - self._last_reconnect_attempt < 2.0:
                    return False
                self._last_reconnect_attempt = now
                if not self._open_unlocked():
                    return False
                self._hid_write_unlocked([CMD_SET_DISPLAY_OPTION, 0x10])
                time.sleep(0.05)
                self._hid_write_unlocked(
                    [CMD_SET_DISPLAY_OPTION, 0x01, 0x00, 0x00, self.orientation, 0x00, self.brightness]
                )
                time.sleep(0.05)
                self._hid_write_unlocked([CMD_SWITCH_DISPLAY_MODE, DISPLAY_MODE_FRAMEBUFFER])
                time.sleep(0.12)
                self._in_framebuffer_mode = True

            if not self._in_framebuffer_mode:
                self._hid_write_unlocked([CMD_SWITCH_DISPLAY_MODE, DISPLAY_MODE_FRAMEBUFFER])
                time.sleep(0.08)
                self._in_framebuffer_mode = True

            ok = False
            if self.protocol_mode == "announce_then_bulk":
                length = len(bgr).to_bytes(4, "little")
                self._drain_hid_unlocked(max_packets=4)
                if not self._hid_write_unlocked([CMD_FLUSH_FRAMEBUFFER, 0x03, *length]):
                    self.frame_errors += 1
                    return False
                ack = self._hid_read_match_unlocked(CMD_FLUSH_FRAMEBUFFER, timeout_ms=160)
                if not ack or len(ack) < 7 or ack[2] != 0x00 or bytes(ack[3:7]) != length:
                    # Firmware busy (e.g. EC 7F 02) or desynced — re-arm framebuffer mode cleanly
                    self._hid_write_unlocked([CMD_SWITCH_DISPLAY_MODE, DISPLAY_MODE_FRAMEBUFFER])
                    time.sleep(0.08)
                    self._drain_hid_unlocked(max_packets=8)
                    if not self._hid_write_unlocked([CMD_FLUSH_FRAMEBUFFER, 0x03, *length]):
                        self.frame_errors += 1
                        return False
                    ack = self._hid_read_match_unlocked(CMD_FLUSH_FRAMEBUFFER, timeout_ms=160)

                if ack and len(ack) >= 7 and ack[2] == 0x00 and bytes(ack[3:7]) == length:
                    if self._write_bulk_unlocked(bgr):
                        done = self._hid_read_unlocked(timeout_ms=150)
                        if done and len(done) >= 2 and done[0] == 0xEE and done[1] == 0x20:
                            ok = True
                        elif done is None:
                            # Missed EE 20 frame-done notification — re-arm for next frame
                            self._hid_write_unlocked([CMD_SWITCH_DISPLAY_MODE, DISPLAY_MODE_FRAMEBUFFER])
                            time.sleep(0.06)
                            self._drain_hid_unlocked(max_packets=8)
                            ok = True
                        else:
                            # Interleaved reply (rare) — still treat sent frame as OK
                            ok = True
            else:
                # Legacy bulk-then-flush fallback
                if self._write_bulk_unlocked(bgr):
                    ok = self._hid_write_unlocked([CMD_FLUSH_FRAMEBUFFER, 0x03, 0x00, 0x84, 0x03])

            if ok:
                self.frames_sent += 1
                self._consecutive_errors = 0
            else:
                self.frame_errors += 1
                self._consecutive_errors += 1
                if self._consecutive_errors >= 5:
                    log.warning("5 consecutive USB frame errors; closing handles to trigger reconnect.")
                    self._close_unlocked()
                    self._consecutive_errors = 0
            return ok


class MockRyujinDriver:
    """No-op driver used for --no-device testing and offline sample rendering."""

    def __init__(self, brightness: int = 100, orientation: int = 0) -> None:
        self.brightness = brightness
        self.orientation = orientation
        self.connected = False
        self.firmware = "MOCK"
        self.last_error = ""
        self.frames_sent = 0
        self.frame_errors = 0

    def open(self) -> bool:
        return True

    def close(self) -> None:
        pass

    def wake_and_init(self, brightness: int | None = None, orientation: int | None = None) -> bool:
        if brightness is not None:
            self.brightness = brightness
        if orientation is not None:
            self.orientation = orientation
        return True

    def set_brightness(self, brightness: int) -> bool:
        self.brightness = max(0, min(100, int(brightness)))
        return True

    def set_orientation(self, orientation: int) -> bool:
        self.orientation = int(orientation) & 3
        return True

    def read_sensors(self) -> tuple[float | None, int | None, int | None]:
        return 26.4, 1820, 860

    def send_frame(self, img: Image.Image) -> bool:
        self.frames_sent += 1
        return True
