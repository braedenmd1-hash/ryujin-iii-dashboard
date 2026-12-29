<div align="center">

# ROG Ryujin III — Audio Player & AIO LCD Dashboard

**An audio-reactive Samsung One UI–inspired Now Playing bar and 4-page matte hardware dashboard for the 3.5" (`320×240`) LCD on the ASUS ROG Ryujin III 240 / 360 AIO liquid cooler — built for Windows with zero Armoury Crate required.**

[![Showcase Site](https://img.shields.io/badge/Live%20Site-GitHub%20Pages-3b82f6?style=flat-square)](https://braedenmd1-hash.github.io/ryujin-iii-dashboard/)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%2F11-0f172a?style=flat-square)](#quick-start)
[![Python](https://img.shields.io/badge/Python-3.10%2B-1e293b?style=flat-square)](#quick-start)
[![Hardware](https://img.shields.io/badge/ROG%20Ryujin%20III-0x0B05%3A0x1AA2-b91c1c?style=flat-square)](#hardware-compatibility--safety)
[![License: MIT](https://img.shields.io/badge/License-MIT-15803d?style=flat-square)](LICENSE)

<br>

<img src="docs/assets/audio_player_wave.gif" alt="ROG Ryujin III live audio-reactive Samsung One UI waveform player" width="440">

<p><sub>Real frame-by-frame output captured from the Python renderer at 20 FPS · <a href="https://braedenmd1-hash.github.io/ryujin-iii-dashboard/"><b>View the GitHub Pages Showcase →</b></a></sub></p>

</div>

---

## Audio-Reactive Now Playing Bar

Designed specifically for the Ryujin III's compact `320×240` IPS screen — no bloated browser engine, no Armoury Crate, ~`1 ms` per frame in pure Pillow + NumPy.

- **Multi-plane overlapping silk waveform** — Deep jewel-tinted rear silhouettes, crisp interlocking foreground crests with subtle sheen, a flanking main-beat companion wing, and a glowing white inner root core inspired by Samsung's One UI media bar.
- **40 Hz WASAPI loopback FFT + beat tracking** — Four specialized musical voices (kick/sub-bass, lead vocal/pitch, snare/percussion, high-pitch shimmer) driven by critically-damped 2nd-order springs with asymmetric fast-beat envelope recovery (`90–170+ BPM`) and tempo-aware main-beat detection.
- **White-core anti-bounce & white-noise immunity** — Peak-hold asymmetric damping keeps the luminous white core calm between periodic beats, while 12-band Wiener spectral flatness prevents random jumps during continuous white/pink noise.
- **Background-faithful pointer & 35+ curated color combos** — Samples the visible 4:3 backdrop window matching the player scrim (ignoring tiny corner logos and off-screen 16:9 sidebars). Preserves true platinum silver for B&W covers, warm champagne for sepia, honors genuine dual-tone covers up to `180°` (like Blue + Gold), and maps single-hue covers across 8 curated hue families with zero neon-green leaks.
- **Universal Windows media support (SMTC)** — Works automatically with Spotify, YouTube, Apple Music, Audiobooks/Podcasts (`1.5×`, `HH:MM:SS`), Video (`16:9`), and Live streams.
- **3 sub-views** — `PLAYER` (flowing wave bar + continuous circular marquee + media-key transport ripple feedback), `LYRICS` (synced scrolling lyrics), and `AUDIO` (12-band live WASAPI spectrum meter + endpoint volume/device).

<p align="center">
  <img src="docs/assets/hero_showcase.png" alt="Six album-art color harmonies on the ROG Ryujin III media player" width="100%">
</p>

---

## Full 4-Page AIO Dashboard

Switch between pages anytime from global Windows hotkeys or the pure Win32 system tray icon. Auto-switches to **Now Playing** when media starts playing and cleanly returns when paused/closed.

<p align="center">
  <img src="docs/assets/dashboard_pages.png" alt="All four dashboard pages: Now Playing, System Stats, Weather, and AI Quota" width="760">
</p>

| Page | Sub-Views | Highlights |
| --- | --- | --- |
| **Now Playing** | `PLAYER` · `LYRICS` · `AUDIO` | Universal SMTC, 40 Hz WASAPI FFT wave bar, smooth seek slide, synced lyrics, 12-band spectrum, optional Spotify queue |
| **PC Stats** | `OVERVIEW` · `THERMALS` · `POWER` | Non-admin CPU/GPU power & temps (via ADL on AMD + system sensors), Ryujin III liquid temp, pump RPM, and VRM fan RPM |
| **Weather** | `NOW` · `HOURLY` · `OUTLOOK` | Live Open-Meteo telemetry with `FEELS`, `WIND`, `RAIN`, `UV`, hourly curve, and 4-day range bars |
| **AI Usage** | `OVERVIEW` · `CHATGPT` · `GEMINI` | Local ChatGPT/Codex session & Gemini/Antigravity CLI quota tracking with combined daily token totals |

Also included:
- **Centered 1 px burn-in protection** — Zero-mean alternating pixel shift with edge-pixel replication (no black seams).
- **Pure Win32 system tray icon** — Zero extra GUI dependencies; left- or right-click for page jumps, playback controls, brightness `±10%`, live toggles, config, and logs.
- **Optional desktop preview** — Test every animation and hotkey on your monitor without plugging in a cooler (`--preview`).
- **Per-app media filtering** — Priority apps, ignore list, and short browser-clip filter in `config.json`.

---

## Global Keyboard Shortcuts

Works globally anywhere in Windows (and with bare keys when `--preview` is focused):

| Shortcut | Action |
| --- | --- |
| `Ctrl + Alt + →` / `←` | Next / previous page |
| `Ctrl + Alt + ↑` / `↓` | Cycle sub-views inside the current page |
| `Ctrl + Alt + Space` | Play / Pause (Now Playing) or refresh |
| `Ctrl + Alt + ,` / `.` | Previous / Next media track |
| `Ctrl + Alt + 1 / 2 / 3 / 4` | Jump to Weather / AI Usage / PC Stats / Now Playing |
| `Ctrl + Alt + [` / `]` | Brightness down / up (10% steps) |
| `Ctrl + Alt + R` | Rotate screen (`0°` / `90°` / `180°` / `270°`) |
| `Ctrl + Alt + Q` | Quit dashboard cleanly |

---

## Hardware Compatibility & Safety

- **Tested hardware:** ASUS **ROG Ryujin III 240** (`VID 0x0B05`, `PID 0x1AA2`, `320×240` BGR888 IPS LCD, FW `AURJ2-S750-0108`). Other `320×240` Ryujin III variants sharing the same protocol can configure `device.vid` / `device.pid` in `config.json`.
- **Display-only USB control (safe with FanControl):** This app **only streams LCD frame packets** and reads passive cooler telemetry. It **never** overrides pump or fan curves (it never sends `EC 1A` control writes), so BIOS curves and tools like **FanControl** stay completely untouched.
- **Zero Armoury Crate dependency:** Talks directly to the cooler over Windows HID/USB bulk endpoints.

---

## Quick Start

```powershell
# 1. Clone the repository
git clone https://github.com/braedenmd1-hash/ryujin-iii-dashboard.git
cd ryujin-iii-dashboard

# 2. Install Python dependencies (Python 3.10+)
py -3 -m pip install -r requirements.txt

# 3. Create your local config (optional — falls back to config.example.json automatically)
copy config.example.json config.json

# 4. Preview on your desktop without hardware
.\Start-RyujinDashboard-Preview.bat

# 5. Run live on your ROG Ryujin III LCD
.\Start-RyujinDashboard.bat
```

### Optional Helpers
- **Run silently in the background:** `Start-RyujinDashboard-Background.bat`
- **Auto-start at Windows logon:** `Install-Autostart.bat` (creates Scheduled Task `RyujinIIIDashboard`)
- **Stop background instance:** `Stop-RyujinDashboard.bat`
- **Remove auto-start:** `Uninstall-Autostart.bat`
- **Spotify queue login (optional):** add your own Spotify app `client_id` to `config.json`, then run `Connect-SpotifyQueue.bat` *(requires Spotify Premium for queue endpoints)*.

---

## Configuration

Edit `config.json` (git-ignored) to customize:
- `device` — `vid`, `pid`, `target_fps`, `brightness`, `orientation`
- `burn_in_protection` — `enabled`, `max_shift_px`, `interval_seconds`
- `media` — `auto_switch_on_play`, `smooth_seek`, `priority_apps`, `ignore_apps`, `ignore_browser_short_clips_seconds`
- `weather` — `city` (blank = auto-detect), `units` (`"C"` or `"F"`), `refresh_seconds`
- `ai_usage` — optional `agy_cli_path` and `codex_sessions_dir`
- `hotkeys` — customize modifier and every shortcut key

---

## License

Released under the [MIT License](LICENSE).
