"""PySide6 UI tests for TrayPopup, MonitorCard, MonitorTrayApp, app bootstrap, and vector icons."""

from __future__ import annotations

import gc
import os
import signal
import time
import uuid
from unittest.mock import patch

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEvent, QEventLoop, QPoint, QPointF, QRect, Qt, QTimer
from PySide6.QtGui import QKeyEvent, QMouseEvent, QWheelEvent
from PySide6.QtWidgets import QApplication, QMenu, QStyle, QStyleOptionSlider, QSystemTrayIcon

from monitor_tray.app import (
    create_single_instance_guard,
    install_signal_handlers,
    run_diagnostics,
)
from monitor_tray.controller import MonitorController
from monitor_tray.ddc.demo_backend import DemoDDCBackend
from monitor_tray.models import BackendDiagnostics, FeatureKind, MonitorInfo
from monitor_tray.ui.icons import (
    create_contrast_pixmap,
    create_link_icon,
    create_monitor_pixmap,
    create_refresh_icon,
    create_sun_pixmap,
    create_tray_icon,
)
from monitor_tray.ui.monitor_card import MonitorCard
from monitor_tray.ui.popup import TrayPopup
from monitor_tray.ui.tray import MonitorTrayApp


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    assert isinstance(app, QApplication)
    return app


@pytest.fixture(autouse=True)
def _cleanup_qt_objects(qapp: QApplication):
    yield
    QCoreApplication.processEvents()
    gc.collect()
    QCoreApplication.processEvents()


def _wait_until(predicate, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        QCoreApplication.processEvents()
        if predicate():
            return
        time.sleep(0.01)
    QCoreApplication.processEvents()
    assert predicate(), "Timed out waiting for Qt UI state"


def _drain_event_loop(ms: int = 30) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def test_vector_icons_render_non_null(qapp: QApplication) -> None:
    tray_none = create_tray_icon(None)
    tray_75 = create_tray_icon(75)
    assert not tray_none.isNull()
    assert not tray_75.isNull()
    assert len(tray_75.availableSizes()) >= 5
    assert not create_sun_pixmap().isNull()
    assert not create_contrast_pixmap().isNull()
    assert not create_monitor_pixmap().isNull()
    assert not create_refresh_icon(14).isNull()
    assert not create_link_icon(14, active=True).isNull()


def test_popup_multi_monitor_sliders_and_sync(qapp: QApplication) -> None:
    backend = DemoDDCBackend(latency=0.005)
    controller = MonitorController(backend, debounce_ms=15)
    popup = TrayPopup(controller, auto_hide_on_blur=False)

    try:
        controller.refresh_monitors()
        _wait_until(lambda: len(popup.monitor_cards) == 2)

        cards = list(popup.monitor_cards.values())
        card1, card2 = cards[0], cards[1]
        assert card1.slider_for(FeatureKind.BRIGHTNESS).value() == 72
        assert card1.slider_for(FeatureKind.CONTRAST).value() == 50
        assert card2.slider_for(FeatureKind.BRIGHTNESS).value() == 60
        assert card2.slider_for(FeatureKind.CONTRAST).value() == 65

        # Independent brightness adjustment on monitor 1
        card1.slider_for(FeatureKind.BRIGHTNESS).setValue(88)
        _wait_until(lambda: (card1.monitor_id, FeatureKind.BRIGHTNESS, 88) in backend.write_log)
        assert card2.slider_for(FeatureKind.BRIGHTNESS).value() == 60

        # Enable Sync All and adjust contrast -> updates BOTH cards and writes to both monitors
        popup._sync_btn.setChecked(True)
        assert popup.sync_all_enabled
        card1.slider_for(FeatureKind.CONTRAST).setValue(42)

        _wait_until(
            lambda: (card1.monitor_id, FeatureKind.CONTRAST, 42) in backend.write_log
            and (card2.monitor_id, FeatureKind.CONTRAST, 42) in backend.write_log
        )
        assert card2.slider_for(FeatureKind.CONTRAST).value() == 42
    finally:
        popup.close()
        controller.shutdown()


def test_popup_unsupported_feature_and_empty_diagnostics(qapp: QApplication) -> None:
    single_no_contrast = MonitorInfo(
        id="demo:/dev/i2c-3",
        name="Simple Display",
        bus="/dev/i2c-3",
        bus_number=3,
        brightness=55,
        contrast=None,
        supports_brightness=True,
        supports_contrast=False,
        backend_name="Demo Mode",
    )
    backend = DemoDDCBackend(monitors=[single_no_contrast], latency=0.0)
    controller = MonitorController(backend, debounce_ms=10)
    popup = TrayPopup(controller, auto_hide_on_blur=False)

    try:
        popup.show()
        controller.refresh_monitors()
        _wait_until(lambda: len(popup.monitor_cards) == 1)
        card = next(iter(popup.monitor_cards.values()))
        assert card.slider_for(FeatureKind.BRIGHTNESS).isEnabled()
        assert not card.slider_for(FeatureKind.CONTRAST).isEnabled()
        assert not popup._sync_btn.isVisible()

        # Simulate empty scan + diagnostics
        popup.set_monitors([])
        diag = BackendDiagnostics(
            active_backend="Direct I2C",
            ddcutil_installed=False,
            ddcutil_path=None,
            i2c_dev_loaded=True,
            i2c_devices=["/dev/i2c-5"],
            accessible_i2c_devices=[],
            inaccessible_i2c_devices=["/dev/i2c-5"],
            issues=["Permission denied on /dev/i2c-5"],
            suggested_commands=["sudo usermod -aG i2c $USER"],
        )
        popup.set_diagnostics(diag)
        QCoreApplication.processEvents()
        assert popup._diag_card.isVisible()
        assert "usermod" in popup._diag_commands.toPlainText()
    finally:
        popup.close()
        controller.shutdown()


def test_tray_app_menu_and_tooltip(qapp: QApplication) -> None:
    backend = DemoDDCBackend(latency=0.0)
    controller = MonitorController(backend, debounce_ms=10)
    tray_app = MonitorTrayApp(controller, app=qapp, auto_hide_on_blur=False)

    try:
        controller.refresh_monitors()
        _wait_until(lambda: "Dell UltraSharp U2723QE" in tray_app.tray_icon.toolTip())

        tooltip = tray_app.tray_icon.toolTip()
        assert "Brightness 72%" in tooltip
        assert "Contrast 50%" in tooltip
        assert "LG UltraGear 27GN950" in tooltip

        menu_texts = [a.text() for a in tray_app.context_menu.actions() if a.text()]
        assert any("Open Brightness & Contrast Controls" in t for t in menu_texts)
        assert any("Dell UltraSharp U2723QE" in t for t in menu_texts)
        assert any("Launch at Login" in t for t in menu_texts)
        assert any("Quit" in t for t in menu_texts)
    finally:
        tray_app.popup.close()
        controller.shutdown()


def test_jump_slider_click_drag_dedup_and_wheel(qapp: QApplication) -> None:
    mon = MonitorInfo(
        id="test:1",
        name="Dell U2723QE",
        bus="/dev/i2c-5",
        bus_number=5,
        brightness=50,
        contrast=50,
        backend_name="Demo",
    )
    backend = DemoDDCBackend(monitors=[mon], latency=0.0)
    controller = MonitorController(backend, debounce_ms=40)
    popup = TrayPopup(controller, auto_hide_on_blur=False)

    try:
        popup.show()
        popup.set_monitors([mon])
        QCoreApplication.processEvents()

        slider = popup.monitor_cards["test:1"].slider_for(FeatureKind.BRIGHTNESS)
        events: list[tuple[str, int]] = []
        slider.valueChanged.connect(lambda v: events.append(("valueChanged", v)))
        slider.immediate_commit.connect(lambda v: events.append(("immediate_commit", v)))

        w, h = slider.width(), slider.height()
        pt_80 = QPointF(w * 0.8, h / 2.0)
        pt_20 = QPointF(w * 0.2, h / 2.0)

        # 1. Track click -> drag -> release: slider stays down during drag, value tracks drag,
        #    and immediate_commit fires ONCE at the final value.
        slider.mousePressEvent(
            QMouseEvent(
                QMouseEvent.Type.MouseButtonPress,
                pt_80,
                pt_80,
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier,
            )
        )
        val_press = slider.value()
        assert slider.isSliderDown()
        assert val_press > 70
        assert not any(kind == "immediate_commit" for kind, _ in events)

        slider.mouseMoveEvent(
            QMouseEvent(
                QMouseEvent.Type.MouseMove,
                pt_20,
                pt_20,
                Qt.MouseButton.NoButton,
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier,
            )
        )
        val_drag = slider.value()
        assert val_drag < 35

        slider.mouseReleaseEvent(
            QMouseEvent(
                QMouseEvent.Type.MouseButtonRelease,
                pt_20,
                pt_20,
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.NoButton,
                Qt.KeyboardModifier.NoModifier,
            )
        )
        assert not slider.isSliderDown()
        commits = [v for kind, v in events if kind == "immediate_commit"]
        assert commits == [val_drag]

        # 2. Clicking the handle without moving emits ZERO signals (no redundant DDC write)
        events.clear()
        opt = QStyleOptionSlider()
        slider.initStyleOption(opt)
        handle_rect = slider.style().subControlRect(
            QStyle.ComplexControl.CC_Slider,
            opt,
            QStyle.SubControl.SC_SliderHandle,
            slider,
        )
        hc = QPointF(handle_rect.center())
        slider.mousePressEvent(
            QMouseEvent(
                QMouseEvent.Type.MouseButtonPress,
                hc,
                hc,
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier,
            )
        )
        slider.mouseReleaseEvent(
            QMouseEvent(
                QMouseEvent.Type.MouseButtonRelease,
                hc,
                hc,
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.NoButton,
                Qt.KeyboardModifier.NoModifier,
            )
        )
        assert events == []

        # 3. Touchpad micro-scroll accumulates to 120 units before stepping +5% and only fires
        #    debounced valueChanged (no immediate_commit double-firing)
        events.clear()
        start_val = slider.value()
        for _ in range(11):
            slider.wheelEvent(
                QWheelEvent(
                    QPointF(w / 2, h / 2),
                    QPointF(w / 2, h / 2),
                    QPoint(0, 0),
                    QPoint(0, 10),
                    Qt.MouseButton.NoButton,
                    Qt.KeyboardModifier.NoModifier,
                    Qt.ScrollPhase.ScrollUpdate,
                    False,
                )
            )
        assert slider.value() == start_val
        assert events == []

        # 12th micro-scroll completes 120 units -> steps +5% via valueChanged only
        slider.wheelEvent(
            QWheelEvent(
                QPointF(w / 2, h / 2),
                QPointF(w / 2, h / 2),
                QPoint(0, 0),
                QPoint(0, 10),
                Qt.MouseButton.NoButton,
                Qt.KeyboardModifier.NoModifier,
                Qt.ScrollPhase.ScrollUpdate,
                False,
            )
        )
        assert slider.value() == start_val + 5
        assert events == [("valueChanged", start_val + 5)]
    finally:
        popup.close()
        controller.shutdown()


def test_long_monitor_name_elides_without_clipping_card_controls(qapp: QApplication) -> None:
    long_mon = MonitorInfo(
        id="long:1",
        name="Samsung Odyssey Neo G9 LS49AG952NNXZA UltraWide Dual-QHD HDR2000",
        manufacturer="Samsung Electronics Co., Ltd.",
        model="LS49AG952NNXZA",
        serial="H4ZR9001234567890",
        bus="/dev/i2c-14",
        bus_number=14,
        brightness=75,
        contrast=50,
        backend_name="ddcutil",
    )
    backend = DemoDDCBackend(monitors=[long_mon], latency=0.0)
    controller = MonitorController(backend, debounce_ms=10)
    popup = TrayPopup(controller, auto_hide_on_blur=False)

    try:
        popup.show()
        popup.set_monitors([long_mon])
        QCoreApplication.processEvents()

        card = popup.monitor_cards["long:1"]
        vp_w = popup._scroll_area.viewport().width()
        assert popup.width() == TrayPopup.POPUP_WIDTH
        assert card.width() <= vp_w
        assert card._bus_badge.geometry().right() < card.width()
        assert card._value_labels[FeatureKind.BRIGHTNESS].geometry().right() < card.width()
        assert card.slider_for(FeatureKind.BRIGHTNESS).geometry().right() < card.width()
        assert card._name_label.full_text() == long_mon.name
        assert card._name_label.text() != long_mon.name  # elided cleanly
        assert card._name_label.toolTip() == long_mon.name
    finally:
        popup.close()
        controller.shutdown()


def test_popup_refresh_preserves_height_shrinks_and_clamps_bottom_anchor(
    qapp: QApplication,
) -> None:
    mons3 = [
        MonitorInfo(
            id=f"m:{i}",
            name=f"Monitor {i}",
            bus=f"/dev/i2c-{i}",
            bus_number=i,
            brightness=50,
            contrast=50,
            backend_name="Demo",
        )
        for i in range(1, 4)
    ]
    backend = DemoDDCBackend(monitors=mons3, latency=0.0)
    controller = MonitorController(backend, debounce_ms=10)
    popup = TrayPopup(controller, auto_hide_on_blur=False)

    try:
        avail = qapp.primaryScreen().availableGeometry()
        bottom_anchor = QRect(avail.right() - 80, avail.bottom() - 24, 24, 24)
        popup.show_near(bottom_anchor)
        QCoreApplication.processEvents()

        # 1. 3 monitors arrive while bottom-anchored popup is already open -> grows UPWARD & stays on screen
        popup.set_monitors(mons3)
        QCoreApplication.processEvents()
        h3 = popup.height()
        scroll_h3 = popup._scroll_area.height()
        assert scroll_h3 > 200
        assert popup.geometry().bottom() <= avail.bottom()
        assert popup.geometry().top() >= avail.top()

        # 2. Refresh same 3 monitors while visible -> must NOT collapse scroll_area to 120px,
        #    old cards are immediately hidden (no same-tick ghost overlap) and freed on event loop.
        popup.set_monitors(mons3)
        visible_cards = [c for c in popup._list_widget.findChildren(MonitorCard) if not c.isHidden()]
        assert len(visible_cards) == 3
        _drain_event_loop(20)
        assert len(popup._list_widget.findChildren(MonitorCard)) == 3
        assert popup._scroll_area.height() == scroll_h3
        assert popup.height() == h3

        # 3. Dropping from 3 monitors -> 1 monitor while visible actually shrinks popup height
        popup.set_monitors(mons3[:1])
        QCoreApplication.processEvents()
        h1 = popup.height()
        assert h1 < h3 - 100
        assert popup.geometry().bottom() <= avail.bottom()

        # 4. Left vertical panel anchor places popup to the right of panel within screen bounds
        left_anchor = QRect(avail.left() + 4, avail.center().y() - 12, 24, 24)
        popup.position_near(left_anchor)
        assert popup.x() >= left_anchor.right()
        assert popup.geometry().right() <= avail.right()

        # 5. Verbose wrapped diagnostics do NOT shift x using inflated sizeHint().width()
        popup.set_monitors([])
        popup.set_diagnostics(
            BackendDiagnostics(
                active_backend="Direct I2C",
                ddcutil_installed=False,
                ddcutil_path=None,
                i2c_dev_loaded=False,
                issues=[
                    "A very long diagnostic explanation string that wraps across multiple lines inside the diagnostics card."
                ],
                suggested_commands=["sudo modprobe i2c-dev"],
            )
        )
        top_right_anchor = QRect(avail.right() - 28, avail.top() + 4, 24, 24)
        popup.position_near(top_right_anchor)
        expected_right_x = avail.left() + avail.width() - TrayPopup.POPUP_WIDTH - 8
        assert popup.x() == expected_right_x
    finally:
        popup.close()
        controller.shutdown()


def test_popup_error_banner_recovery_and_sync_all_edge_cases(qapp: QApplication) -> None:
    backend = DemoDDCBackend(latency=0.0)
    controller = MonitorController(backend, debounce_ms=10)
    tray_app = MonitorTrayApp(controller, app=qapp, auto_hide_on_blur=False)
    popup = tray_app.popup

    try:
        mons = backend.detect_monitors()
        popup.show()
        popup.set_monitors(mons)
        QCoreApplication.processEvents()

        # Trigger error banner and verify sibling "Synced" does not wipe it out or turn dot green
        popup.show_error("LG UltraGear 27GN950: failed to set brightness (I2C NACK)")
        QCoreApplication.processEvents()
        assert popup.has_error
        assert popup._error_banner.isVisible()
        assert "I2C NACK" in popup._error_banner_label.text()
        assert popup._status_dot.color_hex == "#EF4444"

        popup._on_busy_changed(False)
        popup._on_status_changed("Synced")
        QCoreApplication.processEvents()
        assert popup.has_error
        assert popup._error_banner.isVisible()
        assert popup._status_dot.color_hex == "#EF4444"

        # Dismissing banner restores healthy green status dot
        popup._error_dismiss_btn.click()
        QCoreApplication.processEvents()
        assert not popup.has_error
        assert not popup._error_banner.isVisible()
        assert popup._status_dot.color_hex == "#22C55E"

        # Quick-set from context menu respects Sync All when enabled
        popup._sync_btn.setChecked(True)
        assert popup.sync_all_enabled
        tray_app._quick_set(mons[0].id, FeatureKind.BRIGHTNESS, 25)
        QCoreApplication.processEvents()
        assert popup.monitor_cards[mons[0].id].slider_for(FeatureKind.BRIGHTNESS).value() == 25
        assert popup.monitor_cards[mons[1].id].slider_for(FeatureKind.BRIGHTNESS).value() == 25

        # Dropping 2 -> 0 monitors resets Sync All cleanly (consistent with 2 -> 1)
        popup.set_monitors([])
        QCoreApplication.processEvents()
        assert not popup._sync_btn.isVisible()
        assert not popup._sync_btn.isChecked()
        assert not popup.sync_all_enabled

        # Starting a rescan from empty diagnostics state updates diag card back to scanning
        popup.set_diagnostics(
            BackendDiagnostics(
                active_backend="Direct I2C",
                ddcutil_installed=False,
                ddcutil_path=None,
                i2c_dev_loaded=False,
                issues=["No i2c-dev"],
                suggested_commands=["sudo modprobe i2c-dev"],
            )
        )
        assert popup._diag_commands.isVisible()
        popup._on_status_changed("Scanning monitors...")
        QCoreApplication.processEvents()
        assert "Scanning" in popup._diag_title.text()
        assert not popup._diag_commands.isVisible()
    finally:
        popup.close()
        controller.shutdown()


def test_tray_menu_no_submenu_leak_and_in_place_updates(qapp: QApplication) -> None:
    mons = [
        MonitorInfo(
            id=f"m:{i}",
            name=f"B&O Display {i}",
            bus=f"/dev/i2c-{i}",
            bus_number=i,
            brightness=50,
            contrast=50,
            backend_name="Demo",
        )
        for i in range(1, 4)
    ]
    backend = DemoDDCBackend(monitors=mons, latency=0.0)
    controller = MonitorController(backend, debounce_ms=0)
    tray_app = MonitorTrayApp(controller, app=qapp, auto_hide_on_blur=False)

    try:
        controller.refresh_monitors()
        _wait_until(lambda: len(tray_app._monitor_menus) == 3)

        # Escaped ampersands in QMenu titles
        assert "B&&O Display 1" in tray_app._monitor_menus["m:1"].title()

        # Repeated rebuilds must NOT leak submenus after event loop processes DeferredDelete
        for _ in range(25):
            tray_app._rebuild_menu(mons)
        _drain_event_loop(40)
        gc.collect()
        # 3 monitors * (1 monitor submenu + Brightness + Contrast) = 9 live QMenus
        assert len(tray_app.context_menu.findChildren(QMenu)) == 9

        # In-place updates on feature_updated keep exact same submenu instances & avoid icon churn
        existing_menu = tray_app._monitor_menus["m:1"]
        contrast_75_act = dict(tray_app._level_actions[("m:1", FeatureKind.CONTRAST)])[75]
        with patch("monitor_tray.ui.tray.create_tray_icon", wraps=create_tray_icon) as mock_icon:
            contrast_75_act.trigger()
            _wait_until(lambda: "75%" in existing_menu.title())
            # Contrast-only update leaves average brightness unchanged -> no icon re-render
            assert mock_icon.call_count == 0

        assert contrast_75_act.isChecked()
        assert tray_app._monitor_menus["m:1"] is existing_menu
        assert len(tray_app.context_menu.findChildren(QMenu)) == 9
    finally:
        tray_app.popup.close()
        controller.shutdown()


def test_tray_autostart_error_reverts_checkmark_and_notifies_ui(qapp: QApplication) -> None:
    backend = DemoDDCBackend(latency=0.0)
    controller = MonitorController(backend, debounce_ms=10)
    with patch("monitor_tray.ui.tray.is_autostart_enabled", return_value=False):
        tray_app = MonitorTrayApp(controller, app=qapp, auto_hide_on_blur=False)
        try:
            action = tray_app._autostart_action
            assert action is not None
            assert not action.isChecked()

            with patch(
                "monitor_tray.ui.tray.set_autostart_enabled",
                side_effect=PermissionError("Read-only filesystem"),
            ):
                action.trigger()
                QCoreApplication.processEvents()

            assert not action.isChecked()
            assert tray_app.popup.has_error
            assert "Read-only filesystem" in tray_app.popup._error_banner_label.text()
        finally:
            tray_app.popup.close()
            controller.shutdown()


def test_tray_unavailable_standalone_fallback_and_delayed_attach(qapp: QApplication) -> None:
    backend = DemoDDCBackend(latency=0.0)
    controller = MonitorController(backend, debounce_ms=10)
    tray_app = MonitorTrayApp(controller, app=qapp, auto_hide_on_blur=True)

    try:
        with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=False):
            tray_app.start(show_popup=False)
            QCoreApplication.processEvents()

            assert tray_app.popup.standalone_mode
            assert tray_app.popup.isVisible()
            assert qapp.quitOnLastWindowClosed()
            assert tray_app._tray_retry_timer.isActive()

            # Escape and ActivationChange must NOT hide standalone fallback into an unreachable zombie
            tray_app.popup.keyPressEvent(
                QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
            )
            tray_app.popup._last_shown_ts = 0.0
            tray_app.popup.changeEvent(QEvent(QEvent.Type.ActivationChange))
            assert tray_app.popup.isVisible()

        # Once the desktop panel / SNI host appears, polling promotes back to tray mode
        with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=True):
            tray_app._poll_tray_availability()
            QCoreApplication.processEvents()

            assert not tray_app.popup.standalone_mode
            assert not qapp.quitOnLastWindowClosed()
            assert not tray_app._tray_retry_timer.isActive()

        # DoubleClick must NOT toggle popup (avoids X11/XFCE open-then-close race)
        tray_app.popup.hide_popup()
        tray_app.popup._last_hidden_ts = 0.0
        tray_app._on_tray_activated(QSystemTrayIcon.ActivationReason.DoubleClick)
        assert not tray_app.popup.isVisible()

        tray_app._on_tray_activated(QSystemTrayIcon.ActivationReason.Trigger)
        assert tray_app.popup.isVisible()

        # Post-show blur grace period prevents immediate dismissal when menu closes
        tray_app.popup.changeEvent(QEvent(QEvent.Type.ActivationChange))
        assert tray_app.popup.isVisible()
        tray_app.popup._last_shown_ts = 0.0
        tray_app.popup.changeEvent(QEvent(QEvent.Type.ActivationChange))
        assert not tray_app.popup.isVisible()

        # Context menu "Open Brightness & Contrast Controls" opens popup asynchronously
        open_act = next(
            a for a in tray_app.context_menu.actions() if "Open Brightness" in a.text()
        )
        open_act.trigger()
        _wait_until(lambda: tray_app.popup.isVisible())
    finally:
        tray_app._tray_retry_timer.stop()
        tray_app.popup.set_standalone_mode(False)
        tray_app.popup.close()
        qapp.setQuitOnLastWindowClosed(False)
        controller.shutdown()


def test_single_instance_guard_signals_and_diagnose_error(
    qapp: QApplication, capsys: pytest.CaptureFixture[str]
) -> None:
    # 1. Single-instance IPC guard forwards activation to primary instance
    socket_name = f"monitor-tray-test-{uuid.uuid4().hex[:12]}"
    primary = create_single_instance_guard(socket_name)
    secondary = create_single_instance_guard(socket_name)
    received_cmds: list[str] = []
    primary.activated.connect(received_cmds.append)

    try:
        assert primary.try_acquire()
        assert not secondary.try_acquire(command_if_running="show")
        _wait_until(lambda: received_cmds == ["show"])
    finally:
        secondary.close()
        primary.close()

    # 2. Signal bridge handles both SIGTERM and SIGINT on the Qt event loop without deadlocking
    for sig in (signal.SIGTERM, signal.SIGINT):
        quit_calls: list[int] = []
        loop = QEventLoop()

        def _on_quit() -> None:
            quit_calls.append(1)
            loop.quit()

        cleanup = install_signal_handlers(_on_quit)
        try:
            QTimer.singleShot(15, lambda s=sig: os.kill(os.getpid(), s))
            QTimer.singleShot(2000, loop.quit)
            loop.exec()
        finally:
            cleanup()
        assert quit_calls == [1]

    # 3. run_diagnostics handles detect_monitors() exceptions cleanly without traceback crash
    class _FailingBackend(DemoDDCBackend):
        def detect_monitors(self) -> list[MonitorInfo]:
            raise PermissionError("Permission denied on /dev/i2c-5")

    with patch("monitor_tray.app.create_backend", return_value=_FailingBackend()):
        rc = run_diagnostics("auto")
    captured = capsys.readouterr()
    assert rc == 1
    assert "Diagnostics" in captured.out
    assert "Permission denied on /dev/i2c-5" in captured.err
