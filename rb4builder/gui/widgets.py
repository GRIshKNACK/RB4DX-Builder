"""Reusable PySide6 widgets and background WorkerThread for RB4DX Builder GUI."""
from pathlib import Path
import getpass
import json
import os
import platform
import re
import sys
import threading
import time
from PySide6.QtCore import Qt, QThread, QTimer, Signal
from PySide6.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QLabel, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton,
    QSizePolicy, QVBoxLayout, QWidget,
)
from ..common import ROOT
from . import GUI_VERSION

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


def scrub_sensitive_paths(text: str, *, username: str | None = None, home_dir: str | None = None) -> str:
    """Scrub local Windows user profile paths and usernames so logs are safe to paste publicly."""
    result = str(text or '')
    if not result:
        return ''

    # 1. Scrub explicit home directory path first (both backslash and forward-slash forms)
    homes = []
    if home_dir:
        homes.append(str(home_dir))
    else:
        try:
            homes.append(str(Path.home()))
        except Exception:
            pass
    for home in homes:
        norm_bs = home.rstrip('\\/')
        norm_fs = norm_bs.replace('\\', '/')
        for variant in (norm_bs, norm_fs):
            if variant and len(variant) >= 4:
                result = re.sub(re.escape(variant), r'C:\\Users\\<user>', result, flags=re.IGNORECASE)

    # 2. Scrub any generic Windows Users path (e.g. C:\Users\alice\... or D:/Users/bob/...)
    result = re.sub(
        r'([A-Za-z]:\\Users\\)([^\\/\r\n\s"\']+)',
        r'\1<user>',
        result,
        flags=re.IGNORECASE,
    )
    result = re.sub(
        r'([A-Za-z]:/Users/)([^\\/\r\n\s"\']+)',
        r'\1<user>',
        result,
        flags=re.IGNORECASE,
    )

    # 3. Scrub active username occurrences
    names = set()
    if username:
        names.add(str(username).strip())
    else:
        for fn in (getpass.getuser, os.getlogin):
            try:
                val = fn()
                if val:
                    names.add(str(val).strip())
            except Exception:
                pass
        env_user = os.environ.get('USERNAME', '').strip()
        if env_user:
            names.add(env_user)

    for name in sorted(names, key=len, reverse=True):
        if len(name) >= 2:
            result = re.sub(r'(?<![A-Za-z0-9_])' + re.escape(name) + r'(?![A-Za-z0-9_])', '<user>', result, flags=re.IGNORECASE)

    return result


def load_latest_build_report_summary(root=None) -> dict | None:
    """Return a compact summary of the most recent report JSON in dist/, if any."""
    dist_dir = (Path(root) if root is not None else ROOT) / 'dist'
    if not dist_dir.is_dir():
        return None
    candidates = []
    for report_name in ('build-report.json', 'merge-report.json', 'repack-report.json'):
        try:
            for item in dist_dir.iterdir():
                if item.is_dir():
                    rf = item / report_name
                    if rf.is_file():
                        candidates.append((rf.stat().st_mtime, rf))
        except OSError:
            continue
    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    latest_file = candidates[0][1]
    try:
        data = json.loads(latest_file.read_text(encoding='utf-8'))
    except Exception as exc:
        return {'report_file': f'{latest_file.parent.name}/{latest_file.name}', 'parse_error': str(exc)}

    summary = {
        'report_file': f'{latest_file.parent.name}/{latest_file.name}',
        'id': data.get('id', ''),
        'mode': data.get('mode') or data.get('package', {}).get('mode', ''),
    }
    if 'profile' in data:
        summary['profile'] = data['profile']
    if 'title_id' in data:
        summary['title_id'] = data['title_id']
    pkg = data.get('package')
    if isinstance(pkg, dict):
        summary['output_pkg'] = pkg.get('output_name') or pkg.get('name', '')
        summary['output_sha256'] = pkg.get('sha256', '')
    elif data.get('output_pkg'):
        summary['output_pkg'] = data.get('output_pkg')
        summary['output_sha256'] = data.get('sha256', '')
    exe = data.get('executable')
    if isinstance(exe, dict) and exe.get('output_sha256'):
        summary['eboot_sha256'] = exe['output_sha256']
    warnings = data.get('warnings')
    if isinstance(warnings, list):
        summary['warnings_count'] = len(warnings)
    return {k: v for k, v in summary.items() if v not in ('', None)}


def build_diagnostics_text(
    log_text: str,
    *,
    app_version: str = GUI_VERSION,
    root=None,
    tail_lines: int = 100,
    username: str | None = None,
    home_dir: str | None = None,
) -> str:
    """Build a scrubbed troubleshooting bundle ready to paste into a GitHub issue."""
    frozen_mode = 'Frozen EXE (PyInstaller)' if getattr(sys, 'frozen', False) else 'Source Python'
    lines = [
        '### RB4DX PKGDX Diagnostics',
        f'- App Version: {app_version}',
        f'- Runtime Mode: {frozen_mode}',
        f'- OS: {platform.platform()}',
        f'- Python: {platform.python_version()}',
    ]
    report = load_latest_build_report_summary(root=root)
    lines.append('')
    lines.append('#### Latest Build Report')
    if report:
        for k, v in report.items():
            lines.append(f'- {k}: {v}')
    else:
        lines.append('- None found in dist/')

    raw_lines = str(log_text or '').splitlines()
    tailed = raw_lines[-max(1, int(tail_lines)):] if raw_lines else ['(log is empty)']
    lines.append('')
    lines.append(f'#### Log Tail (last {len(tailed)} line(s))')
    lines.append('```text')
    lines.extend(tailed)
    lines.append('```')
    return scrub_sensitive_paths('\n'.join(lines) + '\n', username=username, home_dir=home_dir)


_ERROR_LINE_RE = re.compile(
    r'^(?:[A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception)|\[Error\]|ERROR:|FATAL:|Process could not be completed:|Log:)',
    flags=re.IGNORECASE,
)


def summarize_error_for_dialog(error_text: str, *, max_lines: int = 4, max_chars: int = 360) -> tuple[str, str]:
    """Split a raw multi-line error/traceback into a bounded 2-4 line summary and full details."""
    raw = str(error_text or '').strip()
    if not raw:
        return ('An unexpected error occurred.', '')
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if len(lines) <= max_lines and len(raw) <= max_chars:
        return ('\n'.join(lines), '')

    selected = []
    # Headline (first non-empty line)
    if lines:
        selected.append(lines[0])

    # Highlight the most informative error/exception line(s) near the tail
    tail_highlights = []
    for ln in reversed(lines[1:]):
        if _ERROR_LINE_RE.match(ln) and ln not in selected and ln not in tail_highlights:
            tail_highlights.append(ln)
            if len(tail_highlights) >= 2:
                break
    tail_highlights.reverse()
    if not tail_highlights and len(lines) > 1:
        for ln in lines[-2:]:
            if ln not in selected:
                tail_highlights.append(ln)

    for ln in tail_highlights:
        if len(selected) < max(2, max_lines - 1):
            selected.append(ln)

    footer_note = 'Click "Show Details..." or inspect the Log Drawer for the full output.'
    if len(selected) < max_lines:
        selected.append(footer_note)

    def _clip(line: str, limit: int) -> str:
        return line if len(line) <= limit else (line[: max(20, limit - 1)].rstrip() + '…')

    per_line_cap = max(80, max_chars // max(1, len(selected)))
    bounded = [_clip(ln, per_line_cap) for ln in selected[:max_lines]]
    summary = '\n'.join(bounded)
    if len(summary) > max_chars:
        summary = summary[: max(40, max_chars - 1)].rstrip() + '…'
    return (summary, raw)


def show_error_dialog(
    parent,
    title: str,
    summary: str,
    details: str = '',
    *,
    icon=QMessageBox.Critical,
    exec_dialog: bool = True,
) -> QMessageBox:
    """Display a bounded error dialog with full logs tucked inside Show Details so OK stays on screen."""
    raw_summary = str(summary or '').strip()
    raw_details = str(details or '').strip()
    if raw_details:
        short_text, overflow = summarize_error_for_dialog(raw_summary)
        full_details = raw_details if not overflow else f'{overflow}\n\n{raw_details}'
    else:
        short_text, full_details = summarize_error_for_dialog(raw_summary)

    box = QMessageBox(parent)
    box.setIcon(icon)
    box.setWindowTitle(str(title or 'Error'))
    box.setText(short_text)
    box.setStandardButtons(QMessageBox.Ok)
    if full_details:
        box.setDetailedText(full_details)
    box.setMinimumWidth(440)
    if exec_dialog:
        box.exec()
    return box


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
    """Compact collapsible drawer (e.g. Advanced options), collapsed by default with optional active badge."""
    toggled = Signal(bool)

    def __init__(self, title='Advanced', expanded=False, *, collapsed=None, parent=None):
        super().__init__(parent)
        self._title = title
        self._expanded = (not bool(collapsed)) if collapsed is not None else bool(expanded)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(6)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(8)
        self.toggle_btn = QPushButton()
        self.toggle_btn.setObjectName('LinkToggle')
        self.toggle_btn.clicked.connect(self.toggle)
        header.addWidget(self.toggle_btn)

        self.badge_label = QLabel('')
        self.badge_label.setStyleSheet(
            'background-color: #1e293b; color: #fdba74; border: 1px solid #475569; '
            'border-radius: 9px; padding: 1px 8px; font-size: 11px; font-weight: 600;'
        )
        self.badge_label.setVisible(False)
        header.addWidget(self.badge_label)
        header.addStretch()
        outer.addLayout(header)

        self.body = QFrame()
        self.body.setObjectName('Card')
        self.body_layout = QVBoxLayout(self.body)
        self.body_layout.setContentsMargins(12, 10, 12, 10)
        self.body_layout.setSpacing(8)
        outer.addWidget(self.body)
        self.set_expanded(self._expanded)

    def set_badge(self, text: str = ''):
        cleaned = str(text or '').strip()
        self.badge_label.setText(cleaned)
        self.badge_label.setVisible(bool(cleaned))

    def is_expanded(self):
        return self._expanded

    def is_collapsed(self):
        return not self._expanded

    def set_expanded(self, expanded):
        self._expanded = bool(expanded)
        self.body.setVisible(self._expanded)
        arrow = '▾' if self._expanded else '▸'
        safe_title = str(self._title).replace('&', '&&')
        self.toggle_btn.setText(f'{arrow} {safe_title}')

    def toggle(self):
        self.set_expanded(not self._expanded)
        self.toggled.emit(self._expanded)


class CollapsibleLogDrawer(QWidget):
    """Persistent single-line status + live telemetry + progress bar with collapsed-by-default log drawer."""
    toggled = Signal(bool)
    cleared = Signal()

    def __init__(self, expanded=False, *, app_root=None, app_version=GUI_VERSION, parent=None):
        super().__init__(parent)
        self._expanded = bool(expanded)
        self._app_root = Path(app_root) if app_root is not None else ROOT
        self._app_version = app_version
        self._run_started_mono = None
        self._run_started_wall = 0.0
        self._work_root = None
        self._telemetry_timer = QTimer(self)
        self._telemetry_timer.setInterval(1000)
        self._telemetry_timer.timeout.connect(self._tick_telemetry)
        self._copy_reset_timer = QTimer(self)
        self._copy_reset_timer.setSingleShot(True)
        self._copy_reset_timer.setInterval(2000)
        self._copy_reset_timer.timeout.connect(lambda: self.copy_diag_btn.setText('Copy Diagnostics'))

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
        self.progress_bar.setFormat('Ready')
        bar.addWidget(self.progress_bar)

        self.copy_diag_btn = QPushButton('Copy Diagnostics')
        self.copy_diag_btn.setToolTip('Copy scrubbed version, latest build report summary, and recent log lines')
        self.copy_diag_btn.clicked.connect(self.copy_diagnostics_to_clipboard)
        bar.addWidget(self.copy_diag_btn)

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
        self.status_label.setStyleSheet('color: #cbd5e1; font-weight: 600;')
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

    def set_status(self, message: str):
        """Update footer status text and restore healthy neutral styling (clears prior red error state)."""
        self.status_label.setStyleSheet('color: #cbd5e1; font-weight: 600;')
        self.status_label.setText(str(message or ''))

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
        if self._run_started_mono is None:
            self.set_idle_state('Ready', 'Ready.')
        self.cleared.emit()

    def copy_diagnostics_to_clipboard(self):
        """Copy scrubbed diagnostics summary + recent log tail to clipboard with brief feedback."""
        payload = build_diagnostics_text(
            self.log_view.toPlainText(),
            app_version=self._app_version,
            root=self._app_root,
            tail_lines=100,
        )
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(payload)
        self.copy_diag_btn.setText('Copied!')
        self._copy_reset_timer.start()
        return payload

    def _set_progress_readiness_style(self, state: str):
        if self.progress_bar.property('readinessState') != state:
            self.progress_bar.setProperty('readinessState', state)
            self.progress_bar.style().unpolish(self.progress_bar)
            self.progress_bar.style().polish(self.progress_bar)

    def set_readiness_state(self, label: str, ready: bool):
        """Show context-aware idle readiness on the progress bar and clear stale Elapsed telemetry."""
        if self._run_started_mono is None:
            self._telemetry_timer.stop()
            self.telemetry_label.clear()
            self.telemetry_label.setVisible(False)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(100 if ready else 0)
        self.progress_bar.setFormat(str(label or 'Ready'))
        self._set_progress_readiness_style('ready' if ready else 'waiting')

    def set_progress(self, current, total, label=''):
        self._set_progress_readiness_style('')
        self.status_label.setStyleSheet('color: #cbd5e1; font-weight: 600;')
        if total and total > 0:
            pct = max(0, min(100, int(round(current * 100 / total))))
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(pct)
            if total == 1 or total >= 100:
                self.progress_bar.setFormat('%p%')
            else:
                self.progress_bar.setFormat(f'{current}/{total} ({pct}%)')
        else:
            self.progress_bar.setRange(0, 0)
            self.progress_bar.setFormat('Working...')
        if label:
            self.status_label.setText(label)

    def set_completed_state(self, label: str = 'Ready', status_text: str | None = None):
        """Display a clean human-readable completion label instead of 'X/X (100%)'."""
        self._set_progress_readiness_style('')
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(100)
        self.progress_bar.setFormat(str(label or 'Ready'))
        self.status_label.setStyleSheet('color: #cbd5e1; font-weight: 600;')
        if status_text:
            self.status_label.setText(status_text)

    def set_failed_state(self, label: str = 'Failed', status_text: str | None = None):
        """Display a clean failure label on the progress bar."""
        self._set_progress_readiness_style('')
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat(str(label or 'Failed'))
        if status_text:
            self.status_label.setStyleSheet('color: #fca5a5; font-weight: 600;')
            self.status_label.setText(status_text)

    def set_canceled_state(self, label: str = 'Canceled', status_text: str | None = None):
        """Display a clean canceled label on the progress bar."""
        self._set_progress_readiness_style('')
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat(str(label or 'Canceled'))
        self.status_label.setStyleSheet('color: #cbd5e1; font-weight: 600;')
        if status_text:
            self.status_label.setText(status_text)

    def set_idle_state(self, label: str = 'Ready', message: str = 'Ready.'):
        """Reset progress bar to idle/ready (value 0) and clear any stale Elapsed telemetry."""
        self._telemetry_timer.stop()
        self._run_started_mono = None
        self.telemetry_label.clear()
        self.telemetry_label.setVisible(False)
        self._set_progress_readiness_style('waiting')
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setFormat(str(label or 'Ready'))
        self.status_label.setStyleSheet('color: #cbd5e1; font-weight: 600;')
        self.status_label.setText(message)

    def set_idle(self, message='Ready.'):
        self.set_idle_state('Ready', message)
