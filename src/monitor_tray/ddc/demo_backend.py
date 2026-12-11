"""Simulated multi-monitor DDC/CI backend for UI preview, testing, and --demo mode."""

from __future__ import annotations

import copy
import threading
import time

from monitor_tray.ddc.base import DDCBackend
from monitor_tray.ddc.protocol import DDCError, UnsupportedVcpError
from monitor_tray.models import BackendDiagnostics, FeatureKind, MonitorInfo, VcpValue


class DemoDDCBackend(DDCBackend):
    """In-memory dual-monitor DDC/CI backend simulating real hardware latency."""

    name = "Demo Mode"

    def __init__(
        self,
        monitors: list[MonitorInfo] | None = None,
        *,
        latency: float = 0.02,
    ) -> None:
        self._latency = max(0.0, latency)
        self._lock = threading.Lock()
        initial = monitors if monitors is not None else [
            MonitorInfo(
                id="demo:/dev/i2c-5",
                name="Dell UltraSharp U2723QE",
                manufacturer="Dell",
                model="U2723QE",
                serial="9F4K2M3",
                bus="/dev/i2c-5",
                bus_number=5,
                display_number=1,
                brightness=72,
                brightness_max=100,
                contrast=50,
                contrast_max=100,
                supports_brightness=True,
                supports_contrast=True,
                backend_name=self.name,
            ),
            MonitorInfo(
                id="demo:/dev/i2c-7",
                name="LG UltraGear 27GN950",
                manufacturer="LG",
                model="27GN950",
                serial="204NTBK",
                bus="/dev/i2c-7",
                bus_number=7,
                display_number=2,
                brightness=60,
                brightness_max=100,
                contrast=65,
                contrast_max=100,
                supports_brightness=True,
                supports_contrast=True,
                backend_name=self.name,
            ),
        ]
        self._monitors: dict[str, MonitorInfo] = {m.id: copy.deepcopy(m) for m in initial}
        self._values: dict[tuple[str, FeatureKind], VcpValue] = {}
        for m in initial:
            if m.supports_brightness:
                b_raw = VcpValue.raw_from_percent(m.brightness or 0, m.brightness_max)
                self._values[(m.id, FeatureKind.BRIGHTNESS)] = VcpValue(b_raw, m.brightness_max)
            if m.supports_contrast:
                c_raw = VcpValue.raw_from_percent(m.contrast or 0, m.contrast_max)
                self._values[(m.id, FeatureKind.CONTRAST)] = VcpValue(c_raw, m.contrast_max)

        self.write_log: list[tuple[str, FeatureKind, int]] = []

    def detect_monitors(self) -> list[MonitorInfo]:
        if self._latency > 0:
            time.sleep(self._latency)
        with self._lock:
            result: list[MonitorInfo] = []
            for mon in self._monitors.values():
                clone = copy.deepcopy(mon)
                b_val = self._values.get((mon.id, FeatureKind.BRIGHTNESS))
                c_val = self._values.get((mon.id, FeatureKind.CONTRAST))
                if b_val is not None:
                    clone.brightness = b_val.to_percent()
                    clone.brightness_max = b_val.maximum
                if c_val is not None:
                    clone.contrast = c_val.to_percent()
                    clone.contrast_max = c_val.maximum
                result.append(clone)
            return result

    def get_feature(self, monitor: MonitorInfo, feature: FeatureKind) -> VcpValue:
        if self._latency > 0:
            time.sleep(self._latency)
        with self._lock:
            if monitor.id not in self._monitors:
                raise DDCError(f"Unknown demo monitor: {monitor.id}")
            val = self._values.get((monitor.id, feature))
            if val is None:
                raise UnsupportedVcpError(f"{monitor.name} does not support {feature.value}")
            return val

    def set_feature(self, monitor: MonitorInfo, feature: FeatureKind, raw_value: int) -> None:
        if self._latency > 0:
            time.sleep(self._latency)
        with self._lock:
            if monitor.id not in self._monitors:
                raise DDCError(f"Unknown demo monitor: {monitor.id}")
            existing = self._values.get((monitor.id, feature))
            if existing is None:
                raise UnsupportedVcpError(f"{monitor.name} does not support {feature.value}")
            clamped = max(0, min(existing.maximum, int(raw_value)))
            self._values[(monitor.id, feature)] = VcpValue(clamped, existing.maximum)
            self.write_log.append((monitor.id, feature, clamped))

    def diagnostics(self) -> BackendDiagnostics:
        return BackendDiagnostics(
            active_backend=self.name,
            ddcutil_installed=False,
            ddcutil_path=None,
            i2c_dev_loaded=True,
            i2c_devices=["/dev/i2c-5", "/dev/i2c-7"],
            accessible_i2c_devices=["/dev/i2c-5", "/dev/i2c-7"],
            inaccessible_i2c_devices=[],
            issues=[],
            suggested_commands=[],
        )
