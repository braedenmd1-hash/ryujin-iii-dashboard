"""Universal Windows Now Playing provider: SMTC metadata/art + pure Win32 WASAPI loopback FFT."""

from __future__ import annotations

import base64
import ctypes
import hashlib
import io
import json
import logging
import os
import queue
import re
import subprocess
import threading
import time
from ctypes import POINTER, Structure, byref, c_float, c_int, c_long, c_longlong, c_uint32, c_void_p, wintypes
from pathlib import Path

import numpy as np
from PIL import Image, ImageOps

from ryujin_dash.models import MediaData
from ryujin_dash.providers.lyrics import LyricsProvider

log = logging.getLogger("ryujin_dash.media")

_BRIDGE_SCRIPT = Path(__file__).with_name("smtc_bridge.ps1")

VK_MEDIA_NEXT_TRACK = 0xB0
VK_MEDIA_PREV_TRACK = 0xB1
VK_MEDIA_PLAY_PAUSE = 0xB3


class _GUID(Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_str(cls, s: str) -> "_GUID":
        s = s.strip("{}").replace("-", "")
        d1 = int(s[0:8], 16)
        d2 = int(s[8:12], 16)
        d3 = int(s[12:16], 16)
        d4 = (ctypes.c_ubyte * 8)(*[int(s[16 + i * 2 : 18 + i * 2], 16) for i in range(8)])
        return cls(d1, d2, d3, d4)


class _WAVEFORMATEX(Structure):
    _fields_ = [
        ("wFormatTag", wintypes.WORD),
        ("nChannels", wintypes.WORD),
        ("nSamplesPerSec", wintypes.DWORD),
        ("nAvgBytesPerSec", wintypes.DWORD),
        ("nBlockAlign", wintypes.WORD),
        ("wBitsPerSample", wintypes.WORD),
        ("cbSize", wintypes.WORD),
    ]


_CLSID_MMDeviceEnumerator = _GUID.from_str("BCDE0395-E52F-467C-8E3D-C4579291692E")
_IID_IMMDeviceEnumerator = _GUID.from_str("A95664D2-9614-4F35-A746-DE8DB63617E6")
_IID_IAudioMeterInformation = _GUID.from_str("C02216F6-8C67-4B5B-9D00-D008E73E0064")
_IID_IAudioEndpointVolume = _GUID.from_str("5CDF2C82-841E-4546-9722-0CF74078229A")
_IID_IAudioClient = _GUID.from_str("1CB9AD4C-DBFA-4C32-B178-C2F568A703B2")
_IID_IAudioCaptureClient = _GUID.from_str("C8ADBD64-E71E-48A0-A4DE-185C395CD317")
_AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
_AUDCLNT_BUFFERFLAGS_SILENT = 0x2


def _vcall(ptr: c_void_p, idx: int, restype, argtypes, *args):
    vtbl = ctypes.cast(ptr, POINTER(POINTER(c_void_p))).contents
    fn = ctypes.WINFUNCTYPE(restype, c_void_p, *argtypes)(vtbl[idx])
    return fn(ptr, *args)


def _com_release(ptr: c_void_p | None) -> None:
    if ptr and ptr.value:
        try:
            _vcall(ptr, 2, wintypes.ULONG, [])
        except Exception:
            pass


def _get_device_id(dev_ptr: c_void_p, ole32) -> str:
    """Return IMMDevice::GetId string, freeing the COM task memory safely."""
    if not dev_ptr or not dev_ptr.value:
        return ""
    id_ptr = c_void_p()
    try:
        hr = _vcall(dev_ptr, 5, c_long, [POINTER(c_void_p)], byref(id_ptr))
        if hr == 0 and id_ptr.value:
            return ctypes.wstring_at(id_ptr.value)
    except Exception:
        return ""
    finally:
        if id_ptr.value:
            try:
                ole32.CoTaskMemFree(id_ptr)
            except Exception:
                pass
    return ""


def _get_default_endpoint(enum_ptr: c_void_p, dev_ptr: c_void_p) -> int:
    """Prefer eMultimedia (role=1) for media apps, falling back to eConsole (role=0)."""
    hr = _vcall(enum_ptr, 4, c_long, [c_int, c_int, POINTER(c_void_p)], 0, 1, byref(dev_ptr))
    if hr == 0 and dev_ptr.value:
        return hr
    return _vcall(enum_ptr, 4, c_long, [c_int, c_int, POINTER(c_void_p)], 0, 0, byref(dev_ptr))


class _AudioSpectrumAnalyzer:
    """Perceptual AGC 12-band FFT analyzer for responsive bass/mid/treble reactivity."""

    def __init__(self, sample_rate: int = 48000, n_fft: int = 512) -> None:
        self.n_fft = int(n_fft)
        self.sample_rate = max(8000, int(sample_rate))
        self.window = np.hanning(self.n_fft).astype(np.float32)
        self.bin_edges = self._build_bin_edges(self.sample_rate, self.n_fft)
        self.tilt = (1.0 + np.arange(12, dtype=np.float32) * 0.24).astype(np.float32)
        self.smooth_spec = np.zeros(12, dtype=np.float32)
        self.smooth_peak = 0.0
        self.agc_ref = 0.08
        self.rms_ref = 0.02

    @staticmethod
    def _build_bin_edges(sample_rate: int, n_fft: int) -> np.ndarray:
        hz_per_bin = float(sample_rate) / float(n_fft)
        max_bin = n_fft // 2
        # 12 log-spaced bands across 40 Hz .. 12 kHz (0..2 bass, 3..7 mid/vocal, 8..11 treble)
        freqs = np.geomspace(40.0, min(12000.0, sample_rate * 0.45), 13)
        edges = np.clip(np.rint(freqs / hz_per_bin).astype(np.int32), 1, max_bin)
        # Guarantee monotonically increasing bins of width >= 1
        for i in range(1, len(edges)):
            if edges[i] <= edges[i - 1]:
                edges[i] = min(max_bin, edges[i - 1] + 1)
        return edges

    def set_sample_rate(self, sample_rate: int) -> None:
        sr = max(8000, int(sample_rate))
        if sr != self.sample_rate:
            self.sample_rate = sr
            self.bin_edges = self._build_bin_edges(sr, self.n_fft)

    def process(self, frame: np.ndarray | None, got_audio: bool, meter_peak: float = 0.0) -> dict:
        rms = 0.0
        if got_audio and frame is not None and len(frame) > 0:
            rms = float(np.sqrt(np.mean(np.square(frame, dtype=np.float32))))

        if not got_audio or frame is None or rms < 1.2e-4:
            self.smooth_spec *= 0.72
            self.smooth_spec[self.smooth_spec < 0.008] = 0.0
            self.agc_ref = max(0.028, self.agc_ref * 0.990)
            self.rms_ref = max(0.008, self.rms_ref * 0.990)
            self.smooth_peak *= 0.72
            if self.smooth_peak < 0.008:
                self.smooth_peak = 0.0
        else:
            if len(frame) != self.n_fft:
                buf = np.zeros(self.n_fft, dtype=np.float32)
                take = min(len(frame), self.n_fft)
                buf[-take:] = frame[-take:]
            else:
                buf = frame.astype(np.float32, copy=False)
            fft = np.abs(np.fft.rfft(buf * self.window))
            raw_bands = np.empty(12, dtype=np.float32)
            for i in range(12):
                lo, hi = int(self.bin_edges[i]), int(self.bin_edges[i + 1])
                if hi <= lo:
                    val = float(fft[lo]) if lo < len(fft) else 0.0
                else:
                    val = float(np.mean(fft[lo:hi]))
                raw_bands[i] = val * self.tilt[i]

            frame_ref = max(float(np.percentile(raw_bands, 85)), float(raw_bands.max()) * 0.72)
            if frame_ref > self.agc_ref:
                self.agc_ref = self.agc_ref * 0.82 + frame_ref * 0.18
            else:
                self.agc_ref = max(0.028, self.agc_ref * 0.990)

            if rms > self.rms_ref:
                self.rms_ref = self.rms_ref * 0.82 + rms * 0.18
            else:
                self.rms_ref = max(0.008, self.rms_ref * 0.990)

            norm = np.clip(raw_bands / max(0.028, self.agc_ref * 1.15), 0.0, 1.0)
            bands = np.power(norm, 0.72)
            alpha = np.where(bands > self.smooth_spec, 0.80, 0.36)
            self.smooth_spec = self.smooth_spec * (1.0 - alpha) + bands * alpha
            self.smooth_spec[self.smooth_spec < 0.008] = 0.0

            rms_norm = min(1.0, (rms / max(0.004, self.rms_ref)) ** 0.7)
            peak_val = max(float(self.smooth_spec.max()), rms_norm)
            if meter_peak > 0.005:
                peak_val = max(peak_val, min(1.0, float(meter_peak)))
            if peak_val > self.smooth_peak:
                self.smooth_peak = self.smooth_peak * 0.22 + peak_val * 0.78
            else:
                self.smooth_peak = self.smooth_peak * 0.64 + peak_val * 0.36

        spec = self.smooth_spec
        bass = float(0.55 * float(spec[0:3].max()) + 0.45 * float(spec[0:3].mean()))
        mid = float(0.55 * float(spec[3:8].max()) + 0.45 * float(spec[3:8].mean()))
        treble = float(0.55 * float(spec[8:12].max()) + 0.45 * float(spec[8:12].mean()))
        if bass < 0.008:
            bass = 0.0
        if mid < 0.008:
            mid = 0.0
        if treble < 0.008:
            treble = 0.0

        return {
            "peak": max(0.0, min(1.0, float(self.smooth_peak))),
            "bass": max(0.0, min(1.0, bass)),
            "mid": max(0.0, min(1.0, mid)),
            "treble": max(0.0, min(1.0, treble)),
            "spectrum": [float(v) for v in spec],
        }


def clean_audio_device_name(raw: str) -> str:
    """Extract a friendly short label from Windows audio endpoint names."""
    if not raw:
        return "Audio Output"
    s = raw.strip()
    m = re.match(r"^([^(]+?)\s*\((.+)\)\s*$", s)
    if m:
        prefix = m.group(1).strip()
        inside = m.group(2).strip()
        # Strip leading port numbers like "1 - XG27UCG"
        prefix_clean = re.sub(r"^\d+\s*[-–—]\s*", "", prefix).strip()
        generic_prefix = prefix_clean.lower() in (
            "headphones",
            "headset",
            "speakers",
            "speaker",
            "output",
            "digital audio",
            "line out",
            "earphones",
        )
        generic_inside = bool(
            re.search(r"(high definition audio|usb audio device|steam streaming|realtek\(r\) audio)", inside, re.IGNORECASE)
        )
        if generic_prefix or (not generic_inside and len(prefix_clean) <= 2):
            s = inside
        else:
            s = prefix_clean
    s = re.sub(r"\s*[-–—]\s*Find My\b.*$", "", s, flags=re.IGNORECASE)
    s = re.sub(r"^\d+\s*[-–—]\s*", "", s)
    s = re.sub(r"\s*\b(High Definition Audio Device|High Definition Audio|USB Audio|Stereo|Hands-Free.*)\b", "", s, flags=re.IGNORECASE)
    s = " ".join(s.split()).strip(" -–—")
    return s[:22] if s else raw[:22]


def normalize_source_app(app_id: str, title: str = "", subtitle: str = "") -> str:
    a = (app_id or "").lower()
    t = f"{title} {subtitle}".lower()
    if "spotify" in a:
        return "Spotify"
    if "applemusic" in a or "apple.music" in a or "itunes" in a:
        return "Apple Music"
    if "audible" in a:
        return "Audible"
    if "libby" in a:
        return "Libby"
    if "pocketcasts" in a or "pocket casts" in a:
        return "Pocket Casts"
    if "tidal" in a:
        return "Tidal"
    if "vlc" in a:
        return "VLC"
    if "mpv" in a:
        return "mpv"
    if "mpc-" in a or "mpc." in a:
        return "MPC"
    if "netflix" in a:
        return "Netflix"
    if "plex" in a:
        return "Plex"
    if "twitch" in a:
        return "Twitch"
    if "youtube music" in a or "youtubemusic" in a or "ytmdesktop" in a:
        return "YT Music"
    if "youtube" in a or "youtube" in t:
        return "YouTube"
    if "chrome" in a:
        return "Chrome"
    if "msedge" in a or "edge" in a:
        return "Edge"
    if "firefox" in a or "mozilla" in a:
        return "Firefox"
    if "brave" in a:
        return "Brave"
    if "opera" in a:
        return "Opera"
    # Fallback: take clean stem from AUMID or exe
    stem = re.split(r"[\\!.]", app_id or "")
    for part in stem:
        if part and part.lower() not in ("exe", "app", "com", "org", "net", "windows"):
            return part[:18].replace("_", " ").title()
    return "Media"


def classify_media_kind(
    source_app: str,
    playback_type: str,
    title: str,
    subtitle: str,
    genres: list[str],
    duration_s: float,
    art_aspect: float,
    is_playing: bool,
) -> tuple[str, bool]:
    """Return (media_kind, is_live) for universal Music / Audiobook / Video / Live detection."""
    src = source_app.lower()
    pb = (playback_type or "").lower()
    blob = " ".join([title, subtitle, " ".join(genres or [])]).lower()

    is_live = False
    if is_playing and (duration_s <= 0.0 or re.search(r"\b(live|livestream|radio)\b", src)):
        if duration_s <= 0.0:
            is_live = True

    if (
        src in ("audible", "libby", "pocket casts", "podcasts")
        or any(w in blob for w in ("audiobook", "chapter ", "podcast", "spoken word", "unabridged"))
        or (pb != "video" and not is_live and duration_s >= 1500.0)
    ):
        return "audiobook", False

    if (
        pb == "video"
        or src in ("vlc", "mpv", "mpc", "netflix", "twitch", "plex", "youtube")
        or (art_aspect > 1.38 and src not in ("spotify", "apple music", "tidal", "yt music"))
    ):
        return ("live", True) if is_live else ("video", is_live)

    if is_live:
        return "live", True
    return "music", False


def extract_cover_palette(
    art_bytes: bytes,
) -> tuple[tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]], float]:
    """Sample the visible 4:3 backdrop window for background-faithful (primary, secondary, highlight)."""
    import colorsys

    default_pal = ((196, 200, 208), (168, 174, 186), (242, 244, 248))
    if not art_bytes:
        return default_pal, 1.0
    try:
        with Image.open(io.BytesIO(art_bytes)) as img:
            w, h = img.size
            aspect = (w / float(h)) if h > 0 else 1.0
            rgb = img.convert("RGB")
            # Trim 4% outer margin so thin borders/letterbox lines don't skew colors.
            if w >= 32 and h >= 32:
                mx, my = int(w * 0.04), int(h * 0.04)
                rgb = rgb.crop((mx, my, w - mx, h - my))
            # Match _backdrop()'s visible 4:3 crop & centering.
            rgb = ImageOps.fit(rgb, (40, 30), Image.Resampling.BILINEAR, centering=(0.5, 0.56))
            arr = np.asarray(rgb, dtype=np.float32) / 255.0
            hsv = np.asarray(rgb.convert("HSV"), dtype=np.float32)  # H,S,V in 0..255
    except Exception:
        return default_pal, 1.0

    # Mirror _scrim visibility: emphasize the upper-middle window and gentle center weighting.
    ys = np.linspace(0.0, 1.0, 30)[:, None]
    xs = np.linspace(-1.0, 1.0, 40)[None, :]
    v_spatial = np.clip(0.35 + 0.65 * np.exp(-((ys - 0.36) / 0.34) ** 2), 0.25, 1.0)
    h_spatial = 1.0 - 0.30 * (xs ** 2)
    spatial = (v_spatial * h_spatial).ravel()

    hh = hsv[:, :, 0].ravel()
    ss = hsv[:, :, 1].ravel() / 255.0
    vv = hsv[:, :, 2].ravel() / 255.0
    rr = arr[:, :, 0].ravel()
    gg = arr[:, :, 1].ravel()
    bb = arr[:, :, 2].ravel()

    bright_w = np.clip((vv - 0.08) / 0.36, 0.0, 1.0) * np.clip((0.99 - vv) / 0.12, 0.18, 1.0)
    vis_w = spatial * bright_w
    chroma_w = vis_w * (0.12 + 0.88 * (ss ** 0.95))

    vis_mass = float(np.sum(vis_w))
    if vis_mass < 1e-3:
        return default_pal, aspect

    sat_mass = float(np.sum(vis_w * ss))
    r_m = float(np.sum(rr * vis_w)) / vis_mass
    g_m = float(np.sum(gg * vis_w)) / vis_mass
    b_m = float(np.sum(bb * vis_w)) / vis_mass
    h_bg, s_bg, v_bg = colorsys.rgb_to_hsv(r_m, g_m, b_m)

    if (sat_mass / vis_mass) < 0.12:
        # Genuinely monochrome, charcoal, silver, or subtle warm sepia — preserve exact neutral tint.
        s_keep = max(0.0, min(0.18, s_bg * 1.15))
        v_keep = max(0.72, min(0.88, v_bg * 0.55 + 0.48))
        pr, pg, pb = colorsys.hsv_to_rgb(h_bg, s_keep, v_keep)
        sr, sg, sb = colorsys.hsv_to_rgb((h_bg + 0.04) % 1.0, min(0.24, s_keep + 0.05), max(0.66, v_keep - 0.06))
        primary = (int(round(pr * 255)), int(round(pg * 255)), int(round(pb * 255)))
        secondary = (int(round(sr * 255)), int(round(sg * 255)), int(round(sb * 255)))
        highlight = (
            int(round(primary[0] * 0.35 + 255 * 0.65)),
            int(round(primary[1] * 0.35 + 255 * 0.65)),
            int(round(primary[2] * 0.35 + 255 * 0.65)),
        )
        return (primary, secondary, highlight), aspect

    # Circularly smoothed 24-bin hue histogram (15 deg/bin) weighted by visible area and chroma.
    bins = np.clip((hh / 256.0 * 24.0).astype(np.int32), 0, 23)
    raw_hist = np.zeros(24, dtype=np.float32)
    np.add.at(raw_hist, bins, chroma_w)
    hist = 0.25 * np.roll(raw_hist, 1) + 0.50 * raw_hist + 0.25 * np.roll(raw_hist, -1)
    dom_bin = int(np.argmax(hist))

    # Accept genuine dual-tone secondaries 30..180 deg away (bins 2..12).
    sec_bin = None
    best_score = hist[dom_bin] * 0.24
    for d in range(-11, 13):
        if abs(d) < 2:
            continue
        cand = (dom_bin + d) % 24
        if hist[cand] < best_score:
            continue
        c_mask = (bins == cand) | (bins == (cand - 1) % 24) | (bins == (cand + 1) % 24)
        cw = chroma_w * c_mask
        cw_sum = float(cw.sum())
        if cw_sum > 1e-4 and (float(np.sum(ss * cw)) / cw_sum) >= 0.24:
            best_score = hist[cand]
            sec_bin = cand

    def _bin_to_rgb(b_idx: int) -> tuple[int, int, int]:
        mask = (bins == b_idx) | (bins == (b_idx - 1) % 24) | (bins == (b_idx + 1) % 24)
        w_local = chroma_w.copy()
        w_local[~mask] = 0.0
        w_local[bins == b_idx] *= 2.0
        w_sum = float(w_local.sum())
        if w_sum > 0.05:
            ang = (hh / 256.0) * (2.0 * np.pi)
            h_mean = (float(np.arctan2(np.sum(np.sin(ang) * w_local), np.sum(np.cos(ang) * w_local))) / (2.0 * np.pi)) % 1.0
            s_mean = float(np.sum(ss * w_local)) / w_sum
            v_mean = float(np.sum(vv * w_local)) / w_sum
        else:
            h_mean = (b_idx + 0.5) / 24.0
            s_mean = s_bg
            v_mean = v_bg
        s_out = max(0.20, min(0.90, s_mean * 1.05))
        v_out = max(0.68, min(0.95, v_mean * 0.58 + 0.42))
        r, g, b = colorsys.hsv_to_rgb(h_mean, s_out, v_out)
        return (int(round(r * 255)), int(round(g * 255)), int(round(b * 255)))

    primary = _bin_to_rgb(dom_bin)
    secondary = _bin_to_rgb(sec_bin) if sec_bin is not None else primary
    highlight = (
        int(round(primary[0] * 0.35 + 255 * 0.65)),
        int(round(primary[1] * 0.35 + 255 * 0.65)),
        int(round(primary[2] * 0.35 + 255 * 0.65)),
    )
    return (primary, secondary, highlight), aspect


def _send_media_key(vk: int) -> None:
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.keybd_event.argtypes = [wintypes.BYTE, wintypes.BYTE, wintypes.DWORD, ctypes.c_size_t]
        user32.keybd_event.restype = None
        user32.keybd_event(vk, 0, 0, 0)
        time.sleep(0.02)
        user32.keybd_event(vk, 0, 2, 0)
    except Exception:
        pass


class MediaProvider:
    """Live SMTC media metadata/cover art + WASAPI loopback FFT + endpoint volume."""

    def __init__(self, poll_seconds: float = 0.16, media_cfg: dict | None = None,
                 events: queue.Queue[str] | None = None) -> None:
        media_cfg = media_cfg or {}
        self._ignore_apps = [str(x).strip().lower() for x in (media_cfg.get("ignore_apps") or []) if str(x).strip()]
        self._ignore_browser_short_clips_s = max(0.0, float(media_cfg.get("ignore_browser_short_clips_seconds", 45.0)))
        self.poll_seconds = max(0.1, float(poll_seconds))
        self._events = events
        self._spotify_controls = (0, {})
        self._refresh = threading.Event()
        self._button_thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._cmd_lock = threading.Lock()
        self._stop = threading.Event()
        self._smtc_thread: threading.Thread | None = None
        self._audio_thread: threading.Thread | None = None
        self._proc: subprocess.Popen[str] | None = None
        self._data = MediaData()
        self._cached_art_key = ""
        self._cached_art_bytes = b""
        self._cached_art_hash = ""
        self._cached_aspect = 1.0
        self._cached_palette = self._data.palette
        self._lyrics = None if media_cfg.get("player_only") else LyricsProvider()
        self._default_device_name = self._query_default_device_name()

    def _query_default_device_name(self) -> str:
        try:
            import sounddevice as sd

            for h in sd.query_hostapis():
                if "WASAPI" in str(h.get("name", "")).upper():
                    idx = int(h.get("default_output_device", -1))
                    if idx >= 0:
                        return clean_audio_device_name(str(sd.query_devices(idx).get("name", "")))
        except Exception:
            pass
        return "Audio Output"

    def get(self) -> MediaData:
        """Return a snapshot with smoothly interpolated live playback position."""
        now = time.time()
        with self._lock:
            d = self._data
            pos = d.position_s
            if d.is_playing and not d.is_live and d.duration_s > 0.0 and d.timeline_updated_at > 0.0:
                elapsed = max(0.0, now - d.timeline_updated_at)
                pos = max(0.0, min(d.duration_s, d.position_s + elapsed * max(0.25, d.playback_rate)))
            lyrics_status = d.lyrics_status
            lyrics_lines = d.lyrics_lines
            if self._lyrics is not None and d.active and d.media_kind == "music" and d.title:
                p_status, p_lines = self._lyrics.peek(d.artist, d.title)
                if p_status != "idle":
                    lyrics_status = p_status
                    lyrics_lines = p_lines
            return MediaData(
                active=d.active,
                is_playing=d.is_playing,
                playback_status=d.playback_status,
                media_kind=d.media_kind,
                title=d.title,
                artist=d.artist,
                album=d.album,
                subtitle=d.subtitle,
                source_app=d.source_app,
                position_s=pos,
                duration_s=d.duration_s,
                timeline_updated_at=d.timeline_updated_at,
                playback_rate=d.playback_rate,
                is_live=d.is_live,
                is_shuffle=d.is_shuffle,
                shuffle_enabled=d.shuffle_enabled,
                is_liked=d.is_liked,
                art_hash=d.art_hash,
                art_bytes=d.art_bytes,
                art_aspect=d.art_aspect,
                palette=d.palette,
                audio_device=d.audio_device,
                volume_pct=d.volume_pct,
                muted=d.muted,
                audio_peak=d.audio_peak,
                audio_bass=d.audio_bass,
                audio_mid=d.audio_mid,
                audio_treble=d.audio_treble,
                spectrum=list(d.spectrum),
                lyrics_lines=list(lyrics_lines),
                lyrics_status=lyrics_status,
                updated_at=d.updated_at,
                status=d.status,
            )

    def start(self) -> None:
        if not self._smtc_thread or not self._smtc_thread.is_alive():
            self._stop.clear()
            self._smtc_thread = threading.Thread(target=self._run_smtc, name="SmtcProvider", daemon=True)
            self._smtc_thread.start()
        if self._events is not None and not (self._button_thread and self._button_thread.is_alive()):
            self._button_thread = threading.Thread(target=self._watch_buttons, name="SpotifyButtons", daemon=True)
            self._button_thread.start()
        if not self._audio_thread or not self._audio_thread.is_alive():
            self._audio_thread = threading.Thread(target=self._run_wasapi, name="WasapiLoopback", daemon=True)
            self._audio_thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._refresh.set()
        if self._button_thread:
            self._button_thread.join(timeout=1.0)
        self._kill_bridge()
        if self._smtc_thread:
            self._smtc_thread.join(timeout=2.0)
        if self._audio_thread:
            self._audio_thread.join(timeout=2.0)

    def _watch_buttons(self) -> None:
        """Mirror presses only inside the foreground Spotify playback bar. Never replay clicks."""
        user = ctypes.WinDLL("user32")
        user.GetForegroundWindow.restype = wintypes.HWND
        user.GetAsyncKeyState.restype = ctypes.c_short
        point = wintypes.POINT()
        primary = 2 if user.GetSystemMetrics(23) else 1  # SM_SWAPBUTTON
        held = False
        while not self._stop.is_set():
            hwnd, buttons = self._spotify_controls
            if not buttons or not hwnd or user.GetForegroundWindow() != hwnd:
                held = False
                self._stop.wait(0.04 if buttons else 0.15)
                continue
            down = bool(user.GetAsyncKeyState(primary) & 0x8000)
            if down and not held and user.GetPhysicalCursorPos(byref(point)):
                self._button_press(buttons, point.x, point.y)
            held = down
            self._stop.wait(0.012)

    def _button_press(self, buttons, x, y) -> None:
        for name, (left, top, right, bottom) in buttons.items():
            if left <= x < right and top <= y < bottom:
                self._events.put_nowait("spotify_press_" + name)
                self._refresh.set()
                break

    def toggle_play_pause(self) -> None:
        threading.Thread(target=self._send_transport, args=("play_pause", VK_MEDIA_PLAY_PAUSE), daemon=True).start()

    def skip_next(self) -> None:
        threading.Thread(target=self._send_transport, args=("next", VK_MEDIA_NEXT_TRACK), daemon=True).start()

    def skip_prev(self) -> None:
        threading.Thread(target=self._send_transport, args=("prev", VK_MEDIA_PREV_TRACK), daemon=True).start()

    def toggle_shuffle(self) -> None:
        threading.Thread(target=self._send_transport, args=("toggle_shuffle", 0), daemon=True).start()

    def _send_transport(self, cmd: str, fallback_vk: int) -> None:
        resp = self._bridge_cmd(cmd)
        if fallback_vk and (not resp or not resp.get("ok")):
            _send_media_key(fallback_vk)
        self._refresh.set()

    def _start_bridge(self) -> bool:
        self._kill_bridge()
        try:
            creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            env = os.environ.copy()
            env["RYUJIN_MEDIA_IGNORE_APPS"] = ",".join(self._ignore_apps)
            env["RYUJIN_SHORT_CLIP_SECONDS"] = str(self._ignore_browser_short_clips_s)
            self._proc = subprocess.Popen(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(_BRIDGE_SCRIPT),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                bufsize=1,
                creationflags=creation_flags,
                env=env,
            )
            return True
        except Exception as exc:
            log.warning("Failed to launch SMTC bridge: %s", exc)
            self._proc = None
            return False

    def _kill_bridge(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.write("quit\n")
                    proc.stdin.flush()
            except Exception:
                pass
            try:
                proc.terminate()
                proc.wait(timeout=1.0)
            except Exception:
                pass

    def _bridge_cmd(self, cmd: str) -> dict | None:
        with self._cmd_lock:
            if self._proc is None or self._proc.poll() is not None:
                if not self._start_bridge():
                    return None
            assert self._proc is not None and self._proc.stdin and self._proc.stdout
            try:
                self._proc.stdin.write(cmd + "\n")
                self._proc.stdin.flush()
                line = self._proc.stdout.readline()
                if not line:
                    self._kill_bridge()
                    return None
                return json.loads(line)
            except Exception as exc:
                log.debug("SMTC bridge command '%s' failed: %s", cmd, exc)
                self._kill_bridge()
                return None

    def _should_ignore_session(self, app_id: str, app_name: str, dur_s: float, is_live: bool) -> bool:
        raw, name = app_id.lower(), app_name.lower()
        if any(entry in raw or entry in name for entry in self._ignore_apps):
            return True
        return (app_name in ("Chrome", "Edge", "Firefox", "Brave", "Opera")
                and not is_live and 0.0 < dur_s < self._ignore_browser_short_clips_s)

    def poll_smtc_once(self) -> None:
        resp = self._bridge_cmd("poll")
        self._spotify_controls = ((resp.get("spotify_hwnd"), resp.get("spotify_buttons") or {})
                                  if resp and resp.get("active") else (0, {}))
        now = time.time()
        if not resp or not resp.get("active"):
            self._cached_art_key = ""
            self._cached_art_bytes = b""
            self._cached_art_hash = ""
            self._cached_aspect = 1.0
            self._cached_palette, _ = extract_cover_palette(b"")
            with self._lock:
                d = self._data
                d.active = False
                d.is_playing = False
                d.playback_status = "Closed"
                d.media_kind = "idle"
                d.title = ""
                d.artist = ""
                d.album = ""
                d.subtitle = ""
                d.source_app = ""
                d.position_s = 0.0
                d.duration_s = 0.0
                d.is_live = False
                d.art_bytes = b""
                d.art_hash = ""
                d.art_aspect = 1.0
                d.palette = self._cached_palette
                d.is_shuffle = False
                d.shuffle_enabled = False
                d.is_liked = False
                d.audio_device = self._default_device_name
                d.lyrics_lines = []
                d.lyrics_status = "idle"
                d.updated_at = now
                d.status = "idle"
            return

        title = str(resp.get("title") or "").strip()
        artist = str(resp.get("artist") or resp.get("album_artist") or "").strip()
        album = str(resp.get("album") or "").strip()
        subtitle = str(resp.get("subtitle") or "").strip()

        art_key = str(resp.get("art_key") or "")
        key_changed = art_key != self._cached_art_key
        if resp.get("art_changed") or key_changed or (
            not self._cached_art_bytes and bool(resp.get("art_b64"))
        ):
            b64 = resp.get("art_b64") or ""
            raw = b""
            cached_hash = ""
            if b64:
                try:
                    raw = base64.b64decode(b64)
                except Exception:
                    raw = b""
            if raw:
                new_hash = cached_hash or hashlib.md5(raw).hexdigest()[:12]
                if new_hash != self._cached_art_hash or key_changed or not getattr(self, "_cached_palette", None):
                    self._cached_palette, self._cached_aspect = extract_cover_palette(raw)
                self._cached_art_bytes = raw
                self._cached_art_hash = new_hash
            else:
                self._cached_art_bytes = b""
                self._cached_art_hash = ""
                self._cached_aspect = 1.0
                self._cached_palette, _ = extract_cover_palette(b"")
            self._cached_art_key = art_key

        app_id = str(resp.get("app_id") or "")
        app_name = normalize_source_app(app_id, title, subtitle)
        pb_status = str(resp.get("playback_status") or "Paused")
        is_playing = pb_status.lower() == "playing"
        dur_s = max(0.0, float(resp.get("duration_s") or 0.0))
        pos_s = max(0.0, float(resp.get("position_s") or 0.0))
        tl_ts = float(resp.get("timeline_ts") or 0.0)
        if tl_ts <= 0.0 or (now - tl_ts) > 86400.0:
            tl_ts = now
        rate = float(resp.get("playback_rate") or 1.0)
        genres = list(resp.get("genres") or [])

        kind, is_live = classify_media_kind(
            app_name,
            str(resp.get("playback_type") or ""),
            title,
            subtitle,
            genres,
            dur_s,
            self._cached_aspect,
            is_playing,
        )

        active = bool(title or artist)
        if self._should_ignore_session(app_id, app_name, dur_s, is_live):
            active = is_playing = False
            pb_status = "Closed"
        if self._lyrics is not None and active and kind == "music" and title:
            l_status, l_lines = self._lyrics.request(artist, title, album, dur_s)
        else:
            l_status, l_lines = ("none" if active else "idle"), []

        with self._lock:
            d = self._data
            d.active = active
            d.is_playing = is_playing
            d.playback_status = pb_status
            d.media_kind = kind if d.active else "idle"
            d.title = title or app_name
            d.artist = artist or subtitle or album
            d.album = album
            d.subtitle = subtitle
            d.source_app = app_name
            d.position_s = pos_s
            d.duration_s = dur_s
            d.timeline_updated_at = tl_ts
            d.playback_rate = rate
            d.is_live = is_live
            d.is_shuffle = bool(resp.get("is_shuffle")) if active else False
            d.shuffle_enabled = bool(resp.get("shuffle_enabled")) if active else False
            d.is_liked = bool(resp.get("is_liked")) if active else False
            d.art_hash = self._cached_art_hash
            d.art_bytes = self._cached_art_bytes
            d.art_aspect = self._cached_aspect
            d.palette = self._cached_palette
            d.audio_device = self._default_device_name
            d.lyrics_lines = l_lines
            d.lyrics_status = l_status
            d.updated_at = now
            d.status = "ok" if active else "idle"

    def _run_smtc(self) -> None:
        while not self._stop.is_set():
            self._refresh.clear()
            started = time.monotonic()
            try:
                self.poll_smtc_once()
            except Exception:
                log.exception("Media poll failed, retrying on the next interval")
            delay = self.poll_seconds if self._spotify_controls[0] else max(self.poll_seconds, 0.25)
            self._refresh.wait(max(0.04, delay - (time.monotonic() - started)))

    def _run_wasapi(self) -> None:
        """Pure Win32 COM WASAPI loopback FFT + endpoint volume monitor."""
        ole32 = ctypes.WinDLL("ole32")
        ole32.CoInitializeEx.argtypes = [c_void_p, wintypes.DWORD]
        ole32.CoInitializeEx.restype = c_long
        ole32.CoCreateInstance.argtypes = [POINTER(_GUID), c_void_p, wintypes.DWORD, POINTER(_GUID), POINTER(c_void_p)]
        ole32.CoCreateInstance.restype = c_long
        ole32.CoTaskMemFree.argtypes = [c_void_p]
        ole32.CoInitializeEx(None, 0)

        n_fft = 512
        ring = np.zeros(n_fft, dtype=np.float32)
        analyzer = _AudioSpectrumAnalyzer(sample_rate=48000, n_fft=n_fft)

        last_dev_check = 0.0
        last_vol_check = 0.0

        while not self._stop.is_set():
            enum_ptr = c_void_p()
            dev_ptr = c_void_p()
            ac_ptr = c_void_p()
            cap_ptr = c_void_p()
            meter_ptr = c_void_p()
            vol_ptr = c_void_p()
            wfx_ptr = c_void_p()
            started = False
            active_dev_id = ""

            try:
                hr = ole32.CoCreateInstance(
                    byref(_CLSID_MMDeviceEnumerator), None, 23, byref(_IID_IMMDeviceEnumerator), byref(enum_ptr)
                )
                if hr != 0:
                    time.sleep(2.0)
                    continue
                if _get_default_endpoint(enum_ptr, dev_ptr) != 0:
                    time.sleep(2.0)
                    continue
                active_dev_id = _get_device_id(dev_ptr, ole32)
                self._default_device_name = self._query_default_device_name()

                _vcall(
                    dev_ptr,
                    3,
                    c_long,
                    [POINTER(_GUID), wintypes.DWORD, c_void_p, POINTER(c_void_p)],
                    byref(_IID_IAudioMeterInformation),
                    23,
                    None,
                    byref(meter_ptr),
                )
                _vcall(
                    dev_ptr,
                    3,
                    c_long,
                    [POINTER(_GUID), wintypes.DWORD, c_void_p, POINTER(c_void_p)],
                    byref(_IID_IAudioEndpointVolume),
                    23,
                    None,
                    byref(vol_ptr),
                )

                hr_ac = _vcall(
                    dev_ptr,
                    3,
                    c_long,
                    [POINTER(_GUID), wintypes.DWORD, c_void_p, POINTER(c_void_p)],
                    byref(_IID_IAudioClient),
                    23,
                    None,
                    byref(ac_ptr),
                )
                if hr_ac != 0:
                    time.sleep(1.5)
                    continue
                if _vcall(ac_ptr, 8, c_long, [POINTER(c_void_p)], byref(wfx_ptr)) != 0:
                    time.sleep(1.5)
                    continue
                wfx = ctypes.cast(wfx_ptr, POINTER(_WAVEFORMATEX)).contents
                ch = max(1, int(wfx.nChannels))
                bits = int(wfx.wBitsPerSample)
                sr = max(8000, int(wfx.nSamplesPerSec))
                analyzer.set_sample_rate(sr)
                ring[:] = 0.0

                hr_i = _vcall(
                    ac_ptr,
                    3,
                    c_long,
                    [c_int, wintypes.DWORD, c_longlong, c_longlong, c_void_p, c_void_p],
                    0,
                    _AUDCLNT_STREAMFLAGS_LOOPBACK,
                    1_000_000,
                    0,
                    wfx_ptr,
                    None,
                )
                if hr_i != 0:
                    time.sleep(1.5)
                    continue
                if _vcall(
                    ac_ptr, 14, c_long, [POINTER(_GUID), POINTER(c_void_p)], byref(_IID_IAudioCaptureClient), byref(cap_ptr)
                ) != 0:
                    time.sleep(1.5)
                    continue
                if _vcall(ac_ptr, 10, c_long, []) != 0:
                    time.sleep(1.5)
                    continue
                started = True
                last_dev_check = time.monotonic()

                while not self._stop.is_set():
                    got_audio = False
                    while not self._stop.is_set():
                        pkt_frames = c_uint32(0)
                        hr_n = _vcall(cap_ptr, 5, c_long, [POINTER(c_uint32)], byref(pkt_frames))
                        if hr_n != 0:
                            raise RuntimeError(f"WASAPI disconnected: {hex(hr_n & 0xFFFFFFFF)}")
                        if pkt_frames.value == 0:
                            break
                        data_ptr = c_void_p()
                        num_frames = c_uint32(0)
                        flags = wintypes.DWORD(0)
                        hr_g = _vcall(
                            cap_ptr,
                            3,
                            c_long,
                            [POINTER(c_void_p), POINTER(c_uint32), POINTER(wintypes.DWORD), POINTER(c_longlong), POINTER(c_longlong)],
                            byref(data_ptr),
                            byref(num_frames),
                            byref(flags),
                            None,
                            None,
                        )
                        if hr_g != 0:
                            raise RuntimeError("GetBuffer failed")
                        nf = int(num_frames.value)
                        if nf > 0 and data_ptr.value and not (flags.value & _AUDCLNT_BUFFERFLAGS_SILENT):
                            mono = None
                            if bits == 32:
                                raw = np.ctypeslib.as_array(
                                    ctypes.cast(data_ptr, POINTER(c_float)), shape=(nf * ch,)
                                )
                                mono = raw.reshape(nf, ch).mean(axis=1)
                            elif bits == 16:
                                raw16 = np.ctypeslib.as_array(
                                    ctypes.cast(data_ptr, POINTER(ctypes.c_int16)), shape=(nf * ch,)
                                )
                                mono = raw16.reshape(nf, ch).mean(axis=1).astype(np.float32) / 32768.0
                            if mono is not None:
                                take = min(nf, n_fft)
                                ring = np.roll(ring, -take)
                                ring[-take:] = mono[-take:]
                                got_audio = True
                        _vcall(cap_ptr, 4, c_long, [c_uint32], num_frames)

                    meter_peak = 0.0
                    if meter_ptr.value:
                        pv = c_float(0.0)
                        if _vcall(meter_ptr, 3, c_long, [POINTER(c_float)], byref(pv)) == 0:
                            meter_peak = float(pv.value)

                    metrics = analyzer.process(ring, got_audio=got_audio, meter_peak=meter_peak)

                    now = time.monotonic()
                    vol_pct = None
                    muted = None
                    if vol_ptr.value and (now - last_vol_check) >= 0.35:
                        last_vol_check = now
                        vs = c_float(0.0)
                        mu = wintypes.BOOL(0)
                        if _vcall(vol_ptr, 9, c_long, [POINTER(c_float)], byref(vs)) == 0:
                            vol_pct = int(round(max(0.0, min(1.0, float(vs.value))) * 100.0))
                        if _vcall(vol_ptr, 15, c_long, [POINTER(wintypes.BOOL)], byref(mu)) == 0:
                            muted = bool(mu.value)

                    if (now - last_dev_check) >= 1.0:
                        last_dev_check = now
                        chk_dev = c_void_p()
                        try:
                            if _get_default_endpoint(enum_ptr, chk_dev) == 0:
                                cur_id = _get_device_id(chk_dev, ole32)
                                if cur_id and active_dev_id and cur_id != active_dev_id:
                                    log.info("Default audio output switched; rebinding WASAPI loopback.")
                                    self._default_device_name = self._query_default_device_name()
                                    break
                        finally:
                            _com_release(chk_dev)
                        self._default_device_name = self._query_default_device_name()

                    with self._lock:
                        d = self._data
                        d.audio_peak = metrics["peak"]
                        d.audio_bass = metrics["bass"]
                        d.audio_mid = metrics["mid"]
                        d.audio_treble = metrics["treble"]
                        d.spectrum = metrics["spectrum"]
                        d.audio_device = self._default_device_name
                        if vol_pct is not None:
                            d.volume_pct = vol_pct
                        if muted is not None:
                            d.muted = muted

                    time.sleep(0.025)
            except Exception as exc:
                log.debug("WASAPI loopback cycle reset: %s", exc)
                time.sleep(1.0)
            finally:
                if started and ac_ptr.value:
                    try:
                        _vcall(ac_ptr, 11, c_long, [])
                    except Exception:
                        pass
                if wfx_ptr.value:
                    ole32.CoTaskMemFree(wfx_ptr)
                _com_release(cap_ptr)
                _com_release(ac_ptr)
                _com_release(vol_ptr)
                _com_release(meter_ptr)
                _com_release(dev_ptr)
                _com_release(enum_ptr)
