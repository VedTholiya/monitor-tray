"""Modern dark-slate Qt stylesheet for the Linux notification tray popup."""

from __future__ import annotations

POPUP_STYLESHEET = """
QWidget#popupRoot {
    background: transparent;
}

QFrame#popupContainer {
    background-color: #151A22;
    border: 1px solid #2A3443;
    border-radius: 14px;
}

QLabel {
    color: #E6EDF3;
    background: transparent;
}

QLabel#appTitle {
    font-size: 13px;
    font-weight: 600;
    color: #F1F5F9;
}

QLabel#countBadge {
    font-size: 11px;
    font-weight: 600;
    color: #93C5FD;
    background-color: #1F2D42;
    border: 1px solid #2C4160;
    border-radius: 9px;
    padding: 0px 7px;
    min-height: 18px;
    max-height: 18px;
}

QPushButton#headerIconButton {
    background-color: #1E2633;
    border: 1px solid #2D3748;
    border-radius: 7px;
    color: #CBD5E1;
    font-size: 11px;
    font-weight: 500;
    padding: 4px 8px;
    min-height: 20px;
}

QPushButton#headerIconButton:hover {
    background-color: #273244;
    border-color: #3D4D65;
    color: #F8FAFC;
}

QPushButton#headerIconButton:pressed {
    background-color: #1A222E;
}

QPushButton#headerIconButton:checked {
    background-color: #1D3557;
    border-color: #3B82F6;
    color: #DBEAFE;
}

QPushButton#headerIconButton:disabled {
    color: #64748B;
    background-color: #181F2A;
    border-color: #242D3B;
}

QFrame#headerDivider, QFrame#footerDivider {
    background-color: #232C3A;
    max-height: 1px;
    min-height: 1px;
    border: none;
}

QScrollArea#monitorScrollArea {
    background: transparent;
    border: none;
}

QWidget#monitorListContainer {
    background: transparent;
}

QScrollBar:vertical {
    background: transparent;
    width: 6px;
    margin: 2px 0px 2px 2px;
}

QScrollBar::handle:vertical {
    background: #334155;
    border-radius: 3px;
    min-height: 24px;
}

QScrollBar::handle:vertical:hover {
    background: #475569;
}

QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0px;
}

QFrame#monitorCard {
    background-color: #1C232E;
    border: 1px solid #293344;
    border-radius: 11px;
}

QFrame#monitorCard:hover {
    border-color: #354359;
}

QLabel#monitorName {
    font-size: 13px;
    font-weight: 600;
    color: #F8FAFC;
}

QLabel#monitorSubtitle {
    font-size: 11px;
    color: #8B9BB4;
}

QLabel#busBadge {
    font-size: 10px;
    font-weight: 600;
    color: #94A3B8;
    background-color: #252F3F;
    border: 1px solid #323F54;
    border-radius: 5px;
    padding: 2px 6px;
}

QLabel#featureLabel {
    font-size: 11px;
    font-weight: 500;
    color: #CBD5E1;
}

QLabel#valueLabel {
    font-size: 12px;
    font-weight: 600;
    color: #F1F5F9;
}

QLabel#valueLabelDisabled {
    font-size: 11px;
    font-weight: 500;
    color: #64748B;
}

QSlider::groove:horizontal {
    height: 6px;
    border-radius: 3px;
    background: #2B3547;
}

QSlider::handle:horizontal {
    background: #F8FAFC;
    border: 2px solid #1C232E;
    width: 12px;
    height: 12px;
    margin: -5px 0;
    border-radius: 8px;
}

QSlider::handle:horizontal:hover {
    background: #FFFFFF;
    border: 2px solid #93C5FD;
}

QSlider::handle:horizontal:disabled {
    background: #475569;
    border: 2px solid #1C232E;
}

QSlider#brightnessSlider::sub-page:horizontal {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #EA9B20, stop:1 #F7C948);
    border-radius: 3px;
}

QSlider#brightnessSlider::handle:horizontal:hover {
    border: 2px solid #F7C948;
}

QSlider#contrastSlider::sub-page:horizontal {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 #3B82F6, stop:1 #60A5FA);
    border-radius: 3px;
}

QSlider#contrastSlider::handle:horizontal:hover {
    border: 2px solid #60A5FA;
}

QSlider::sub-page:horizontal:disabled {
    background: #334155;
    border-radius: 3px;
}

QFrame#diagnosticsCard {
    background-color: #1C232E;
    border: 1px solid #303C4F;
    border-radius: 11px;
}

QLabel#diagTitle {
    font-size: 13px;
    font-weight: 600;
    color: #F8FAFC;
}

QLabel#diagBody {
    font-size: 11px;
    color: #94A3B8;
}

QPlainTextEdit#diagCommands {
    background-color: #11161D;
    border: 1px solid #263040;
    border-radius: 7px;
    color: #A5F3FC;
    font-family: monospace;
    font-size: 11px;
    padding: 6px;
}

QPushButton#primaryButton {
    background-color: #2563EB;
    border: 1px solid #3B82F6;
    border-radius: 7px;
    color: #FFFFFF;
    font-size: 11px;
    font-weight: 600;
    padding: 6px 12px;
}

QPushButton#primaryButton:hover {
    background-color: #3B82F6;
}

QPushButton#secondaryButton {
    background-color: #242E3E;
    border: 1px solid #34435A;
    border-radius: 7px;
    color: #E2E8F0;
    font-size: 11px;
    font-weight: 500;
    padding: 6px 10px;
}

QPushButton#secondaryButton:hover {
    background-color: #2E3B4F;
}

QFrame#errorBanner {
    background-color: #2A161A;
    border: 1px solid #7F1D1D;
    border-radius: 9px;
}

QLabel#errorBannerText {
    font-size: 11px;
    color: #FECACA;
}

QPushButton#errorBannerDismiss {
    background: transparent;
    border: none;
    color: #FCA5A5;
    font-size: 13px;
    font-weight: 600;
    padding: 0px 4px;
    border-radius: 5px;
    min-width: 18px;
    min-height: 18px;
}

QPushButton#errorBannerDismiss:hover {
    color: #FFFFFF;
    background-color: #451A22;
}

QLabel#statusText {
    font-size: 11px;
    color: #94A3B8;
}

QLabel#backendBadge {
    font-size: 10px;
    font-weight: 500;
    color: #94A3B8;
    background-color: #1E2633;
    border: 1px solid #2A3443;
    border-radius: 5px;
    padding: 2px 6px;
}

QPushButton#quitButton {
    background: transparent;
    border: none;
    color: #94A3B8;
    font-size: 11px;
    font-weight: 500;
    padding: 2px 6px;
    border-radius: 5px;
}

QPushButton#quitButton:hover {
    color: #FCA5A5;
    background-color: #2D1F24;
}
"""
