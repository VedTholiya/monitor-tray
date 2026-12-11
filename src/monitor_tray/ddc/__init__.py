"""DDC/CI backend package and factory."""

from __future__ import annotations

from monitor_tray.ddc.auto_backend import AutoDDCBackend
from monitor_tray.ddc.base import DDCBackend, collect_diagnostics
from monitor_tray.ddc.ddcutil_backend import DdcutilBackend
from monitor_tray.ddc.demo_backend import DemoDDCBackend
from monitor_tray.ddc.i2c_backend import I2CDDCBackend
from monitor_tray.ddc.protocol import (
    DDCError,
    DDCNullMessageError,
    DDCPermissionError,
    DDCProtocolError,
    UnsupportedVcpError,
)


def create_backend(kind: str = "auto") -> DDCBackend:
    """Create a DDC/CI backend by name: 'auto', 'ddcutil', 'i2c', or 'demo'."""
    normalized = kind.strip().lower()
    if normalized == "auto":
        return AutoDDCBackend()
    if normalized == "ddcutil":
        return DdcutilBackend()
    if normalized == "i2c":
        return I2CDDCBackend()
    if normalized == "demo":
        return DemoDDCBackend()
    raise ValueError(f"Unknown backend '{kind}'. Expected one of: auto, ddcutil, i2c, demo.")


__all__ = [
    "AutoDDCBackend",
    "DDCBackend",
    "DDCError",
    "DDCNullMessageError",
    "DDCPermissionError",
    "DDCProtocolError",
    "DdcutilBackend",
    "DemoDDCBackend",
    "I2CDDCBackend",
    "UnsupportedVcpError",
    "collect_diagnostics",
    "create_backend",
]
