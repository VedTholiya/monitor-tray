"""Floating system tray popup window housing per-monitor brightness & contrast controls."""

from __future__ import annotations

import time

from PySide6.QtCore import QEvent, QPoint, QRect, Qt, Signal
from PySide6.QtGui import QCloseEvent, QColor, QCursor, QGuiApplication, QKeyEvent
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from monitor_tray import __app_name__
from monitor_tray.controller import MonitorController
from monitor_tray.models import BackendDiagnostics, FeatureKind, MonitorInfo
from monitor_tray.ui.icons import create_link_icon, create_refresh_icon, create_sun_pixmap
from monitor_tray.ui.monitor_card import ElidedLabel, MonitorCard
from monitor_tray.ui.theme import POPUP_STYLESHEET


class _StatusDot(QWidget):
    """Tiny colored status indicator dot in the popup footer."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._color = QColor("#22C55E")
        self.setFixedSize(8, 8)

    @property
    def color_hex(self) -> str:
        return self._color.name().upper()

    def set_color(self, hex_color: str) -> None:
        self._color = QColor(hex_color)
        self.update()

    def paintEvent(self, _event) -> None:
        from PySide6.QtGui import QPainter

        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(self._color)
        p.drawEllipse(0, 0, 8, 8)
        p.end()


class TrayPopup(QWidget):
    """Frameless floating popup anchored near the Linux notification tray icon."""

    quit_requested = Signal()

    POPUP_WIDTH = 368
    MAX_SCROLL_HEIGHT = 430
    _POST_SHOW_GRACE_SEC = 0.18

    _TRAY_FLAGS = (
        Qt.WindowType.Tool
        | Qt.WindowType.FramelessWindowHint
        | Qt.WindowType.WindowStaysOnTopHint
    )
    _STANDALONE_FLAGS = Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint

    def __init__(
        self,
        controller: MonitorController,
        *,
        auto_hide_on_blur: bool = True,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent, self._TRAY_FLAGS)
        self._controller = controller
        self._auto_hide_on_blur = auto_hide_on_blur
        self._standalone_mode = False
        self._cards: dict[str, MonitorCard] = {}
        self._sync_all = False
        self._last_diagnostics: BackendDiagnostics | None = None
        self._last_hidden_ts: float = 0.0
        self._last_shown_ts: float = 0.0
        self._has_scanned = False
        self._busy = False
        self._has_error = False
        self._last_error_message: str | None = None
        self._last_anchor_rect: QRect | None = None
        self._last_ref_point: QPoint | None = None
        self._positioned = False

        self.setObjectName("popupRoot")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setFixedWidth(self.POPUP_WIDTH)
        self.setStyleSheet(POPUP_STYLESHEET)

        self._build_ui()
        self._connect_signals()

    @property
    def sync_all_enabled(self) -> bool:
        return self._sync_all

    @property
    def standalone_mode(self) -> bool:
        return self._standalone_mode

    @property
    def has_error(self) -> bool:
        return self._has_error

    @property
    def monitor_cards(self) -> dict[str, MonitorCard]:
        return dict(self._cards)

    def set_standalone_mode(self, standalone: bool) -> None:
        """Toggle fallback standalone window mode when no system tray is available."""
        standalone = bool(standalone)
        if self._standalone_mode == standalone:
            return
        self._standalone_mode = standalone
        was_visible = self.isVisible()
        self.setWindowFlags(self._STANDALONE_FLAGS if standalone else self._TRAY_FLAGS)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        if was_visible:
            self.show()
            self.raise_()
            self.activateWindow()

    def was_just_hidden(self, threshold_sec: float = 0.28) -> bool:
        """Avoid immediate hide-then-reopen flicker when clicking the tray icon to dismiss."""
        return (time.monotonic() - self._last_hidden_ts) < threshold_sec

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(6, 6, 6, 6)
        outer.setSpacing(0)

        self._container = QFrame(self)
        self._container.setObjectName("popupContainer")
        outer.addWidget(self._container)

        root = QVBoxLayout(self._container)
        root.setContentsMargins(14, 12, 14, 11)
        root.setSpacing(10)

        # --- Header bar ---
        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(7)

        app_icon = QLabel(self._container)
        app_icon.setPixmap(create_sun_pixmap(18))
        app_icon.setFixedSize(20, 20)
        header.addWidget(app_icon)

        title = QLabel(__app_name__, self._container)
        title.setObjectName("appTitle")
        header.addWidget(title)

        self._count_badge = QLabel("0", self._container)
        self._count_badge.setObjectName("countBadge")
        self._count_badge.setVisible(False)
        header.addWidget(self._count_badge)

        header.addStretch(1)

        self._sync_btn = QPushButton("Sync", self._container)
        self._sync_btn.setObjectName("headerIconButton")
        self._sync_btn.setCheckable(True)
        self._sync_btn.setIcon(create_link_icon(14, active=False))
        self._sync_btn.setToolTip("Sync brightness and contrast sliders across all monitors")
        self._sync_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._sync_btn.setVisible(False)
        self._sync_btn.toggled.connect(self._on_sync_toggled)
        header.addWidget(self._sync_btn)

        self._refresh_btn = QPushButton(self._container)
        self._refresh_btn.setObjectName("headerIconButton")
        self._refresh_btn.setIcon(create_refresh_icon(14))
        self._refresh_btn.setToolTip("Rescan connected DDC/CI monitors")
        self._refresh_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._refresh_btn.clicked.connect(self._controller.refresh_monitors)
        header.addWidget(self._refresh_btn)

        root.addLayout(header)

        top_div = QFrame(self._container)
        top_div.setObjectName("headerDivider")
        root.addWidget(top_div)

        # --- Dismissible inline error banner ---
        self._error_banner = QFrame(self._container)
        self._error_banner.setObjectName("errorBanner")
        error_layout = QHBoxLayout(self._error_banner)
        error_layout.setContentsMargins(10, 7, 6, 7)
        error_layout.setSpacing(6)

        self._error_banner_label = QLabel("", self._error_banner)
        self._error_banner_label.setObjectName("errorBannerText")
        self._error_banner_label.setWordWrap(True)
        error_layout.addWidget(self._error_banner_label, 1)

        self._error_dismiss_btn = QPushButton("×", self._error_banner)
        self._error_dismiss_btn.setObjectName("errorBannerDismiss")
        self._error_dismiss_btn.setToolTip("Dismiss error")
        self._error_dismiss_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._error_dismiss_btn.clicked.connect(self.clear_error)
        error_layout.addWidget(self._error_dismiss_btn, 0, Qt.AlignmentFlag.AlignTop)

        self._error_banner.setVisible(False)
        root.addWidget(self._error_banner)

        # --- Scrollable monitor list ---
        self._scroll_area = QScrollArea(self._container)
        self._scroll_area.setObjectName("monitorScrollArea")
        self._scroll_area.setWidgetResizable(True)
        self._scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll_area.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._scroll_area.setFrameShape(QFrame.Shape.NoFrame)

        self._list_widget = QWidget(self._scroll_area)
        self._list_widget.setObjectName("monitorListContainer")
        self._list_layout = QVBoxLayout(self._list_widget)
        self._list_layout.setContentsMargins(0, 0, 0, 0)
        self._list_layout.setSpacing(10)
        self._scroll_area.setWidget(self._list_widget)

        root.addWidget(self._scroll_area)

        # --- Loading / Diagnostics empty state ---
        self._diag_card = QFrame(self._container)
        self._diag_card.setObjectName("diagnosticsCard")
        diag_layout = QVBoxLayout(self._diag_card)
        diag_layout.setContentsMargins(12, 12, 12, 12)
        diag_layout.setSpacing(8)

        self._diag_title = QLabel("Scanning for external monitors...", self._diag_card)
        self._diag_title.setObjectName("diagTitle")
        self._diag_title.setWordWrap(True)
        diag_layout.addWidget(self._diag_title)

        self._diag_body = QLabel(
            "Probing connected DDC/CI displays over HDMI, DisplayPort, or USB-C.",
            self._diag_card,
        )
        self._diag_body.setObjectName("diagBody")
        self._diag_body.setWordWrap(True)
        diag_layout.addWidget(self._diag_body)

        self._diag_commands = QPlainTextEdit(self._diag_card)
        self._diag_commands.setObjectName("diagCommands")
        self._diag_commands.setReadOnly(True)
        self._diag_commands.setMaximumHeight(92)
        self._diag_commands.setVisible(False)
        diag_layout.addWidget(self._diag_commands)

        diag_buttons = QHBoxLayout()
        diag_buttons.setContentsMargins(0, 2, 0, 0)
        diag_buttons.setSpacing(8)

        self._copy_cmd_btn = QPushButton("Copy Commands", self._diag_card)
        self._copy_cmd_btn.setObjectName("secondaryButton")
        self._copy_cmd_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._copy_cmd_btn.setVisible(False)
        self._copy_cmd_btn.clicked.connect(self._copy_suggested_commands)
        diag_buttons.addWidget(self._copy_cmd_btn)

        diag_buttons.addStretch(1)

        self._retry_btn = QPushButton("Retry Scan", self._diag_card)
        self._retry_btn.setObjectName("primaryButton")
        self._retry_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._retry_btn.setVisible(False)
        self._retry_btn.clicked.connect(self._controller.refresh_monitors)
        diag_buttons.addWidget(self._retry_btn)

        diag_layout.addLayout(diag_buttons)
        root.addWidget(self._diag_card)

        self._scroll_area.setVisible(False)

        # --- Footer bar ---
        bottom_div = QFrame(self._container)
        bottom_div.setObjectName("footerDivider")
        root.addWidget(bottom_div)

        footer = QHBoxLayout()
        footer.setContentsMargins(0, 0, 0, 0)
        footer.setSpacing(6)

        self._status_dot = _StatusDot(self._container)
        footer.addWidget(self._status_dot)

        self._status_label = ElidedLabel("Starting...", self._container)
        self._status_label.setObjectName("statusText")
        footer.addWidget(self._status_label, 1)

        self._backend_badge = QLabel(self._controller.active_backend_label, self._container)
        self._backend_badge.setObjectName("backendBadge")
        footer.addWidget(self._backend_badge)

        quit_btn = QPushButton("Quit", self._container)
        quit_btn.setObjectName("quitButton")
        quit_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        quit_btn.clicked.connect(self.quit_requested.emit)
        footer.addWidget(quit_btn)

        root.addLayout(footer)

    def _connect_signals(self) -> None:
        self._controller.monitors_changed.connect(self.set_monitors)
        self._controller.diagnostics_ready.connect(self.set_diagnostics)
        self._controller.busy_changed.connect(self._on_busy_changed)
        self._controller.status_changed.connect(self._on_status_changed)
        self._controller.error_occurred.connect(self._on_error)
        self._controller.feature_updated.connect(self._on_feature_updated)

    def _on_sync_toggled(self, checked: bool) -> None:
        self._sync_all = checked
        self._sync_btn.setIcon(create_link_icon(14, active=checked))

    def _restore_status_dot(self) -> None:
        if self._has_error:
            self._status_dot.set_color("#EF4444")
        elif self._busy:
            self._status_dot.set_color("#F59E0B")
        elif self._cards:
            self._status_dot.set_color("#22C55E")
        elif self._has_scanned:
            self._status_dot.set_color("#94A3B8")

    def _on_busy_changed(self, busy: bool) -> None:
        self._busy = busy
        self._refresh_btn.setEnabled(not busy)
        self._retry_btn.setEnabled(not busy)
        self._restore_status_dot()

    def _on_status_changed(self, text: str) -> None:
        self._backend_badge.setText(self._controller.active_backend_label)

        if text == "Scanning monitors...":
            self._last_diagnostics = None
            if self._has_error:
                self.clear_error()
            if not self._diag_card.isHidden():
                self._diag_title.setText("Scanning for external monitors...")
                self._diag_body.setText(
                    "Probing connected DDC/CI displays over HDMI, DisplayPort, or USB-C."
                )
                self._diag_commands.setVisible(False)
                self._copy_cmd_btn.setVisible(False)
                self._fit_height(reposition=self.isVisible())

        # Keep an active write error visible if a sibling monitor finishes and emits "Synced"
        if self._has_error and text == "Synced":
            return

        self._status_label.setText(text)
        self._status_label.setToolTip(text)

    def show_error(self, message: str) -> None:
        """Display a readable dismissible error banner and red footer indicator."""
        self._has_error = True
        self._last_error_message = message
        self._error_banner_label.setText(message)
        self._error_banner.setVisible(True)
        self._status_dot.set_color("#EF4444")
        self._status_label.setText(message)
        self._status_label.setToolTip(message)
        self._fit_height(reposition=self.isVisible())

    def clear_error(self) -> None:
        """Dismiss any visible error banner and restore the normal status indicator."""
        if not self._has_error and self._error_banner.isHidden():
            return
        self._has_error = False
        self._last_error_message = None
        self._error_banner.setVisible(False)
        self._error_banner_label.setText("")
        self._restore_status_dot()
        if self._cards:
            plural = "monitor" if len(self._cards) == 1 else "monitors"
            ready_text = f"{len(self._cards)} {plural} connected"
            self._status_label.setText(ready_text)
            self._status_label.setToolTip(ready_text)
        elif self._has_scanned:
            self._status_label.setText("No DDC/CI monitors found")
            self._status_label.setToolTip("No DDC/CI monitors found")
        self._fit_height(reposition=self.isVisible())

    def _on_error(self, message: str) -> None:
        self.show_error(message)

    def _on_feature_updated(self, monitor_id: str, feature_str: str, percent: int) -> None:
        card = self._cards.get(monitor_id)
        if card is None:
            return
        try:
            feature = FeatureKind(feature_str)
        except ValueError:
            return
        # Only sync visual state if slider is not actively being dragged
        slider = card.slider_for(feature)
        if not slider.isSliderDown():
            card.set_feature_value(feature, percent)

    def _on_card_feature_changed(
        self,
        monitor_id: str,
        feature: FeatureKind,
        percent: int,
        immediate: bool,
    ) -> None:
        if self._has_error:
            self.clear_error()
        if self._sync_all and len(self._cards) > 1:
            for other_id, card in self._cards.items():
                if other_id != monitor_id:
                    card.set_feature_value(feature, percent)
            self._controller.request_set_all(feature, percent, immediate=immediate)
        else:
            self._controller.request_set_feature(
                monitor_id, feature, percent, immediate=immediate
            )

    def set_monitors(self, monitors: list[MonitorInfo]) -> None:
        """Rebuild or update monitor cards after a scan completes."""
        self._has_scanned = True
        self._backend_badge.setText(self._controller.active_backend_label)

        # Hide old cards immediately (no ghost overlap) while keeping Qt ownership until deleteLater
        while self._list_layout.count():
            item = self._list_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.deleteLater()
        self._cards.clear()

        if monitors:
            self._last_diagnostics = None
            for mon in monitors:
                card = MonitorCard(mon, self._list_widget)
                card.feature_changed.connect(self._on_card_feature_changed)
                self._list_layout.addWidget(card)
                card.show()
                self._cards[mon.id] = card

            self._count_badge.setText(str(len(monitors)))
            self._count_badge.setVisible(True)
            self._sync_btn.setVisible(len(monitors) > 1)
            if len(monitors) <= 1 and self._sync_btn.isChecked():
                self._sync_btn.setChecked(False)

            self._diag_card.setVisible(False)
            self._scroll_area.setVisible(True)
        else:
            self._count_badge.setVisible(False)
            self._sync_btn.setVisible(False)
            if self._sync_btn.isChecked():
                self._sync_btn.setChecked(False)
            self._scroll_area.setVisible(False)
            self._diag_card.setVisible(True)
            self._retry_btn.setVisible(True)
            if self._last_diagnostics is None:
                self._diag_title.setText("No DDC/CI Monitors Detected")
                self._diag_body.setText(
                    "Connect an external monitor with DDC/CI enabled in its on-screen menu (OSD), "
                    "and ensure your user has permission to access /dev/i2c-* devices."
                )
                self._diag_commands.setVisible(False)
                self._copy_cmd_btn.setVisible(False)

        self._restore_status_dot()
        self._fit_height(reposition=self.isVisible())

    def set_diagnostics(self, diag: BackendDiagnostics) -> None:
        """Render actionable Linux setup diagnostics when no monitors are detected."""
        self._last_diagnostics = diag
        self._backend_badge.setText(diag.active_backend)
        if self._cards:
            return

        self._diag_title.setText("No DDC/CI Monitors Detected")
        if diag.issues:
            bullets = "\n".join(f"• {issue}" for issue in diag.issues)
            self._diag_body.setText(bullets)
        else:
            self._diag_body.setText(
                "Verify your monitor supports DDC/CI and that it is enabled in the monitor OSD."
            )

        if diag.suggested_commands:
            self._diag_commands.setPlainText("\n".join(diag.suggested_commands))
            self._diag_commands.setVisible(True)
            self._copy_cmd_btn.setVisible(True)
        else:
            self._diag_commands.setVisible(False)
            self._copy_cmd_btn.setVisible(False)

        self._retry_btn.setVisible(True)
        self._fit_height(reposition=self.isVisible())

    def _copy_suggested_commands(self) -> None:
        if not self._last_diagnostics or not self._last_diagnostics.suggested_commands:
            return
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText("\n".join(self._last_diagnostics.suggested_commands))
            self._status_label.setText("Copied setup commands")
            self._status_label.setToolTip("Copied setup commands to clipboard")
            self._restore_status_dot()

    def _max_scroll_height_for_screen(self) -> int:
        screen = self.screen() or QGuiApplication.primaryScreen()
        if screen is None:
            return self.MAX_SCROLL_HEIGHT
        avail_h = screen.availableGeometry().height()
        chrome_reserve = 220 if not self._error_banner.isHidden() else 160
        return max(120, min(self.MAX_SCROLL_HEIGHT, avail_h - chrome_reserve))

    def _fit_height(self, *, reposition: bool = False) -> None:
        if not self._scroll_area.isHidden():
            self._list_layout.activate()
            margins = self._list_layout.contentsMargins()
            card_heights = [card.sizeHint().height() for card in self._cards.values()]
            if card_heights:
                spacing = self._list_layout.spacing() * max(0, len(card_heights) - 1)
                computed_h = sum(card_heights) + spacing + margins.top() + margins.bottom()
            else:
                computed_h = 0
            content_h = max(computed_h, self._list_layout.sizeHint().height())
            max_scroll = self._max_scroll_height_for_screen()
            scroll_h = min(max_scroll, max(120, content_h + 2))
            self._scroll_area.setFixedHeight(scroll_h)

        container_layout = self._container.layout()
        if container_layout is not None:
            container_layout.activate()
        outer_layout = self.layout()
        if outer_layout is not None:
            outer_layout.activate()
            if outer_layout.hasHeightForWidth():
                target_h = outer_layout.totalHeightForWidth(self.POPUP_WIDTH)
            else:
                target_h = outer_layout.sizeHint().height()
        else:
            target_h = self.sizeHint().height()

        if target_h <= 0:
            target_h = self.sizeHint().height()
        self.resize(self.POPUP_WIDTH, target_h)

        if reposition and self.isVisible():
            if self._positioned:
                self._apply_position(self._last_anchor_rect, ref_point=self._last_ref_point)
            else:
                self._clamp_to_screen()

    def _clamp_to_screen(self) -> None:
        screen = (
            QGuiApplication.screenAt(self.geometry().center())
            or self.screen()
            or QGuiApplication.primaryScreen()
        )
        if screen is None:
            return
        avail = screen.availableGeometry()
        margin = 8
        width = self.POPUP_WIDTH
        height = self.height()
        min_x = avail.left() + margin
        min_y = avail.top() + margin
        max_x = max(min_x, avail.left() + avail.width() - width - margin)
        max_y = max(min_y, avail.top() + avail.height() - height - margin)
        x = max(min_x, min(self.x(), max_x))
        y = max(min_y, min(self.y(), max_y))
        if x != self.x() or y != self.y():
            self.move(QPoint(x, y))

    def _apply_position(
        self,
        anchor: QRect | None,
        *,
        ref_point: QPoint | None = None,
    ) -> None:
        width = self.POPUP_WIDTH
        height = self.height()

        if anchor is not None and not anchor.isEmpty():
            point = anchor.center()
        else:
            anchor = None
            point = ref_point if ref_point is not None else QCursor.pos()

        screen = QGuiApplication.screenAt(point) or QGuiApplication.primaryScreen()
        if screen is None:
            return
        avail = screen.availableGeometry()
        margin = 8

        if anchor is not None:
            dist_top = abs(anchor.top() - avail.top())
            dist_bottom = abs((avail.top() + avail.height() - 1) - anchor.bottom())
            dist_left = abs(anchor.left() - avail.left())
            dist_right = abs((avail.left() + avail.width() - 1) - anchor.right())
            min_v = min(dist_top, dist_bottom)
            min_h = min(dist_left, dist_right)

            if min_h < min_v and min_h <= 64:
                # Vertical panel along left or right screen edge
                y = anchor.center().y() - height // 2
                if dist_left <= dist_right:
                    x = anchor.right() + margin
                else:
                    x = anchor.left() - width - margin
            else:
                x = anchor.center().x() - width // 2
                if dist_top <= dist_bottom:
                    y = anchor.bottom() + margin
                else:
                    y = anchor.top() - height - margin
        else:
            # Fallback when DE (e.g., Wayland/GNOME AppIndicator) doesn't expose tray geometry
            x = point.x() - width // 2
            if point.y() < avail.center().y():
                y = avail.top() + margin
            else:
                y = avail.top() + avail.height() - height - margin

        # Clamp strictly within available screen geometry
        min_x = avail.left() + margin
        min_y = avail.top() + margin
        max_x = max(min_x, avail.left() + avail.width() - width - margin)
        max_y = max(min_y, avail.top() + avail.height() - height - margin)
        x = max(min_x, min(x, max_x))
        y = max(min_y, min(y, max_y))
        self.move(QPoint(x, y))

    def position_near(self, anchor_rect: QRect | None = None) -> None:
        """Position the popup cleanly adjacent to the system tray icon inside the screen bounds."""
        self._fit_height(reposition=False)
        anchor = QRect(anchor_rect) if (anchor_rect and not anchor_rect.isEmpty()) else None
        ref_point = anchor.center() if anchor is not None else QCursor.pos()
        self._last_anchor_rect = anchor
        self._last_ref_point = QPoint(ref_point)
        self._positioned = True
        self._apply_position(anchor, ref_point=ref_point)

    def show_near(self, anchor_rect: QRect | None = None) -> None:
        self._last_shown_ts = time.monotonic()
        self.position_near(anchor_rect)
        self.show()
        self.raise_()
        self.activateWindow()

    def hide_popup(self) -> None:
        self._last_hidden_ts = time.monotonic()
        self.hide()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Escape and not self._standalone_mode:
            self.hide_popup()
            event.accept()
            return
        super().keyPressEvent(event)

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if (
            self._auto_hide_on_blur
            and not self._standalone_mode
            and event.type() == QEvent.Type.ActivationChange
            and self.isVisible()
            and not self.isActiveWindow()
            and (time.monotonic() - self._last_shown_ts) >= self._POST_SHOW_GRACE_SEC
        ):
            self.hide_popup()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._standalone_mode:
            self.quit_requested.emit()
        super().closeEvent(event)
