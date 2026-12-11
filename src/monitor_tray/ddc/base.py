"""Abstract DDC/CI backend interface and Linux environment diagnostics."""

from __future__ import annotations

import glob
import os
import shutil
from abc import ABC, abstractmethod
from pathlib import Path

from monitor_tray.models import BackendDiagnostics, FeatureKind, MonitorInfo, VcpValue


class DDCBackend(ABC):
    """Abstract interface for detecting monitors and reading/writing DDC/CI features."""

    name: str = "base"

    @abstractmethod
    def detect_monitors(self) -> list[MonitorInfo]:
        """Discover connected DDC/CI monitors and read initial brightness/contrast."""

    @abstractmethod
    def get_feature(self, monitor: MonitorInfo, feature: FeatureKind) -> VcpValue:
        """Read the raw VCP value (current, max) for a monitor feature."""

    @abstractmethod
    def set_feature(self, monitor: MonitorInfo, feature: FeatureKind, raw_value: int) -> None:
        """Write a raw VCP value for a monitor feature."""

    def get_percent(self, monitor: MonitorInfo, feature: FeatureKind) -> int:
        """Read a monitor feature and return a 0..100 percentage."""
        vcp = self.get_feature(monitor, feature)
        pct = vcp.to_percent()
        if feature is FeatureKind.BRIGHTNESS:
            monitor.brightness_max = vcp.maximum or 100
            monitor.brightness = pct
        else:
            monitor.contrast_max = vcp.maximum or 100
            monitor.contrast = pct
        return pct

    def set_percent(self, monitor: MonitorInfo, feature: FeatureKind, percent: int) -> int:
        """Write a 0..100 percentage to the monitor, scaling to its raw VCP range."""
        clamped = max(0, min(100, int(percent)))
        maximum = monitor.get_max(feature)
        raw = VcpValue.raw_from_percent(clamped, maximum)
        self.set_feature(monitor, feature, raw)
        monitor.set_value(feature, clamped)
        return clamped

    def diagnostics(self) -> BackendDiagnostics:
        """Collect Linux DDC/CI environment diagnostics."""
        return collect_diagnostics(active_backend=self.name)

    def close(self) -> None:
        """Release any backend resources or terminate in-flight subprocesses on shutdown."""


def _bus_sort_key(path: str) -> tuple[int, str]:
    suffix = path.rsplit("-", 1)[-1]
    try:
        return (int(suffix), path)
    except ValueError:
        return (10**9, path)


def collect_diagnostics(active_backend: str = "auto") -> BackendDiagnostics:
    """Inspect the Linux environment for DDC/CI readiness and actionable fixes."""
    ddcutil_path = shutil.which("ddcutil")
    ddcutil_installed = ddcutil_path is not None

    i2c_devices = sorted(glob.glob("/dev/i2c-*"), key=_bus_sort_key)
    accessible: list[str] = []
    inaccessible: list[str] = []

    for dev in i2c_devices:
        if os.access(dev, os.R_OK | os.W_OK):
            accessible.append(dev)
        else:
            inaccessible.append(dev)

    # Check if i2c-dev module is loaded or built-in (/sys/class/i2c-dev exists)
    i2c_dev_loaded = Path("/sys/class/i2c-dev").exists() or bool(i2c_devices)

    issues: list[str] = []
    commands: list[str] = []

    if not i2c_dev_loaded:
        issues.append("The Linux 'i2c-dev' kernel module is not loaded (no /dev/i2c-* buses found).")
        commands.append("sudo modprobe i2c-dev")
    elif not i2c_devices:
        issues.append("No /dev/i2c-* devices found. Verify an external monitor is connected via HDMI, DisplayPort, or USB-C.")
        commands.append("sudo modprobe i2c-dev")
    elif inaccessible:
        if not accessible:
            issues.append(
                f"Found {len(inaccessible)} I2C device(s), but your user lacks read/write permission."
            )
        else:
            issues.append(
                f"Found {len(inaccessible)} inaccessible I2C device(s) out of {len(i2c_devices)} total; "
                "display buses may lack read/write permission."
            )
        commands.append(
            "sudo usermod -aG i2c $USER  # ensure udev grants 'i2c' rw access (or run setup-i2c-permissions.sh), then re-login"
        )

    if not ddcutil_installed:
        issues.append(
            "Optional 'ddcutil' tool is not installed (recommended for broadest monitor compatibility)."
        )
        commands.append("sudo apt install ddcutil  # or: sudo dnf install ddcutil / sudo pacman -S ddcutil")

    if not issues:
        issues.append(
            "No DDC/CI-capable external monitor responded. Ensure DDC/CI is enabled in your monitor's on-screen menu (OSD)."
        )

    return BackendDiagnostics(
        active_backend=active_backend,
        ddcutil_installed=ddcutil_installed,
        ddcutil_path=ddcutil_path,
        i2c_dev_loaded=i2c_dev_loaded,
        i2c_devices=i2c_devices,
        accessible_i2c_devices=accessible,
        inaccessible_i2c_devices=inaccessible,
        issues=issues,
        suggested_commands=commands,
    )
