"""Clean, modern dark stylesheet for the RB4DX & Universal PS4/PS5 PKG Builder GUI."""

DARK_STYLESHEET = """
QMainWindow, QWidget {
    background-color: #0e131a;
    color: #e6edf3;
    font-family: "Segoe UI", "Inter", sans-serif;
    font-size: 13px;
}

QTabWidget::pane {
    border: 1px solid #222d3d;
    border-radius: 10px;
    background-color: #131a23;
    top: -1px;
}

QTabBar::tab {
    background-color: transparent;
    color: #8b9bb0;
    border: none;
    border-bottom: 2px solid transparent;
    padding: 9px 18px;
    margin-right: 4px;
    font-weight: 600;
}

QTabBar::tab:selected {
    color: #f8fafc;
    border-bottom: 2px solid #38bdf8;
}

QTabBar::tab:hover:!selected {
    color: #cbd5e1;
}

QFrame#Card {
    border: 1px solid #222d3d;
    border-radius: 10px;
    background-color: #161f2b;
}

QFrame#DropZone {
    border: 1.5px dashed #334155;
    border-radius: 10px;
    background-color: #111822;
}

QFrame#DropZone[filled="true"] {
    border: 1.5px solid #2d435c;
    background-color: #141e2b;
}

QFrame#DropZone[dragActive="true"] {
    border: 1.5px dashed #38bdf8;
    background-color: #13263a;
}

QPushButton {
    background-color: #1d2837;
    color: #e6edf3;
    border: 1px solid #2f3e52;
    border-radius: 6px;
    padding: 6px 12px;
    font-weight: 600;
}

QPushButton:hover {
    background-color: #263549;
    border-color: #475569;
}

QPushButton:pressed {
    background-color: #182230;
}

QPushButton:disabled {
    background-color: #141b24;
    color: #526074;
    border-color: #1e2836;
}

QPushButton#PrimaryButton {
    background-color: #0284c7;
    border: 1px solid #38bdf8;
    color: #ffffff;
    padding: 7px 20px;
}

QPushButton#PrimaryButton:hover {
    background-color: #0369a1;
}

QPushButton#PrimaryButton:disabled {
    background-color: #163244;
    border-color: #1d4157;
    color: #6b8799;
}

QPushButton#DangerButton {
    background-color: #7f1d1d;
    border: 1px solid #ef4444;
    color: #fee2e2;
}

QPushButton#DangerButton:hover {
    background-color: #991b1b;
}

QPushButton#ClearButton {
    background-color: transparent;
    color: #94a3b8;
    border: 1px solid #2f3e52;
    border-radius: 6px;
    padding: 4px 8px;
    font-weight: 700;
    min-width: 28px;
    max-width: 28px;
}

QPushButton#ClearButton:hover {
    background-color: #3f1d24;
    border-color: #ef4444;
    color: #fca5a5;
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
    color: #e2e8f0;
}

QLineEdit, QComboBox, QSpinBox {
    background-color: #0c1219;
    color: #e6edf3;
    border: 1px solid #2f3e52;
    border-radius: 6px;
    padding: 6px 10px;
}

QLineEdit:focus, QComboBox:focus, QSpinBox:focus {
    border-color: #38bdf8;
}

QComboBox::drop-down {
    border: none;
    width: 22px;
}

QTableWidget {
    background-color: #0c1219;
    alternate-background-color: #111822;
    border: 1px solid #222d3d;
    border-radius: 8px;
    gridline-color: #1b2533;
    selection-background-color: #1e3a5f;
    selection-color: #f8fafc;
}

QHeaderView::section {
    background-color: #161f2b;
    color: #94a3b8;
    border: none;
    border-bottom: 1px solid #222d3d;
    border-right: 1px solid #1b2533;
    padding: 6px 8px;
    font-weight: 600;
}

QPlainTextEdit#LogOutput {
    background-color: #090d12;
    color: #cbd5e1;
    border: 1px solid #222d3d;
    border-radius: 6px;
    font-family: "Cascadia Code", "Consolas", monospace;
    font-size: 12px;
}

QProgressBar {
    background-color: #0c1219;
    border: 1px solid #222d3d;
    border-radius: 6px;
    text-align: center;
    color: #e6edf3;
    height: 16px;
    font-size: 11px;
    font-weight: 600;
}

QProgressBar::chunk {
    background-color: #0284c7;
    border-radius: 5px;
}

QCheckBox {
    spacing: 8px;
    color: #cbd5e1;
}

QScrollBar:vertical {
    background: #0c1219;
    width: 9px;
    border-radius: 4px;
}

QScrollBar::handle:vertical {
    background: #334155;
    border-radius: 4px;
    min-height: 24px;
}
"""
