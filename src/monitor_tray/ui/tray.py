"""System tray integration wiring QSystemTrayIcon, context menu, and TrayPopup."""

from __future__ import annotations

import logging

from PySide6.QtCore import QObject, QRect, QTimer
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

from monitor_tray import __app_name__
from monitor_tray.autostart import is_autostart_enabled, set_autostart_enabled
from monitor_tray.controller import MonitorController
from monitor_tray.models import FeatureKind, MonitorInfo
from monitor_tray.ui.icons import create_tray_icon
from monitor_tray.ui.popup import TrayPopup

logger = logging.getLogger(__name__)

_QUICK_LEVELS = (0, 25, 50, 75, 100)
_UNSET = object()


def _escape_mnemonic(text: str) -> str:
    """Escape ampersands so Qt QMenu/QAction titles display literal '&'."""
    return text.replace("&", "&&")


def _format_monitor_menu_title(mon: MonitorInfo) -> str:
    if not mon.supports_brightness:
        b_txt = "N/A"
    elif mon.brightness is not None:
        b_txt = f"{mon.brightness}%"
    else:
        b_txt = "--"

    if not mon.supports_contrast:
        c_txt = "N/A"
    elif mon.contrast is not None:
        c_txt = f"{mon.contrast}%"
    else:
        c_txt = "--"

    return f"{_escape_mnemonic(mon.name)}  ({b_txt} / {c_txt})"


class MonitorTrayApp(QObject):
    """Coordinates the QSystemTrayIcon, dynamic context menu, and floating popup."""

    _TRAY_RETRY_INTERVAL_MS = 1500
    _TRAY_RETRY_MAX_ATTEMPTS = 20

    def __init__(
        self,
        controller: MonitorController,
        *,
        app: QApplication | None = None,
        auto_hide_on_blur: bool = True,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._app = app or QApplication.instance()
        self._controller = controller
        self._popup = TrayPopup(controller, auto_hide_on_blur=auto_hide_on_blur)
        self._popup.quit_requested.connect(self.quit)

        self._menu = QMenu()
        self._owned_submenus: list[QMenu] = []
        self._monitor_menus: dict[str, QMenu] = {}
        self._level_actions: dict[tuple[str, FeatureKind], list[tuple[int, QAction]]] = {}
        self._autostart_action: QAction | None = None
        self._last_icon_brightness: int | None | object = _UNSET
        self._quitting = False

        self._tray_retry_attempts = 0
        self._tray_retry_timer = QTimer(self)
        self._tray_retry_timer.setInterval(self._TRAY_RETRY_INTERVAL_MS)
        self._tray_retry_timer.timeout.connect(self._poll_tray_availability)

        self._tray = QSystemTrayIcon(create_tray_icon(None), self)
        self._tray.setContextMenu(self._menu)
        self._tray.activated.connect(self._on_tray_activated)

        self._controller.monitors_changed.connect(self._on_monitors_changed)
        self._controller.feature_updated.connect(self._on_feature_updated)

        self._rebuild_menu([])
        self._update_tray_appearance([])

    @property
    def popup(self) -> TrayPopup:
        return self._popup

    @property
    def tray_icon(self) -> QSystemTrayIcon:
        return self._tray

    @property
    def context_menu(self) -> QMenu:
        return self._menu

    def start(self, *, show_popup: bool = False) -> None:
        """Show the system tray icon and trigger initial DDC/CI monitor discovery."""
        tray_available = QSystemTrayIcon.isSystemTrayAvailable()
        if tray_available:
            self._attach_tray()
        else:
            logger.warning(
                "No system tray detected by Qt; displaying control window directly and "
                "retrying tray attachment. On GNOME, install/enable the AppIndicator extension."
            )
            self._popup.set_standalone_mode(True)
            if self._app is not None:
                self._app.setQuitOnLastWindowClosed(True)
            self._tray_retry_attempts = 0
            self._tray_retry_timer.start()

        self._controller.refresh_monitors()

        if show_popup or not tray_available:
            self._popup.show_near(self._tray_geometry())

    def _attach_tray(self) -> None:
        self._tray_retry_timer.stop()
        self._tray.show()
        self._popup.set_standalone_mode(False)
        if self._app is not None:
            self._app.setQuitOnLastWindowClosed(False)

    def _poll_tray_availability(self) -> None:
        if QSystemTrayIcon.isSystemTrayAvailable():
            logger.info("System tray became available; attaching tray icon.")
            self._attach_tray()
            return
        self._tray_retry_attempts += 1
        if self._tray_retry_attempts >= self._TRAY_RETRY_MAX_ATTEMPTS:
            self._tray_retry_timer.stop()

    def _tray_geometry(self) -> QRect | None:
        rect = self._tray.geometry()
        return rect if not rect.isEmpty() else None

    def toggle_popup(self) -> None:
        if self._popup.isVisible():
            self._popup.hide_popup()
        elif not self._popup.was_just_hidden():
            self._popup.show_near(self._tray_geometry())

    def show_popup(self) -> None:
        self._popup.show_near(self._tray_geometry())

    def _open_popup_deferred(self) -> None:
        """Defer popup open by one event-loop turn so native/Qt tray menus finish closing."""
        QTimer.singleShot(0, self.show_popup)

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self.toggle_popup()
        elif reason == QSystemTrayIcon.ActivationReason.MiddleClick:
            self._controller.refresh_monitors()

    def _on_monitors_changed(self, monitors: list[MonitorInfo]) -> None:
        self._rebuild_menu(monitors)
        self._update_tray_appearance(monitors)

    def _on_feature_updated(self, monitor_id: str, feature_str: str, _percent: int) -> None:
        monitors = self._controller.monitors()
        self._update_tray_appearance(monitors)

        mon_menu = self._monitor_menus.get(monitor_id)
        mon = next((m for m in monitors if m.id == monitor_id), None)
        if mon_menu is None or mon is None:
            self._rebuild_menu(monitors)
            return

        # Update submenu title and checkmarks in place without leaking QMenus or breaking open menus
        mon_menu.setTitle(_format_monitor_menu_title(mon))
        try:
            feature = FeatureKind(feature_str)
        except ValueError:
            return
        current_val = mon.get_value(feature)
        for level, action in self._level_actions.get((monitor_id, feature), ()):
            action.setChecked(current_val == level)

    def _update_tray_appearance(self, monitors: list[MonitorInfo]) -> None:
        if not monitors:
            if self._last_icon_brightness is not None:
                self._tray.setIcon(create_tray_icon(None))
                self._last_icon_brightness = None
            self._tray.setToolTip(f"{__app_name__}\nNo DDC/CI monitors detected")
            return

        brightness_vals = [
            m.brightness for m in monitors if m.supports_brightness and m.brightness is not None
        ]
        avg_brightness = (
            round(sum(brightness_vals) / len(brightness_vals)) if brightness_vals else None
        )
        if avg_brightness != self._last_icon_brightness:
            self._tray.setIcon(create_tray_icon(avg_brightness))
            self._last_icon_brightness = avg_brightness

        lines = [__app_name__]
        for m in monitors:
            parts: list[str] = []
            if m.supports_brightness and m.brightness is not None:
                parts.append(f"Brightness {m.brightness}%")
            if m.supports_contrast and m.contrast is not None:
                parts.append(f"Contrast {m.contrast}%")
            detail = " · ".join(parts) if parts else "Connected"
            lines.append(f"{m.name}: {detail}")
        self._tray.setToolTip("\n".join(lines))

    def _clear_menu(self) -> None:
        self._menu.clear()
        for sub in self._owned_submenus:
            sub.deleteLater()
        self._owned_submenus.clear()
        self._monitor_menus.clear()
        self._level_actions.clear()
        self._autostart_action = None

    def _rebuild_menu(self, monitors: list[MonitorInfo]) -> None:
        self._clear_menu()

        open_action = QAction("Open Brightness & Contrast Controls", self._menu)
        font = open_action.font()
        font.setBold(True)
        open_action.setFont(font)
        open_action.triggered.connect(self._open_popup_deferred)
        self._menu.addAction(open_action)

        self._menu.addSeparator()

        if monitors:
            for mon in monitors:
                mon_menu = self._menu.addMenu(_format_monitor_menu_title(mon))
                self._owned_submenus.append(mon_menu)
                self._monitor_menus[mon.id] = mon_menu

                if mon.supports_brightness:
                    b_menu = mon_menu.addMenu("Brightness")
                    b_actions: list[tuple[int, QAction]] = []
                    for level in _QUICK_LEVELS:
                        act = QAction(f"{level}%", b_menu)
                        act.setCheckable(True)
                        act.setChecked(mon.brightness == level)
                        act.setData((mon.id, FeatureKind.BRIGHTNESS, level))
                        act.triggered.connect(self._on_quick_action_triggered)
                        b_menu.addAction(act)
                        b_actions.append((level, act))
                    self._level_actions[(mon.id, FeatureKind.BRIGHTNESS)] = b_actions

                if mon.supports_contrast:
                    c_menu = mon_menu.addMenu("Contrast")
                    c_actions: list[tuple[int, QAction]] = []
                    for level in _QUICK_LEVELS:
                        act = QAction(f"{level}%", c_menu)
                        act.setCheckable(True)
                        act.setChecked(mon.contrast == level)
                        act.setData((mon.id, FeatureKind.CONTRAST, level))
                        act.triggered.connect(self._on_quick_action_triggered)
                        c_menu.addAction(act)
                        c_actions.append((level, act))
                    self._level_actions[(mon.id, FeatureKind.CONTRAST)] = c_actions

                if not mon.supports_brightness and not mon.supports_contrast:
                    no_ctrl = QAction("No supported controls", mon_menu)
                    no_ctrl.setEnabled(False)
                    mon_menu.addAction(no_ctrl)
        else:
            no_mon = QAction("No DDC/CI monitors detected", self._menu)
            no_mon.setEnabled(False)
            self._menu.addAction(no_mon)

        self._menu.addSeparator()

        refresh_action = QAction("Refresh Monitors", self._menu)
        refresh_action.triggered.connect(self._controller.refresh_monitors)
        self._menu.addAction(refresh_action)

        autostart_action = QAction("Launch at Login", self._menu)
        autostart_action.setCheckable(True)
        autostart_action.setChecked(is_autostart_enabled())
        autostart_action.triggered.connect(self._toggle_autostart)
        self._menu.addAction(autostart_action)
        self._autostart_action = autostart_action

        self._menu.addSeparator()

        quit_action = QAction("Quit", self._menu)
        quit_action.triggered.connect(self.quit)
        self._menu.addAction(quit_action)

    def _on_quick_action_triggered(self, _checked: bool = False) -> None:
        sender = self.sender()
        if not isinstance(sender, QAction):
            return
        data = sender.data()
        if isinstance(data, tuple) and len(data) == 3:
            monitor_id, feature, level = data
            self._quick_set(monitor_id, feature, level)

    def _quick_set(self, monitor_id: str, feature: FeatureKind, level: int) -> None:
        cards = self._popup.monitor_cards
        if self._popup.sync_all_enabled and len(cards) > 1:
            for card in cards.values():
                card.set_feature_value(feature, level)
            self._controller.request_set_all(feature, level, immediate=True)
        else:
            card = cards.get(monitor_id)
            if card is not None:
                card.set_feature_value(feature, level)
            self._controller.request_set_feature(monitor_id, feature, level, immediate=True)

    def _toggle_autostart(self, enabled: bool) -> None:
        try:
            path = set_autostart_enabled(enabled)
            logger.info("Autostart %s (%s)", "enabled" if enabled else "disabled", path)
        except OSError as exc:
            logger.error("Failed updating autostart entry: %s", exc)
            if self._autostart_action is not None:
                actual = is_autostart_enabled()
                self._autostart_action.blockSignals(True)
                self._autostart_action.setChecked(actual)
                self._autostart_action.blockSignals(False)
            msg = f"Could not update Launch at Login: {exc}"
            self._popup.show_error(msg)
            if self._tray.isVisible() and self._tray.supportsMessages():
                self._tray.showMessage(
                    __app_name__,
                    msg,
                    QSystemTrayIcon.MessageIcon.Warning,
                    5000,
                )

    def quit(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        self._tray_retry_timer.stop()
        self._popup.hide()
        self._popup.set_standalone_mode(False)
        self._tray.hide()
        self._controller.shutdown()
        if self._app is not None:
            self._app.quit()
