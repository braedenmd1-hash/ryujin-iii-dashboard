"""Shared dataclasses for media playback, interaction, and player state."""

from __future__ import annotations

from dataclasses import dataclass, field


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
    is_shuffle: bool = False
    shuffle_enabled: bool = False
    is_liked: bool = False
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
    media: MediaData = field(default_factory=MediaData)
    brightness: int = 100
    orientation: int = 0
    fps_actual: float = 0.0
