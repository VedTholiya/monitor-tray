"""Unit tests for I2CDDCBackend, DdcutilBackend, AutoDDCBackend, and DemoDDCBackend."""

from __future__ import annotations

import ctypes
import errno
import fcntl
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from monitor_tray.ddc import (
    AutoDDCBackend,
    DDCError,
    DDCPermissionError,
    DdcutilBackend,
    DemoDDCBackend,
    I2CDDCBackend,
    UnsupportedVcpError,
    collect_diagnostics,
    create_backend,
)
from monitor_tray.ddc.ddcutil_backend import parse_detect_output, parse_vcp_output
from monitor_tray.ddc.i2c_backend import LinuxI2CTransport, is_candidate_display_bus
from monitor_tray.ddc.protocol import (
    DDCCI_VCP_REPLY_LENGTH,
    I2C_RDWR,
    I2C_SLAVE,
    OP_GET_VCP,
    OP_SET_VCP,
    VCP_BRIGHTNESS,
    VCP_CONTRAST,
)
from monitor_tray.models import FeatureKind, MonitorInfo, VcpValue
from tests.test_protocol import _make_edid, _make_vcp_reply


class FakeI2CTransport:
    """In-memory Linux /dev/i2c-* transport simulator."""

    def __init__(self) -> None:
        self.adapters: dict[str, str] = {}
        self.edids: dict[str, bytes] = {}
        self.vcp: dict[tuple[str, int], tuple[int, int]] = {}
        self.unsupported: set[tuple[str, int]] = set()
        self.fail_once: set[tuple[str, int]] = set()
        self.null_once: set[tuple[str, int]] = set()
        self.permission_denied_buses: set[str] = set()
        self.probed_edid_buses: list[str] = []
        self.read_lengths: list[int] = []
        self._last_requested_vcp: dict[str, int] = {}

    def list_buses(self) -> list[str]:
        return list(self.adapters.keys())

    def adapter_name(self, bus_path: str) -> str:
        return self.adapters.get(bus_path, "")

    def read_edid(self, bus_path: str) -> bytes:
        self.probed_edid_buses.append(bus_path)
        if bus_path in self.permission_denied_buses:
            raise DDCPermissionError(f"denied {bus_path}")
        if bus_path not in self.edids:
            raise DDCError(f"no edid on {bus_path}")
        return self.edids[bus_path]

    def write_ddcci(self, bus_path: str, payload: bytes) -> None:
        if bus_path in self.permission_denied_buses:
            raise DDCPermissionError(f"denied {bus_path}")
        opcode = payload[2]
        vcp_code = payload[3]
        if opcode == OP_GET_VCP:
            self._last_requested_vcp[bus_path] = vcp_code
        elif opcode == OP_SET_VCP:
            raw_val = (payload[4] << 8) | payload[5]
            _, max_val = self.vcp[(bus_path, vcp_code)]
            self.vcp[(bus_path, vcp_code)] = (raw_val, max_val)

    def read_ddcci(self, bus_path: str, length: int) -> bytes:
        self.read_lengths.append(length)
        vcp_code = self._last_requested_vcp[bus_path]
        key = (bus_path, vcp_code)
        if key in self.fail_once:
            self.fail_once.remove(key)
            return b"\x00" * 11  # triggers checksum/source error -> retry
        if key in self.null_once:
            self.null_once.remove(key)
            return bytes((0x6E, 0x80, 0xBE)) + b"\x00" * 8  # VESA Null Message -> retry
        if key in self.unsupported:
            return _make_vcp_reply(vcp_code, 0, 100, result_code=0x01)
        cur, mx = self.vcp[key]
        return _make_vcp_reply(vcp_code, cur, mx)


def test_candidate_bus_filter() -> None:
    assert is_candidate_display_bus("AMDGPU DM i2c hw bus 1")
    assert is_candidate_display_bus("NVIDIA i2c adapter 2 at 1:00.0")
    assert is_candidate_display_bus("i915 gmbus dpb")
    assert is_candidate_display_bus("DPMST")
    assert is_candidate_display_bus("Thunderbolt DP AUX bus")
    assert is_candidate_display_bus("DisplayPort high-speed AUX")

    assert not is_candidate_display_bus("")
    assert not is_candidate_display_bus("   ")
    assert not is_candidate_display_bus("SMBus I801 adapter at efa0")
    assert not is_candidate_display_bus("Synopsys DesignWare I2C adapter")
    assert not is_candidate_display_bus("DesignWare I2C adapter")
    assert not is_candidate_display_bus("AMDGPU SMU")
    assert not is_candidate_display_bus("NVIDIA GPU I2C adapter")
    assert not is_candidate_display_bus("Intel LPSS I2C")
    assert not is_candidate_display_bus("Intel ISH I2C")
    assert not is_candidate_display_bus("DDR4 SPD bus")
    assert not is_candidate_display_bus("i2c-amd-mp2")


def test_linux_i2c_transport_drm_and_pci_filtering(tmp_path: Path) -> None:
    sysfs = tmp_path / "sys"
    drm = sysfs / "class" / "drm"
    i2c_dev = sysfs / "class" / "i2c-dev"
    i2c_bus = sysfs / "bus" / "i2c" / "devices"
    pci = sysfs / "devices" / "pci0000:00"

    edid_dell = _make_edid("DEL", model="DELL U2723QE", serial="SER1")
    edid_edp = _make_edid("LGD", model="LaptopPanel")

    # Connected external DP monitor on i2c-5 with cached DRM EDID
    dp1 = drm / "card1-DP-1"
    dp1.mkdir(parents=True)
    (dp1 / "status").write_text("connected\n", encoding="utf-8")
    (dp1 / "edid").write_bytes(edid_dell)
    (dp1 / "ddc").symlink_to(i2c_bus / "i2c-5")

    # Internal laptop eDP panel on i2c-2 -> must be skipped!
    edp1 = drm / "card0-eDP-1"
    edp1.mkdir(parents=True)
    (edp1 / "status").write_text("connected\n", encoding="utf-8")
    (edp1 / "edid").write_bytes(edid_edp)
    (edp1 / "ddc").symlink_to(i2c_bus / "i2c-2")

    # Disconnected HDMI port on i2c-3 -> must be skipped!
    hdmi1 = drm / "card1-HDMI-A-1"
    hdmi1.mkdir(parents=True)
    (hdmi1 / "status").write_text("disconnected\n", encoding="utf-8")
    (hdmi1 / "ddc").symlink_to(i2c_bus / "i2c-3")

    # Non-DRM PCI devices:
    # i2c-6: NVIDIA proprietary display adapter (PCI class 0x030000) -> allowed
    nv_gpu = pci / "0000:01:00.0"
    nv_gpu.mkdir(parents=True)
    (nv_gpu / "class").write_text("0x030000\n", encoding="utf-8")
    (i2c_bus / "i2c-6").mkdir(parents=True)
    (i2c_bus / "i2c-6" / "device").symlink_to(nv_gpu)

    # i2c-7: NVIDIA USB-C UCSI controller (PCI class 0x0c8000) -> excluded
    nv_ucsi = pci / "0000:01:00.3"
    nv_ucsi.mkdir(parents=True)
    (nv_ucsi / "class").write_text("0x0c8000\n", encoding="utf-8")
    (i2c_bus / "i2c-7").mkdir(parents=True)
    (i2c_bus / "i2c-7" / "device").symlink_to(nv_ucsi)

    # i2c-8: Generic motherboard SMBus with obscure name (PCI class 0x0c0500) -> excluded
    mb_smbus = pci / "0000:00:1f.4"
    mb_smbus.mkdir(parents=True)
    (mb_smbus / "class").write_text("0x0c0500\n", encoding="utf-8")
    (i2c_bus / "i2c-8").mkdir(parents=True)
    (i2c_bus / "i2c-8" / "device").symlink_to(mb_smbus)

    # i2c-9: AMDGPU SMU on PCI display class 0x030000 -> excluded by name filter
    amd_gpu = pci / "0000:03:00.0"
    amd_gpu.mkdir(parents=True)
    (amd_gpu / "class").write_text("0x030000\n", encoding="utf-8")
    (i2c_bus / "i2c-9").mkdir(parents=True)
    (i2c_bus / "i2c-9" / "device").symlink_to(amd_gpu)

    for num, name in [
        (2, "i915 gmbus edp"),
        (3, "AMDGPU DM i2c hw bus 0"),
        (5, "AMDGPU DM i2c hw bus 1"),
        (6, "NVIDIA i2c adapter 2 at 1:00.0"),
        (7, "NVIDIA GPU I2C adapter"),
        (8, "Motherboard Mystery Bus"),
        (9, "AMDGPU SMU"),
    ]:
        (i2c_dev / f"i2c-{num}").mkdir(parents=True, exist_ok=True)
        (i2c_dev / f"i2c-{num}" / "name").write_text(f"{name}\n", encoding="utf-8")

    transport = LinuxI2CTransport(sysfs_root=sysfs)
    assert transport.is_display_bus("/dev/i2c-5", transport.adapter_name("/dev/i2c-5"))
    assert not transport.is_display_bus("/dev/i2c-2", transport.adapter_name("/dev/i2c-2"))
    assert not transport.is_display_bus("/dev/i2c-3", transport.adapter_name("/dev/i2c-3"))
    assert transport.is_display_bus("/dev/i2c-6", transport.adapter_name("/dev/i2c-6"))
    assert not transport.is_display_bus("/dev/i2c-7", transport.adapter_name("/dev/i2c-7"))
    assert not transport.is_display_bus("/dev/i2c-8", transport.adapter_name("/dev/i2c-8"))
    assert not transport.is_display_bus("/dev/i2c-9", transport.adapter_name("/dev/i2c-9"))

    # Reading EDID on DRM-backed bus uses kernel-cached sysfs EDID without opening /dev/i2c-5
    assert transport.read_edid("/dev/i2c-5") == edid_dell


def test_linux_i2c_transport_ioctl_rdwr_flock_and_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    events: list[str] = []
    edid_bytes = _make_edid("DEL", model="DELL U2723QE")
    vcp_reply = _make_vcp_reply(VCP_BRIGHTNESS, 75, 100)

    def fake_open(path: str, flags: int) -> int:
        events.append(f"open:{path}")
        return 42

    def fake_close(fd: int) -> None:
        events.append(f"close:{fd}")

    def fake_flock(fd: int, op: int) -> None:
        if op == fcntl.LOCK_EX:
            events.append(f"lock:{fd}")
        elif op == fcntl.LOCK_UN:
            events.append(f"unlock:{fd}")

    def fake_ioctl(fd: int, request: int, arg, mutate_flag: bool = False) -> int:
        events.append(f"ioctl:{hex(request)}")
        if request == I2C_RDWR:
            assert arg.nmsgs == 2
            read_msg = arg.msgs[1]
            assert read_msg.len == 128
            ctypes.memmove(read_msg.buf, edid_bytes, 128)
            return 2
        return 0

    def fake_write(fd: int, data: bytes) -> int:
        events.append(f"write:{len(data)}")
        return len(data)

    def fake_read(fd: int, length: int) -> bytes:
        events.append(f"read:{length}")
        return vcp_reply[:length]

    monkeypatch.setattr(os, "open", fake_open)
    monkeypatch.setattr(os, "close", fake_close)
    monkeypatch.setattr(fcntl, "flock", fake_flock)
    monkeypatch.setattr(fcntl, "ioctl", fake_ioctl)
    monkeypatch.setattr(os, "write", fake_write)
    monkeypatch.setattr(os, "read", fake_read)

    transport = LinuxI2CTransport(sysfs_root=tmp_path / "empty_sys")

    # EDID read uses I2C_RDWR repeated-start under flock
    assert transport.read_edid("/dev/i2c-5") == edid_bytes
    assert events == ["open:/dev/i2c-5", "lock:42", f"ioctl:{hex(I2C_RDWR)}", "unlock:42", "close:42"]

    # transact_ddcci keeps single fd open and flocked across write + read
    events.clear()
    reply = transport.transact_ddcci("/dev/i2c-5", b"\x51\x82\x01\x10\xac", 11, 0.0)
    assert reply == vcp_reply
    assert events == [
        "open:/dev/i2c-5",
        "lock:42",
        f"ioctl:{hex(I2C_SLAVE)}",
        "write:5",
        "read:11",
        "unlock:42",
        "close:42",
    ]

    # Short write must raise DDCError
    monkeypatch.setattr(os, "write", lambda _fd, _data: 2)
    with pytest.raises(DDCError, match="Short I2C write"):
        transport.write_ddcci("/dev/i2c-5", b"\x51\x84\x03\x10\x00\x32\x99")

    # EBUSY on I2C_SLAVE gives clear driver-conflict message
    def busy_ioctl(_fd: int, _req: int, _arg, _mut: bool = False) -> int:
        raise OSError(errno.EBUSY, "Device or resource busy")

    monkeypatch.setattr(fcntl, "ioctl", busy_ioctl)
    with pytest.raises(DDCError, match="busy.*ddcci"):
        transport.write_ddcci("/dev/i2c-5", b"\x51\x84\x03\x10\x00\x32\x99")


def test_i2c_backend_detect_read_write_and_retry() -> None:
    transport = FakeI2CTransport()
    transport.adapters = {
        "/dev/i2c-0": "SMBus I801 adapter at efa0",
        "/dev/i2c-5": "AMDGPU DM i2c hw bus 1",
        "/dev/i2c-7": "AMDGPU DM aux hw bus 2",
    }
    transport.edids["/dev/i2c-5"] = _make_edid("DEL", model="DELL U2723QE", serial="ABC123")
    transport.edids["/dev/i2c-7"] = _make_edid("GSM", model="27GN950")

    transport.vcp[("/dev/i2c-5", VCP_BRIGHTNESS)] = (70, 100)
    transport.vcp[("/dev/i2c-5", VCP_CONTRAST)] = (50, 100)
    transport.vcp[("/dev/i2c-7", VCP_BRIGHTNESS)] = (128, 255)
    transport.unsupported.add(("/dev/i2c-7", VCP_CONTRAST))
    # Simulate a transient I2C read glitch on first attempt and a Null Message on contrast
    transport.fail_once.add(("/dev/i2c-5", VCP_BRIGHTNESS))
    transport.null_once.add(("/dev/i2c-5", VCP_CONTRAST))

    backend = I2CDDCBackend(transport=transport, read_delay=0, write_delay=0, retries=3)
    monitors = backend.detect_monitors()

    # SMBus /dev/i2c-0 must never even be EDID-probed
    assert "/dev/i2c-0" not in transport.probed_edid_buses
    # Standard VESA VCP reply reads request exactly 11 bytes (never 12)
    assert transport.read_lengths and all(n == DDCCI_VCP_REPLY_LENGTH for n in transport.read_lengths)
    assert len(monitors) == 2

    m1, m2 = monitors
    assert m1.name == "DELL U2723QE"
    assert m1.bus == "/dev/i2c-5"
    assert m1.bus_number == 5
    assert m1.brightness == 70
    assert m1.contrast == 50
    assert m1.supports_brightness and m1.supports_contrast

    assert m2.name == "LG 27GN950"
    assert m2.brightness == 50  # 128/255 rounds to 50%
    assert m2.brightness_max == 255
    assert m2.supports_brightness and not m2.supports_contrast

    # Write scaled brightness to m2 (100% -> raw 255) and contrast to m1
    backend.set_percent(m2, FeatureKind.BRIGHTNESS, 100)
    assert transport.vcp[("/dev/i2c-7", VCP_BRIGHTNESS)][0] == 255

    backend.set_percent(m1, FeatureKind.CONTRAST, 80)
    assert transport.vcp[("/dev/i2c-5", VCP_CONTRAST)][0] == 80


def test_i2c_backend_all_zero_sentinel_and_permission_propagation() -> None:
    transport = FakeI2CTransport()
    transport.adapters = {
        "/dev/i2c-5": "AMDGPU DM i2c hw bus 1",
        "/dev/i2c-6": "AMDGPU DM i2c hw bus 2",
    }
    transport.edids["/dev/i2c-5"] = _make_edid("DEL", model="DELL U2723QE")
    transport.edids["/dev/i2c-6"] = _make_edid("GSM", model="27GN950")
    # Bus 5 reports all-zero (0, 0) for contrast (common unsupported sentinel) and (50, 0) for brightness quirk
    transport.vcp[("/dev/i2c-5", VCP_BRIGHTNESS)] = (50, 0)
    transport.vcp[("/dev/i2c-5", VCP_CONTRAST)] = (0, 0)
    # Bus 6 reports all-zero for both -> skipped as non-DDC monitor
    transport.vcp[("/dev/i2c-6", VCP_BRIGHTNESS)] = (0, 0)
    transport.vcp[("/dev/i2c-6", VCP_CONTRAST)] = (0, 0)

    backend = I2CDDCBackend(transport=transport, read_delay=0, write_delay=0)
    mons = backend.detect_monitors()
    assert len(mons) == 1
    assert mons[0].supports_brightness and mons[0].brightness == 50
    assert not mons[0].supports_contrast

    # When all candidate display buses fail with permission denied, detect_monitors raises DDCPermissionError
    transport.permission_denied_buses = {"/dev/i2c-5", "/dev/i2c-6"}
    with pytest.raises(DDCPermissionError, match="/dev/i2c-5"):
        backend.detect_monitors()
    diag = backend.diagnostics()
    assert any("/dev/i2c-5" in issue for issue in diag.issues)


def test_i2c_backend_propagates_permission_error_on_write() -> None:
    transport = FakeI2CTransport()
    transport.adapters = {"/dev/i2c-5": "AMDGPU DM i2c hw bus 1"}
    transport.edids["/dev/i2c-5"] = _make_edid("DEL", model="DELL U2723QE")
    transport.vcp[("/dev/i2c-5", VCP_BRIGHTNESS)] = (60, 100)
    transport.vcp[("/dev/i2c-5", VCP_CONTRAST)] = (50, 100)

    backend = I2CDDCBackend(transport=transport, read_delay=0, write_delay=0, retries=3)
    mon = backend.detect_monitors()[0]
    transport.permission_denied_buses.add("/dev/i2c-5")
    with pytest.raises(DDCPermissionError):
        backend.set_percent(mon, FeatureKind.BRIGHTNESS, 40)


def test_collect_diagnostics_reports_partial_permissions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("monitor_tray.ddc.base.glob.glob", lambda _p: ["/dev/i2c-0", "/dev/i2c-5", "/dev/i2c-6"])
    monkeypatch.setattr("monitor_tray.ddc.base.os.access", lambda dev, _mode: dev == "/dev/i2c-0")
    monkeypatch.setattr("monitor_tray.ddc.base.shutil.which", lambda _name: "/usr/bin/ddcutil")

    diag = collect_diagnostics("Direct I2C")
    assert len(diag.accessible_i2c_devices) == 1
    assert len(diag.inaccessible_i2c_devices) == 2
    assert any("inaccessible" in issue.lower() for issue in diag.issues)
    assert any("usermod" in cmd for cmd in diag.suggested_commands)


def test_parse_ddcutil_detect_terse_verbose_phantom_and_binary_serial() -> None:
    terse = """
Display 1
   I2C bus:             /dev/i2c-5
   DRM connector:       card1-DP-1
   Monitor:             DEL:DELL U2723QE:9F4K2M3

Phantom display
   I2C bus:             /dev/i2c-99
   DRM connector:       card1-DP-2
   Monitor:             BAD:GHOST_OVERWRITE:WRONG

Invalid display
   I2C bus:             /dev/i2c-2
   DRM connector:       card1-eDP-1
   Monitor:             LGD::

Display 2
   I2C bus:             /dev/i2c-8
   Monitor:             GSM:27GN950:
"""
    monitors = parse_detect_output(terse)
    assert len(monitors) == 2
    assert monitors[0].name == "DELL U2723QE"
    assert monitors[0].bus == "/dev/i2c-5"
    assert monitors[0].bus_number == 5
    assert monitors[0].serial == "9F4K2M3"
    assert monitors[1].name == "LG 27GN950"
    assert monitors[1].bus_number == 8

    verbose = """
Display 1
   I2C bus:  /dev/i2c-4
   EDID synopsis:
      Mfg id:               SAM - Samsung Electric Company
      Model:                Odyssey G7
      Product code:         28741  (0x7045)
      Serial number:        H4ZN900
      Binary serial number: 808464433 (0x30303031)

Display 2
   I2C bus:  /dev/i2c-6
   EDID synopsis:
      Mfg id:               DEL - UNK
      Model:                U2723QE
      Serial number:        (null)
      Binary serial number: 123456 (0x0001e240)
"""
    v_mons = parse_detect_output(verbose)
    assert len(v_mons) == 2
    assert v_mons[0].name == "Samsung Electric Company Odyssey G7"
    assert v_mons[0].bus_number == 4
    # Binary serial number must NOT overwrite ASCII Serial number
    assert v_mons[0].serial == "H4ZN900"
    # UNK mfg name falls back to PNP lookup ("DEL" -> "Dell") and (null) is ignored
    assert v_mons[1].name == "Dell U2723QE"
    assert v_mons[1].serial == ""


def test_parse_ddcutil_vcp_outputs() -> None:
    assert parse_vcp_output("VCP 10 C 75 100", expected_vcp=0x10) == VcpValue(75, 100)
    assert parse_vcp_output(
        "VCP code 0x12 (Contrast                      ): current value =    62, max value =   100",
        expected_vcp=0x12,
    ) == VcpValue(62, 100)

    # Harmless warning containing 'unsupported' does not poison a valid VCP reply
    assert parse_vcp_output(
        "WARNING: unsupported kernel feature\nVCP 10 C 80 100\n",
        expected_vcp=0x10,
    ) == VcpValue(80, 100)

    # Standard terse unsupported output: VCP <hex> ERR
    with pytest.raises(UnsupportedVcpError):
        parse_vcp_output("VCP 12 ERR", expected_vcp=0x12)

    # Mismatched VCP code rejected
    with pytest.raises(DDCError, match="VCP code mismatch"):
        parse_vcp_output("VCP 12 C 50 100", expected_vcp=0x10)


def test_ddcutil_backend_end_to_end_mocked() -> None:
    calls: list[list[str]] = []

    def fake_runner(cmd: list[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if "detect" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout="Display 1\n  I2C bus: /dev/i2c-6\n  Monitor: BNQ:PD2705U:SN1\n",
                stderr="",
            )
        if "getvcp" in cmd and "10" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="VCP 10 C 65 100\n", stderr="")
        if "getvcp" in cmd and "12" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="VCP 12 C 45 100\n", stderr="")
        if "setvcp" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected command: {cmd}")

    backend = DdcutilBackend(executable="/usr/bin/ddcutil", runner=fake_runner)
    monitors = backend.detect_monitors()
    assert len(monitors) == 1
    assert monitors[0].name == "BenQ PD2705U"
    assert monitors[0].brightness == 65
    assert monitors[0].contrast == 45

    backend.set_percent(monitors[0], FeatureKind.BRIGHTNESS, 90)
    assert calls[-1] == ["/usr/bin/ddcutil", "--bus", "6", "setvcp", "10", "90", "--noverify"]

    # 16-bit upper clamp in set_feature
    backend.set_feature(monitors[0], FeatureKind.BRIGHTNESS, 999999)
    assert calls[-1] == ["/usr/bin/ddcutil", "--bus", "6", "setvcp", "10", "65535", "--noverify"]


def test_ddcutil_backend_errors_fallbacks_and_rwlock() -> None:
    # executable="" must explicitly disable ddcutil without falling back to shutil.which
    assert not DdcutilBackend(executable="").is_available

    # Non-zero detect exit raises DDCPermissionError / DDCError instead of silently returning []
    perm_backend = DdcutilBackend(
        executable="/usr/bin/ddcutil",
        runner=lambda cmd, _t: subprocess.CompletedProcess(
            cmd, 1, stdout="", stderr="Cannot open /dev/i2c-5: Permission denied"
        ),
    )
    with pytest.raises(DDCPermissionError):
        perm_backend.detect_monitors()

    err_backend = DdcutilBackend(
        executable="/usr/bin/ddcutil",
        runner=lambda cmd, _t: subprocess.CompletedProcess(
            cmd, 1, stdout="", stderr="libddcutil initialization failed"
        ),
    )
    with pytest.raises(DDCError):
        err_backend.detect_monitors()

    # Non-option error mentioning --noverify must NOT trigger a second retry without --noverify
    set_calls: list[list[str]] = []

    def fail_set_runner(cmd: list[str], _t: float) -> subprocess.CompletedProcess[str]:
        set_calls.append(cmd)
        return subprocess.CompletedProcess(
            cmd, 1, stdout="", stderr="DDC communication failed while running setvcp --noverify"
        )

    set_backend = DdcutilBackend(executable="/usr/bin/ddcutil", runner=fail_set_runner)
    mon = MonitorInfo(id="bus:/dev/i2c-6", name="Test", bus="/dev/i2c-6", bus_number=6)
    with pytest.raises(DDCError):
        set_backend.set_feature(mon, FeatureKind.BRIGHTNESS, 50)
    assert len(set_calls) == 1

    # RWLock guarantees detect_monitors() never overlaps with concurrent set_feature()
    overlap_detected = False
    detect_active = False
    set_active = False
    state_lock = threading.Lock()
    detect_started = threading.Event()
    allow_detect_finish = threading.Event()

    def concurrent_runner(cmd: list[str], _t: float) -> subprocess.CompletedProcess[str]:
        nonlocal overlap_detected, detect_active, set_active
        if "detect" in cmd:
            with state_lock:
                detect_active = True
                if set_active:
                    overlap_detected = True
            detect_started.set()
            allow_detect_finish.wait(timeout=2.0)
            with state_lock:
                detect_active = False
            return subprocess.CompletedProcess(
                cmd, 0, stdout="Display 1\n  I2C bus: /dev/i2c-6\n  Monitor: DEL:U2723QE:SN1\n", stderr=""
            )
        if "getvcp" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="VCP 10 C 50 100\n", stderr="")
        if "setvcp" in cmd:
            with state_lock:
                set_active = True
                if detect_active:
                    overlap_detected = True
            time.sleep(0.02)
            with state_lock:
                set_active = False
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(cmd)

    rw_backend = DdcutilBackend(executable="/usr/bin/ddcutil", runner=concurrent_runner)
    t_detect = threading.Thread(target=rw_backend.detect_monitors)
    t_detect.start()
    assert detect_started.wait(timeout=2.0)

    t_set = threading.Thread(target=rw_backend.set_feature, args=(mon, FeatureKind.BRIGHTNESS, 70))
    t_set.start()
    time.sleep(0.05)
    allow_detect_finish.set()

    t_detect.join(timeout=3.0)
    t_set.join(timeout=3.0)
    assert not overlap_detected


def test_ddcutil_real_subprocess_non_utf8_and_close_termination() -> None:
    # Non-UTF-8 EDID bytes in stdout must not crash with UnicodeDecodeError
    backend = DdcutilBackend(executable=sys.executable, timeout=5.0)
    res = backend._run(
        [
            "-c",
            "import sys; sys.stdout.buffer.write(b'Display 1\\n  I2C bus: /dev/i2c-5\\n  Monitor: DEL:Bad\\xffName:SN1\\n')",
        ]
    )
    assert res.returncode == 0
    mons = parse_detect_output(res.stdout)
    assert len(mons) == 1
    assert mons[0].bus_number == 5

    # close() terminates a long-running child subprocess promptly
    slow_backend = DdcutilBackend(executable=sys.executable, timeout=10.0)
    exc_box: list[BaseException] = []

    def run_slow() -> None:
        try:
            slow_backend._run(["-c", "import time; time.sleep(10)"])
        except BaseException as exc:
            exc_box.append(exc)

    t = threading.Thread(target=run_slow)
    t.start()
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        with slow_backend._procs_lock:
            if slow_backend._active_procs:
                break
        time.sleep(0.01)

    t0 = time.monotonic()
    slow_backend.close()
    t.join(timeout=2.0)
    elapsed = time.monotonic() - t0
    assert not t.is_alive()
    assert elapsed < 1.5


def test_auto_backend_fallback_and_clean_empty_behavior() -> None:
    transport = FakeI2CTransport()
    transport.adapters = {"/dev/i2c-5": "AMDGPU DM i2c hw bus 1"}
    transport.edids["/dev/i2c-5"] = _make_edid("DEL", model="DELL U2723QE")
    transport.vcp[("/dev/i2c-5", VCP_BRIGHTNESS)] = (55, 100)
    transport.vcp[("/dev/i2c-5", VCP_CONTRAST)] = (50, 100)

    ddcutil_missing = DdcutilBackend(executable="")
    i2c_backend = I2CDDCBackend(transport=transport, read_delay=0, write_delay=0)

    auto = AutoDDCBackend(ddcutil_backend=ddcutil_missing, i2c_backend=i2c_backend)
    mons = auto.detect_monitors()
    assert len(mons) == 1
    assert auto.active_backend_name == "Direct I2C"

    auto.set_percent(mons[0], FeatureKind.BRIGHTNESS, 33)
    assert transport.vcp[("/dev/i2c-5", VCP_BRIGHTNESS)][0] == 33

    # When ddcutil runs cleanly and returns 0 monitors (e.g. laptop with no external display),
    # AutoDDCBackend must NOT trigger redundant raw I2C probing.
    transport.probed_edid_buses.clear()
    ddcutil_empty = DdcutilBackend(
        executable="/usr/bin/ddcutil",
        runner=lambda cmd, _t: subprocess.CompletedProcess(cmd, 0, stdout="", stderr=""),
    )
    auto_empty = AutoDDCBackend(ddcutil_backend=ddcutil_empty, i2c_backend=i2c_backend)
    assert auto_empty.detect_monitors() == []
    assert auto_empty.active_backend_name == "ddcutil"
    assert transport.probed_edid_buses == []

    # When ddcutil raises DDCPermissionError, AutoDDCBackend propagates it instead of re-probing raw I2C
    ddcutil_denied = DdcutilBackend(
        executable="/usr/bin/ddcutil",
        runner=lambda cmd, _t: subprocess.CompletedProcess(
            cmd, 1, stdout="", stderr="Permission denied opening /dev/i2c-5"
        ),
    )
    auto_denied = AutoDDCBackend(ddcutil_backend=ddcutil_denied, i2c_backend=i2c_backend)
    with pytest.raises(DDCPermissionError):
        auto_denied.detect_monitors()
    assert transport.probed_edid_buses == []


def test_demo_backend_and_factory() -> None:
    demo = create_backend("demo")
    assert isinstance(demo, DemoDDCBackend)
    mons = demo.detect_monitors()
    assert len(mons) == 2

    with pytest.raises(ValueError, match="Unknown backend"):
        create_backend("invalid-backend")
