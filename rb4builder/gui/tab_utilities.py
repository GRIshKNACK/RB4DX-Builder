"""Tab 4 — Console Quick Check (PS4 / PS5 FTP), App Updates, & Workspace Cleanup Utilities."""
import html
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QFrame, QHBoxLayout, QHeaderView, QLabel, QLineEdit,
    QMessageBox, QPlainTextEdit, QPushButton, QSpinBox, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget,
)
from . import GUI_VERSION
from .console_utils import (
    delete_workspace_items, fetch_ps5_static_log, scan_workspace_cleanup,
)
from .updater import APP_RELEASES_PAGE_URL, check_app_update
from .widgets import CompatibilityBadge, WorkerThread


class UtilitiesTab(QWidget):
    log_message = Signal(str)
    error_message = Signal(str)

    def __init__(self, settings, *, update_fetcher=None, parent=None):
        super().__init__(parent)
        self.settings = settings
        self._update_fetcher = update_fetcher
        self.cleanup_entries = []
        self._ftp_worker = None
        self._app_update_worker = None
        self._build_ui()
        self.refresh_workspace()

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 12)
        layout.setSpacing(12)

        # Card 1: Console Quick Check (PS4 / PS5)
        console_card = QFrame()
        console_card.setObjectName('Card')
        console_layout = QVBoxLayout(console_card)
        console_layout.setContentsMargins(12, 10, 12, 10)
        console_layout.setSpacing(8)

        conn_row = QHBoxLayout()
        conn_row.setSpacing(8)
        self.console_title_label = QLabel('Console Quick Check (PS4 / PS5)')
        self.console_title_label.setStyleSheet('font-weight: 700; color: #e2e8f0;')
        conn_row.addWidget(self.console_title_label)
        conn_row.addSpacing(8)
        self.ip_edit = QLineEdit(self.settings.get('ps5_ip', '192.168.6.217'))
        self.ip_edit.setFixedWidth(145)
        self.ip_edit.setPlaceholderText('Console IP (PS4 / PS5)')
        conn_row.addWidget(self.ip_edit)
        self.port_spin = QSpinBox()
        self.port_spin.setRange(1, 65535)
        self.port_spin.setValue(int(self.settings.get('ps5_port', 2121)))
        self.port_spin.setFixedWidth(78)
        conn_row.addWidget(self.port_spin)

        self.fetch_btn = QPushButton('Fetch static.log')
        self.fetch_btn.setObjectName('PrimaryButton')
        self.fetch_btn.clicked.connect(self._fetch_log)
        conn_row.addWidget(self.fetch_btn)

        self.ps5_badge = CompatibilityBadge('Not Checked')
        conn_row.addWidget(self.ps5_badge)
        conn_row.addStretch()
        console_layout.addLayout(conn_row)

        self.ps5_output = QPlainTextEdit()
        self.ps5_output.setObjectName('LogOutput')
        self.ps5_output.setReadOnly(True)
        self.ps5_output.setPlaceholderText(
            'Fetch /data/RB4DX/static.log via FTP from PS4 (GoldHEN / nexHEN) or PS5 '
            'to confirm PIE/GOT hooks and ASLR base.'
        )
        self.ps5_output.setMaximumHeight(130)
        console_layout.addWidget(self.ps5_output)
        layout.addWidget(console_card)

        # Card 2: Workspace Cleanup
        ws_card = QFrame()
        ws_card.setObjectName('Card')
        ws_layout = QVBoxLayout(ws_card)
        ws_layout.setContentsMargins(12, 10, 12, 10)
        ws_layout.setSpacing(8)

        ws_head = QHBoxLayout()
        title2 = QLabel('Workspace Cleanup')
        title2.setStyleSheet('font-weight: 700; color: #e2e8f0;')
        note = QLabel('inputs\\ is always protected.')
        note.setStyleSheet('color: #94a3b8; font-size: 12px;')
        ws_head.addWidget(title2)
        ws_head.addSpacing(8)
        ws_head.addWidget(note, 1)
        ws_layout.addLayout(ws_head)

        self.ws_table = QTableWidget(0, 4)
        self.ws_table.setHorizontalHeaderLabels(['Select', 'Folder', 'Item', 'Size'])
        self.ws_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.ws_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.ws_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeToContents)
        self.ws_table.verticalHeader().setVisible(False)
        self.ws_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.ws_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        ws_layout.addWidget(self.ws_table, 1)

        ws_actions = QHBoxLayout()
        self.ws_total_label = QLabel('Total: 0.00 GiB')
        self.ws_total_label.setStyleSheet('color: #94a3b8; font-weight: 600;')
        refresh_btn = QPushButton('Refresh')
        refresh_btn.clicked.connect(self.refresh_workspace)
        delete_btn = QPushButton('Delete Selected')
        delete_btn.setObjectName('DangerButton')
        delete_btn.clicked.connect(self._delete_selected)
        ws_actions.addWidget(self.ws_total_label, 1)
        ws_actions.addWidget(refresh_btn)
        ws_actions.addWidget(delete_btn)
        ws_layout.addLayout(ws_actions)
        layout.addWidget(ws_card, 1)

        # Card 3: On-Demand App Update Check (never queries network on startup)
        upd_card = QFrame()
        upd_card.setObjectName('Card')
        upd_row = QHBoxLayout(upd_card)
        upd_row.setContentsMargins(12, 8, 12, 8)
        upd_row.setSpacing(10)

        ver_label = QLabel(f'RB4DX PKGDX  v{GUI_VERSION}')
        ver_label.setStyleSheet('font-weight: 700; color: #e2e8f0;')
        upd_row.addWidget(ver_label)

        self.check_app_update_btn = QPushButton('Check for Updates')
        self.check_app_update_btn.clicked.connect(self.check_for_app_updates)
        upd_row.addWidget(self.check_app_update_btn)

        self.app_update_label = QLabel('Click to check GitHub Releases (on-demand only).')
        self.app_update_label.setStyleSheet('color: #94a3b8; font-size: 12px;')
        self.app_update_label.setOpenExternalLinks(True)
        self.app_update_label.setTextInteractionFlags(Qt.TextBrowserInteraction)
        upd_row.addWidget(self.app_update_label, 1)
        layout.addWidget(upd_card)

    def collect_settings(self):
        return {
            'ps5_ip': self.ip_edit.text().strip() or '192.168.6.217',
            'ps5_port': self.port_spin.value(),
        }

    def check_for_app_updates(self):
        if self._app_update_worker is not None:
            return
        self.check_app_update_btn.setEnabled(False)
        self.app_update_label.setStyleSheet('color: #94a3b8; font-size: 12px;')
        self.app_update_label.setText('Checking GitHub Releases...')

        fetcher = self._update_fetcher

        def _task(log_cb=None, progress_cb=None, cancel_check=None):
            return check_app_update(GUI_VERSION, fetcher=fetcher)

        self._app_update_worker = WorkerThread(_task)
        self._app_update_worker.succeeded.connect(self._on_app_update_result)
        self._app_update_worker.failed.connect(self._on_app_update_error)
        self._app_update_worker.finished.connect(self._clear_app_update_worker)
        self._app_update_worker.start()

    def _clear_app_update_worker(self):
        self._app_update_worker = None
        self.check_app_update_btn.setEnabled(True)

    def _on_app_update_result(self, status):
        if status.error:
            self.app_update_label.setStyleSheet('color: #fcd34d; font-size: 12px;')
            self.app_update_label.setText(status.error)
            self.log_message.emit(f'App update check: {status.error}')
            return
        if status.update_available:
            safe_url = html.escape(status.release_url or APP_RELEASES_PAGE_URL, quote=True)
            safe_ver = html.escape(f'v{status.latest_version}')
            self.app_update_label.setStyleSheet('color: #fdba74; font-size: 12px; font-weight: 600;')
            self.app_update_label.setText(
                f'Update available: {safe_ver} — '
                f'<a href="{safe_url}" style="color: #93c5fd;">Open Release Page ↗</a>'
            )
            self.log_message.emit(f'App update available: v{status.latest_version} ({status.release_url})')
        else:
            self.app_update_label.setStyleSheet('color: #6ee7b7; font-size: 12px; font-weight: 600;')
            self.app_update_label.setText(f'Up to date (v{status.current_version}).')
            self.log_message.emit(f'RB4DX PKGDX is up to date (v{status.current_version}).')

    def _on_app_update_error(self, err):
        self.app_update_label.setStyleSheet('color: #fcd34d; font-size: 12px;')
        self.app_update_label.setText(f'Update check failed: {err}')
        self.log_message.emit(f'App update check failed: {err}')

    def _fetch_log(self):
        if self._ftp_worker is not None:
            return
        ip = self.ip_edit.text().strip()
        port = self.port_spin.value()
        self.fetch_btn.setEnabled(False)
        self.ps5_badge.set_state('idle', 'Connecting...')

        def _task(log_cb=None, progress_cb=None, cancel_check=None):
            return fetch_ps5_static_log(ip, port=port)

        self._ftp_worker = WorkerThread(_task)
        self._ftp_worker.succeeded.connect(self._on_ftp_done)
        self._ftp_worker.failed.connect(self._on_ftp_failed)
        self._ftp_worker.finished.connect(self._clear_ftp_worker)
        self._ftp_worker.start()

    def _clear_ftp_worker(self):
        self._ftp_worker = None
        self.fetch_btn.setEnabled(True)

    def _on_ftp_done(self, res):
        if not res.connected:
            self.ps5_badge.set_state('block', 'Unreachable', res.error)
            self.ps5_output.setPlainText(res.error)
            self.error_message.emit(res.error)
            return
        if not res.log_exists:
            self.ps5_badge.set_state('warn', 'No static.log', res.error)
            listing = ', '.join(res.directory_entries) if res.directory_entries else '(empty)'
            self.ps5_output.setPlainText(f'{res.error}\n/data/RB4DX: {listing}')
            return

        badge = f'19 Hooks · base={res.detected_base or "?"}' if res.hooks_active else 'Log Found'
        self.ps5_badge.set_state('ok' if res.hooks_active else 'warn', badge)
        self.ps5_output.setPlainText(res.log_text)
        self.log_message.emit(f'Console check OK: {badge}')

    def _on_ftp_failed(self, err):
        self.ps5_badge.set_state('block', 'FTP Error', err)
        self.ps5_output.setPlainText(err)
        self.error_message.emit(f'Console FTP error: {err}')

    def refresh_workspace(self):
        self.cleanup_entries = scan_workspace_cleanup()
        self.ws_table.setRowCount(len(self.cleanup_entries))
        total = 0
        for row, entry in enumerate(self.cleanup_entries):
            total += entry.size_bytes
            chk = QTableWidgetItem()
            chk.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            chk.setCheckState(Qt.Unchecked)
            self.ws_table.setItem(row, 0, chk)
            self.ws_table.setItem(row, 1, QTableWidgetItem(entry.category))
            self.ws_table.setItem(row, 2, QTableWidgetItem(entry.name))
            size_gb = entry.size_bytes / (1024 ** 3)
            size_txt = f'{size_gb:.2f} GiB' if size_gb >= 0.05 else f'{entry.size_bytes / (1024**2):.1f} MiB'
            self.ws_table.setItem(row, 3, QTableWidgetItem(size_txt))
        self.ws_total_label.setText(f'Total cleanable: {total / (1024**3):.2f} GiB')

    def _delete_selected(self):
        selected = []
        dist_selected = []
        for row, entry in enumerate(self.cleanup_entries):
            item = self.ws_table.item(row, 0)
            if item and item.checkState() == Qt.Checked:
                selected.append(entry)
                if entry.protected_warning:
                    dist_selected.append(entry.name)
        if not selected:
            return

        total_gib = sum(e.size_bytes for e in selected) / (1024 ** 3)
        msg = f'Permanently delete {len(selected)} item(s) ({total_gib:.2f} GiB)?\n\n'
        msg += '\n'.join(f'• {e.category}\\{e.name}' for e in selected[:12])
        if dist_selected:
            msg += '\n\nWARNING: Includes published dist\\ folder(s): ' + ', '.join(dist_selected)
        reply = QMessageBox.warning(
            self, 'Confirm Cleanup', msg, QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        )
        if reply != QMessageBox.Yes:
            return
        try:
            deleted, freed = delete_workspace_items([e.path for e in selected])
            self.log_message.emit(f'Deleted {len(deleted)} item(s), freed {freed / (1024**3):.2f} GiB.')
            self.refresh_workspace()
        except Exception as exc:
            self.error_message.emit(f'Cleanup error: {exc}')
            QMessageBox.critical(self, 'Cleanup Error', str(exc))
