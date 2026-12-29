"""Interactive external-screen installer and hardware auto-detection wizard."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from ryujin_dash.driver.displays import (
    RYUJIN_VARIANTS,
    detect_ryujin_devices,
    detect_serial_ports,
    enumerate_monitors,
    get_local_ip,
)


def print_detected_displays() -> None:
    """Print all detected external screens and endpoints."""
    print("=== Detected External Screens ===")
    ryujin = detect_ryujin_devices()
    print("\n[1] ASUS ROG Ryujin III AIO LCD (USB):")
    if ryujin:
        for pid, label in ryujin:
            print(f"    - {label}  (VID=0x0B05, PID=0x{pid:04X})")
    else:
        print("    - None detected right now")

    mons = enumerate_monitors()
    print("\n[2] Windows Monitors (HDMI / USB-C / Case LCD):")
    if mons:
        for m in mons:
            tag = "PRIMARY" if m.is_primary else "EXTERNAL"
            print(f"    - Monitor {m.index}: {m.width}x{m.height} at ({m.x}, {m.y}) [{tag}] ({m.name})")
    else:
        print("    - Unable to enumerate monitors")

    ports = detect_serial_ports()
    print("\n[3] Serial COM Ports (Turing Smart Screen / TURZX / XuanFang 3.5\"):")
    if ports:
        for dev, desc in ports:
            print(f"    - {dev}: {desc}")
    else:
        print("    - None detected")

    print("\n[4] Web Stream (Phone / Tablet / OBS / Car Thing / NZXT CAM Web):")
    print(f"    - LAN URL: http://{get_local_ip()}:8766")

    print("\n[5] Floating Desktop Window:")
    print("    - Always available (resizable scale 1x-4x, optional always-on-top)")


def _ask(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    try:
        val = input(f"{prompt}{suffix}: ").strip()
    except EOFError:
        return default
    return val if val else default


def _ask_int(prompt: str, default: int, lo: int, hi: int) -> int:
    while True:
        raw = _ask(prompt, str(default))
        try:
            n = int(raw)
            if lo <= n <= hi:
                return n
        except ValueError:
            pass
        print(f"  Please enter a number between {lo} and {hi}.")


def _ask_bool(prompt: str, default: bool = True) -> bool:
    d_str = "Y/n" if default else "y/N"
    raw = _ask(f"{prompt} ({d_str})").lower()
    if not raw:
        return default
    return raw.startswith("y")


def _install_pyserial() -> bool:
    print("  Installing pyserial for Turing/TURZX USB-C serial screens...")
    res = subprocess.run([sys.executable, "-m", "pip", "install", "pyserial"], check=False)
    return res.returncode == 0


def _register_autostart(project_root: Path) -> None:
    launcher = project_root / "run_background.pyw"
    py_exe = Path(sys.executable)
    pyw = py_exe.with_name("pythonw.exe")
    exe = str(pyw if pyw.exists() else py_exe)
    ps = (
        f"$action = New-ScheduledTaskAction -Execute '{exe}' -Argument '\"{launcher}\"' "
        f"-WorkingDirectory '{project_root}'; "
        "$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME; "
        "$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries "
        "-ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1); "
        "Register-ScheduledTask -TaskName 'RyujinAudioPlayer' -Action $action -Trigger $trigger "
        "-Settings $settings -Force | Out-Null"
    )
    res = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", ps],
        check=False,
    )
    if res.returncode == 0:
        print("  Installed Scheduled Task 'RyujinAudioPlayer' (runs at Windows logon).")
    else:
        print("  Could not register Scheduled Task. You can run Install-Autostart.bat later.")


def run_setup_wizard(config_path: Path) -> int:
    """Guide the user through selecting an external display and writing config.json."""
    print("\n============================================================")
    print("  Ryujin Audio Player — External Screen Setup Wizard")
    print("============================================================\n")
    print_detected_displays()
    print("\nSelect your target screen:")
    print("  [1] ASUS ROG Ryujin III 240/360 AIO LCD (USB)")
    print("  [2] Secondary HDMI / USB-C Monitor or Case LCD (fullscreen)")
    print("  [3] Turing Smart Screen / TURZX / XuanFang 3.5\" (USB-C Serial)")
    print("  [4] Web Stream (Phone / Tablet / OBS / Car Thing / Browser)")
    print("  [5] Floating Desktop Window")

    choice = _ask_int("\nDisplay choice", 1, 1, 5)

    # Load existing config or example so media/hotkey customizations are preserved.
    base_cfg: dict = {}
    example_path = config_path.with_name("config.example.json")
    for cand in (config_path, example_path):
        if cand.exists():
            try:
                base_cfg = json.loads(cand.read_text(encoding="utf-8"))
                break
            except Exception:
                continue

    display = dict(base_cfg.get("display") or {})
    display.setdefault("target_fps", 20)
    display.setdefault("vid", 0x0B05)
    display.setdefault("pid", 0x1AA2)
    display.setdefault("monitor_index", 2)
    display.setdefault("fit_mode", "contain")
    display.setdefault("serial_port", "")
    display.setdefault("turing_rev", "A")
    display.setdefault("web_host", "0.0.0.0")
    display.setdefault("web_port", 8766)
    display.setdefault("window_scale", 2)
    display.setdefault("always_on_top", True)

    if choice == 1:
        display["type"] = "ryujin_iii"
        print("\nRyujin III variant:")
        variants = list(RYUJIN_VARIANTS.items())
        for idx, (pid, label) in enumerate(variants, start=1):
            print(f"  [{idx}] {label} (PID 0x{pid:04X})")
        v_idx = _ask_int("Variant", 1, 1, len(variants))
        display["vid"] = 0x0B05
        display["pid"] = variants[v_idx - 1][0]
    elif choice == 2:
        display["type"] = "monitor"
        mons = enumerate_monitors()
        ext = next((m.index for m in mons if not m.is_primary), 1)
        display["monitor_index"] = _ask_int("Monitor index", ext, 1, max(1, len(mons) or 8))
        fit = _ask("Scaling mode ('contain' keeps 4:3 intact, 'cover' fills screen)", "contain").lower()
        display["fit_mode"] = "cover" if fit == "cover" else "contain"
    elif choice == 3:
        display["type"] = "turing"
        try:
            import serial  # noqa: F401
        except ImportError:
            if _ask_bool("pyserial is required for USB-C serial screens. Install it now?", True):
                _install_pyserial()
        ports = detect_serial_ports()
        def_port = ports[0][0] if ports else "COM3"
        display["serial_port"] = _ask("Serial COM port", def_port)
        rev = _ask("Protocol revision ('A' for Turing/TURZX, 'B' for XuanFang)", "A").upper()
        display["turing_rev"] = "B" if rev == "B" else "A"
        fit = _ask("Scaling mode ('contain' or 'cover')", "cover").lower()
        display["fit_mode"] = "contain" if fit == "contain" else "cover"
    elif choice == 4:
        display["type"] = "web"
        display["web_port"] = _ask_int("HTTP stream port", 8766, 1024, 65535)
        lan = _ask_bool("Allow other devices on your LAN (phone/tablet/Car Thing) to connect?", True)
        display["web_host"] = "0.0.0.0" if lan else "127.0.0.1"
        host_show = get_local_ip() if lan else "127.0.0.1"
        print(f"  Viewer URL will be: http://{host_show}:{display['web_port']}")
    else:
        display["type"] = "window"
        display["window_scale"] = _ask_int("Window scale (1=320x240, 2=640x480, 3=960x720)", 2, 1, 4)
        display["always_on_top"] = _ask_bool("Keep window always on top?", True)

    display["brightness"] = _ask_int("Brightness (10-100%)", 100, 10, 100)
    ori_deg = _ask("Orientation in degrees (0, 90, 180, 270)", "0")
    display["orientation"] = {"0": 0, "90": 1, "180": 2, "270": 3}.get(ori_deg, 0)

    burn_in = dict(base_cfg.get("burn_in_protection") or {})
    burn_in["enabled"] = _ask_bool("Enable 1 px burn-in pixel shift?", True)
    burn_in.setdefault("max_shift_px", 1)
    burn_in.setdefault("interval_seconds", 45.0)

    base_cfg["display"] = display
    base_cfg["burn_in_protection"] = burn_in
    base_cfg.pop("device", None)

    config_path.write_text(json.dumps(base_cfg, indent=2) + "\n", encoding="utf-8")
    print(f"\nSaved configuration to {config_path}")

    if _ask_bool("Launch automatically at Windows logon?", False):
        _register_autostart(config_path.parent)

    print("\nSetup complete! Run Start-RyujinDashboard.bat to launch your audio player.\n")
    return 0
