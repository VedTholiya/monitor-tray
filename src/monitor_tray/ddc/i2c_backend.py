"""Direct Linux /dev/i2c-* DDC/CI hardware backend (zero external binary dependencies)."""

from __future__ import annotations

import ctypes
import errno
import fcntl
import glob
import logging
import os
import re
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Protocol

from monitor_tray.ddc.base import DDCBackend, _bus_sort_key, collect_diagnostics
from monitor_tray.ddc.protocol import (
    DDCCI_I2C_ADDR,
    DDCCI_VCP_REPLY_LENGTH,
    DDCError,
    DDCPermissionError,
    EDID_I2C_ADDR,
    I2C_M_RD,
    I2C_RDWR,
    I2C_SLAVE,
    UnsupportedVcpError,
    decode_vcp_reply,
    encode_get_vcp,
    encode_set_vcp,
    parse_edid,
)
from monitor_tray.models import BackendDiagnostics, FeatureKind, MonitorInfo, VcpValue

logger = logging.getLogger(__name__)

# Adapter name substrings that are never external display DDC buses.
_NON_DISPLAY_ADAPTER_PATTERNS = (
    "smbus",
    "designware",
    "i801",
    "piix4",
    "ucsi",
    "hid-over-i2c",
    "elan",
    "amdgpu smu",
    "nvidia gpu i2c",
    "nforce2",
    "viapro",
    "sis96x",
    "ali1535",
    "amd-mp2",
    "amd mp2",
    "intel lpss",
    "cros_ec",
    "ch341",
    "cp2112",
    "i2c-gpio",
    "ipmi",
    "fch",
)

# Short non-display tokens matched on word boundaries to avoid false substring hits.
_NON_DISPLAY_ADAPTER_WORD_RE = re.compile(r"\b(?:ish|spd|lpss|tpm|mei)\b", re.IGNORECASE)

_INTERNAL_CONNECTOR_PREFIXES = ("edp-", "lvds-", "dsi-")
_DRM_CONNECTOR_RE = re.compile(r"^card\d+-(.+)$", re.IGNORECASE)
_BUS_NUMBER_RE = re.compile(r"i2c-(\d+)$")


class _I2CMsg(ctypes.Structure):
    """Matches Linux `struct i2c_msg` from <linux/i2c.h>."""

    _fields_ = [
        ("addr", ctypes.c_uint16),
        ("flags", ctypes.c_uint16),
        ("len", ctypes.c_uint16),
        ("buf", ctypes.POINTER(ctypes.c_uint8)),
    ]


class _I2CRdwrIoctlData(ctypes.Structure):
    """Matches Linux `struct i2c_rdwr_ioctl_data` from <linux/i2c-dev.h>."""

    _fields_ = [
        ("msgs", ctypes.POINTER(_I2CMsg)),
        ("nmsgs", ctypes.c_uint32),
    ]


@dataclass(frozen=True)
class DrmBusInfo:
    """DRM connector metadata associated with a `/dev/i2c-*` bus in sysfs."""

    bus_path: str
    connector: str
    is_internal: bool
    status: str
    edid_path: Path | None


class I2CTransport(Protocol):
    """Low-level I2C bus transport abstraction (allows mocking in tests)."""

    def list_buses(self) -> list[str]: ...

    def adapter_name(self, bus_path: str) -> str: ...

    def read_edid(self, bus_path: str) -> bytes: ...

    def write_ddcci(self, bus_path: str, payload: bytes) -> None: ...

    def read_ddcci(self, bus_path: str, length: int) -> bytes: ...


class LinuxI2CTransport:
    """Real Linux /dev/i2c-* ioctl transport with DRM/PCI filtering and flock locking."""

    def __init__(
        self,
        *,
        sysfs_root: Path = Path("/sys"),
        dev_glob: str = "/dev/i2c-*",
    ) -> None:
        self._sysfs_root = sysfs_root
        self._dev_glob = dev_glob

    def list_buses(self) -> list[str]:
        return sorted(glob.glob(self._dev_glob), key=_bus_sort_key)

    def adapter_name(self, bus_path: str) -> str:
        bus_name = Path(bus_path).name
        sysfs_path = self._sysfs_root / "class" / "i2c-dev" / bus_name / "name"
        try:
            return sysfs_path.read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            return ""

    def _scan_drm_buses(self) -> dict[str, DrmBusInfo]:
        """Map `/dev/i2c-N` paths to `/sys/class/drm/card*-*` connector metadata."""
        drm_root = self._sysfs_root / "class" / "drm"
        if not drm_root.is_dir():
            return {}

        buses: dict[str, DrmBusInfo] = {}
        try:
            entries = sorted(drm_root.iterdir(), key=lambda p: p.name)
        except OSError:
            return {}

        for entry in entries:
            match = _DRM_CONNECTOR_RE.match(entry.name)
            if not match or not entry.is_dir():
                continue

            conn_type = match.group(1)
            is_internal = conn_type.lower().startswith(_INTERNAL_CONNECTOR_PREFIXES)
            status = self._read_sysfs_text(entry / "status").lower()
            edid_candidate = entry / "edid"
            edid_path = edid_candidate if edid_candidate.is_file() else None

            i2c_names: set[str] = set()
            ddc_link = entry / "ddc"
            if ddc_link.exists() or ddc_link.is_symlink():
                target_name = self._resolve_i2c_name(ddc_link)
                if target_name:
                    i2c_names.add(target_name)

            for pattern in ("i2c-*", "drm_dp_aux*/i2c-*"):
                for aux_node in entry.glob(pattern):
                    target_name = self._resolve_i2c_name(aux_node)
                    if target_name:
                        i2c_names.add(target_name)

            for i2c_name in i2c_names:
                bus_path = f"/dev/{i2c_name}"
                info = DrmBusInfo(
                    bus_path=bus_path,
                    connector=entry.name,
                    is_internal=is_internal,
                    status=status,
                    edid_path=edid_path,
                )
                existing = buses.get(bus_path)
                # Prefer connected external connectors if multiple DRM entries reference one bus.
                if existing is None or (
                    (existing.is_internal or existing.status != "connected")
                    and not info.is_internal
                    and info.status == "connected"
                ):
                    buses[bus_path] = info

        return buses

    @staticmethod
    def _resolve_i2c_name(path: Path) -> str | None:
        candidates: list[str] = []
        if path.is_symlink():
            try:
                candidates.append(Path(os.readlink(path)).name)
            except OSError:
                pass
        try:
            candidates.append(path.resolve().name)
        except OSError:
            pass
        candidates.append(path.name)
        for name in candidates:
            if _BUS_NUMBER_RE.fullmatch(name):
                return name
        return None

    @staticmethod
    def _read_sysfs_text(path: Path) -> str:
        try:
            return path.read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            return ""

    def _pci_device_class(self, bus_path: str) -> str | None:
        """Walk parent sysfs device directories to find the owning PCI class (e.g., 0x030000)."""
        bus_name = Path(bus_path).name
        candidates = (
            self._sysfs_root / "bus" / "i2c" / "devices" / bus_name / "device",
            self._sysfs_root / "class" / "i2c-dev" / bus_name / "device",
        )
        root_resolved = self._sysfs_root.resolve()
        for start in candidates:
            if not start.exists():
                continue
            try:
                cur = start.resolve()
            except OSError:
                continue
            for _ in range(5):
                class_file = cur / "class"
                if class_file.is_file():
                    cls_text = self._read_sysfs_text(class_file).lower()
                    if cls_text.startswith("0x"):
                        return cls_text
                if cur == root_resolved or cur == cur.parent:
                    break
                cur = cur.parent
        return None

    def is_display_bus(self, bus_path: str, adapter_name: str) -> bool:
        """Determine safely via DRM/PCI sysfs whether `bus_path` is an external display DDC bus."""
        drm_info = self._scan_drm_buses().get(bus_path)
        if drm_info is not None:
            if drm_info.is_internal:
                logger.debug("Skipping internal panel bus %s (%s)", bus_path, drm_info.connector)
                return False
            if drm_info.status and drm_info.status != "connected":
                logger.debug(
                    "Skipping disconnected DRM bus %s (%s: %s)",
                    bus_path,
                    drm_info.connector,
                    drm_info.status,
                )
                return False
            if adapter_name and not is_candidate_display_bus(adapter_name):
                return False
            return True

        if not is_candidate_display_bus(adapter_name):
            return False

        pci_class = self._pci_device_class(bus_path)
        if pci_class is not None:
            # Only probe PCI Display Controllers (class 0x03xxxx); excludes SMBus/UCSI/USB/ISA.
            return pci_class.startswith("0x03")

        return True

    def read_edid(self, bus_path: str) -> bytes:
        # Prefer kernel-cached DRM sysfs EDID to avoid unnecessary I2C writes to address 0x50.
        drm_info = self._scan_drm_buses().get(bus_path)
        if drm_info is not None and drm_info.edid_path is not None:
            try:
                cached = drm_info.edid_path.read_bytes()
                if len(cached) >= 128 and parse_edid(cached[:128]) is not None:
                    return cached[:128]
            except OSError:
                pass

        with self._open_locked(bus_path) as fd:
            try:
                return self._read_edid_i2c_rdwr(fd)
            except OSError as exc:
                if exc.errno not in (errno.EOPNOTSUPP, errno.ENOTTY, errno.EINVAL):
                    raise self._translate_os_error(exc, bus_path, "reading EDID", EDID_I2C_ADDR) from exc

            # Fallback for adapters without I2C_RDWR support.
            try:
                fcntl.ioctl(fd, I2C_SLAVE, EDID_I2C_ADDR)
                self._write_all(fd, b"\x00", bus_path)
                data = bytearray()
                while len(data) < 128:
                    chunk = os.read(fd, 128 - len(data))
                    if not chunk:
                        break
                    data.extend(chunk)
                return bytes(data)
            except OSError as exc:
                raise self._translate_os_error(exc, bus_path, "reading EDID", EDID_I2C_ADDR) from exc

    @staticmethod
    def _read_edid_i2c_rdwr(fd: int) -> bytes:
        """Read 128-byte base EDID with an atomic I2C_RDWR repeated-start transaction."""
        write_buf = (ctypes.c_uint8 * 1)(0x00)
        read_buf = (ctypes.c_uint8 * 128)()
        msgs = (_I2CMsg * 2)(
            _I2CMsg(EDID_I2C_ADDR, 0, 1, write_buf),
            _I2CMsg(EDID_I2C_ADDR, I2C_M_RD, 128, read_buf),
        )
        ioctl_data = _I2CRdwrIoctlData(msgs, 2)
        fcntl.ioctl(fd, I2C_RDWR, ioctl_data, True)
        return bytes(read_buf)

    def transact_ddcci(
        self,
        bus_path: str,
        payload: bytes,
        read_length: int,
        delay: float,
    ) -> bytes:
        """Perform an atomic DDC/CI write + delay + read while keeping fd open and flocked."""
        with self._open_locked(bus_path) as fd:
            try:
                fcntl.ioctl(fd, I2C_SLAVE, DDCCI_I2C_ADDR)
                self._write_all(fd, payload, bus_path)
                if delay > 0:
                    time.sleep(delay)
                return os.read(fd, read_length)
            except OSError as exc:
                raise self._translate_os_error(
                    exc, bus_path, "transacting DDC/CI", DDCCI_I2C_ADDR
                ) from exc

    def set_ddcci(self, bus_path: str, payload: bytes, post_delay: float = 0.0) -> None:
        """Write a DDC/CI command while holding flock across the mandatory post-write delay."""
        with self._open_locked(bus_path) as fd:
            try:
                fcntl.ioctl(fd, I2C_SLAVE, DDCCI_I2C_ADDR)
                self._write_all(fd, payload, bus_path)
                if post_delay > 0:
                    time.sleep(post_delay)
            except OSError as exc:
                raise self._translate_os_error(
                    exc, bus_path, "writing DDC/CI", DDCCI_I2C_ADDR
                ) from exc

    def write_ddcci(self, bus_path: str, payload: bytes) -> None:
        self.set_ddcci(bus_path, payload, post_delay=0.0)

    def read_ddcci(self, bus_path: str, length: int) -> bytes:
        with self._open_locked(bus_path) as fd:
            try:
                fcntl.ioctl(fd, I2C_SLAVE, DDCCI_I2C_ADDR)
                return os.read(fd, length)
            except OSError as exc:
                raise self._translate_os_error(
                    exc, bus_path, "reading DDC/CI", DDCCI_I2C_ADDR
                ) from exc

    @staticmethod
    def _write_all(fd: int, payload: bytes, bus_path: str) -> None:
        written = os.write(fd, payload)
        if written != len(payload):
            raise DDCError(
                f"Short I2C write on {bus_path} ({written} of {len(payload)} bytes written)"
            )

    @staticmethod
    def _translate_os_error(exc: OSError, bus_path: str, action: str, addr: int) -> DDCError:
        if isinstance(exc, PermissionError) or exc.errno == errno.EACCES:
            return DDCPermissionError(f"Permission denied {action} on {bus_path}")
        if exc.errno == errno.EBUSY:
            return DDCError(
                f"{bus_path} address 0x{addr:02x} is busy (bound by a kernel driver such as 'ddcci')"
            )
        return DDCError(f"Failed {action} on {bus_path}: {exc}")

    @contextmanager
    def _open_locked(self, bus_path: str) -> Iterator[int]:
        try:
            fd = os.open(bus_path, os.O_RDWR)
        except PermissionError as exc:
            raise DDCPermissionError(f"Permission denied opening {bus_path}") from exc
        except OSError as exc:
            if exc.errno == errno.EACCES:
                raise DDCPermissionError(f"Permission denied opening {bus_path}") from exc
            raise DDCError(f"Cannot open {bus_path}: {exc}") from exc

        locked = False
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                locked = True
            except OSError as exc:
                if exc.errno not in (errno.EOPNOTSUPP, errno.ENOLCK, errno.EINVAL):
                    raise DDCError(f"Failed locking {bus_path}: {exc}") from exc
            yield fd
        finally:
            if locked:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            os.close(fd)


def is_candidate_display_bus(adapter_name: str) -> bool:
    """Filter out unidentified or known non-display motherboard I2C/SMBus controllers."""
    lowered = adapter_name.lower().strip()
    if not lowered:
        return False
    if any(pattern in lowered for pattern in _NON_DISPLAY_ADAPTER_PATTERNS):
        return False
    if _NON_DISPLAY_ADAPTER_WORD_RE.search(lowered):
        return False
    return True


def parse_bus_number(bus_path: str) -> int | None:
    match = _BUS_NUMBER_RE.search(bus_path)
    return int(match.group(1)) if match else None


class I2CDDCBackend(DDCBackend):
    """Communicates directly with Linux monitors over /dev/i2c-* using VESA DDC/CI."""

    name = "Direct I2C"

    def __init__(
        self,
        transport: I2CTransport | None = None,
        *,
        read_delay: float = 0.05,
        write_delay: float = 0.05,
        post_read_delay: float | None = None,
        retries: int = 3,
    ) -> None:
        self._transport: I2CTransport = transport or LinuxI2CTransport()
        self._read_delay = max(0.0, read_delay)
        self._write_delay = max(0.0, write_delay)
        if post_read_delay is None:
            self._post_read_delay = 0.04 if self._read_delay > 0 else 0.0
        else:
            self._post_read_delay = max(0.0, post_read_delay)
        self._retries = max(1, retries)
        self._locks_guard = threading.Lock()
        self._bus_locks: dict[str, threading.Lock] = {}
        self._bus_last_io: dict[str, float] = {}
        self._last_permission_denied: list[str] = []

    def _lock_for(self, bus_path: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._bus_locks.get(bus_path)
            if lock is None:
                lock = threading.Lock()
                self._bus_locks[bus_path] = lock
            return lock

    def _wait_bus_cooldown(self, bus_path: str) -> None:
        """Enforce VESA DDC/CI §4.1 inter-message quiet interval on a bus."""
        if self._post_read_delay <= 0:
            return
        last_io = self._bus_last_io.get(bus_path)
        if last_io is None:
            return
        remaining = self._post_read_delay - (time.monotonic() - last_io)
        if remaining > 0:
            time.sleep(remaining)

    def _mark_bus_io(self, bus_path: str) -> None:
        self._bus_last_io[bus_path] = time.monotonic()

    def _is_bus_candidate(self, bus_path: str, adapter: str) -> bool:
        checker = getattr(self._transport, "is_display_bus", None)
        if callable(checker):
            return bool(checker(bus_path, adapter))
        return is_candidate_display_bus(adapter)

    def detect_monitors(self) -> list[MonitorInfo]:
        monitors: list[MonitorInfo] = []
        permission_denied: list[str] = []

        for bus_path in self._transport.list_buses():
            adapter = self._transport.adapter_name(bus_path)
            if not self._is_bus_candidate(bus_path, adapter):
                logger.debug("Skipping non-display I2C bus %s (%s)", bus_path, adapter)
                continue

            try:
                monitor = self._probe_bus(bus_path)
            except DDCPermissionError as exc:
                logger.warning("Permission denied probing display bus %s: %s", bus_path, exc)
                permission_denied.append(bus_path)
                continue

            if monitor is not None:
                monitors.append(monitor)

        with self._locks_guard:
            self._last_permission_denied = list(permission_denied)

        if not monitors and permission_denied:
            buses_str = ", ".join(permission_denied)
            raise DDCPermissionError(
                f"Permission denied accessing display I2C bus(es): {buses_str}"
            )

        return monitors

    def diagnostics(self) -> BackendDiagnostics:
        diag = collect_diagnostics(active_backend=self.name)
        with self._locks_guard:
            denied = list(self._last_permission_denied)
        if denied:
            note = f"Permission denied accessing display I2C bus(es): {', '.join(denied)}"
            if note not in diag.issues:
                diag.issues.insert(0, note)
        return diag

    def _probe_bus(self, bus_path: str) -> MonitorInfo | None:
        # Step 1: Read-only EDID check at 0x50 (or DRM sysfs) ensures we only send DDC/CI to real monitors.
        try:
            with self._lock_for(bus_path):
                self._wait_bus_cooldown(bus_path)
                try:
                    edid_bytes = self._transport.read_edid(bus_path)
                finally:
                    self._mark_bus_io(bus_path)
        except DDCPermissionError:
            raise
        except DDCError as exc:
            logger.debug("EDID probe skipped on %s: %s", bus_path, exc)
            return None

        edid = parse_edid(edid_bytes)
        if edid is None:
            logger.debug("Invalid EDID header or checksum on %s", bus_path)
            return None

        bus_num = parse_bus_number(bus_path)
        monitor = MonitorInfo(
            id=f"i2c:{bus_path}",
            name=edid.display_name,
            manufacturer=edid.manufacturer_name,
            model=edid.model,
            serial=edid.serial,
            bus=bus_path,
            bus_number=bus_num,
            backend_name=self.name,
        )

        # Step 2: Query Brightness (0x10) and Contrast (0x12). At least one must succeed.
        brightness_ok = self._populate_feature(monitor, FeatureKind.BRIGHTNESS)
        contrast_ok = self._populate_feature(monitor, FeatureKind.CONTRAST)

        if not brightness_ok and not contrast_ok:
            logger.debug("Monitor %s on %s did not answer DDC/CI VCP queries", monitor.name, bus_path)
            return None

        return monitor

    def _populate_feature(self, monitor: MonitorInfo, feature: FeatureKind) -> bool:
        try:
            vcp = self.get_feature(monitor, feature)
        except UnsupportedVcpError:
            if feature is FeatureKind.BRIGHTNESS:
                monitor.supports_brightness = False
            else:
                monitor.supports_contrast = False
            return False
        except DDCPermissionError:
            raise
        except DDCError as exc:
            logger.debug(
                "Could not read %s on %s: %s", feature.value, monitor.bus, exc
            )
            if feature is FeatureKind.BRIGHTNESS:
                monitor.supports_brightness = False
            else:
                monitor.supports_contrast = False
            return False

        # All-zero VCP replies (current=0, max=0) are a common firmware sentinel for unsupported/locked VCPs.
        if vcp.current == 0 and vcp.maximum == 0:
            logger.debug(
                "Ignoring all-zero (0/0) %s reply on %s as unsupported",
                feature.value,
                monitor.bus,
            )
            if feature is FeatureKind.BRIGHTNESS:
                monitor.supports_brightness = False
            else:
                monitor.supports_contrast = False
            return False

        pct = vcp.to_percent()
        if feature is FeatureKind.BRIGHTNESS:
            monitor.brightness = pct
            monitor.brightness_max = vcp.maximum or 100
            monitor.supports_brightness = True
        else:
            monitor.contrast = pct
            monitor.contrast_max = vcp.maximum or 100
            monitor.supports_contrast = True
        return True

    def get_feature(self, monitor: MonitorInfo, feature: FeatureKind) -> VcpValue:
        if not monitor.bus:
            raise DDCError(f"Monitor '{monitor.name}' has no I2C bus path")

        packet = encode_get_vcp(feature.vcp_code)
        last_error: Exception | None = None
        transact = getattr(self._transport, "transact_ddcci", None)

        with self._lock_for(monitor.bus):
            for attempt in range(self._retries):
                self._wait_bus_cooldown(monitor.bus)
                wait_s = self._read_delay * (1.0 + 0.5 * attempt)
                try:
                    if callable(transact):
                        reply = transact(monitor.bus, packet, DDCCI_VCP_REPLY_LENGTH, wait_s)
                    else:
                        self._transport.write_ddcci(monitor.bus, packet)
                        if wait_s > 0:
                            time.sleep(wait_s)
                        reply = self._transport.read_ddcci(monitor.bus, DDCCI_VCP_REPLY_LENGTH)
                    return decode_vcp_reply(reply, expected_vcp=feature.vcp_code)
                except UnsupportedVcpError:
                    raise
                except DDCPermissionError:
                    raise
                except DDCError as exc:
                    last_error = exc
                    if attempt + 1 < self._retries and self._read_delay > 0:
                        time.sleep(self._read_delay * (attempt + 1))
                finally:
                    self._mark_bus_io(monitor.bus)

        assert last_error is not None
        raise last_error

    def set_feature(self, monitor: MonitorInfo, feature: FeatureKind, raw_value: int) -> None:
        if not monitor.bus:
            raise DDCError(f"Monitor '{monitor.name}' has no I2C bus path")

        packet = encode_set_vcp(feature.vcp_code, raw_value)
        last_error: Exception | None = None
        set_atomic = getattr(self._transport, "set_ddcci", None)

        with self._lock_for(monitor.bus):
            for attempt in range(self._retries):
                self._wait_bus_cooldown(monitor.bus)
                try:
                    if callable(set_atomic):
                        set_atomic(monitor.bus, packet, self._write_delay)
                    else:
                        self._transport.write_ddcci(monitor.bus, packet)
                        if self._write_delay > 0:
                            time.sleep(self._write_delay)
                    return
                except DDCPermissionError:
                    raise
                except DDCError as exc:
                    last_error = exc
                    if attempt + 1 < self._retries and self._write_delay > 0:
                        time.sleep(self._write_delay * (attempt + 1))
                finally:
                    self._mark_bus_io(monitor.bus)

        assert last_error is not None
        raise last_error
