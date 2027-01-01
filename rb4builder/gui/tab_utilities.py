"""Tab 4 — Standalone PKG Inspector & Verifier, Console Quick Check (PS4/PS5), Cleanup, & Updates."""
from pathlib import Path
import html
from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QFileDialog, QFrame, QGridLayout,
    QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMessageBox, QPlainTextEdit,
    QPushButton, QScrollArea, QSpinBox, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)
from ..common import ROOT
from . import GUI_VERSION
from .console_utils import (
    delete_workspace_items, fetch_ps5_static_log, scan_workspace_cleanup,
)
from .pkg_verifier import (
    compute_file_sha256_streaming, inspect_standalone_pkg,
    resolve_packager_exe, run_pkg_integrity_verify,
)
from .updater import APP_RELEASES_PAGE_URL, check_app_update
from .widgets import (
    CompatibilityBadge, DropZoneFrame, WorkerThread, format_byte_size, show_error_dialog,
)


class UtilitiesTab(QWidget):
    log_message = Signal(str)
    status_message = Signal(str)
    error_message = Signal(str)
    progress_changed = Signal(int, int, str)
    task_state_changed = Signal(str, str)
    readiness_changed = Signal()
    busy_changed = Signal(bool)

    def __init__(self, settings, *, app_root=None, update_fetcher=None, parent=None):
        super().__init__(parent)
        self.settings = settings
        self._app_root = Path(app_root) if app_root is not None else None
        self._update_fetcher = update_fetcher
        self.cleanup_entries = []
        self.inspected_pkg_path = None
        self.inspected_result = None
        self.computed_sha256 = ''
        self._ftp_worker = None
        self._app_update_worker = None
        self._inspect_worker = None
        self._hash_worker = None
        self._verify_worker = None
        self._copy_sha_timer = QTimer(self)
        self._copy_sha_timer.setSingleShot(True)
        self._copy_sha_timer.setInterval(2000)
        self._copy_sha_timer.timeout.connect(lambda: self.copy_sha_btn.setText('Copy SHA-256'))
        self._build_ui()
        self.refresh_workspace()
        self.refresh_packager_availability()

    def _build_ui(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setStyleSheet('QScrollArea { background: transparent; border: none; }')
        container = QWidget()
        container.setStyleSheet('background: transparent;')
        layout = QVBoxLayout(container)
        layout.setContentsMargins(16, 14, 16, 12)
        layout.setSpacing(12)

        # Card 1: Standalone PKG Inspector & Verifier
        self.inspector_drop = DropZoneFrame(accept_dirs=False, extensions={'.pkg'})
        self.inspector_drop.paths_dropped.connect(self._on_inspector_dropped)

        insp_head = QHBoxLayout()
        insp_head.setSpacing(8)
        self.inspector_title_label = QLabel('Standalone PKG Inspector & Verifier')
        self.inspector_title_label.setStyleSheet('font-weight: 700; color: #f8fafc;')
        self.inspector_file_label = QLabel('Drop any PS4 .pkg here or click Browse...')
        self.inspector_file_label.setStyleSheet('color: #94a3b8; font-size: 12px;')
        self.inspector_browse_btn = QPushButton('Browse...')
        self.inspector_browse_btn.clicked.connect(self._browse_inspector_pkg)
        self.inspector_clear_btn = QPushButton('×')
        self.inspector_clear_btn.setObjectName('ClearButton')
        self.inspector_clear_btn.setVisible(False)
        self.inspector_clear_btn.clicked.connect(self._clear_inspector_pkg)
        insp_head.addWidget(self.inspector_title_label)
        insp_head.addSpacing(6)
        insp_head.addWidget(self.inspector_file_label, 1)
        insp_head.addWidget(self.inspector_browse_btn)
        insp_head.addWidget(self.inspector_clear_btn)
        self.inspector_drop._layout.addLayout(insp_head)

        grid = QGridLayout()
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(5)

        def _mk_key(text):
            lbl = QLabel(text)
            lbl.setStyleSheet('color: #94a3b8; font-size: 12px; font-weight: 600;')
            return lbl

        def _mk_val(text='—'):
            lbl = QLabel(text)
            lbl.setStyleSheet('color: #eef2f7; font-size: 12px; font-weight: 600;')
            lbl.setTextInteractionFlags(Qt.TextSelectableByMouse)
            return lbl

        self.meta_title_id = _mk_val()
        self.meta_content_id = _mk_val()
        self.meta_app_ver = _mk_val()
        self.meta_pkg_type = _mk_val()
        self.meta_file_size = _mk_val()
        self.meta_rb4dx_badge = CompatibilityBadge('—')
        self.meta_npbind_badge = CompatibilityBadge('—')
        self.verify_status_badge = CompatibilityBadge('Not Verified')

        grid.addWidget(_mk_key('Title ID:'), 0, 0)
        grid.addWidget(self.meta_title_id, 0, 1)
        grid.addWidget(_mk_key('Content ID:'), 0, 2)
        grid.addWidget(self.meta_content_id, 0, 3)

        grid.addWidget(_mk_key('App Version:'), 1, 0)
        grid.addWidget(self.meta_app_ver, 1, 1)
        grid.addWidget(_mk_key('Package Type:'), 1, 2)
        grid.addWidget(self.meta_pkg_type, 1, 3)

        grid.addWidget(_mk_key('File Size:'), 2, 0)
        grid.addWidget(self.meta_file_size, 2, 1)
        grid.addWidget(_mk_key('RB4DX Status:'), 2, 2)
        grid.addWidget(self.meta_rb4dx_badge, 2, 3, alignment=Qt.AlignLeft)

        grid.addWidget(_mk_key('npbind.dat:'), 3, 0)
        grid.addWidget(self.meta_npbind_badge, 3, 1, alignment=Qt.AlignLeft)
        grid.addWidget(_mk_key('Integrity:'), 3, 2)
        grid.addWidget(self.verify_status_badge, 3, 3, alignment=Qt.AlignLeft)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 2)
        self.inspector_drop._layout.addLayout(grid)

        # Action row: Compute SHA-256 + Copy SHA-256 + Verify PKG Integrity
        insp_actions = QHBoxLayout()
        insp_actions.setSpacing(8)
        self.compute_sha_btn = QPushButton('Compute SHA-256')
        self.compute_sha_btn.setEnabled(False)
        self.compute_sha_btn.clicked.connect(self.start_sha256_hash)
        self.copy_sha_btn = QPushButton('Copy SHA-256')
        self.copy_sha_btn.setEnabled(False)
        self.copy_sha_btn.clicked.connect(self._copy_sha256)
        self.verify_pkg_btn = QPushButton('Verify PKG Integrity')
        self.verify_pkg_btn.setObjectName('PrimaryButton')
        self.verify_pkg_btn.setEnabled(False)
        self.verify_pkg_btn.clicked.connect(self.start_pkg_verify)
        self.sha_value_label = QLabel('')
        self.sha_value_label.setStyleSheet(
            'color: #fdba74; font-family: "Cascadia Code", "Consolas", monospace; font-size: 11px;'
        )
        self.sha_value_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        insp_actions.addWidget(self.compute_sha_btn)
        insp_actions.addWidget(self.copy_sha_btn)
        insp_actions.addWidget(self.verify_pkg_btn)
        insp_actions.addWidget(self.sha_value_label, 1)
        self.inspector_drop._layout.addLayout(insp_actions)

        self.inspector_byo_hint = QLabel('')
        self.inspector_byo_hint.setStyleSheet('color: #fcd34d; font-size: 11px;')
        self.inspector_byo_hint.setVisible(False)
        self.inspector_drop._layout.addWidget(self.inspector_byo_hint)
        layout.addWidget(self.inspector_drop)

        # Card 2: Console Quick Check (PS4 / PS5)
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
        self.ps5_output.setMaximumHeight(110)
        console_layout.addWidget(self.ps5_output)
        layout.addWidget(console_card)

        # Card 3: Workspace Cleanup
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
        self.ws_table.setMinimumHeight(115)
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

        # Card 4: On-Demand App Update Check (never queries network on startup)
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

        scroll.setWidget(container)
        outer.addWidget(scroll)

    def collect_settings(self):
        return {
            'ps5_ip': self.ip_edit.text().strip() or '192.168.6.217',
            'ps5_port': self.port_spin.value(),
        }

    # --- Standalone PKG Inspector & Verifier ---

    def _resolved_packager(self):
        return resolve_packager_exe(self.settings.get('last_packager'), root=self._app_root)

    def get_readiness_prompt(self) -> tuple[str, bool]:
        has_pkg = (
            self.inspected_pkg_path is not None
            and self.inspected_result is not None
            and not self.inspected_result.pkg_info.error
        )
        if has_pkg:
            return ('Ready to Verify', True)
        return ('Ready', False)

    def refresh_packager_availability(self, *, emit_readiness=True):
        has_pkg = self.inspected_pkg_path is not None and self.inspected_result is not None and not self.inspected_result.pkg_info.error
        busy = self._hash_worker is not None or self._verify_worker is not None or self._inspect_worker is not None
        packager = self._resolved_packager()
        self.compute_sha_btn.setEnabled(has_pkg and not busy)
        self.copy_sha_btn.setEnabled(bool(self.computed_sha256))
        if packager is None:
            self.verify_pkg_btn.setEnabled(False)
            self.verify_pkg_btn.setToolTip(
                'orbis-pub-cmd.exe is missing. Import Fake PKG Tools 3.87 via the First-Run BYO Setup Card.'
            )
            if has_pkg:
                self.inspector_byo_hint.setText(
                    'orbis-pub-cmd.exe not found — import Fake PKG Tools 3.87 via the First-Run BYO Setup Card '
                    'above to enable PKG integrity verification.'
                )
                self.inspector_byo_hint.setVisible(True)
            else:
                self.inspector_byo_hint.setVisible(False)
        else:
            self.verify_pkg_btn.setEnabled(has_pkg and not busy)
            self.verify_pkg_btn.setToolTip(f'Run {packager.name} img_verify on the loaded PKG.')
            self.inspector_byo_hint.setVisible(False)
        if emit_readiness:
            self.readiness_changed.emit()

    def _on_inspector_dropped(self, paths):
        if paths:
            self.load_pkg_for_inspection(paths[0])

    def _browse_inspector_pkg(self):
        start_dir = self.settings.get('last_game_dir', str((self._app_root or ROOT) / 'inputs'))
        path, _ = QFileDialog.getOpenFileName(
            self, 'Select PS4 PKG to Inspect & Verify', start_dir, 'PS4 Packages (*.pkg)'
        )
        if path:
            self.load_pkg_for_inspection(Path(path))

    def _clear_inspector_pkg(self):
        self.inspected_pkg_path = None
        self.inspected_result = None
        self.computed_sha256 = ''
        self.inspector_drop.set_filled(False)
        self.inspector_file_label.setText('Drop any PS4 .pkg here or click Browse...')
        self.inspector_file_label.setStyleSheet('color: #94a3b8; font-size: 12px;')
        self.inspector_clear_btn.setVisible(False)
        for lbl in (self.meta_title_id, self.meta_content_id, self.meta_app_ver, self.meta_pkg_type, self.meta_file_size):
            lbl.setText('—')
        self.meta_rb4dx_badge.set_state('idle', '—')
        self.meta_npbind_badge.set_state('idle', '—')
        self.verify_status_badge.set_state('idle', 'Not Verified')
        self.sha_value_label.setText('')
        self.refresh_packager_availability()

    def load_pkg_for_inspection(self, path, *, pkgtool_exe=None):
        """Inspect a PS4 PKG asynchronously (lightweight header/SFO/npbind check, no full extraction)."""
        if self._inspect_worker is not None:
            return
        pkg_path = Path(path)
        self.inspected_pkg_path = pkg_path
        self.inspected_result = None
        self.computed_sha256 = ''
        self.sha_value_label.setText('')
        self.inspector_drop.set_filled(True)
        self.inspector_file_label.setText(f'Inspecting {pkg_path.name}...')
        self.inspector_file_label.setStyleSheet('color: #f8fafc; font-weight: 600;')
        self.inspector_file_label.setToolTip(str(pkg_path))
        self.inspector_clear_btn.setVisible(True)
        self.verify_status_badge.set_state('idle', 'Not Verified')
        self.refresh_packager_availability()

        packager = self._resolved_packager()
        app_root = self._app_root

        def _task(log_cb=None, progress_cb=None, cancel_check=None):
            return inspect_standalone_pkg(
                pkg_path,
                packager_path=packager,
                pkgtool_exe=pkgtool_exe,
                root=app_root,
            )

        self._inspect_worker = WorkerThread(_task)
        self._inspect_worker.succeeded.connect(self._on_inspection_done)
        self._inspect_worker.failed.connect(self._on_inspection_failed)
        self._inspect_worker.finished.connect(self._clear_inspect_worker)
        self._inspect_worker.start()

    def _clear_inspect_worker(self):
        self._inspect_worker = None
        self.refresh_packager_availability()

    def _on_inspection_done(self, result):
        self.inspected_result = result
        info = result.pkg_info
        self.inspector_file_label.setText(info.path.name)
        if info.error:
            self.meta_title_id.setText('—')
            self.meta_content_id.setText(info.content_id or '—')
            self.meta_app_ver.setText('—')
            self.meta_pkg_type.setText('Invalid PKG')
            self.meta_file_size.setText(format_byte_size(info.size) if info.size else '—')
            self.meta_rb4dx_badge.set_state('block', 'Invalid PKG', info.error)
            self.meta_npbind_badge.set_state('idle', 'Not Present / N/A', info.error)
            self.error_message.emit(f'PKG inspection error ({info.path.name}): {info.error}')
        else:
            self.meta_title_id.setText(info.title_id or '—')
            self.meta_content_id.setText(info.content_id or '—')
            self.meta_app_ver.setText(info.effective_version or '—')
            self.meta_pkg_type.setText(result.package_type)
            self.meta_file_size.setText(format_byte_size(info.size))
            self.meta_rb4dx_badge.set_state(
                result.rb4dx_status.level, result.rb4dx_status.badge, result.rb4dx_status.detail
            )
            self.meta_npbind_badge.set_state(
                result.npbind_status.level, result.npbind_status.badge, result.npbind_status.detail
            )
            self.log_message.emit(
                f'Inspected {info.path.name}: {info.title_id} · {result.package_type} · '
                f'RB4DX={result.rb4dx_status.badge} · npbind={result.npbind_status.badge}'
            )
        self.refresh_packager_availability()

    def _on_inspection_failed(self, err):
        self.inspector_file_label.setText('Inspection failed')
        self.error_message.emit(f'PKG inspection failed: {err}')

    def start_sha256_hash(self):
        if self._hash_worker is not None or self.inspected_pkg_path is None:
            return
        pkg_path = self.inspected_pkg_path
        self.computed_sha256 = ''
        self.sha_value_label.setText('Computing SHA-256...')
        self.busy_changed.emit(True)

        def _task(log_cb=None, progress_cb=None, cancel_check=None):
            return compute_file_sha256_streaming(
                pkg_path, log_cb=log_cb, progress_cb=progress_cb, cancel_check=cancel_check,
            )

        self._hash_worker = WorkerThread(_task)
        self._hash_worker.log_line.connect(self.log_message.emit)
        self._hash_worker.progress.connect(self.progress_changed.emit)
        self._hash_worker.succeeded.connect(self._on_hash_done)
        self._hash_worker.failed.connect(self._on_hash_failed)
        self._hash_worker.finished.connect(self._clear_hash_worker)
        self.refresh_packager_availability()
        self._hash_worker.start()

    def _on_hash_done(self, digest):
        self.computed_sha256 = digest
        self.sha_value_label.setText(digest)
        self.status_message.emit('SHA-256 computed.')
        self.task_state_changed.emit('completed', 'Complete')
        self.refresh_packager_availability()

    def _on_hash_failed(self, err):
        self.sha_value_label.setText('')
        if 'cancel' in str(err).lower():
            self.status_message.emit('SHA-256 canceled.')
            self.task_state_changed.emit('canceled', 'Canceled')
            return
        self.error_message.emit(f'SHA-256 error: {err}')
        self.task_state_changed.emit('failed', 'Failed')

    def _clear_hash_worker(self):
        self._hash_worker = None
        self.busy_changed.emit(False)
        self.refresh_packager_availability(emit_readiness=False)

    def _copy_sha256(self):
        if not self.computed_sha256:
            return
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self.computed_sha256)
        self.copy_sha_btn.setText('Copied!')
        self._copy_sha_timer.start()

    def start_pkg_verify(self):
        if self._verify_worker is not None or self.inspected_pkg_path is None:
            return
        packager = self._resolved_packager()
        if packager is None:
            self.refresh_packager_availability()
            QMessageBox.warning(
                self,
                'orbis-pub-cmd.exe Required',
                'Import Fake PKG Tools 3.87 via the First-Run BYO Setup Card '
                '(inputs\\tools\\orbis-pub-cmd.exe) to verify PKG integrity.',
            )
            return

        pkg_path = self.inspected_pkg_path
        app_root = self._app_root
        self.verify_status_badge.set_state('idle', 'Verifying...')
        self.busy_changed.emit(True)

        def _task(log_cb=None, progress_cb=None, cancel_check=None):
            return run_pkg_integrity_verify(
                pkg_path,
                packager_path=packager,
                root=app_root,
                log_cb=log_cb,
                progress_cb=progress_cb,
                cancel_check=cancel_check,
            )

        self._verify_worker = WorkerThread(_task)
        self._verify_worker.log_line.connect(self.log_message.emit)
        self._verify_worker.progress.connect(self.progress_changed.emit)
        self._verify_worker.succeeded.connect(self._on_verify_done)
        self._verify_worker.failed.connect(self._on_verify_failed)
        self._verify_worker.finished.connect(self._clear_verify_worker)
        self.refresh_packager_availability()
        self._verify_worker.start()

    def _on_verify_done(self, result):
        if result.ok:
            self.verify_status_badge.set_state('ok', 'PASS · Integrity OK', result.summary)
            self.log_message.emit(f'PKG integrity verified: {self.inspected_pkg_path.name}')
            self.status_message.emit(f'Verified: {self.inspected_pkg_path.name}')
            self.task_state_changed.emit('completed', 'Verified')
        else:
            self.verify_status_badge.set_state('block', 'FAIL · Corrupt / Error', result.output)
            self.error_message.emit(f'PKG integrity check failed: {result.output}')
            self.task_state_changed.emit('failed', 'Failed')

    def _on_verify_failed(self, err):
        if 'cancel' in str(err).lower():
            self.verify_status_badge.set_state('idle', 'Canceled')
            self.status_message.emit('PKG verify canceled.')
            self.task_state_changed.emit('canceled', 'Canceled')
            return
        self.verify_status_badge.set_state('block', 'FAIL · Verify Error', str(err))
        self.error_message.emit(f'PKG verify error: {err}')
        self.task_state_changed.emit('failed', 'Failed')

    def _clear_verify_worker(self):
        self._verify_worker = None
        self.busy_changed.emit(False)
        self.refresh_packager_availability(emit_readiness=False)

    # --- App Update Checker ---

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

    # --- Console Quick Check (PS4 / PS5) ---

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

    # --- Workspace Cleanup ---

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
            show_error_dialog(self, 'Cleanup Error', str(exc))
