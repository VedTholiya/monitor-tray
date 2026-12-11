"""Auto-selecting Linux DDC/CI backend (ddcutil with direct /dev/i2c-* fallback)."""

from __future__ import annotations

import logging
import threading

from monitor_tray.ddc.base import DDCBackend, collect_diagnostics
from monitor_tray.ddc.ddcutil_backend import DdcutilBackend
from monitor_tray.ddc.i2c_backend import I2CDDCBackend
from monitor_tray.ddc.protocol import DDCPermissionError
from monitor_tray.models import BackendDiagnostics, FeatureKind, MonitorInfo, VcpValue

logger = logging.getLogger(__name__)


class AutoDDCBackend(DDCBackend):
    """Automatically prefers `ddcutil` when available and falls back to direct `/dev/i2c-*`."""

    name = "Auto (DDC/CI)"

    def __init__(
        self,
        ddcutil_backend: DdcutilBackend | None = None,
        i2c_backend: I2CDDCBackend | None = None,
    ) -> None:
        self._ddcutil = ddcutil_backend or DdcutilBackend()
        self._i2c = i2c_backend or I2CDDCBackend()
        self._lock = threading.Lock()
        self._active_name = self._ddcutil.name if self._ddcutil.is_available else self._i2c.name

    @property
    def active_backend_name(self) -> str:
        with self._lock:
            return self._active_name

    def _set_active_name(self, name: str) -> None:
        with self._lock:
            self._active_name = name

    def _delegate_for(self, monitor: MonitorInfo) -> DDCBackend:
        if monitor.backend_name == self._ddcutil.name and self._ddcutil.is_available:
            return self._ddcutil
        if monitor.backend_name == self._i2c.name:
            return self._i2c
        return self._ddcutil if self._ddcutil.is_available else self._i2c

    def detect_monitors(self) -> list[MonitorInfo]:
        if self._ddcutil.is_available:
            try:
                monitors = self._ddcutil.detect_monitors()
                self._set_active_name(self._ddcutil.name)
                return monitors
            except DDCPermissionError:
                self._set_active_name(self._ddcutil.name)
                raise
            except Exception as exc:
                logger.warning("ddcutil detection failed, falling back to Direct I2C: %s", exc)

        monitors = self._i2c.detect_monitors()
        self._set_active_name(self._i2c.name)
        return monitors

    def get_feature(self, monitor: MonitorInfo, feature: FeatureKind) -> VcpValue:
        return self._delegate_for(monitor).get_feature(monitor, feature)

    def set_feature(self, monitor: MonitorInfo, feature: FeatureKind, raw_value: int) -> None:
        self._delegate_for(monitor).set_feature(monitor, feature, raw_value)

    def diagnostics(self) -> BackendDiagnostics:
        active = self.active_backend_name
        if active == self._i2c.name:
            return self._i2c.diagnostics()
        return collect_diagnostics(active_backend=active)

    def close(self) -> None:
        self._ddcutil.close()
        self._i2c.close()
