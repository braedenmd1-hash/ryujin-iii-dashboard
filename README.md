<div align="center">

# Ryujin Audio Player — Reactive Now Playing for External Screens

**A Samsung One UI–inspired, audio-reactive Now Playing bar built for the ASUS ROG Ryujin III AIO LCD, secondary HDMI/USB-C mini-displays, Turing Smart Screen / TURZX 3.5" panels, and any phone/tablet/OBS browser screen.**

[![Showcase Site](https://img.shields.io/badge/Live%20Site-GitHub%20Pages-3b82f6?style=flat-square)](https://braedenmd1-hash.github.io/ryujin-iii-dashboard/)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%2F11-0f172a?style=flat-square)](#install--external-screen-setup)
[![Python](https://img.shields.io/badge/Python-3.10%2B-1e293b?style=flat-square)](#install--external-screen-setup)
[![Displays](https://img.shields.io/badge/Screens-Ryujin%20III%20%7C%20HDMI%20%7C%20Turing%20%7C%20Web-b91c1c?style=flat-square)](#supported-external-screens)
[![License: MIT](https://img.shields.io/badge/License-MIT-15803d?style=flat-square)](LICENSE)

<br>

<img src="docs/assets/audio_player_wave.gif" alt="Live audio-reactive Samsung One UI waveform player" width="440">

<p><sub>Real frame-by-frame output captured from the Python renderer at 20 FPS · <a href="https://braedenmd1-hash.github.io/ryujin-iii-dashboard/"><b>View the GitHub Pages Showcase →</b></a></sub></p>

</div>

---

## Highlights

Built specifically for compact external screens — no heavy browser engine, no Armoury Crate, ~`1 ms` per frame in pure Pillow + NumPy.

- **Multi-plane overlapping silk waveform** — Deep jewel-tinted rear silhouettes, crisp interlocking foreground crests with subtle sheen, a flanking main-beat companion wing, and a glowing white inner root core.
- **40 Hz WASAPI loopback FFT + beat physics** — Four specialized musical voices (kick/sub-bass, lead vocal/pitch, snare/percussion, high-pitch shimmer) driven by critically-damped 2nd-order springs, asymmetric fast-beat recovery (`90–170+ BPM`), and weighted tempo consensus.
- **White-core anti-bounce & white-noise immunity** — Peak-hold asymmetric damping keeps the white inner core calm between periodic beats, while 12-band Wiener spectral flatness prevents random jumps during continuous white/pink noise.
- **Background-faithful pointer & 35+ curated color combos** — Samples the visible 4:3 backdrop window matching the player scrim (ignoring tiny corner logos and off-screen 16:9 sidebars). Preserves pearl platinum for B&W covers, warm champagne for sepia, honors genuine dual-tone covers up to `180°` (like Blue + Gold), and maps single-hue covers across 8 harmonic families with zero neon-green leaks.
- **Universal Windows media support (SMTC)** — Works automatically with Spotify, YouTube, Apple Music, Audiobooks/Podcasts (`1.5×`, `HH:MM:SS`), Video (`16:9`), and Live streams.
- **Paused shows stay on screen.** Playing videos take precedence over paused videos, followed by music. Stop or close the show to return to music. For browsers that report video as music, sessions of at least ten minutes count as video.
- **Like and Shuffle indicators.** The check mirrors Spotify’s saved indicator, which can also mean the track is in another playlist. A dot appears under Shuffle when it is active. The dashboard reads Windows shuffle status and checks the English Spotify desktop playback bar when accessible. While Spotify is in front, the dashboard checks pointer presses against those five buttons locally to animate the matching control. It never replays the click. Windows must expose shuffle control for the tray toggle to work.
- **Built-in burn-in protection & tray controls** — Centered 1 px edge-replicated pixel shift + zero-dependency Win32 system tray icon.

<p align="center">
  <img src="docs/assets/hero_showcase.png" alt="Starboy, Midnight City, Birds of a Feather, Dreams, Do I Wanna Know? and Kill Bill on the dashboard" width="100%">
</p>

---

## Three Live Views (`PLAYER` · `LYRICS` · `AUDIO`)

Switch views anytime with global hotkeys or the system tray icon:

<p align="center">
  <img src="docs/assets/player_views.png" alt="M83’s Midnight City in the player, lyrics and spectrum views" width="100%">
</p>

| View | Shortcut | What It Shows |
| --- | --- | --- |
| **Player** | `Ctrl + Alt + 1` | Multi-plane reactive wave progress bar, continuous circular title marquee, smooth seek slide, track-end taper, and media-key transport ripple feedback |
| **Lyrics** | `Ctrl + Alt + 2` | Synced scrolling lyrics over the dimmed ambient cover |
| **Audio Spectrum** | `Ctrl + Alt + 3` | Live 12-band WASAPI loopback spectrum meter with output device & volume |

When no media session is open, it settles cleanly into a minimal matte **`NO MEDIA`** sine-wave standby screen.

---

## Supported External Screens

One guided installer sets up any of these five display backends:

| Backend | `--display` | Connection & Notes |
| --- | --- | --- |
| **ASUS ROG Ryujin III 240 / 360** | `ryujin_iii` | Direct USB/HID (`0x0B05:0x1AA2`, plus White `0x1ADA` & EVA-02 `0x1ADE`). Display-only — never overrides pump/fan curves (`FanControl` safe). |
| **Any Secondary Monitor / Mini LCD** | `monitor` | Borderless fullscreen pinned to any HDMI / USB-C monitor, 5"/7"/8.8" case LCD, portable display, or tablet via Spacedesk/Duet (`contain` or `cover` scaling). |
| **Turing Smart Screen / TURZX / XuanFang 3.5"** | `turing` | Direct USB-C serial (`480×320` RGB565, Rev A & Rev B protocols). Setup wizard auto-detects COM ports and offers to install `pyserial`. |
| **Web Stream (Any Screen on LAN)** | `web` | Built-in zero-dependency MJPEG server (`http://<pc-ip>:8766`). Works on phones, tablets, OBS Browser Source, Raspberry Pi kiosks, Car Thing browsers, and NZXT CAM Web Integration. |
| **Floating Desktop Window** | `window` | Draggable always-on-top mini-player window (`1×`–`4×` scale) on your main screen. |

---

## Install & External Screen Setup

### Guided Installer (Recommended)

```powershell
git clone https://github.com/braedenmd1-hash/ryujin-iii-dashboard.git
cd ryujin-iii-dashboard
.\Install-Setup.bat
```

`Install-Setup.bat` installs Python dependencies, auto-detects connected Ryujin III USB coolers, Windows monitors, COM serial ports, and your LAN web URL, writes `config.json`, and optionally registers Windows logon auto-start (`RyujinAudioPlayer`).

### CLI Quick Launch & Overrides

```powershell
# List all detected external screens
py -3 -m ryujin_dash --list-displays

# Re-run the interactive external-screen setup wizard anytime
py -3 -m ryujin_dash --setup

# Override display backend directly from the command line
py -3 -m ryujin_dash --display monitor --monitor 2
py -3 -m ryujin_dash --display turing --serial-port COM4
py -3 -m ryujin_dash --display web --web-port 8766
py -3 -m ryujin_dash --display window
py -3 -m ryujin_dash --no-device --preview
```

*(With `PYTHONPATH=src`, or run via `.\Start-RyujinDashboard.bat` after completing setup.)*

### Helper Scripts
- `Start-RyujinDashboard.bat` — Launch live using your configured `config.json`
- `Start-RyujinDashboard-Preview.bat` — Launch with an extra 2× desktop preview window
- `Start-RyujinDashboard-Background.bat` — Run silently via `pythonw` / `pyw`
- `Stop-RyujinDashboard.bat` — Stop any running instance cleanly
- `Install-Autostart.bat` / `Uninstall-Autostart.bat` — Add or remove Windows logon task `RyujinAudioPlayer`

---

## Global Keyboard Shortcuts

Works anywhere in Windows (and with bare keys when `--preview` or `--display window` is focused):

| Shortcut | Action |
| --- | --- |
| `Ctrl + Alt + →` / `←` *(or `↑` / `↓`)* | Cycle `PLAYER` · `LYRICS` · `AUDIO` |
| `Ctrl + Alt + 1 / 2 / 3` | Jump straight to Player / Lyrics / Audio Spectrum |
| `Ctrl + Alt + Space` | Play / Pause |
| `Ctrl + Alt + ,` / `.` | Previous / Next track |
| `Ctrl + Alt + [` / `]` | Brightness down / up (10% steps) |
| `Ctrl + Alt + R` | Rotate display (`0°` / `90°` / `180°` / `270°`) |
| `Ctrl + Alt + Q` | Quit cleanly |

---

## Hardware Safety (ROG Ryujin III)

- **Display-only USB control:** Only streams `320×240` BGR888 LCD frames. It **never** sends `EC 1A` fan/pump duty commands, so BIOS curves and tools like **FanControl** remain completely untouched.
- **Zero Armoury Crate required:** Communicates directly via pure Win32 `ctypes` WinUSB + HID.

---

## Configuration (`config.json`)

Generated automatically by `Install-Setup.bat` (or copy `config.example.json` → `config.json`):
- `display` — `type` (`ryujin_iii` | `monitor` | `turing` | `web` | `window`), `vid`/`pid`, `monitor_index`, `fit_mode`, `serial_port`, `turing_rev`, `web_host`, `web_port`, `window_scale`, `always_on_top`, `target_fps`, `brightness`, `orientation`
- `burn_in_protection` — `enabled`, `max_shift_px`, `interval_seconds`
- `media` — `smooth_seek`, `ignore_apps`, `ignore_browser_short_clips_seconds`
- `hotkeys` — customize modifier and every shortcut key

---

## License

Released under the [MIT License](LICENSE).
