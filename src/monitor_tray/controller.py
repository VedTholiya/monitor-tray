"""Asynchronous Qt controller with debouncing and coalescing for DDC/CI hardware writes."""

from __future__ import annotations

import copy
import logging
import threading
from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import QObject, Qt, QThread, QTimer, Signal, Slot

from monitor_tray.ddc.auto_backend import AutoDDCBackend
from monitor_tray.ddc.base import DDCBackend
from monitor_tray.models import BackendDiagnostics, FeatureKind, MonitorInfo

logger = logging.getLogger(__name__)

_WriteKey = tuple[str, FeatureKind]


class MonitorController(QObject):
    """Coordinates background monitor discovery and debounced brightness/contrast writes.

    DDC/CI I2C commands take ~40-150ms each. This controller keeps the Qt UI thread
    completely non-blocking while coalescing rapid slider drags so only the latest
    target value per (monitor, feature) is sent to the hardware.
    """

    monitors_changed = Signal(list)
    feature_updated = Signal(str, str, int)  # (monitor_id, feature_value, percent)
    busy_changed = Signal(bool)
    status_changed = Signal(str)
    error_occurred = Signal(str)
    diagnostics_ready = Signal(object)

    # Internal queued signals marshal all worker completions and off-thread requests onto the GUI thread.
    _refresh_finished = Signal(object, object, object, object)
    _write_finished = Signal(str, object, object, object)
    _main_request_set = Signal(str, object, int, bool)
    _main_dispatch_key = Signal(object)

    def __init__(
        self,
        backend: DDCBackend,
        *,
        debounce_ms: int = 65,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._backend = backend
        self._debounce_ms = max(0, debounce_ms)
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="ddc-worker")

        self._state_lock = threading.Lock()
        self._monitors: dict[str, MonitorInfo] = {}
        self._monitor_order: list[str] = []
        self._pending_targets: dict[_WriteKey, int] = {}
        self._in_flight_targets: dict[_WriteKey, int] = {}
        self._confirmed_values: dict[_WriteKey, int] = {}
        self._write_seq: dict[_WriteKey, int] = {}
        self._in_flight: set[_WriteKey] = set()
        self._refreshing = False
        self._shutting_down = False

        self._debounce_timers: dict[_WriteKey, QTimer] = {}
        self._timer_keys: dict[QTimer, _WriteKey] = {}

        self._refresh_finished.connect(
            self._on_refresh_finished, Qt.ConnectionType.QueuedConnection
        )
        self._write_finished.connect(
            self._on_write_finished, Qt.ConnectionType.QueuedConnection
        )
        self._main_request_set.connect(
            self._on_main_request_set, Qt.ConnectionType.QueuedConnection
        )
        self._main_dispatch_key.connect(
            self._dispatch_key, Qt.ConnectionType.QueuedConnection
        )

    @property
    def backend(self) -> DDCBackend:
        return self._backend

    @property
    def active_backend_label(self) -> str:
        if isinstance(self._backend, AutoDDCBackend):
            return self._backend.active_backend_name
        return self._backend.name

    def monitors(self) -> list[MonitorInfo]:
        with self._state_lock:
            return [
                copy.copy(self._monitors[mid])
                for mid in self._monitor_order
                if mid in self._monitors
            ]

    def get_monitor(self, monitor_id: str) -> MonitorInfo | None:
        with self._state_lock:
            mon = self._monitors.get(monitor_id)
            return copy.copy(mon) if mon is not None else None

    def refresh_monitors(self) -> None:
        """Asynchronously scan for connected DDC/CI monitors."""
        with self._state_lock:
            if self._refreshing or self._shutting_down:
                return
            self._refreshing = True
            write_seq_snapshot = dict(self._write_seq)
            try:
                self._executor.submit(self._run_refresh, write_seq_snapshot)
            except RuntimeError:
                self._refreshing = False
                return

        self.busy_changed.emit(True)
        self.status_changed.emit("Scanning monitors...")

    def _run_refresh(self, write_seq_snapshot: dict[_WriteKey, int]) -> None:
        monitors_result: list[MonitorInfo] | None = None
        diag: BackendDiagnostics | None = None
        error_msg: str | None = None

        try:
            detected = self._backend.detect_monitors()
            monitors_result = detected
            if not detected:
                diag = self._backend.diagnostics()
        except Exception as exc:
            logger.exception("Monitor discovery failed")
            error_msg = f"Monitor detection failed: {exc}"
            try:
                diag = self._backend.diagnostics()
            except Exception:
                diag = None

        with self._state_lock:
            if self._shutting_down:
                self._refreshing = False
                return

        self._refresh_finished.emit(write_seq_snapshot, monitors_result, diag, error_msg)

    @Slot(object, object, object, object)
    def _on_refresh_finished(
        self,
        write_seq_snapshot: dict[_WriteKey, int],
        monitors_result: list[MonitorInfo] | None,
        diag: BackendDiagnostics | None,
        error_msg: str | None,
    ) -> None:
        with self._state_lock:
            if self._shutting_down:
                return

            self._refreshing = False
            if monitors_result is not None:
                reconciled: list[MonitorInfo] = []
                new_ids = {m.id for m in monitors_result}

                for mon in monitors_result:
                    fresh = copy.copy(mon)
                    prev = self._monitors.get(fresh.id)
                    for feature in (FeatureKind.BRIGHTNESS, FeatureKind.CONTRAST):
                        key: _WriteKey = (fresh.id, feature)
                        had_newer_write = self._write_seq.get(key, 0) > write_seq_snapshot.get(
                            key, 0
                        )
                        if key in self._pending_targets:
                            if not had_newer_write:
                                hw_val = fresh.get_value(feature)
                                if hw_val is not None:
                                    self._confirmed_values[key] = hw_val
                            fresh.set_value(feature, self._pending_targets[key])
                        elif key in self._in_flight_targets:
                            fresh.set_value(feature, self._in_flight_targets[key])
                        elif key in self._in_flight or had_newer_write:
                            preserved = self._confirmed_values.get(key)
                            if preserved is None and prev is not None:
                                preserved = prev.get_value(feature)
                            if preserved is not None:
                                fresh.set_value(feature, preserved)
                        else:
                            hw_val = fresh.get_value(feature)
                            if hw_val is not None:
                                self._confirmed_values[key] = hw_val
                    reconciled.append(fresh)

                self._monitors = {m.id: m for m in reconciled}
                self._monitor_order = [m.id for m in reconciled]

                for stale_key in [k for k in self._pending_targets if k[0] not in new_ids]:
                    self._pending_targets.pop(stale_key, None)
                for stale_key in [k for k in self._confirmed_values if k[0] not in new_ids]:
                    self._confirmed_values.pop(stale_key, None)
                for stale_key in [k for k in self._write_seq if k[0] not in new_ids]:
                    self._write_seq.pop(stale_key, None)

                emitted_monitors = [copy.copy(m) for m in reconciled]
                active_ids = new_ids
            else:
                # Preserve existing working monitors on transient detection errors.
                emitted_monitors = [
                    copy.copy(self._monitors[mid])
                    for mid in self._monitor_order
                    if mid in self._monitors
                ]
                active_ids = set(self._monitors.keys())

            still_busy = bool(self._in_flight) or self._refreshing

        self._prune_timers(active_ids)

        self.monitors_changed.emit(emitted_monitors)
        if diag is not None:
            self.diagnostics_ready.emit(diag)
        self.busy_changed.emit(still_busy)

        if error_msg:
            self.status_changed.emit("Detection error")
            self.error_occurred.emit(error_msg)
        elif emitted_monitors:
            plural = "monitor" if len(emitted_monitors) == 1 else "monitors"
            self.status_changed.emit(f"{len(emitted_monitors)} {plural} connected")
        else:
            self.status_changed.emit("No DDC/CI monitors found")

    def _dispose_timer(self, timer: QTimer) -> None:
        self._timer_keys.pop(timer, None)
        timer.stop()
        try:
            timer.timeout.disconnect(self._on_debounce_timeout)
        except (RuntimeError, TypeError):
            pass
        timer.setParent(None)
        timer.deleteLater()

    def _prune_timers(self, active_monitor_ids: set[str]) -> None:
        stale_keys = [k for k in self._debounce_timers if k[0] not in active_monitor_ids]
        for key in stale_keys:
            timer = self._debounce_timers.pop(key)
            self._dispose_timer(timer)

    @Slot()
    def _on_debounce_timeout(self) -> None:
        sender = self.sender()
        if isinstance(sender, QTimer):
            key = self._timer_keys.get(sender)
            if key is not None:
                self._dispatch_key(key)

    @Slot(str, object, int, bool)
    def _on_main_request_set(
        self,
        monitor_id: str,
        feature: FeatureKind,
        percent: int,
        immediate: bool,
    ) -> None:
        self.request_set_feature(monitor_id, feature, percent, immediate=immediate)

    def request_set_feature(
        self,
        monitor_id: str,
        feature: FeatureKind,
        percent: int,
        *,
        immediate: bool = False,
    ) -> None:
        """Schedule a debounced (or immediate) DDC/CI write for a monitor feature."""
        clamped = max(0, min(100, int(percent)))
        if QThread.currentThread() != self.thread():
            self._main_request_set.emit(monitor_id, feature, clamped, bool(immediate))
            return

        key: _WriteKey = (monitor_id, feature)

        with self._state_lock:
            if self._shutting_down:
                return
            monitor = self._monitors.get(monitor_id)
            if monitor is None or not monitor.supports(feature):
                return
            if key not in self._confirmed_values:
                cur = monitor.get_value(feature)
                if cur is not None:
                    self._confirmed_values[key] = cur
            monitor.set_value(feature, clamped)
            self._pending_targets[key] = clamped
            self._write_seq[key] = self._write_seq.get(key, 0) + 1

        if immediate or self._debounce_ms == 0:
            timer = self._debounce_timers.get(key)
            if timer is not None and timer.isActive():
                timer.stop()
            self._dispatch_key(key)
            return

        timer = self._debounce_timers.get(key)
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(self._on_debounce_timeout)
            self._debounce_timers[key] = timer
            self._timer_keys[timer] = key
        timer.start(self._debounce_ms)

    def request_set_all(
        self,
        feature: FeatureKind,
        percent: int,
        *,
        immediate: bool = False,
    ) -> None:
        """Apply a brightness or contrast value to all detected monitors supporting it."""
        for monitor in self.monitors():
            if monitor.supports(feature):
                self.request_set_feature(monitor.id, feature, percent, immediate=immediate)

    @Slot(object)
    def _dispatch_key(self, key: _WriteKey) -> None:
        with self._state_lock:
            if self._shutting_down or key in self._in_flight or key not in self._pending_targets:
                return
            self._in_flight.add(key)
            try:
                self._executor.submit(self._drain_writes, key)
            except RuntimeError:
                self._in_flight.discard(key)
                return

        self.busy_changed.emit(True)
        self.status_changed.emit(f"Updating {key[1].label.lower()}...")

    def _drain_writes(self, key: _WriteKey) -> None:
        monitor_id, feature = key
        last_applied: int | None = None
        last_error: str | None = None

        try:
            while True:
                with self._state_lock:
                    if self._shutting_down:
                        self._pending_targets.pop(key, None)
                        self._in_flight_targets.pop(key, None)
                        self._in_flight.discard(key)
                        return
                    target = self._pending_targets.pop(key, None)
                    monitor = self._monitors.get(monitor_id)
                    if target is None or monitor is None:
                        # Atomically clear _in_flight under the same lock so no concurrent
                        # immediate=True write can observe key in _in_flight and get stranded.
                        self._in_flight_targets.pop(key, None)
                        self._in_flight.discard(key)
                        break
                    self._in_flight_targets[key] = target
                    monitor_snapshot = copy.copy(monitor)

                try:
                    applied = self._backend.set_percent(monitor_snapshot, feature, target)
                    with self._state_lock:
                        self._confirmed_values[key] = applied
                        self._write_seq[key] = self._write_seq.get(key, 0) + 1
                        live_mon = self._monitors.get(monitor_id)
                        if live_mon is not None and key not in self._pending_targets:
                            live_mon.set_value(feature, applied)
                    last_applied = applied
                    last_error = None
                except Exception as exc:
                    logger.warning(
                        "Failed setting %s=%s on %s: %s",
                        feature.value,
                        target,
                        monitor_snapshot.name,
                        exc,
                    )
                    last_error = f"{monitor_snapshot.name}: failed to set {feature.label.lower()} ({exc})"
        finally:
            with self._state_lock:
                self._in_flight_targets.pop(key, None)
                self._in_flight.discard(key)
                shutting_down = self._shutting_down
                needs_redispatch = (not shutting_down) and (key in self._pending_targets)

        if shutting_down:
            return

        if needs_redispatch:
            self._main_dispatch_key.emit(key)

        self._write_finished.emit(monitor_id, feature, last_applied, last_error)

    @Slot(str, object, object, object)
    def _on_write_finished(
        self,
        monitor_id: str,
        feature: FeatureKind,
        last_applied: int | None,
        last_error: str | None,
    ) -> None:
        key: _WriteKey = (monitor_id, feature)
        emit_value: int | None = None

        with self._state_lock:
            if self._shutting_down:
                return

            has_newer_activity = key in self._pending_targets or key in self._in_flight
            if last_error is not None and not has_newer_activity:
                confirmed = self._confirmed_values.get(key)
                if confirmed is None:
                    confirmed = last_applied
                if confirmed is not None:
                    live_mon = self._monitors.get(monitor_id)
                    if live_mon is not None:
                        live_mon.set_value(feature, confirmed)
                    emit_value = confirmed
            elif last_applied is not None and not has_newer_activity:
                emit_value = last_applied

            still_busy = bool(self._in_flight) or self._refreshing

        if emit_value is not None:
            self.feature_updated.emit(monitor_id, feature.value, emit_value)

        self.busy_changed.emit(still_busy)
        if last_error:
            self.status_changed.emit("Write failed")
            self.error_occurred.emit(last_error)
        elif not still_busy:
            self.status_changed.emit("Synced")

    def shutdown(self) -> None:
        """Stop pending timers and cleanly terminate/wait for in-flight DDC operations.

        Safe to invoke multiple times (idempotent).
        """
        with self._state_lock:
            already_shutting_down = self._shutting_down
            self._shutting_down = True
            self._pending_targets.clear()

        if QThread.currentThread() == self.thread():
            timers = list(self._debounce_timers.values())
            self._debounce_timers.clear()
            self._timer_keys.clear()
            for timer in timers:
                self._dispose_timer(timer)

        if already_shutting_down:
            return

        try:
            self._backend.close()
        except Exception:
            logger.debug("Backend close failed during shutdown", exc_info=True)

        self._executor.shutdown(wait=True, cancel_futures=True)
