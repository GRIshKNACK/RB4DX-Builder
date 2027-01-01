"""Reusable PySide6 widgets and background WorkerThread for RB4DX Builder GUI."""
from pathlib import Path
import threading
import time
from PySide6.QtCore import Qt, QThread, QTimer, Signal
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QPlainTextEdit, QProgressBar, QPushButton,
    QSizePolicy, QVBoxLayout, QWidget,
)
from ..common import ROOT

MIB = 1024 ** 2
GIB = 1024 ** 3


def format_elapsed(seconds: float) -> str:
    """Format non-negative elapsed seconds as mm:ss."""
    total = max(0, int(seconds))
    mins, secs = divmod(total, 60)
    return f'{mins:02d}:{secs:02d}'


def format_byte_size(num_bytes: int) -> str:
    """Format byte size cleanly in GiB (>= 1 GiB) or MiB (< 1 GiB)."""
    val = max(0, int(num_bytes))
    if val >= GIB:
        return f'{val / GIB:.2f} GiB'
    return f'{val / MIB:.1f} MiB'


def format_telemetry_text(elapsed_seconds: float, output_pkg_bytes: int | None = None) -> str:
    """Format compact live telemetry label: 'Elapsed 01:42' or 'Elapsed 01:42 · Output 4.82 GiB'."""
    base = f'Elapsed {format_elapsed(elapsed_seconds)}'
    if output_pkg_bytes is not None and output_pkg_bytes > 0:
        return f'{base} · Output {format_byte_size(output_pkg_bytes)}'
    return base


def find_active_output_pkg_size(work_root=None, *, since_timestamp: float = 0.0) -> int | None:
    """Fast bounded poll for an actively written .pkg under .work/<run>/{out,packaging,pkg-tmp,output}."""
    base = Path(work_root) if work_root is not None else (ROOT / '.work')
    if not base.is_dir():
        return None
    cutoff = max(0.0, float(since_timestamp) - 1.0)
    best_mtime = -1.0
    best_size = None

    def _scan_dir(directory: Path):
        nonlocal best_mtime, best_size
        try:
            entries = list(directory.iterdir())
        except OSError:
            return
        for item in entries:
            if item.suffix.lower() != '.pkg':
                continue
            try:
                st = item.stat()
            except OSError:
                continue
            if st.st_size > 0 and st.st_mtime >= cutoff:
                if st.st_mtime > best_mtime or (st.st_mtime == best_mtime and (best_size is None or st.st_size > best_size)):
                    best_mtime = st.st_mtime
                    best_size = st.st_size

    _scan_dir(base)
    try:
        children = list(base.iterdir())
    except OSError:
        children = []
    for run_dir in children:
        if not run_dir.is_dir():
            continue
        _scan_dir(run_dir)
        for sub_name in ('out', 'packaging', 'pkg-tmp', 'output'):
            sub = run_dir / sub_name
            if sub.is_dir():
                _scan_dir(sub)
    return best_size


class WorkerThread(QThread):
    """Generic background worker with live log, step progress, and cooperative cancel."""
    log_line = Signal(str)
    progress = Signal(int, int, str)
    succeeded = Signal(object)
    failed = Signal(str)

    def __init__(self, fn, *args, **kwargs):
        super().__init__()
        self._fn = fn
        self._args = args
        self._kwargs = kwargs
        self._cancel = threading.Event()

    def request_cancel(self):
        self._cancel.set()

    def is_cancelled(self):
        return self._cancel.is_set()

    def run(self):
        try:
            result = self._fn(
                *self._args,
                log_cb=self.log_line.emit,
                progress_cb=self.progress.emit,
                cancel_check=self.is_cancelled,
                **self._kwargs,
            )
            self.succeeded.emit(result)
        except Exception as exc:
            self.failed.emit(str(exc))


class CompatibilityBadge(QLabel):
    """Compact color-coded status pill (ok / warn / block / idle)."""

    STYLES = {
        'ok': 'background-color: #064e3b; color: #6ee7b7; border: 1px solid #10b981; border-radius: 11px; padding: 3px 11px; font-weight: 700; font-size: 12px;',
        'warn': 'background-color: #451a03; color: #fcd34d; border: 1px solid #f59e0b; border-radius: 11px; padding: 3px 11px; font-weight: 700; font-size: 12px;',
        'block': 'background-color: #450a0a; color: #fca5a5; border: 1px solid #ef4444; border-radius: 11px; padding: 3px 11px; font-weight: 700; font-size: 12px;',
        'idle': 'background-color: #1e293b; color: #94a3b8; border: 1px solid #334155; border-radius: 11px; padding: 3px 11px; font-weight: 600; font-size: 12px;',
    }

    def __init__(self, text='Ready', parent=None):
        super().__init__(text, parent)
        self.set_state('idle', text)

    def set_state(self, level, text, tooltip=''):
        self.setStyleSheet(self.STYLES.get(level, self.STYLES['idle']))
        self.setText(text)
        self.setToolTip(tooltip)


class DropZoneFrame(QFrame):
    """Drag-and-drop file/folder target with clean filled/hover states."""
    paths_dropped = Signal(list)

    def __init__(self, accept_dirs=False, extensions=None, parent=None):
        super().__init__(parent)
        self.setObjectName('DropZone')
        self.setAcceptDrops(True)
        self._accept_dirs = accept_dirs
        self._extensions = {e.lower() for e in (extensions or [])}
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(12, 10, 12, 10)
        self._layout.setSpacing(6)

    def set_filled(self, filled):
        self.setProperty('filled', bool(filled))
        self.style().unpolish(self)
        self.style().polish(self)

    def _filter_urls(self, urls):
        accepted = []
        for url in urls:
            if not url.isLocalFile():
                continue
            p = Path(url.toLocalFile())
            if p.is_dir() and self._accept_dirs:
                accepted.append(p)
            elif p.is_file() and (not self._extensions or p.suffix.lower() in self._extensions):
                accepted.append(p)
        return accepted

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls() and self._filter_urls(event.mimeData().urls()):
            self.setProperty('dragActive', True)
            self.style().unpolish(self)
            self.style().polish(self)
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragLeaveEvent(self, event):
        self.setProperty('dragActive', False)
        self.style().unpolish(self)
        self.style().polish(self)
        super().dragLeaveEvent(event)

    def dropEvent(self, event):
        self.setProperty('dragActive', False)
        self.style().unpolish(self)
        self.style().polish(self)
        paths = self._filter_urls(event.mimeData().urls())
        if paths:
            self.paths_dropped.emit(paths)
            event.acceptProposedAction()
        else:
            event.ignore()


class CollapsibleSection(QWidget):
    """Compact collapsible drawer (e.g. Advanced options), closed by default."""
    toggled = Signal(bool)

    def __init__(self, title='Advanced', expanded=False, parent=None):
        super().__init__(parent)
        self._title = title
        self._expanded = bool(expanded)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(6)

        self.toggle_btn = QPushButton()
        self.toggle_btn.setObjectName('LinkToggle')
        self.toggle_btn.clicked.connect(self.toggle)
        outer.addWidget(self.toggle_btn)

        self.body = QFrame()
        self.body.setObjectName('Card')
        self.body_layout = QVBoxLayout(self.body)
        self.body_layout.setContentsMargins(12, 10, 12, 10)
        self.body_layout.setSpacing(8)
        outer.addWidget(self.body)
        self.set_expanded(self._expanded)

    def is_expanded(self):
        return self._expanded

    def set_expanded(self, expanded):
        self._expanded = bool(expanded)
        self.body.setVisible(self._expanded)
        arrow = '▾' if self._expanded else '▸'
        self.toggle_btn.setText(f'{arrow} {self._title}')

    def toggle(self):
        self.set_expanded(not self._expanded)
        self.toggled.emit(self._expanded)


class CollapsibleLogDrawer(QWidget):
    """Persistent single-line status + live telemetry + progress bar with collapsed-by-default log drawer."""
    toggled = Signal(bool)

    def __init__(self, expanded=False, parent=None):
        super().__init__(parent)
        self._expanded = bool(expanded)
        self._run_started_mono = None
        self._run_started_wall = 0.0
        self._work_root = None
        self._telemetry_timer = QTimer(self)
        self._telemetry_timer.setInterval(1000)
        self._telemetry_timer.timeout.connect(self._tick_telemetry)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 4, 0, 0)
        root.setSpacing(6)

        bar = QHBoxLayout()
        bar.setSpacing(10)
        self.toggle_btn = QPushButton()
        self.toggle_btn.setFixedWidth(104)
        self.toggle_btn.clicked.connect(self.toggle)
        bar.addWidget(self.toggle_btn)

        self.status_label = QLabel('Ready.')
        self.status_label.setStyleSheet('color: #cbd5e1; font-weight: 600;')
        self.status_label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        bar.addWidget(self.status_label)

        self.telemetry_label = QLabel('')
        self.telemetry_label.setStyleSheet(
            'color: #fdba74; font-family: "Cascadia Code", "Consolas", monospace; '
            'font-size: 11px; font-weight: 600;'
        )
        self.telemetry_label.setVisible(False)
        bar.addWidget(self.telemetry_label)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFixedWidth(210)
        self.progress_bar.setFormat('Idle')
        bar.addWidget(self.progress_bar)

        self.clear_btn = QPushButton('Clear')
        self.clear_btn.clicked.connect(self.clear)
        bar.addWidget(self.clear_btn)
        root.addLayout(bar)

        self.log_view = QPlainTextEdit()
        self.log_view.setObjectName('LogOutput')
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(4000)
        self.log_view.setMinimumHeight(130)
        self.log_view.setMaximumHeight(200)
        root.addWidget(self.log_view)
        self.set_expanded(self._expanded)

    def start_activity(self, work_root=None):
        """Start the 1-second elapsed timer and live output PKG size telemetry."""
        self._work_root = Path(work_root) if work_root is not None else (ROOT / '.work')
        self._run_started_mono = time.monotonic()
        self._run_started_wall = time.time()
        self.telemetry_label.setText(format_telemetry_text(0.0, None))
        self.telemetry_label.setVisible(True)
        self._telemetry_timer.start()

    def _tick_telemetry(self):
        if self._run_started_mono is None:
            return
        elapsed = time.monotonic() - self._run_started_mono
        pkg_size = find_active_output_pkg_size(self._work_root, since_timestamp=self._run_started_wall)
        self.telemetry_label.setText(format_telemetry_text(elapsed, pkg_size))

    def stop_activity(self):
        """Stop the telemetry timer while preserving the final elapsed duration."""
        self._telemetry_timer.stop()
        if self._run_started_mono is not None:
            elapsed = time.monotonic() - self._run_started_mono
            pkg_size = find_active_output_pkg_size(self._work_root, since_timestamp=self._run_started_wall)
            self.telemetry_label.setText(format_telemetry_text(elapsed, pkg_size))
            self.telemetry_label.setVisible(True)
        self._run_started_mono = None

    def is_expanded(self):
        return self._expanded

    def set_expanded(self, expanded):
        self._expanded = bool(expanded)
        self.log_view.setVisible(self._expanded)
        self.clear_btn.setVisible(self._expanded)
        self.toggle_btn.setText('Hide Log' if self._expanded else 'Show Log')

    def toggle(self):
        self.set_expanded(not self._expanded)
        self.toggled.emit(self._expanded)

    def append_log(self, line):
        self.log_view.appendPlainText(line)

    def append_warning(self, line):
        self.log_view.appendPlainText(line)
        self.status_label.setStyleSheet('color: #fcd34d; font-weight: 600;')
        self.status_label.setText(line if len(line) <= 110 else line[:107] + '...')

    def append_error(self, line):
        self.log_view.appendPlainText(line)
        self.status_label.setStyleSheet('color: #fca5a5; font-weight: 600;')
        self.status_label.setText('Error — see log.')
        if not self._expanded:
            self.set_expanded(True)

    def clear(self):
        self.log_view.clear()

    def set_progress(self, current, total, label=''):
        if total and total > 0:
            pct = max(0, min(100, int(round(current * 100 / total))))
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(pct)
            self.progress_bar.setFormat(f'{current}/{total} ({pct}%)')
        else:
            self.progress_bar.setRange(0, 0)
        if label:
            self.status_label.setText(label)

    def set_idle(self, message='Ready.'):
        self._telemetry_timer.stop()
        self._run_started_mono = None
        self.telemetry_label.clear()
        self.telemetry_label.setVisible(False)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat('Idle')
        self.status_label.setText(message)
