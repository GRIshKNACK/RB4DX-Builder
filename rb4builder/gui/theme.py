"""Banner-aligned dark obsidian stylesheet for RB4DX PKGDX (fiery orange -> crimson -> electric blue)."""

DARK_STYLESHEET = """
QMainWindow, QWidget {
    background-color: #0a0d13;
    color: #eef2f7;
    font-family: "Segoe UI", "Inter", sans-serif;
    font-size: 13px;
}

QTabWidget::pane {
    border: 1px solid #242f45;
    border-radius: 10px;
    background-color: #101520;
    top: -1px;
}

QTabBar::tab {
    background-color: transparent;
    color: #8c9bb3;
    border: none;
    border-bottom: 2px solid transparent;
    padding: 9px 18px;
    margin-right: 4px;
    font-weight: 600;
}

QTabBar::tab:selected {
    color: #ffffff;
    border-bottom: 2px solid #f97316;
}

QTabBar::tab:hover:!selected {
    color: #fdba74;
}

QFrame#Card {
    border: 1px solid #242f45;
    border-radius: 10px;
    background-color: #141b29;
}

QFrame#DropZone {
    border: 1.5px dashed #364561;
    border-radius: 10px;
    background-color: #0e131e;
}

QFrame#DropZone[filled="true"] {
    border: 1.5px solid #3b5598;
    background-color: #121a2b;
}

QFrame#DropZone[dragActive="true"] {
    border: 1.5px dashed #f97316;
    background-color: #1d151d;
}

QPushButton {
    background-color: #1a2336;
    color: #eef2f7;
    border: 1px solid #2f3e5c;
    border-radius: 6px;
    padding: 6px 12px;
    font-weight: 600;
}

QPushButton:hover {
    background-color: #24304a;
    border-color: #4f6796;
}

QPushButton:focus {
    border-color: #fb923c;
}

QPushButton:pressed {
    background-color: #141c2c;
}

QPushButton:disabled {
    background-color: #121824;
    color: #55637a;
    border-color: #1d2638;
}

QPushButton#PrimaryButton {
    background: qlineargradient(
        x1: 0, y1: 0, x2: 1, y2: 0,
        stop: 0.0 #ea580c,
        stop: 0.48 #dc2626,
        stop: 1.0 #2563eb
    );
    border: 1px solid #fb923c;
    color: #ffffff;
    padding: 7px 20px;
}

QPushButton#PrimaryButton:hover {
    background: qlineargradient(
        x1: 0, y1: 0, x2: 1, y2: 0,
        stop: 0.0 #f97316,
        stop: 0.48 #e11d48,
        stop: 1.0 #3b82f6
    );
    border-color: #fdba74;
}

QPushButton#PrimaryButton:pressed {
    background: qlineargradient(
        x1: 0, y1: 0, x2: 1, y2: 0,
        stop: 0.0 #c2410c,
        stop: 0.48 #be123c,
        stop: 1.0 #1d4ed8
    );
}

QPushButton#PrimaryButton:disabled {
    background: #1b2232;
    border-color: #283247;
    color: #6b7a94;
}

QPushButton#DangerButton {
    background-color: #7f1d1d;
    border: 1px solid #e11d48;
    color: #ffe4e6;
}

QPushButton#DangerButton:hover {
    background-color: #9f1239;
    border-color: #fb7185;
}

QPushButton#ClearButton {
    background-color: transparent;
    color: #94a3b8;
    border: 1px solid #2f3e5c;
    border-radius: 6px;
    padding: 4px 8px;
    font-weight: 700;
    min-width: 28px;
    max-width: 28px;
}

QPushButton#ClearButton:hover {
    background-color: #3f1524;
    border-color: #e11d48;
    color: #fda4af;
}

QPushButton#LinkToggle {
    background-color: transparent;
    border: none;
    color: #94a3b8;
    padding: 4px 2px;
    text-align: left;
    font-weight: 600;
}

QPushButton#LinkToggle:hover {
    color: #fdba74;
}

QLineEdit, QComboBox, QSpinBox {
    background-color: #090d14;
    color: #eef2f7;
    border: 1px solid #2f3e5c;
    border-radius: 6px;
    padding: 6px 10px;
}

QLineEdit:focus, QComboBox:focus, QSpinBox:focus {
    border-color: #f97316;
}

QComboBox::drop-down {
    border: none;
    width: 22px;
}

QTableWidget {
    background-color: #090d14;
    alternate-background-color: #0f1522;
    border: 1px solid #242f45;
    border-radius: 8px;
    gridline-color: #1a2335;
    selection-background-color: #1e3a8a;
    selection-color: #ffffff;
}

QHeaderView::section {
    background-color: #141b29;
    color: #94a3b8;
    border: none;
    border-bottom: 1px solid #242f45;
    border-right: 1px solid #1a2335;
    padding: 6px 8px;
    font-weight: 600;
}

QPlainTextEdit#LogOutput {
    background-color: #070a0f;
    color: #cbd5e1;
    border: 1px solid #242f45;
    border-radius: 6px;
    font-family: "Cascadia Code", "Consolas", monospace;
    font-size: 12px;
}

QProgressBar {
    background-color: #090d14;
    border: 1px solid #242f45;
    border-radius: 6px;
    text-align: center;
    color: #f8fafc;
    height: 16px;
    font-size: 11px;
    font-weight: 600;
}

QProgressBar::chunk {
    background: qlineargradient(
        x1: 0, y1: 0, x2: 1, y2: 0,
        stop: 0.0 #f97316,
        stop: 0.48 #e11d48,
        stop: 1.0 #2563eb
    );
    border-radius: 5px;
}

QProgressBar[readinessState="ready"] {
    border-color: #10b981;
    color: #ecfdf5;
}

QProgressBar[readinessState="ready"]::chunk {
    background: qlineargradient(
        x1: 0, y1: 0, x2: 1, y2: 0,
        stop: 0.0 #047857,
        stop: 1.0 #10b981
    );
    border-radius: 5px;
}

QProgressBar[readinessState="waiting"] {
    border-color: #242f45;
    color: #94a3b8;
}

QCheckBox {
    spacing: 8px;
    color: #cbd5e1;
}

QScrollBar:vertical {
    background: #090d14;
    width: 9px;
    border-radius: 4px;
}

QScrollBar::handle:vertical {
    background: #334155;
    border-radius: 4px;
    min-height: 24px;
}

QScrollBar::handle:vertical:hover {
    background: #4f6796;
}
"""
