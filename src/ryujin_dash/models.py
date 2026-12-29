"""Shared dataclasses for telemetry, weather, AI usage, interaction, and dashboard state."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class WeatherHourly:
    time_label: str = "--:--"
    temp_c: float = 0.0
    weather_code: int = 0
    precip_prob: int = 0


@dataclass
class WeatherDaily:
    day_label: str = "---"
    temp_max_c: float = 0.0
    temp_min_c: float = 0.0
    weather_code: int = 0
    precip_prob: int = 0


@dataclass
class WeatherData:
    city: str = "Loading..."
    region: str = ""
    temp_c: float = 0.0
    feels_like_c: float = 0.0
    humidity_pct: int = 0
    wind_kph: float = 0.0
    weather_code: int = 0
    condition: str = "Syncing"
    is_day: bool = True
    precip_prob: int = 0
    uv_index: float = 0.0
    hourly: list[WeatherHourly] = field(default_factory=list)
    daily: list[WeatherDaily] = field(default_factory=list)
    updated_at: float = 0.0
    status: str = "loading"


@dataclass
class QuotaWindow:
    label: str = ""
    remaining_pct: float = 0.0
    used_pct: float = 0.0
    resets_at: float | None = None
    reset_text: str = "--"


@dataclass
class AiUsageData:
    chatgpt_plan: str = "Plus"
    chatgpt_5h: QuotaWindow = field(default_factory=lambda: QuotaWindow(label="5H"))
    chatgpt_weekly: QuotaWindow = field(default_factory=lambda: QuotaWindow(label="7D"))
    chatgpt_today_tokens: int = 0
    chatgpt_session_tokens: int = 0
    chatgpt_status: str = "loading"
    gemini_5h: QuotaWindow = field(default_factory=lambda: QuotaWindow(label="5H"))
    gemini_weekly: QuotaWindow = field(default_factory=lambda: QuotaWindow(label="7D"))
    gemini_3p_5h: QuotaWindow = field(default_factory=lambda: QuotaWindow(label="3P 5H"))
    gemini_3p_weekly: QuotaWindow = field(default_factory=lambda: QuotaWindow(label="3P 7D"))
    gemini_today_tokens: int = 0
    gemini_status: str = "loading"
    combined_today_tokens: int = 0
    updated_at: float = 0.0


@dataclass
class PcStatsData:
    cpu_name: str = "CPU"
    cpu_power_w: float = 0.0
    cpu_soc_power_w: float = 0.0
    cpu_temp_c: float = 0.0
    cpu_load_pct: float = 0.0
    gpu_name: str = "GPU"
    gpu_power_w: float = 0.0
    gpu_edge_temp_c: float = 0.0
    gpu_hotspot_temp_c: float = 0.0
    gpu_mem_temp_c: float = 0.0
    gpu_load_pct: float = 0.0
    gpu_fan_rpm: int = 0
    gpu_clock_mhz: int = 0
    liquid_temp_c: float = 0.0
    pump_rpm: int = 0
    vrm_fan_rpm: int = 0
    total_power_w: float = 0.0
    history_total_w: list[float] = field(default_factory=list)
    history_cpu_w: list[float] = field(default_factory=list)
    history_gpu_w: list[float] = field(default_factory=list)
    history_cpu_temp: list[float] = field(default_factory=list)
    history_gpu_temp: list[float] = field(default_factory=list)
    history_liquid_temp: list[float] = field(default_factory=list)
    updated_at: float = 0.0
    status: str = "loading"


@dataclass
class ShelfAlbum:
    album_id: str
    title: str
    artist: str
    year: int = 0
    art_hash: str = ""
    art_bytes: bytes = b""
    card_color: tuple[int, int, int] = (36, 36, 40)
    on_card_color: tuple[int, int, int] = (255, 255, 255)
    deep_color: tuple[int, int, int] = (28, 28, 32)
    dark_text: bool = False
    track_count: int = 10
    is_seed: bool = False


@dataclass
class MediaData:
    active: bool = False
    is_playing: bool = False
    playback_status: str = "Closed"
    media_kind: str = "idle"  # "music", "audiobook", "video", "live", "idle"
    title: str = ""
    artist: str = ""
    album: str = ""
    subtitle: str = ""
    source_app: str = ""
    position_s: float = 0.0
    duration_s: float = 0.0
    timeline_updated_at: float = 0.0
    playback_rate: float = 1.0
    is_live: bool = False
    art_hash: str = ""
    art_bytes: bytes = b""
    art_aspect: float = 1.0
    palette: tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int]] = (
        (110, 128, 245),
        (218, 92, 168),
        (244, 246, 250),
    )
    audio_device: str = ""
    volume_pct: int = 0
    muted: bool = False
    audio_peak: float = 0.0
    audio_bass: float = 0.0
    audio_mid: float = 0.0
    audio_treble: float = 0.0
    spectrum: list[float] = field(default_factory=lambda: [0.0] * 12)
    lyrics_lines: list[tuple[float, str]] = field(default_factory=list)
    lyrics_status: str = "idle"  # "idle", "loading", "ok", "none"
    shelf_albums: list[ShelfAlbum] = field(default_factory=list)
    shelf_active_index: int = 0
    updated_at: float = 0.0
    status: str = "idle"


@dataclass
class InteractionState:
    sub_view: int = 0
    pulse_t: float = -10.0
    scroll_offset: float = 0.0
    last_action: str = ""
    last_action_t: float = -10.0


@dataclass
class DashboardState:
    weather: WeatherData = field(default_factory=WeatherData)
    ai_usage: AiUsageData = field(default_factory=AiUsageData)
    pc_stats: PcStatsData = field(default_factory=PcStatsData)
    media: MediaData = field(default_factory=MediaData)
    brightness: int = 100
    orientation: int = 0
    fps_actual: float = 0.0
