"""Live PC stats provider: AMD ADL PMLog (CPU+GPU power & thermals), Win32 CPU load, and Ryujin III sensors."""

from __future__ import annotations

import ctypes
import logging
import threading
import time
from collections import deque
from ctypes import Structure, byref, c_char, c_int, c_uint64, c_void_p, wintypes

from ryujin_dash.models import PcStatsData

log = logging.getLogger("ryujin_dash.pc_stats")

# AMD PMLog sensor indices (from adl_defines.h)
PMLOG_CLK_GFXCLK = 1
PMLOG_TEMPERATURE_EDGE = 8
PMLOG_TEMPERATURE_MEM = 9
PMLOG_FAN_RPM = 14
PMLOG_SOC_POWER = 17
PMLOG_INFO_ACTIVITY_GFX = 19
PMLOG_ASIC_POWER = 23
PMLOG_TEMPERATURE_HOTSPOT = 27
PMLOG_TEMPERATURE_GFX = 28
PMLOG_TEMPERATURE_SOC = 29
PMLOG_GFX_POWER = 30
PMLOG_BOARD_POWER = 73

_ALLOC_FUNC = ctypes.CFUNCTYPE(c_void_p, c_int)


class _AdapterInfo(Structure):
    _fields_ = [
        ("iSize", c_int),
        ("iAdapterIndex", c_int),
        ("strUDID", c_char * 256),
        ("iBusNumber", c_int),
        ("iDeviceNumber", c_int),
        ("iFunctionNumber", c_int),
        ("iVendorID", c_int),
        ("strAdapterName", c_char * 256),
        ("strDisplayName", c_char * 256),
        ("iPresent", c_int),
        ("iExist", c_int),
        ("strDriverPath", c_char * 256),
        ("strDriverPathExt", c_char * 256),
        ("strPNPString", c_char * 256),
        ("iOSDisplayIndex", c_int),
    ]


class _SingleSensorData(Structure):
    _fields_ = [("supported", c_int), ("value", c_int)]


class _PMLogDataOutput(Structure):
    _fields_ = [("size", c_int), ("sensors", _SingleSensorData * 256)]


class _FILETIME(Structure):
    _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]


def _ft_to_int(ft: _FILETIME) -> int:
    return (ft.dwHighDateTime << 32) | ft.dwLowDateTime


class _AmdAdlReader:
    """Thin ctypes wrapper over atiadlxx.dll for non-admin Ryzen + Radeon telemetry."""

    def __init__(self) -> None:
        self._adl = None
        self._ctx = c_void_p()
        self._bufs: list[ctypes.Array] = []
        self._alloc_cb = _ALLOC_FUNC(self._alloc)
        self._dgpu_idx: int | None = None
        self._dgpu_name = "GPU"
        self._apu_idx: int | None = None
        self._ready = False

    def _alloc(self, size: int) -> int:
        b = ctypes.create_string_buffer(max(1, size))
        self._bufs.append(b)
        return ctypes.addressof(b)

    def open(self) -> bool:
        try:
            adl = ctypes.WinDLL("atiadlxx.dll")
            adl.ADL2_Main_Control_Create.argtypes = [_ALLOC_FUNC, c_int, ctypes.POINTER(c_void_p)]
            adl.ADL2_Main_Control_Create.restype = c_int
            adl.ADL2_Main_Control_Destroy.argtypes = [c_void_p]
            adl.ADL2_Main_Control_Destroy.restype = c_int
            adl.ADL2_Adapter_NumberOfAdapters_Get.argtypes = [c_void_p, ctypes.POINTER(c_int)]
            adl.ADL2_Adapter_NumberOfAdapters_Get.restype = c_int
            adl.ADL2_Adapter_AdapterInfo_Get.argtypes = [c_void_p, ctypes.POINTER(_AdapterInfo), c_int]
            adl.ADL2_Adapter_AdapterInfo_Get.restype = c_int
            adl.ADL2_New_QueryPMLogData_Get.argtypes = [c_void_p, c_int, ctypes.POINTER(_PMLogDataOutput)]
            adl.ADL2_New_QueryPMLogData_Get.restype = c_int

            if adl.ADL2_Main_Control_Create(self._alloc_cb, 1, byref(self._ctx)) != 0:
                return False
            self._adl = adl

            num = c_int(0)
            adl.ADL2_Adapter_NumberOfAdapters_Get(self._ctx, byref(num))
            if num.value <= 0:
                return False

            arr = (_AdapterInfo * num.value)()
            adl.ADL2_Adapter_AdapterInfo_Get(self._ctx, arr, ctypes.sizeof(arr))
            seen: set[tuple[int, int, str]] = set()
            for a in arr:
                name = a.strAdapterName.decode("utf-8", "ignore").strip()
                key = (a.iBusNumber, a.iDeviceNumber, name)
                if key in seen:
                    continue
                seen.add(key)
                pmlog = self._query(a.iAdapterIndex)
                if pmlog is None:
                    continue
                is_apu = name.lower() == "amd radeon(tm) graphics" or (
                    pmlog.sensors[PMLOG_TEMPERATURE_SOC].supported
                    and not pmlog.sensors[PMLOG_BOARD_POWER].supported
                    and not pmlog.sensors[PMLOG_TEMPERATURE_HOTSPOT].supported
                )
                if is_apu and self._apu_idx is None:
                    self._apu_idx = a.iAdapterIndex
                elif not is_apu and self._dgpu_idx is None:
                    self._dgpu_idx = a.iAdapterIndex
                    self._dgpu_name = name.replace("AMD Radeon ", "") if name else "Radeon GPU"

            self._ready = self._dgpu_idx is not None or self._apu_idx is not None
            return self._ready
        except Exception as exc:
            log.warning("AMD ADL init failed: %s", exc)
            return False

    def close(self) -> None:
        if self._adl and self._ctx:
            try:
                self._adl.ADL2_Main_Control_Destroy(self._ctx)
            except Exception:
                pass
        self._adl = None
        self._ctx = c_void_p()
        self._ready = False
        self._bufs.clear()

    def _query(self, adapter_idx: int) -> _PMLogDataOutput | None:
        if not self._adl or not self._ctx:
            return None
        out = _PMLogDataOutput()
        out.size = ctypes.sizeof(out)
        if self._adl.ADL2_New_QueryPMLogData_Get(self._ctx, adapter_idx, byref(out)) != 0:
            return None
        return out

    def read(self) -> dict[str, float | int | str]:
        res: dict[str, float | int | str] = {"gpu_name": self._dgpu_name}
        if not self._ready:
            return res
        if self._dgpu_idx is not None:
            pm = self._query(self._dgpu_idx)
            if pm:
                s = pm.sensors
                if s[PMLOG_BOARD_POWER].supported:
                    res["gpu_power_w"] = float(s[PMLOG_BOARD_POWER].value)
                elif s[PMLOG_ASIC_POWER].supported:
                    res["gpu_power_w"] = float(s[PMLOG_ASIC_POWER].value)
                if s[PMLOG_TEMPERATURE_EDGE].supported:
                    res["gpu_edge_temp_c"] = float(s[PMLOG_TEMPERATURE_EDGE].value)
                if s[PMLOG_TEMPERATURE_HOTSPOT].supported:
                    res["gpu_hotspot_temp_c"] = float(s[PMLOG_TEMPERATURE_HOTSPOT].value)
                if s[PMLOG_TEMPERATURE_MEM].supported:
                    res["gpu_mem_temp_c"] = float(s[PMLOG_TEMPERATURE_MEM].value)
                if s[PMLOG_INFO_ACTIVITY_GFX].supported:
                    res["gpu_load_pct"] = float(s[PMLOG_INFO_ACTIVITY_GFX].value)
                if s[PMLOG_FAN_RPM].supported:
                    res["gpu_fan_rpm"] = int(s[PMLOG_FAN_RPM].value)
                if s[PMLOG_CLK_GFXCLK].supported:
                    res["gpu_clock_mhz"] = int(s[PMLOG_CLK_GFXCLK].value)

        if self._apu_idx is not None:
            pm = self._query(self._apu_idx)
            if pm:
                s = pm.sensors
                if s[PMLOG_SOC_POWER].supported:
                    res["cpu_soc_power_w"] = float(s[PMLOG_SOC_POWER].value)
                # On AM5 Raphael CPUs, PMLog[17] (SOC_POWER) + PMLog[30]
                # (CORE/GFX_POWER) tracks total CPU package draw monotonically under load,
                # whereas PMLog[23] (ASIC_POWER) drops sharply under multi-core CPU load.
                if s[PMLOG_SOC_POWER].supported and s[PMLOG_GFX_POWER].supported:
                    res["cpu_power_w"] = float(s[PMLOG_SOC_POWER].value + s[PMLOG_GFX_POWER].value)
                elif s[PMLOG_ASIC_POWER].supported:
                    res["cpu_power_w"] = float(s[PMLOG_ASIC_POWER].value)
                if s[PMLOG_TEMPERATURE_SOC].supported:
                    res["cpu_temp_c"] = float(s[PMLOG_TEMPERATURE_SOC].value)
                elif s[PMLOG_TEMPERATURE_GFX].supported:
                    res["cpu_temp_c"] = float(s[PMLOG_TEMPERATURE_GFX].value)
        return res


class _CpuLoadReader:
    def __init__(self) -> None:
        self._k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._k32.GetSystemTimes.argtypes = [
            ctypes.POINTER(_FILETIME),
            ctypes.POINTER(_FILETIME),
            ctypes.POINTER(_FILETIME),
        ]
        self._k32.GetSystemTimes.restype = wintypes.BOOL
        self._prev: tuple[int, int, int] | None = None

    def read(self) -> float:
        idle, kernel, user = _FILETIME(), _FILETIME(), _FILETIME()
        if not self._k32.GetSystemTimes(byref(idle), byref(kernel), byref(user)):
            return 0.0
        cur = (_ft_to_int(idle), _ft_to_int(kernel), _ft_to_int(user))
        if self._prev is None:
            self._prev = cur
            return 0.0
        d_idle = cur[0] - self._prev[0]
        d_total = (cur[1] - self._prev[1]) + (cur[2] - self._prev[2])
        self._prev = cur
        if d_total <= 0:
            return 0.0
        busy = max(0.0, min(100.0, (1.0 - d_idle / float(d_total)) * 100.0))
        return busy


class PcStatsProvider:
    """Polls AMD ADL + Win32 CPU load + Ryujin III liquid/pump/fan sensors."""

    def __init__(
        self,
        driver=None,
        refresh_seconds: float = 2.5,
        history_len: int = 60,
        cooler_poll_interval: float | None = None,
    ) -> None:
        self.driver = driver
        self.refresh_seconds = max(0.25, float(refresh_seconds))
        self.history_len = max(16, int(history_len))
        self.cooler_poll_interval = (
            max(self.refresh_seconds, float(cooler_poll_interval))
            if cooler_poll_interval is not None
            else self.refresh_seconds
        )

        self._adl = _AmdAdlReader()
        self._cpu_load = _CpuLoadReader()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

        self._hist_total_w: deque[float] = deque(maxlen=self.history_len)
        self._hist_cpu_w: deque[float] = deque(maxlen=self.history_len)
        self._hist_gpu_w: deque[float] = deque(maxlen=self.history_len)
        self._hist_cpu_t: deque[float] = deque(maxlen=self.history_len)
        self._hist_gpu_t: deque[float] = deque(maxlen=self.history_len)
        self._hist_liq_t: deque[float] = deque(maxlen=self.history_len)
        self._last_cooler_poll = 0.0
        self._liquid_t = 0.0
        self._pump_rpm = 0
        self._vrm_rpm = 0
        self._data = PcStatsData()

    def get(self) -> PcStatsData:
        with self._lock:
            return self._data

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._adl.open()
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="PcStatsProvider", daemon=True)
        self._thread.start()

    def trigger_refresh(self) -> None:
        self._wake.set()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=2.0)
        self._adl.close()

    def fetch_once(self) -> PcStatsData:
        if not self._adl._ready:
            self._adl.open()
        adl_data = self._adl.read()
        cpu_load = self._cpu_load.read()

        now = time.monotonic()
        if self.driver is not None and (now - self._last_cooler_poll) >= self.cooler_poll_interval:
            self._last_cooler_poll = now
            try:
                lt, prpm, vrpm = self.driver.read_sensors()
                if lt is not None:
                    self._liquid_t = float(lt)
                if prpm is not None:
                    self._pump_rpm = int(prpm)
                if vrpm is not None:
                    self._vrm_rpm = int(vrpm)
            except Exception as exc:
                log.debug("Cooler sensor read failed: %s", exc)

        cpu_w = float(adl_data.get("cpu_power_w", 0.0))
        cpu_soc_w = float(adl_data.get("cpu_soc_power_w", 0.0))
        cpu_t = float(adl_data.get("cpu_temp_c", 0.0))
        gpu_w = float(adl_data.get("gpu_power_w", 0.0))
        gpu_edge_t = float(adl_data.get("gpu_edge_temp_c", 0.0))
        gpu_hot_t = float(adl_data.get("gpu_hotspot_temp_c", gpu_edge_t))
        gpu_mem_t = float(adl_data.get("gpu_mem_temp_c", 0.0))
        gpu_load = float(adl_data.get("gpu_load_pct", 0.0))
        gpu_fan = int(adl_data.get("gpu_fan_rpm", 0))
        gpu_clk = int(adl_data.get("gpu_clock_mhz", 0))
        total_w = cpu_w + gpu_w

        self._hist_total_w.append(total_w)
        self._hist_cpu_w.append(cpu_w)
        self._hist_gpu_w.append(gpu_w)
        self._hist_cpu_t.append(cpu_t)
        self._hist_gpu_t.append(gpu_edge_t if gpu_edge_t > 0 else gpu_hot_t)
        self._hist_liq_t.append(self._liquid_t)

        data = PcStatsData(
            cpu_name="CPU",
            cpu_power_w=cpu_w,
            cpu_soc_power_w=cpu_soc_w,
            cpu_temp_c=cpu_t,
            cpu_load_pct=cpu_load,
            gpu_name=str(adl_data.get("gpu_name", "GPU")),
            gpu_power_w=gpu_w,
            gpu_edge_temp_c=gpu_edge_t,
            gpu_hotspot_temp_c=gpu_hot_t,
            gpu_mem_temp_c=gpu_mem_t,
            gpu_load_pct=gpu_load,
            gpu_fan_rpm=gpu_fan,
            gpu_clock_mhz=gpu_clk,
            liquid_temp_c=self._liquid_t,
            pump_rpm=self._pump_rpm,
            vrm_fan_rpm=self._vrm_rpm,
            total_power_w=total_w,
            history_total_w=list(self._hist_total_w),
            history_cpu_w=list(self._hist_cpu_w),
            history_gpu_w=list(self._hist_gpu_w),
            history_cpu_temp=list(self._hist_cpu_t),
            history_gpu_temp=list(self._hist_gpu_t),
            history_liquid_temp=list(self._hist_liq_t),
            updated_at=time.time(),
            status="ok" if self._adl._ready else "no adl",
        )
        with self._lock:
            self._data = data
        return data

    def _run(self) -> None:
        while not self._stop.is_set():
            self.fetch_once()
            self._wake.wait(timeout=self.refresh_seconds)
            self._wake.clear()
            if self._stop.is_set():
                break
