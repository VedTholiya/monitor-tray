# Display Control (`monitor-tray`)

A lightweight Linux notification tray application built with **Python + PySide6 (Qt 6)** to control external monitor **brightness** and **contrast** directly over **DDC/CI** (HDMI, DisplayPort, USB-C).

## Features

- **System tray popup UI**: Left-click the tray icon for a dark-slate floating popup with smooth click-to-jump Brightness and Contrast sliders (plus scroll-wheel adjustment over any slider).
- **Multi-monitor support**: Detects every connected DDC/CI display via EDID (manufacturer, model, serial, and I2C bus), with an optional **Sync** toggle to adjust all monitors together.
- **Dual Linux DDC/CI engine (`auto` mode)**:
  - Uses **`ddcutil`** automatically when installed for broadest monitor compatibility.
  - Falls back seamlessly to a built-in **pure-Python `/dev/i2c-*` VESA DDC/CI + EDID backend** with zero external binary dependencies.
- **Responsive, non-blocking slider control**: Background worker threads debounce and coalesce rapid slider drags so I2C hardware latency never stalls the UI.
- **Dynamic tray icon & context menu**: Tray icon shows an active brightness arc, tooltip lists all monitors' current readings, and the right-click menu offers quick percentage presets, manual refresh, and a **Launch at Login** toggle (XDG autostart).

---

## Linux Prerequisites

1. **Enable DDC/CI on your monitor**: Most monitors have this enabled by default; if yours does not respond, check its on-screen menu (OSD) for **DDC/CI** and set it to **On**.
2. **Install Qt 6 / XCB & Python runtime dependencies**:
   PySide6 (Qt 6.5+) requires the XCB cursor library on X11/XWayland sessions (and `python3-venv` on Ubuntu/Debian for virtual environments):
   - **Ubuntu / Debian**: `sudo apt install python3-venv libxcb-cursor0` *(minimal/server installs may also need `libxcb-icccm4 libxcb-image0 libxcb-keysyms1 libxcb-render-util0 libxcb-shape0 libegl1`)*
   - **Fedora**: `sudo dnf install xcb-util-cursor`
   - **Arch Linux**: `sudo pacman -S xcb-util-cursor`
3. **Grant non-root `/dev/i2c-*` access**:
   ```bash
   sudo ./scripts/setup-i2c-permissions.sh
   ```
   This loads `i2c-dev`, persists `/etc/modules-load.d/i2c-dev.conf`, adds your user to the `i2c` group, and installs `/etc/udev/rules.d/65-monitor-tray-i2c.rules` scoped to PCI display controllers (`ATTRS{class}=="0x03*"`) with `TAG+="uaccess"` (active immediately on systemd desktop sessions; log out and back in for `i2c` group membership elsewhere).
   - On ARM/SoC or non-PCI display adapters, pass `--all-i2c`.
   - When invoking via `su`, pass your username explicitly: `su -c './scripts/setup-i2c-permissions.sh youruser'`.
4. **(Recommended) Install `ddcutil`**:
   - **Ubuntu / Debian**: `sudo apt install ddcutil`
   - **Fedora**: `sudo dnf install ddcutil`
   - **Arch Linux**: `sudo pacman -S ddcutil`
5. **Desktop environment & Wayland notes**:
   - **GNOME Shell**: Requires a StatusNotifierItem / AppIndicator extension (such as `gnome-shell-extension-appindicator` / Ubuntu AppIndicators) to display tray icons. Under AppIndicator, left-clicking the tray icon opens the context menu rather than toggling the popup directly — choose **Open Brightness & Contrast Controls** at the top of the menu to open the sliders.
   - **Wayland (GNOME, KDE Plasma, Sway, Hyprland)**: Wayland restricts client-side global window positioning, so the floating popup may appear centered or at a compositor-chosen position instead of anchored next to the tray icon. Launch with `QT_QPA_PLATFORM=xcb monitor-tray` if you prefer XWayland tray-anchored positioning.
   - **KDE Plasma, XFCE, Cinnamon, MATE, Waybar**: Support StatusNotifierItem / system tray icons natively.

---

## Installation & Usage

### Option A: Install onto `PATH` (Recommended for desktop autostart)

```bash
cd monitor-tray
pipx install .          # or: uv tool install .
```

### Option B: Local Virtual Environment (Development)

```bash
cd monitor-tray
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

### Launch in the Notification Tray

```bash
monitor-tray            # or .venv/bin/monitor-tray if venv is not activated
```

### Useful CLI Options

| Flag | Description |
| --- | --- |
| `monitor-tray` | Start in the notification tray using `auto` DDC/CI detection |
| `monitor-tray --show` | Start in the tray and immediately open the popup |
| `monitor-tray --diagnose` | Inspect `/dev/i2c-*` permissions, `ddcutil` status, and detected monitors |
| `monitor-tray --backend i2c` | Force the built-in pure-Python `/dev/i2c-*` backend |
| `monitor-tray --backend ddcutil` | Force the `ddcutil` CLI backend |
| `monitor-tray --demo --show` | Preview the UI with simulated dual monitors (no hardware required) |
| `monitor-tray -v` | Enable verbose debug logging |

### Start Automatically at Login

Right-click the notification tray icon and check **Launch at Login** (recommended — automatically writes `~/.config/autostart/monitor-tray.desktop` with the exact properly escaped executable path for `.venv`, `pipx`, or standalone builds).

If you prefer installing `assets/monitor-tray.desktop` manually into `~/.config/autostart/`:
- When installed via `pipx`/`uv tool` (on your login session `PATH`), copying `assets/monitor-tray.desktop` works directly.
- When installed in a local `.venv`, desktop login sessions do **not** activate `.venv`; update both `Exec=` and `TryExec=` in `~/.config/autostart/monitor-tray.desktop` to the full path to `.venv/bin/monitor-tray` (enclosing `Exec=` in double quotes if the path contains spaces).

### Optional: Package as a Standalone Linux Executable

```bash
pip install pyinstaller
pyinstaller --onefile --paths src --name monitor-tray src/monitor_tray/app.py
```

*(The in-app **Launch at Login** toggle automatically detects standalone PyInstaller binaries.)*

---

## Project Structure

```text
monitor-tray/
├── LICENSE
├── .gitignore
├── pyproject.toml
├── assets/
│   └── monitor-tray.desktop
├── scripts/
│   └── setup-i2c-permissions.sh
├── src/monitor_tray/
│   ├── app.py                # CLI flags & Qt application bootstrap
│   ├── autostart.py          # XDG autostart ~/.config/autostart manager
│   ├── controller.py         # Async debounced/coalescing DDC worker
│   ├── models.py             # MonitorInfo, VcpValue, EdidInfo, Diagnostics
│   ├── ddc/
│   │   ├── protocol.py       # Pure-Python VESA DDC/CI framing & EDID parser
│   │   ├── i2c_backend.py    # Direct /dev/i2c-* ioctl DDC/CI backend
│   │   ├── ddcutil_backend.py# Linux ddcutil CLI backend
│   │   ├── auto_backend.py   # Auto backend (ddcutil -> Direct I2C fallback)
│   │   └── demo_backend.py   # Simulated dual-monitor backend (--demo)
│   └── ui/
│       ├── icons.py          # Crisp HiDPI QPainter vector icons
│       ├── theme.py          # Dark-slate Qt stylesheet
│       ├── monitor_card.py   # Per-monitor card & click-to-jump sliders
│       ├── popup.py          # Floating tray popup & diagnostics view
│       └── tray.py           # QSystemTrayIcon & dynamic context menu
└── tests/
    ├── test_protocol.py
    ├── test_backends.py
    ├── test_controller_and_autostart.py
    ├── test_autostart_and_packaging.py
    └── test_ui.py
```

## Running Tests

```bash
pip install -e ".[dev]"
QT_QPA_PLATFORM=offscreen pytest -v
```
