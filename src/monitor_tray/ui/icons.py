"""Crisp QPainter-rendered vector icons for the system tray and popup controls."""

from __future__ import annotations

import math

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QBrush, QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap


def _new_pixmap(size: int, dpr: float = 2.0) -> tuple[QPixmap, QPainter]:
    px = int(round(size * dpr))
    pixmap = QPixmap(px, px)
    pixmap.setDevicePixelRatio(dpr)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    return pixmap, painter


def _render_tray_pixmap(size: int, brightness_pct: int | None, dpr: float = 2.0) -> QPixmap:
    pixmap, p = _new_pixmap(size, dpr=dpr)
    p.scale(size / 32.0, size / 32.0)

    cx, cy = 16.0, 16.0

    # Subtle dark backing disc for contrast on light desktop panels
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(22, 27, 34, 215))
    p.drawEllipse(QPointF(cx, cy), 14.2, 14.2)

    # Outer subtle ring
    ring_pen = QPen(QColor(255, 255, 255, 45), 1.0)
    p.setPen(ring_pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawEllipse(QPointF(cx, cy), 13.7, 13.7)

    # Brightness level arc along outer rim when known
    if brightness_pct is not None:
        clamped = max(0, min(100, int(brightness_pct)))
        arc_rect = QRectF(cx - 12.2, cy - 12.2, 24.4, 24.4)
        arc_pen = QPen(QColor("#F7C948"), 2.1, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        p.setPen(arc_pen)
        span_angle = int(round(-360 * 16 * (clamped / 100.0)))
        if span_angle != 0:
            p.drawArc(arc_rect, 90 * 16, span_angle)

    # 8 sun rays
    ray_pen = QPen(QColor("#F8FAFC"), 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
    p.setPen(ray_pen)
    r_inner = 6.3
    r_outer = 9.0
    for i in range(8):
        angle = math.radians(i * 45)
        x1 = cx + math.cos(angle) * r_inner
        y1 = cy + math.sin(angle) * r_inner
        x2 = cx + math.cos(angle) * r_outer
        y2 = cy + math.sin(angle) * r_outer
        p.drawLine(QPointF(x1, y1), QPointF(x2, y2))

    # Central sun core
    core_color = QColor("#F7C948") if (brightness_pct is None or brightness_pct > 0) else QColor("#94A3B8")
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QBrush(core_color))
    p.drawEllipse(QPointF(cx, cy), 4.0, 4.0)

    p.end()
    return pixmap


def create_tray_icon(brightness_pct: int | None = None) -> QIcon:
    """Render a multi-size, high-contrast sun/brightness icon legible on dark and light panels."""
    icon = QIcon()
    for size in (16, 22, 24, 32, 48):
        icon.addPixmap(_render_tray_pixmap(size, brightness_pct, dpr=2.0))
    return icon


def create_sun_pixmap(size: int = 18, color: str = "#F7C948") -> QPixmap:
    """Render a minimalist sun icon for brightness sliders."""
    pixmap, p = _new_pixmap(size, dpr=2.0)
    cx, cy = size / 2.0, size / 2.0
    qcolor = QColor(color)

    pen = QPen(qcolor, 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
    p.setPen(pen)
    r_in = size * 0.29
    r_out = size * 0.43
    for i in range(8):
        angle = math.radians(i * 45)
        p.drawLine(
            QPointF(cx + math.cos(angle) * r_in, cy + math.sin(angle) * r_in),
            QPointF(cx + math.cos(angle) * r_out, cy + math.sin(angle) * r_out),
        )

    p.setBrush(QBrush(qcolor))
    p.setPen(Qt.PenStyle.NoPen)
    p.drawEllipse(QPointF(cx, cy), size * 0.18, size * 0.18)

    p.end()
    return pixmap


def create_contrast_pixmap(size: int = 18, color: str = "#60A5FA") -> QPixmap:
    """Render a classic half-filled contrast circle icon."""
    pixmap, p = _new_pixmap(size, dpr=2.0)
    cx, cy = size / 2.0, size / 2.0
    radius = size * 0.38
    qcolor = QColor(color)

    # Outer ring
    p.setPen(QPen(qcolor, 1.5))
    p.setBrush(Qt.BrushStyle.NoBrush)
    rect = QRectF(cx - radius, cy - radius, radius * 2, radius * 2)
    p.drawEllipse(rect)

    # Right half filled
    path = QPainterPath()
    path.moveTo(cx, cy - radius)
    path.arcTo(rect, 90, -180)
    path.closeSubpath()
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QBrush(qcolor))
    p.drawPath(path)

    p.end()
    return pixmap


def create_monitor_pixmap(size: int = 18, color: str = "#94A3B8") -> QPixmap:
    """Render a clean desktop monitor outline icon."""
    pixmap, p = _new_pixmap(size, dpr=2.0)
    qcolor = QColor(color)
    pen = QPen(qcolor, 1.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)

    # Screen bezel
    screen_rect = QRectF(size * 0.11, size * 0.16, size * 0.78, size * 0.50)
    p.drawRoundedRect(screen_rect, 2.0, 2.0)

    # Stand neck & base
    cx = size / 2.0
    p.drawLine(QPointF(cx, size * 0.67), QPointF(cx, size * 0.82))
    p.drawLine(QPointF(size * 0.30, size * 0.84), QPointF(size * 0.70, size * 0.84))

    p.end()
    return pixmap


def create_refresh_icon(size: int = 16, color: str = "#CBD5E1") -> QIcon:
    """Render a clean circular refresh arrow icon."""
    pixmap, p = _new_pixmap(size, dpr=2.0)
    p.scale(size / 16.0, size / 16.0)
    qcolor = QColor(color)
    pen = QPen(qcolor, 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)

    margin = 3.2
    rect = QRectF(margin, margin, 16.0 - 2 * margin, 16.0 - 2 * margin)
    p.drawArc(rect, 45 * 16, 285 * 16)

    # Arrowhead near top-right
    tip_x = 12.16
    tip_y = 4.48
    p.drawLine(QPointF(tip_x, tip_y), QPointF(tip_x - 3.3, tip_y - 0.5))
    p.drawLine(QPointF(tip_x, tip_y), QPointF(tip_x + 0.3, tip_y - 3.3))

    p.end()
    return QIcon(pixmap)


def create_link_icon(size: int = 16, active: bool = False) -> QIcon:
    """Render a chain/sync link icon for multi-monitor synchronization."""
    color = "#60A5FA" if active else "#94A3B8"
    pixmap, p = _new_pixmap(size, dpr=2.0)
    qcolor = QColor(color)
    pen = QPen(qcolor, 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)

    p.translate(size / 2.0, size / 2.0)
    p.scale(size / 16.0, size / 16.0)
    p.rotate(-45)
    p.drawRoundedRect(QRectF(-5.5, -2.2, 5.2, 4.4), 2.0, 2.0)
    p.drawRoundedRect(QRectF(0.3, -2.2, 5.2, 4.4), 2.0, 2.0)
    p.drawLine(QPointF(-1.4, 0.0), QPointF(1.4, 0.0))

    p.end()
    return QIcon(pixmap)
