"""Reusable per-monitor brightness & contrast control card with click-to-jump sliders."""

from __future__ import annotations

import time

from PySide6.QtCore import QEvent, QSize, Qt, Signal
from PySide6.QtGui import QMouseEvent, QResizeEvent, QWheelEvent
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QSlider,
    QStyle,
    QStyleOptionSlider,
    QVBoxLayout,
    QWidget,
)

from monitor_tray.models import FeatureKind, MonitorInfo
from monitor_tray.ui.icons import (
    create_contrast_pixmap,
    create_monitor_pixmap,
    create_sun_pixmap,
)


class ElidedLabel(QLabel):
    """Single-line label that elides overflowing text instead of expanding parent layouts."""

    def __init__(
        self,
        text: str = "",
        parent: QWidget | None = None,
        *,
        elide_mode: Qt.TextElideMode = Qt.TextElideMode.ElideRight,
    ) -> None:
        super().__init__(parent)
        self._full_text = text
        self._elide_mode = elide_mode
        self._explicit_tooltip: str | None = None
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setMinimumWidth(0)
        self._update_elided_text()

    def full_text(self) -> str:
        """Return the un-elided original label text."""
        return self._full_text

    def setText(self, text: str) -> None:  # noqa: N802 (Qt override)
        self._full_text = text
        self._update_elided_text()

    def setToolTip(self, tooltip: str) -> None:  # noqa: N802 (Qt override)
        self._explicit_tooltip = tooltip or None
        super().setToolTip(tooltip)

    def minimumSizeHint(self) -> QSize:  # noqa: N802 (Qt override)
        hint = super().minimumSizeHint()
        return QSize(0, max(hint.height(), self.fontMetrics().height()))

    def sizeHint(self) -> QSize:  # noqa: N802 (Qt override)
        fm = self.fontMetrics()
        text_w = fm.horizontalAdvance(self._full_text)
        base_h = max(super().sizeHint().height(), fm.height())
        return QSize(min(text_w, 160), base_h)

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802 (Qt override)
        super().resizeEvent(event)
        self._update_elided_text()

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802 (Qt override)
        super().changeEvent(event)
        if event.type() in (
            QEvent.Type.FontChange,
            QEvent.Type.StyleChange,
            QEvent.Type.Polish,
        ):
            self._update_elided_text()

    def _update_elided_text(self) -> None:
        avail = self.contentsRect().width()
        if avail <= 0:
            super().setText(self._full_text)
            if self._explicit_tooltip is None:
                super().setToolTip(self._full_text)
            return
        fm = self.fontMetrics()
        elided = fm.elidedText(self._full_text, self._elide_mode, avail)
        super().setText(elided)
        if self._explicit_tooltip is None:
            super().setToolTip(self._full_text if elided != self._full_text else "")


class JumpSlider(QSlider):
    """Horizontal slider where clicking on the track jumps directly and supports dragging."""

    immediate_commit = Signal(int)

    _WHEEL_NOTCH_UNITS = 120
    _WHEEL_STEP = 5
    _WHEEL_IDLE_RESET_SEC = 0.35

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(Qt.Orientation.Horizontal, parent)
        self.setRange(0, 100)
        self.setSingleStep(1)
        self.setPageStep(5)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        self._track_dragging = False
        self._changed_during_press = False
        self._wheel_accum = 0
        self._last_wheel_ts = 0.0

        self.valueChanged.connect(self._on_internal_value_changed)

    def _on_internal_value_changed(self, _value: int) -> None:
        if self.isSliderDown() or self._track_dragging:
            self._changed_during_press = True

    def _value_from_x(self, x: float) -> int:
        opt = QStyleOptionSlider()
        self.initStyleOption(opt)
        groove = self.style().subControlRect(
            QStyle.ComplexControl.CC_Slider,
            opt,
            QStyle.SubControl.SC_SliderGroove,
            self,
        )
        handle = self.style().subControlRect(
            QStyle.ComplexControl.CC_Slider,
            opt,
            QStyle.SubControl.SC_SliderHandle,
            self,
        )
        span = max(1, groove.width() - handle.width())
        pos = int(round(x - groove.x() - handle.width() / 2.0))
        pos = max(0, min(span, pos))
        return QStyle.sliderValueFromPosition(
            self.minimum(), self.maximum(), pos, span, opt.upsideDown
        )

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.isEnabled():
            self._changed_during_press = False
            opt = QStyleOptionSlider()
            self.initStyleOption(opt)
            handle = self.style().subControlRect(
                QStyle.ComplexControl.CC_Slider,
                opt,
                QStyle.SubControl.SC_SliderHandle,
                self,
            )
            if not handle.contains(event.position().toPoint()):
                self._track_dragging = True
                self.setSliderDown(True)
                new_val = self._value_from_x(event.position().x())
                if new_val != self.value():
                    self._changed_during_press = True
                    self.setValue(new_val)
                event.accept()
                return
            self._track_dragging = False
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._track_dragging and self.isEnabled():
            new_val = self._value_from_x(event.position().x())
            if new_val != self.value():
                self._changed_during_press = True
                self.setValue(new_val)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        was_track_drag = self._track_dragging
        if event.button() == Qt.MouseButton.LeftButton and was_track_drag:
            self._track_dragging = False
            self.setSliderDown(False)
            event.accept()
        else:
            super().mouseReleaseEvent(event)

        if (
            event.button() == Qt.MouseButton.LeftButton
            and self.isEnabled()
            and self._changed_during_press
        ):
            self._changed_during_press = False
            self.immediate_commit.emit(self.value())

    def wheelEvent(self, event: QWheelEvent) -> None:
        if not self.isEnabled():
            event.ignore()
            return
        delta = event.angleDelta().y()
        if delta == 0:
            event.ignore()
            return

        now = time.monotonic()
        if (now - self._last_wheel_ts) > self._WHEEL_IDLE_RESET_SEC or (
            self._wheel_accum != 0 and (self._wheel_accum > 0) != (delta > 0)
        ):
            self._wheel_accum = 0
        self._last_wheel_ts = now
        self._wheel_accum += delta

        steps = int(self._wheel_accum / self._WHEEL_NOTCH_UNITS)
        if steps != 0:
            self._wheel_accum -= steps * self._WHEEL_NOTCH_UNITS
            new_val = max(
                self.minimum(),
                min(self.maximum(), self.value() + steps * self._WHEEL_STEP),
            )
            if new_val != self.value():
                # Emit debounced valueChanged only; avoid double-firing immediate_commit
                self.setValue(new_val)
        event.accept()


class MonitorCard(QFrame):
    """Card widget displaying one external monitor's brightness and contrast sliders."""

    # Emitted as (monitor_id, feature_kind, percent, immediate)
    feature_changed = Signal(str, object, int, bool)

    def __init__(self, monitor: MonitorInfo, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("monitorCard")
        self._monitor = monitor
        self._sliders: dict[FeatureKind, JumpSlider] = {}
        self._value_labels: dict[FeatureKind, QLabel] = {}

        self._build_ui()
        self.update_from_monitor(monitor)

    @property
    def monitor_id(self) -> str:
        return self._monitor.id

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 10, 12, 12)
        layout.setSpacing(8)

        # Header row: icon + title + bus pill
        header_row = QHBoxLayout()
        header_row.setContentsMargins(0, 0, 0, 0)
        header_row.setSpacing(8)

        icon_label = QLabel(self)
        icon_label.setPixmap(create_monitor_pixmap(18))
        icon_label.setFixedSize(20, 20)
        icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        header_row.addWidget(icon_label)

        title_col = QVBoxLayout()
        title_col.setContentsMargins(0, 0, 0, 0)
        title_col.setSpacing(1)

        self._name_label = ElidedLabel(self._monitor.name, self)
        self._name_label.setObjectName("monitorName")
        title_col.addWidget(self._name_label)

        self._subtitle_label = ElidedLabel(self._monitor.subtitle, self)
        self._subtitle_label.setObjectName("monitorSubtitle")
        title_col.addWidget(self._subtitle_label)

        header_row.addLayout(title_col, 1)

        self._bus_badge = QLabel(self._monitor.bus_label, self)
        self._bus_badge.setObjectName("busBadge")
        self._bus_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        header_row.addWidget(self._bus_badge, 0, Qt.AlignmentFlag.AlignTop)

        layout.addLayout(header_row)

        # Brightness and Contrast slider rows
        layout.addLayout(self._create_slider_row(FeatureKind.BRIGHTNESS, "brightnessSlider"))
        layout.addLayout(self._create_slider_row(FeatureKind.CONTRAST, "contrastSlider"))

    def _create_slider_row(self, feature: FeatureKind, object_name: str) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setContentsMargins(0, 2, 0, 0)
        row.setSpacing(8)

        icon_label = QLabel(self)
        pixmap = (
            create_sun_pixmap(16)
            if feature is FeatureKind.BRIGHTNESS
            else create_contrast_pixmap(16)
        )
        icon_label.setPixmap(pixmap)
        icon_label.setFixedSize(18, 18)
        icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        row.addWidget(icon_label)

        text_label = QLabel(feature.label, self)
        text_label.setObjectName("featureLabel")
        text_label.setFixedWidth(64)
        row.addWidget(text_label)

        slider = JumpSlider(self)
        slider.setObjectName(object_name)
        slider.setAccessibleName(f"{self._monitor.name} {feature.label}")
        if feature is FeatureKind.BRIGHTNESS:
            slider.valueChanged.connect(self._on_brightness_changed)
            slider.immediate_commit.connect(self._on_brightness_committed)
        else:
            slider.valueChanged.connect(self._on_contrast_changed)
            slider.immediate_commit.connect(self._on_contrast_committed)
        row.addWidget(slider, 1)

        value_label = QLabel("--", self)
        value_label.setObjectName("valueLabel")
        value_label.setFixedWidth(36)
        value_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(value_label)

        self._sliders[feature] = slider
        self._value_labels[feature] = value_label
        return row

    def _on_brightness_changed(self, value: int) -> None:
        self._on_slider_changed(FeatureKind.BRIGHTNESS, value, immediate=False)

    def _on_brightness_committed(self, value: int) -> None:
        self._on_slider_changed(FeatureKind.BRIGHTNESS, value, immediate=True)

    def _on_contrast_changed(self, value: int) -> None:
        self._on_slider_changed(FeatureKind.CONTRAST, value, immediate=False)

    def _on_contrast_committed(self, value: int) -> None:
        self._on_slider_changed(FeatureKind.CONTRAST, value, immediate=True)

    def _on_slider_changed(self, feature: FeatureKind, value: int, *, immediate: bool) -> None:
        self._value_labels[feature].setText(f"{value}%")
        self.feature_changed.emit(self._monitor.id, feature, value, immediate)

    def update_from_monitor(self, monitor: MonitorInfo) -> None:
        """Refresh card text, enabled state, and slider positions from `MonitorInfo`."""
        self._monitor = monitor
        self._name_label.setText(monitor.name)
        self._subtitle_label.setText(monitor.subtitle)
        self._bus_badge.setText(monitor.bus_label)

        for feature in (FeatureKind.BRIGHTNESS, FeatureKind.CONTRAST):
            slider = self._sliders[feature]
            label = self._value_labels[feature]
            supported = monitor.supports(feature)
            val = monitor.get_value(feature)

            slider.blockSignals(True)
            slider.setEnabled(supported)
            slider.setAccessibleName(f"{monitor.name} {feature.label}")
            if supported and val is not None:
                slider.setValue(max(0, min(100, val)))
                slider.setToolTip("")
                label.setObjectName("valueLabel")
                label.setText(f"{slider.value()}%")
            elif supported:
                slider.setValue(50)
                slider.setToolTip("")
                label.setObjectName("valueLabel")
                label.setText("--")
            else:
                slider.setValue(0)
                label.setObjectName("valueLabelDisabled")
                label.setText("N/A")
                slider.setToolTip(f"{monitor.name} does not expose DDC/CI {feature.label.lower()}")
            slider.blockSignals(False)

            label.style().unpolish(label)
            label.style().polish(label)

    def set_feature_value(self, feature: FeatureKind, percent: int) -> None:
        """Update a slider programmatically without triggering a hardware write loop."""
        slider = self._sliders[feature]
        if not slider.isEnabled():
            return
        clamped = max(0, min(100, int(percent)))
        slider.blockSignals(True)
        slider.setValue(clamped)
        slider.blockSignals(False)
        self._value_labels[feature].setText(f"{clamped}%")

    def slider_for(self, feature: FeatureKind) -> JumpSlider:
        return self._sliders[feature]
