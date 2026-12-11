"""Core data models for monitors, VCP features, and Linux DDC diagnostics."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class FeatureKind(str, Enum):
    """Supported VESA MCCS VCP features."""

    BRIGHTNESS = "brightness"
    CONTRAST = "contrast"

    @property
    def vcp_code(self) -> int:
        if self is FeatureKind.BRIGHTNESS:
            return 0x10
        return 0x12

    @property
    def vcp_hex(self) -> str:
        return f"{self.vcp_code:02x}"

    @property
    def label(self) -> str:
        return "Brightness" if self is FeatureKind.BRIGHTNESS else "Contrast"


@dataclass(frozen=True)
class VcpValue:
    """Raw current and maximum values reported by a monitor for a VCP feature."""

    current: int
    maximum: int = 100

    def to_percent(self) -> int:
        """Convert hardware raw value to a clamped 0..100 integer percentage."""
        if self.maximum <= 0:
            return max(0, min(100, self.current))
        pct = (self.current * 100 + self.maximum // 2) // self.maximum
        return max(0, min(100, pct))

    @staticmethod
    def raw_from_percent(percent: int, maximum: int) -> int:
        """Convert a 0..100 percentage into the monitor's raw 0..maximum range."""
        clamped_pct = max(0, min(100, int(percent)))
        max_val = maximum if maximum > 0 else 100
        raw = (clamped_pct * max_val + 50) // 100
        return max(0, min(max_val, raw))


@dataclass(frozen=True)
class EdidInfo:
    """Decoded monitor identification metadata extracted from a 128-byte EDID block."""

    manufacturer_code: str
    manufacturer_name: str
    model: str
    serial: str
    product_code: int

    @property
    def display_name(self) -> str:
        model = self.model.strip()
        mfg = self.manufacturer_name.strip() or self.manufacturer_code.strip()
        if model and mfg:
            if model.lower().startswith(mfg.lower()) or (
                self.manufacturer_code
                and model.lower().startswith(self.manufacturer_code.lower())
            ):
                return model
            return f"{mfg} {model}"
        if model:
            return model
        if mfg:
            return f"{mfg} Display ({self.product_code:04X})"
        return f"External Display ({self.product_code:04X})"


@dataclass
class MonitorInfo:
    """Represents a connected DDC/CI-capable external monitor."""

    id: str
    name: str
    manufacturer: str = ""
    model: str = ""
    serial: str = ""
    bus: str = ""
    bus_number: int | None = None
    display_number: int | None = None
    brightness: int | None = None
    brightness_max: int = 100
    contrast: int | None = None
    contrast_max: int = 100
    supports_brightness: bool = True
    supports_contrast: bool = True
    backend_name: str = ""

    @property
    def bus_label(self) -> str:
        if self.bus_number is not None:
            return f"I2C-{self.bus_number}"
        if self.bus:
            return self.bus.rsplit("/", 1)[-1].upper()
        if self.display_number is not None:
            return f"DISP-{self.display_number}"
        return "DDC/CI"

    @property
    def subtitle(self) -> str:
        parts: list[str] = []
        if self.manufacturer and self.manufacturer.lower() not in self.name.lower():
            parts.append(self.manufacturer)
        if self.bus:
            parts.append(self.bus)
        elif self.display_number is not None:
            parts.append(f"Display #{self.display_number}")
        if self.serial:
            parts.append(f"S/N {self.serial}")
        return " · ".join(parts) if parts else "DDC/CI Monitor"

    def get_value(self, feature: FeatureKind) -> int | None:
        return self.brightness if feature is FeatureKind.BRIGHTNESS else self.contrast

    def get_max(self, feature: FeatureKind) -> int:
        return self.brightness_max if feature is FeatureKind.BRIGHTNESS else self.contrast_max

    def set_value(self, feature: FeatureKind, percent: int) -> None:
        clamped = max(0, min(100, int(percent)))
        if feature is FeatureKind.BRIGHTNESS:
            self.brightness = clamped
        else:
            self.contrast = clamped

    def supports(self, feature: FeatureKind) -> bool:
        return self.supports_brightness if feature is FeatureKind.BRIGHTNESS else self.supports_contrast


@dataclass
class BackendDiagnostics:
    """Environment checks to guide Linux users when no DDC/CI monitors are reachable."""

    active_backend: str
    ddcutil_installed: bool
    ddcutil_path: str | None
    i2c_dev_loaded: bool
    i2c_devices: list[str] = field(default_factory=list)
    accessible_i2c_devices: list[str] = field(default_factory=list)
    inaccessible_i2c_devices: list[str] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    suggested_commands: list[str] = field(default_factory=list)

    def format_text(self) -> str:
        lines = [
            f"Backend preference : {self.active_backend}",
            f"ddcutil available  : {'yes (' + self.ddcutil_path + ')' if self.ddcutil_installed and self.ddcutil_path else 'no'}",
            f"i2c-dev module     : {'loaded' if self.i2c_dev_loaded else 'not detected'}",
            f"/dev/i2c-* devices : {len(self.i2c_devices)} total "
            f"({len(self.accessible_i2c_devices)} readable/writable, "
            f"{len(self.inaccessible_i2c_devices)} permission denied)",
        ]
        if self.issues:
            lines.append("")
            lines.append("Detected issues:")
            for issue in self.issues:
                lines.append(f"  - {issue}")
        if self.suggested_commands:
            lines.append("")
            lines.append("Suggested setup commands:")
            for cmd in self.suggested_commands:
                lines.append(f"  $ {cmd}")
        return "\n".join(lines)
