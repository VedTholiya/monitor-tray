"""Linux ddcutil CLI backend for broad DDC/CI hardware compatibility."""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import threading
from contextlib import contextmanager
from typing import Callable, Iterator

from monitor_tray.ddc.base import DDCBackend
from monitor_tray.ddc.i2c_backend import parse_bus_number
from monitor_tray.ddc.protocol import (
    DDCError,
    DDCPermissionError,
    PNP_MANUFACTURERS,
    UnsupportedVcpError,
)
from monitor_tray.models import FeatureKind, MonitorInfo, VcpValue

logger = logging.getLogger(__name__)

CommandRunner = Callable[[list[str], float], subprocess.CompletedProcess[str]]

_DISPLAY_HEADER_RE = re.compile(r"^Display\s+(\d+)\s*$")
_INVALID_HEADER_RE = re.compile(r"^(?:Invalid|Phantom)\s+display\b", re.IGNORECASE)
_I2C_BUS_RE = re.compile(r"^I2C bus:\s*(\S+)", re.IGNORECASE)
_TERSE_MONITOR_RE = re.compile(r"^Monitor:\s*(.+)$", re.IGNORECASE)
_MFG_ID_RE = re.compile(r"^Mfg id:\s*([A-Z0-9]{3})(?:\s*-\s*(.+))?$", re.IGNORECASE)
_MODEL_RE = re.compile(r"^Model:\s*(.+)$", re.IGNORECASE)
_SERIAL_RE = re.compile(r"^Serial number:\s*(.+)$", re.IGNORECASE)

# Example terse output: "VCP 10 C 75 100" or "VCP 12 ERR"
_VCP_TERSE_RE = re.compile(r"\bVCP\s+([0-9A-Fa-f]+)\s+C\s+(\d+)\s+(\d+)\b")
_VCP_TERSE_ERR_RE = re.compile(r"\bVCP\s+([0-9A-Fa-f]+)\s+ERR\b", re.IGNORECASE)
# Example verbose output: "VCP code 0x10 (Brightness): current value =    75, max value =   100"
_VCP_VERBOSE_RE = re.compile(
    r"current value\s*=\s*(\d+)\s*,\s*max value\s*=\s*(\d+)", re.IGNORECASE
)
_VCP_VERBOSE_CODE_RE = re.compile(r"VCP code\s+0x([0-9A-Fa-f]+)", re.IGNORECASE)

_PLACEHOLDER_MFG_NAMES = frozenset({"unk", "unknown", "invalid", "unspecified", "(null)"})
_PLACEHOLDER_TEXT_VALUES = frozenset({"(null)", "unspecified"})
_UNKNOWN_OPTION_HINTS = (
    "unknown option",
    "invalid option",
    "unrecognized option",
    "invalid argument",
)


class _RWLock:
    """Writer-preferring reader/writer lock to serialize `ddcutil detect` against per-bus ops."""

    def __init__(self) -> None:
        self._cond = threading.Condition(threading.Lock())
        self._readers = 0
        self._writer = False
        self._waiting_writers = 0

    @contextmanager
    def read_lock(self) -> Iterator[None]:
        with self._cond:
            while self._writer or self._waiting_writers > 0:
                self._cond.wait()
            self._readers += 1
        try:
            yield
        finally:
            with self._cond:
                self._readers -= 1
                if self._readers == 0:
                    self._cond.notify_all()

    @contextmanager
    def write_lock(self) -> Iterator[None]:
        with self._cond:
            self._waiting_writers += 1
            try:
                while self._writer or self._readers > 0:
                    self._cond.wait()
                self._writer = True
            finally:
                self._waiting_writers -= 1
        try:
            yield
        finally:
            with self._cond:
                self._writer = False
                self._cond.notify_all()


def _c_locale_env() -> dict[str, str]:
    env = os.environ.copy()
    env["LC_ALL"] = "C"
    return env


def _default_runner(cmd: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_c_locale_env(),
        timeout=timeout,
        check=False,
    )


def _is_unknown_option(output: str, flag: str) -> bool:
    lowered = output.lower()
    return flag.lower() in lowered and any(hint in lowered for hint in _UNKNOWN_OPTION_HINTS)


def _is_permission_error(output: str) -> bool:
    lowered = output.lower()
    return (
        "permission denied" in lowered
        or "eacces" in lowered
        or ("cannot open /dev/i2c" in lowered and "permission" in lowered)
    )


def _is_unsupported_error(output: str) -> bool:
    lowered = output.lower()
    return (
        "unsupported" in lowered
        or "not supported" in lowered
        or ("vcp code" in lowered and "not found" in lowered)
    )


def _build_monitor_name(mfg_code: str, mfg_name: str, model: str, display_num: int) -> str:
    clean_model = model.strip()
    clean_mfg = (mfg_name or PNP_MANUFACTURERS.get(mfg_code.upper(), mfg_code)).strip()
    if clean_model and clean_mfg:
        if clean_model.lower().startswith(clean_mfg.lower()) or (
            mfg_code and clean_model.lower().startswith(mfg_code.lower())
        ):
            return clean_model
        return f"{clean_mfg} {clean_model}"
    if clean_model:
        return clean_model
    if clean_mfg:
        return f"{clean_mfg} Display #{display_num}"
    return f"External Display #{display_num}"


def parse_detect_output(output: str, backend_name: str = "ddcutil") -> list[MonitorInfo]:
    """Parse both `ddcutil detect --terse` and standard `ddcutil detect` outputs."""
    monitors: list[MonitorInfo] = []

    current_display: int | None = None
    in_invalid = False
    bus = ""
    mfg_code = ""
    mfg_name = ""
    model = ""
    serial = ""

    def flush() -> None:
        nonlocal current_display, in_invalid, bus, mfg_code, mfg_name, model, serial
        if current_display is not None and not in_invalid:
            bus_num = parse_bus_number(bus) if bus else None
            resolved_mfg = mfg_name or PNP_MANUFACTURERS.get(mfg_code.upper(), mfg_code)
            name = _build_monitor_name(mfg_code, resolved_mfg, model, current_display)
            mon_id = f"bus:{bus}" if bus else f"display:{current_display}"
            monitors.append(
                MonitorInfo(
                    id=mon_id,
                    name=name,
                    manufacturer=resolved_mfg,
                    model=model.strip(),
                    serial=serial.strip(),
                    bus=bus,
                    bus_number=bus_num,
                    display_number=current_display,
                    backend_name=backend_name,
                )
            )
        current_display = None
        in_invalid = False
        bus = ""
        mfg_code = ""
        mfg_name = ""
        model = ""
        serial = ""

    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        is_indented = raw_line[0].isspace()

        header_match = _DISPLAY_HEADER_RE.match(line)
        if header_match:
            flush()
            current_display = int(header_match.group(1))
            continue

        # Any non-indented non-Display header (Invalid display, Phantom display, notes/warnings)
        # ends the current display section so its fields cannot corrupt the prior valid display.
        if not is_indented or _INVALID_HEADER_RE.match(line):
            flush()
            in_invalid = True
            continue

        if current_display is None or in_invalid:
            continue

        if match := _I2C_BUS_RE.match(line):
            bus = match.group(1).strip()
            continue

        if match := _TERSE_MONITOR_RE.match(line):
            parts = match.group(1).split(":", 2)
            if len(parts) >= 1 and parts[0].strip():
                mfg_code = parts[0].strip()
            if len(parts) >= 2 and parts[1].strip():
                model = parts[1].strip()
            if len(parts) >= 3 and parts[2].strip():
                serial = parts[2].strip()
            continue

        if match := _MFG_ID_RE.match(line):
            mfg_code = match.group(1).strip()
            raw_mfg_name = (match.group(2) or "").strip()
            if raw_mfg_name and raw_mfg_name.lower() not in _PLACEHOLDER_MFG_NAMES:
                mfg_name = raw_mfg_name
            continue

        if match := _MODEL_RE.match(line):
            candidate_model = match.group(1).strip()
            if candidate_model and candidate_model.lower() not in _PLACEHOLDER_TEXT_VALUES:
                model = candidate_model
            continue

        if match := _SERIAL_RE.match(line):
            candidate_serial = match.group(1).strip()
            if candidate_serial and candidate_serial.lower() not in _PLACEHOLDER_TEXT_VALUES:
                serial = candidate_serial
            continue

    flush()
    return monitors


def parse_vcp_output(output: str, expected_vcp: int | None = None) -> VcpValue:
    """Parse terse or verbose `ddcutil getvcp` output."""
    text = output.strip()

    if match := _VCP_TERSE_RE.search(text):
        parsed_code = int(match.group(1), 16)
        if expected_vcp is not None and parsed_code != (expected_vcp & 0xFF):
            raise DDCError(
                f"VCP code mismatch in ddcutil output (got 0x{parsed_code:02x}, expected 0x{expected_vcp:02x})"
            )
        return VcpValue(current=int(match.group(2)), maximum=int(match.group(3)))

    if match := _VCP_VERBOSE_RE.search(text):
        if expected_vcp is not None:
            code_match = _VCP_VERBOSE_CODE_RE.search(text)
            if code_match is not None:
                parsed_code = int(code_match.group(1), 16)
                if parsed_code != (expected_vcp & 0xFF):
                    raise DDCError(
                        f"VCP code mismatch in ddcutil output (got 0x{parsed_code:02x}, expected 0x{expected_vcp:02x})"
                    )
        return VcpValue(current=int(match.group(1)), maximum=int(match.group(2)))

    if match := _VCP_TERSE_ERR_RE.search(text):
        raise UnsupportedVcpError(text)

    if _is_unsupported_error(text):
        raise UnsupportedVcpError(text)

    raise DDCError(f"Could not parse ddcutil getvcp output: {text!r}")


class DdcutilBackend(DDCBackend):
    """DDC/CI backend powered by the Linux `ddcutil` CLI."""

    name = "ddcutil"

    def __init__(
        self,
        executable: str | None = None,
        runner: CommandRunner | None = None,
        timeout: float = 8.0,
    ) -> None:
        self._executable = shutil.which("ddcutil") if executable is None else (executable or None)
        self._custom_runner: CommandRunner | None = runner
        self._timeout = timeout
        self._rw_lock = _RWLock()
        self._locks_guard = threading.Lock()
        self._monitor_locks: dict[str, threading.Lock] = {}
        self._procs_lock = threading.Lock()
        self._active_procs: set[subprocess.Popen[str]] = set()
        self._closed = False

    @property
    def is_available(self) -> bool:
        return bool(self._executable)

    def close(self) -> None:
        """Terminate any in-flight `ddcutil` subprocesses so shutdown does not hang."""
        with self._procs_lock:
            self._closed = True
            procs = list(self._active_procs)

        for proc in procs:
            try:
                proc.terminate()
            except OSError:
                pass
        for proc in procs:
            try:
                proc.wait(timeout=0.2)
            except (subprocess.TimeoutExpired, OSError):
                try:
                    proc.kill()
                except OSError:
                    pass

    def _lock_for(self, monitor_id: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._monitor_locks.get(monitor_id)
            if lock is None:
                lock = threading.Lock()
                self._monitor_locks[monitor_id] = lock
            return lock

    def _require_executable(self) -> str:
        if not self._executable:
            raise DDCError("ddcutil is not installed or not on PATH")
        return self._executable

    def _exec_managed_subprocess(
        self, cmd: list[str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        with self._procs_lock:
            if self._closed:
                raise DDCError("ddcutil backend is shutting down")
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=_c_locale_env(),
            )
            self._active_procs.add(proc)

        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            raise
        finally:
            with self._procs_lock:
                self._active_procs.discard(proc)

        return subprocess.CompletedProcess(cmd, proc.returncode, stdout=stdout, stderr=stderr)

    def _run(self, args: list[str], timeout: float | None = None) -> subprocess.CompletedProcess[str]:
        exe = self._require_executable()
        cmd = [exe, *args]
        effective_timeout = timeout if timeout is not None else self._timeout
        try:
            if self._custom_runner is not None:
                return self._custom_runner(cmd, effective_timeout)
            return self._exec_managed_subprocess(cmd, effective_timeout)
        except subprocess.TimeoutExpired as exc:
            raise DDCError(f"Command timed out: {' '.join(cmd)}") from exc
        except UnicodeDecodeError as exc:
            raise DDCError(f"Invalid text encoding from {' '.join(cmd)}: {exc}") from exc
        except OSError as exc:
            raise DDCError(f"Failed executing {' '.join(cmd)}: {exc}") from exc

    @staticmethod
    def _selector_args(monitor: MonitorInfo) -> list[str]:
        if monitor.bus_number is not None:
            return ["--bus", str(monitor.bus_number)]
        if monitor.display_number is not None:
            return ["--display", str(monitor.display_number)]
        raise DDCError(f"Monitor '{monitor.name}' has neither bus nor display number")

    def detect_monitors(self) -> list[MonitorInfo]:
        if not self.is_available:
            return []

        with self._rw_lock.write_lock():
            result = self._run(["detect", "--terse"], timeout=12.0)
            combined = f"{result.stdout or ''}\n{result.stderr or ''}".strip()
            if result.returncode != 0 and _is_unknown_option(combined, "--terse"):
                result = self._run(["detect"], timeout=12.0)
                combined = f"{result.stdout or ''}\n{result.stderr or ''}".strip()

            output = result.stdout or ""
            monitors = parse_detect_output(output, backend_name=self.name)

            if result.returncode != 0:
                if _is_permission_error(combined):
                    raise DDCPermissionError(combined)
                if not monitors:
                    raise DDCError(
                        combined or f"ddcutil detect failed with exit code {result.returncode}"
                    )

            supported_monitors: list[MonitorInfo] = []
            for monitor in monitors:
                b_ok = self._populate_feature_locked(monitor, FeatureKind.BRIGHTNESS)
                c_ok = self._populate_feature_locked(monitor, FeatureKind.CONTRAST)
                if b_ok or c_ok:
                    supported_monitors.append(monitor)
                else:
                    logger.debug(
                        "Skipping ddcutil monitor %s: neither brightness nor contrast responded",
                        monitor.name,
                    )

            return supported_monitors

    def _populate_feature_locked(self, monitor: MonitorInfo, feature: FeatureKind) -> bool:
        try:
            vcp = self._get_feature_inner(monitor, feature)
        except UnsupportedVcpError:
            if feature is FeatureKind.BRIGHTNESS:
                monitor.supports_brightness = False
            else:
                monitor.supports_contrast = False
            return False
        except DDCPermissionError:
            raise
        except DDCError as exc:
            logger.debug("ddcutil getvcp %s failed for %s: %s", feature.vcp_hex, monitor.name, exc)
            if feature is FeatureKind.BRIGHTNESS:
                monitor.supports_brightness = False
            else:
                monitor.supports_contrast = False
            return False

        if vcp.current == 0 and vcp.maximum == 0:
            logger.debug(
                "Ignoring all-zero (0/0) ddcutil %s reply for %s as unsupported",
                feature.value,
                monitor.name,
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

    def _get_feature_inner(self, monitor: MonitorInfo, feature: FeatureKind) -> VcpValue:
        selector = self._selector_args(monitor)
        result = self._run([*selector, "getvcp", feature.vcp_hex, "--terse"])
        if result.returncode != 0:
            combined = f"{result.stdout or ''}\n{result.stderr or ''}".strip()
            if _is_permission_error(combined):
                raise DDCPermissionError(combined)
            if _is_unknown_option(combined, "--terse"):
                result = self._run([*selector, "getvcp", feature.vcp_hex])
                if result.returncode != 0:
                    fb_combined = f"{result.stdout or ''}\n{result.stderr or ''}".strip()
                    if _is_permission_error(fb_combined):
                        raise DDCPermissionError(fb_combined)
                    if _is_unsupported_error(fb_combined):
                        raise UnsupportedVcpError(fb_combined)
                    raise DDCError(fb_combined or f"ddcutil getvcp {feature.vcp_hex} failed")
            else:
                if _is_unsupported_error(combined):
                    raise UnsupportedVcpError(combined)
                if _VCP_TERSE_ERR_RE.search(result.stdout or "") and not (result.stderr or "").strip():
                    raise UnsupportedVcpError(combined)
                raise DDCError(combined or f"ddcutil getvcp {feature.vcp_hex} failed")

        return parse_vcp_output(result.stdout or "", expected_vcp=feature.vcp_code)

    def get_feature(self, monitor: MonitorInfo, feature: FeatureKind) -> VcpValue:
        selector = self._selector_args(monitor)
        rw_ctx = (
            self._rw_lock.read_lock()
            if selector[0] == "--bus"
            else self._rw_lock.write_lock()
        )
        with rw_ctx:
            with self._lock_for(monitor.id):
                return self._get_feature_inner(monitor, feature)

    def set_feature(self, monitor: MonitorInfo, feature: FeatureKind, raw_value: int) -> None:
        selector = self._selector_args(monitor)
        clamped = max(0, min(0xFFFF, int(raw_value)))
        rw_ctx = (
            self._rw_lock.read_lock()
            if selector[0] == "--bus"
            else self._rw_lock.write_lock()
        )
        with rw_ctx:
            with self._lock_for(monitor.id):
                result = self._run([*selector, "setvcp", feature.vcp_hex, str(clamped), "--noverify"])
                if result.returncode != 0:
                    combined = f"{result.stdout or ''}\n{result.stderr or ''}".strip()
                    if _is_unknown_option(combined, "--noverify"):
                        result = self._run([*selector, "setvcp", feature.vcp_hex, str(clamped)])
                if result.returncode != 0:
                    msg = (result.stderr or result.stdout or f"ddcutil setvcp {feature.vcp_hex} failed").strip()
                    if _is_permission_error(msg):
                        raise DDCPermissionError(msg)
                    raise DDCError(msg)
