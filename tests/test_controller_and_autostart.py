"""Tests for MonitorController debouncing/coalescing and XDG autostart management."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication
from PySide6.QtWidgets import QApplication

from monitor_tray.autostart import (
    autostart_file_path,
    is_autostart_enabled,
    set_autostart_enabled,
)
from monitor_tray.controller import MonitorController
from monitor_tray.ddc.demo_backend import DemoDDCBackend
from monitor_tray.ddc.protocol import DDCError
from monitor_tray.models import FeatureKind, MonitorInfo


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    assert isinstance(app, QApplication)
    return app


def _wait_until(predicate, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QCoreApplication.processEvents()
        if predicate():
            return
        time.sleep(0.01)
    QCoreApplication.processEvents()
    assert predicate(), "Timed out waiting for condition"


def test_controller_refresh_and_coalesced_writes(qapp: QApplication) -> None:
    backend = DemoDDCBackend(latency=0.015)
    controller = MonitorController(backend, debounce_ms=25)

    discovered: list[list[MonitorInfo]] = []
    updated: list[tuple[str, str, int]] = []
    controller.monitors_changed.connect(discovered.append)
    controller.feature_updated.connect(lambda mid, feat, pct: updated.append((mid, feat, pct)))

    try:
        controller.refresh_monitors()
        _wait_until(lambda: len(discovered) == 1)
        assert len(discovered[0]) == 2
        mon_id = discovered[0][0].id

        # Simulate rapid slider drag across 15 values
        for pct in range(10, 86, 5):
            controller.request_set_feature(mon_id, FeatureKind.BRIGHTNESS, pct)

        _wait_until(lambda: any(u[2] == 85 for u in updated))
        # Coalescing means hardware received far fewer writes than the 16 slider ticks
        assert len(backend.write_log) < 6
        assert backend.write_log[-1] == (mon_id, FeatureKind.BRIGHTNESS, 85)
        assert backend.get_feature(discovered[0][0], FeatureKind.BRIGHTNESS).current == 85
    finally:
        controller.shutdown()


def test_controller_set_all_and_error_rollback(qapp: QApplication) -> None:
    class FailingContrastBackend(DemoDDCBackend):
        def set_feature(self, monitor: MonitorInfo, feature: FeatureKind, raw_value: int) -> None:
            if feature is FeatureKind.CONTRAST:
                raise DDCError("I2C NACK")
            super().set_feature(monitor, feature, raw_value)

    backend = FailingContrastBackend(latency=0.005)
    controller = MonitorController(backend, debounce_ms=10)
    errors: list[str] = []
    updated: list[tuple[str, str, int]] = []
    controller.error_occurred.connect(errors.append)
    controller.feature_updated.connect(lambda mid, feat, pct: updated.append((mid, feat, pct)))

    try:
        controller.refresh_monitors()
        _wait_until(lambda: len(controller.monitors()) == 2)

        controller.request_set_all(FeatureKind.BRIGHTNESS, 40, immediate=True)
        _wait_until(lambda: len(updated) == 2)
        assert all(m.brightness == 40 for m in controller.monitors())

        first = controller.monitors()[0]
        original_contrast = first.contrast
        assert original_contrast == 50

        controller.request_set_feature(first.id, FeatureKind.CONTRAST, 90, immediate=True)
        _wait_until(lambda: len(errors) == 1)
        assert "I2C NACK" in errors[0]

        # Failed write must roll back both controller state and UI via feature_updated
        assert controller.get_monitor(first.id).contrast == original_contrast
        assert (first.id, "contrast", original_contrast) in updated
    finally:
        controller.shutdown()


def test_controller_immediate_write_never_stranded(qapp: QApplication) -> None:
    """Regression test for #5 item 2: immediate=True must never be stranded when _drain_writes exits."""
    backend = DemoDDCBackend(latency=0.002)
    controller = MonitorController(backend, debounce_ms=0)

    try:
        controller.refresh_monitors()
        _wait_until(lambda: len(controller.monitors()) == 2)
        mon_id = controller.monitors()[0].id

        for target in range(1, 51):
            controller.request_set_feature(mon_id, FeatureKind.BRIGHTNESS, target, immediate=True)
            time.sleep(0.001)

        _wait_until(
            lambda: backend.get_feature(controller.monitors()[0], FeatureKind.BRIGHTNESS).current == 50
            and not controller._in_flight
            and not controller._pending_targets
        )
        assert controller.get_monitor(mon_id).brightness == 50
    finally:
        controller.shutdown()


def test_controller_refresh_reconciles_writes_preserves_on_error_and_prunes_timers(
    qapp: QApplication,
) -> None:
    detect_entered = threading.Event()
    allow_detect_finish = threading.Event()
    fail_detect = False
    drop_second_monitor = False

    class ControlledBackend(DemoDDCBackend):
        def detect_monitors(self) -> list[MonitorInfo]:
            if fail_detect:
                raise DDCError("temporary timeout")
            mons = super().detect_monitors()
            if drop_second_monitor:
                mons = mons[:1]
            if not allow_detect_finish.is_set():
                detect_entered.set()
                allow_detect_finish.wait(timeout=2.0)
            return mons

    backend = ControlledBackend(latency=0.0)
    allow_detect_finish.set()
    controller = MonitorController(backend, debounce_ms=30)
    discovered: list[list[MonitorInfo]] = []
    errors: list[str] = []
    controller.monitors_changed.connect(discovered.append)
    controller.error_occurred.connect(errors.append)

    try:
        controller.refresh_monitors()
        _wait_until(lambda: len(discovered) == 1)
        m1_id, m2_id = discovered[0][0].id, discovered[0][1].id

        # Create a debounce timer for m2 so we can verify pruning later
        controller.request_set_feature(m2_id, FeatureKind.BRIGHTNESS, 55, immediate=False)
        assert (m2_id, FeatureKind.BRIGHTNESS) in controller._debounce_timers
        _wait_until(lambda: backend.get_feature(discovered[0][1], FeatureKind.BRIGHTNESS).current == 55)

        # Start a slow refresh that captured stale brightness=72 BEFORE our write to 25
        allow_detect_finish.clear()
        detect_entered.clear()
        controller.refresh_monitors()
        assert detect_entered.wait(timeout=2.0)

        controller.request_set_feature(m1_id, FeatureKind.BRIGHTNESS, 25, immediate=True)
        _wait_until(lambda: backend.get_feature(discovered[0][0], FeatureKind.BRIGHTNESS).current == 25)

        # Let stale refresh finish -> must NOT clobber 25 back to 72!
        allow_detect_finish.set()
        _wait_until(lambda: len(discovered) == 2)
        assert discovered[-1][0].brightness == 25
        assert controller.get_monitor(m1_id).brightness == 25

        # Transient detect error must NOT wipe existing monitors
        fail_detect = True
        controller.refresh_monitors()
        _wait_until(lambda: len(errors) == 1)
        assert len(controller.monitors()) == 2
        fail_detect = False

        # Removing monitor 2 on refresh prunes its debounce QTimer
        drop_second_monitor = True
        controller.refresh_monitors()
        _wait_until(lambda: len(controller.monitors()) == 1)
        assert (m2_id, FeatureKind.BRIGHTNESS) not in controller._debounce_timers
    finally:
        allow_detect_finish.set()
        controller.shutdown()


def test_controller_signal_ordering_off_thread_request_and_idempotent_shutdown(
    qapp: QApplication,
) -> None:
    refresh_entered = threading.Event()
    allow_refresh_finish = threading.Event()
    close_count = 0

    class HookedBackend(DemoDDCBackend):
        def detect_monitors(self) -> list[MonitorInfo]:
            mons = super().detect_monitors()
            if not allow_refresh_finish.is_set():
                refresh_entered.set()
                allow_refresh_finish.wait(timeout=2.0)
            return mons

        def close(self) -> None:
            nonlocal close_count
            close_count += 1

    backend = HookedBackend(latency=0.005)
    allow_refresh_finish.set()
    controller = MonitorController(backend, debounce_ms=15)

    busy_events: list[bool] = []
    status_events: list[str] = []
    controller.busy_changed.connect(busy_events.append)
    controller.status_changed.connect(status_events.append)

    try:
        controller.refresh_monitors()
        _wait_until(lambda: len(controller.monitors()) == 2)
        mon_id = controller.monitors()[0].id

        # Off-thread request_set_feature must safely marshal onto the Qt GUI thread
        bg = threading.Thread(
            target=controller.request_set_feature,
            args=(mon_id, FeatureKind.BRIGHTNESS, 37),
        )
        bg.start()
        bg.join(timeout=2.0)
        _wait_until(lambda: backend.get_feature(controller.monitors()[0], FeatureKind.BRIGHTNESS).current == 37)

        # Queued worker completion must NOT clobber busy=True / "Scanning monitors..." of a new refresh
        busy_events.clear()
        status_events.clear()
        controller.request_set_feature(mon_id, FeatureKind.BRIGHTNESS, 44, immediate=True)
        # Wait for worker thread to finish backend write and queue _write_finished without pumping Qt events yet
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if backend.get_feature(controller.monitors()[0], FeatureKind.BRIGHTNESS).current == 44 and not controller._in_flight:
                break
            time.sleep(0.005)

        allow_refresh_finish.clear()
        refresh_entered.clear()
        controller.refresh_monitors()
        assert refresh_entered.wait(timeout=2.0)
        QCoreApplication.processEvents()

        # While refresh is active, busy must stay True and status must NOT become "Synced"
        assert busy_events[-1] is True
        assert status_events[-1] == "Scanning monitors..."

        allow_refresh_finish.set()
        _wait_until(lambda: busy_events[-1] is False)
    finally:
        allow_refresh_finish.set()
        controller.shutdown()
        # Idempotent second shutdown and post-shutdown calls must not fail
        controller.shutdown()
        controller.refresh_monitors()
        controller.request_set_feature("demo:/dev/i2c-5", FeatureKind.BRIGHTNESS, 50, immediate=True)
        assert close_count == 1


def test_controller_shutdown_gc_eventloop_no_crash(qapp: QApplication) -> None:
    """Regression test: GC of MonitorController after shutdown() + QEventLoop must not crash."""
    import gc
    from PySide6.QtCore import QEventLoop, QTimer

    def _run_cycle() -> None:
        backend = DemoDDCBackend(latency=0.0)
        ctrl = MonitorController(backend, debounce_ms=20)
        ctrl.refresh_monitors()
        _wait_until(lambda: len(ctrl.monitors()) == 2)
        mon_id = ctrl.monitors()[0].id
        ctrl.request_set_feature(mon_id, FeatureKind.BRIGHTNESS, 61, immediate=False)
        ctrl.shutdown()

    for _ in range(5):
        _run_cycle()
        gc.collect()
        loop = QEventLoop()
        QTimer.singleShot(20, loop.quit)
        loop.exec()


def test_autostart_enable_disable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert not is_autostart_enabled()

    created = set_autostart_enabled(True, exec_cmd="/usr/local/bin/monitor-tray")
    assert created == autostart_file_path()
    assert is_autostart_enabled()

    content = created.read_text(encoding="utf-8")
    assert "[Desktop Entry]" in content
    assert "Exec=/usr/local/bin/monitor-tray" in content
    assert "X-GNOME-Autostart-enabled=true" in content

    set_autostart_enabled(False)
    assert not is_autostart_enabled()
    assert not created.exists()
