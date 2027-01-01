"""Tab 4 — LAN PKG Sender (FTP uploader to /data/pkg/ & Range-capable HTTP / Remote Package Installer)."""
from pathlib import Path
import threading
from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QFileDialog, QFrame, QGridLayout, QHBoxLayout, QLabel,
    QLineEdit, QMessageBox, QPushButton, QScrollArea, QSpinBox, QVBoxLayout, QWidget,
)
from ..common import ROOT
from .inspector import format_pkg_summary, inspect_pkg_file
from .lan_sender import (
    DEFAULT_FTP_DIR, DEFAULT_FTP_PORT, DEFAULT_HTTP_PORT, DEFAULT_RPI_PORT,
    PS5_ETAHEN_FTP_PORT, SingleFilePkgServer, TransferCancelledError,
    detect_local_lan_ip, discover_consoles_on_lan, find_latest_dist_pkg,
    format_discovered_console, format_eta, is_cgnat_or_non_lan_ip,
    push_to_remote_package_installer, test_ftp_connection, upload_pkg_via_ftp,
)
from .widgets import (
    CompatibilityBadge, DropZoneFrame, WorkerThread, format_byte_size,
)


class LanSenderTab(QWidget):
    log_message = Signal(str)
    status_message = Signal(str)
    error_message = Signal(str)
    progress_changed = Signal(int, int, str)
    task_state_changed = Signal(str, str)
    readiness_changed = Signal()
    busy_changed = Signal(bool)
    settings_changed = Signal()

    def __init__(self, settings, *, app_root=None, lan_scanner=None, parent=None):
        super().__init__(parent)
        self.settings = settings
        self._app_root = Path(app_root) if app_root is not None else ROOT
        self._lan_scanner = lan_scanner
        self.selected_pkg_path = None
        self.selected_pkg_info = None
        self.discovered_consoles = []
        self._lan_ip_user_overridden = False
        self._last_tested_console_ip = ''

        self._ftp_worker = None
        self._ftp_test_worker = None
        self._rpi_worker = None
        self._scan_worker = None
        self._scan_cancel_event = None
        self._http_server = None
        self._http_stats_timer = QTimer(self)
        self._http_stats_timer.setInterval(500)
        self._http_stats_timer.timeout.connect(self._poll_http_stats)

        self._copy_url_timer = QTimer(self)
        self._copy_url_timer.setSingleShot(True)
        self._copy_url_timer.setInterval(2000)
        self._copy_url_timer.timeout.connect(lambda: self.copy_url_btn.setText('Copy URL'))

        self._build_ui()
        self.refresh_readiness()

    def _build_ui(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.scroll_area = QScrollArea()
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QFrame.NoFrame)
        self.scroll_area.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.scroll_area.setStyleSheet('QScrollArea { background: transparent; border: none; }')
        container = QWidget()
        container.setStyleSheet('background: transparent;')
        layout = QVBoxLayout(container)
        layout.setContentsMargins(14, 12, 14, 14)
        layout.setSpacing(10)

        # Card 1: PKG Selection (drag-and-drop / Browse / Load Latest Build)
        self.pkg_drop = DropZoneFrame(accept_dirs=False, extensions={'.pkg'})
        self.pkg_drop.paths_dropped.connect(self._on_pkg_dropped)

        pkg_row = QHBoxLayout()
        pkg_row.setSpacing(8)
        pkg_title = QLabel('PKG to Send')
        pkg_title.setStyleSheet('font-weight: 700; color: #f8fafc;')
        self.pkg_label = QLabel('Drop a .pkg here, click Browse..., or click Load Latest Build')
        self.pkg_label.setStyleSheet('color: #94a3b8; font-size: 12px;')
        self.load_latest_btn = QPushButton('Load Latest Build')
        self.load_latest_btn.setToolTip('Select the newest built .pkg under dist\\')
        self.load_latest_btn.clicked.connect(self.load_latest_build)
        self.browse_pkg_btn = QPushButton('Browse...')
        self.browse_pkg_btn.clicked.connect(self._browse_pkg)
        self.clear_pkg_btn = QPushButton('×')
        self.clear_pkg_btn.setObjectName('ClearButton')
        self.clear_pkg_btn.setVisible(False)
        self.clear_pkg_btn.clicked.connect(self.clear_selected_pkg)

        pkg_row.addWidget(pkg_title)
        pkg_row.addSpacing(6)
        pkg_row.addWidget(self.pkg_label, 1)
        pkg_row.addWidget(self.load_latest_btn)
        pkg_row.addWidget(self.browse_pkg_btn)
        pkg_row.addWidget(self.clear_pkg_btn)
        self.pkg_drop._layout.addLayout(pkg_row)

        pkg_sub_row = QHBoxLayout()
        pkg_sub_row.setContentsMargins(0, 0, 0, 0)
        pkg_sub_row.setSpacing(8)
        self.pkg_meta_label = QLabel('')
        self.pkg_meta_label.setStyleSheet('color: #94a3b8; font-size: 11px;')
        self.pkg_meta_label.setVisible(False)
        self.auto_load_cb = QCheckBox('Auto-fill newly built PKGs')
        self.auto_load_cb.setChecked(bool(self.settings.get('lan_auto_load_latest_build', True)))
        self.auto_load_cb.setToolTip(
            'Automatically populate PKG to Send when Game Merger, RB4DX Updater, or DLC Merger finishes '
            '(paused while an FTP upload or HTTP server is active).'
        )
        self.auto_load_cb.toggled.connect(lambda _checked: self.settings_changed.emit())
        pkg_sub_row.addWidget(self.pkg_meta_label, 1)
        pkg_sub_row.addWidget(self.auto_load_cb)
        self.pkg_drop._layout.addLayout(pkg_sub_row)
        layout.addWidget(self.pkg_drop)

        # Card 2: Console & Network Target Settings
        target_card = QFrame()
        target_card.setObjectName('Card')
        target_layout = QVBoxLayout(target_card)
        target_layout.setContentsMargins(12, 10, 12, 10)
        target_layout.setSpacing(8)

        target_head = QLabel('Console & LAN Target')
        target_head.setStyleSheet('font-weight: 700; color: #f8fafc;')
        target_layout.addWidget(target_head)

        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(7)

        def _lbl(text):
            w = QLabel(text)
            w.setStyleSheet('color: #94a3b8; font-size: 12px; font-weight: 600;')
            return w

        saved_ip = str(self.settings.get('lan_console_ip') or self.settings.get('ps5_ip') or '').strip()
        self.console_ip_edit = QLineEdit(saved_ip)
        self.console_ip_edit.setPlaceholderText('e.g. 192.168.1.50 (PS4 / PS5)')
        self.console_ip_edit.textChanged.connect(self._on_target_changed)
        self.console_ip_edit.editingFinished.connect(self._auto_refresh_lan_ip_if_allowed)
        self.scan_lan_btn = QPushButton('Scan LAN')
        self.scan_lan_btn.setToolTip('On-demand scan for PS4 / PS5 consoles on your local LAN (DDP + FTP/RPI probe)')
        self.scan_lan_btn.clicked.connect(self._on_scan_lan_clicked)

        console_ip_box = QHBoxLayout()
        console_ip_box.setContentsMargins(0, 0, 0, 0)
        console_ip_box.setSpacing(6)
        console_ip_box.addWidget(self.console_ip_edit, 1)
        console_ip_box.addWidget(self.scan_lan_btn)

        port_spin_style = 'QSpinBox { padding: 5px 6px; }'

        self.ftp_port_spin = QSpinBox()
        self.ftp_port_spin.setRange(1, 65535)
        self.ftp_port_spin.setValue(int(self.settings.get('lan_ftp_port', DEFAULT_FTP_PORT)))
        self.ftp_port_spin.setMinimumWidth(92)
        self.ftp_port_spin.setStyleSheet(port_spin_style)

        self.port_2121_btn = QPushButton('2121')
        self.port_2121_btn.setToolTip('PS4 GoldHEN / PS5 ftpsrv & nexHEN default FTP port (2121)')
        self.port_2121_btn.setFixedWidth(54)
        self.port_2121_btn.clicked.connect(lambda: self.ftp_port_spin.setValue(DEFAULT_FTP_PORT))

        self.port_1337_btn = QPushButton('1337')
        self.port_1337_btn.setToolTip('PS5 etaHEN default FTP port (1337)')
        self.port_1337_btn.setFixedWidth(54)
        self.port_1337_btn.clicked.connect(lambda: self.ftp_port_spin.setValue(PS5_ETAHEN_FTP_PORT))

        ftp_port_box = QHBoxLayout()
        ftp_port_box.setContentsMargins(0, 0, 0, 0)
        ftp_port_box.setSpacing(6)
        ftp_port_box.addWidget(self.ftp_port_spin)
        ftp_port_box.addWidget(self.port_2121_btn)
        ftp_port_box.addWidget(self.port_1337_btn)
        ftp_port_box.addStretch()

        self.ftp_dir_edit = QLineEdit(str(self.settings.get('lan_ftp_dir') or DEFAULT_FTP_DIR))
        self.ftp_dir_edit.setPlaceholderText('/data/pkg/')

        self.ftp_user_edit = QLineEdit('')
        self.ftp_user_edit.setPlaceholderText('anonymous')
        self.ftp_pass_edit = QLineEdit('')
        self.ftp_pass_edit.setEchoMode(QLineEdit.Password)
        self.ftp_pass_edit.setPlaceholderText('optional (never saved)')

        self.rpi_port_spin = QSpinBox()
        self.rpi_port_spin.setRange(1, 65535)
        self.rpi_port_spin.setValue(int(self.settings.get('lan_rpi_port', DEFAULT_RPI_PORT)))
        self.rpi_port_spin.setMinimumWidth(92)
        self.rpi_port_spin.setStyleSheet(port_spin_style)

        self.http_port_spin = QSpinBox()
        self.http_port_spin.setRange(1024, 65535)
        self.http_port_spin.setValue(int(self.settings.get('lan_http_port', DEFAULT_HTTP_PORT)))
        self.http_port_spin.setMinimumWidth(92)
        self.http_port_spin.setStyleSheet(port_spin_style)
        self.http_port_spin.valueChanged.connect(self._update_http_url_preview)

        self.lan_ip_edit = QLineEdit(detect_local_lan_ip(saved_ip))
        self.lan_ip_edit.setPlaceholderText('Local PC IPv4 (auto-detected)')
        self.lan_ip_edit.textEdited.connect(self._on_lan_ip_edited_by_user)
        self.lan_ip_edit.textChanged.connect(self._update_http_url_preview)
        self.detect_ip_btn = QPushButton('Detect IP')
        self.detect_ip_btn.clicked.connect(self.detect_lan_ip)

        lan_ip_box = QHBoxLayout()
        lan_ip_box.setContentsMargins(0, 0, 0, 0)
        lan_ip_box.setSpacing(6)
        lan_ip_box.addWidget(self.lan_ip_edit, 1)
        lan_ip_box.addWidget(self.detect_ip_btn)

        grid.addWidget(_lbl('Console IP:'), 0, 0)
        grid.addLayout(console_ip_box, 0, 1)
        grid.addWidget(_lbl('FTP Port:'), 0, 2)
        grid.addLayout(ftp_port_box, 0, 3)

        grid.addWidget(_lbl('Remote Folder:'), 1, 0)
        grid.addWidget(self.ftp_dir_edit, 1, 1)
        grid.addWidget(_lbl('FTP Login:'), 1, 2)
        auth_box = QHBoxLayout()
        auth_box.setContentsMargins(0, 0, 0, 0)
        auth_box.setSpacing(6)
        auth_box.addWidget(self.ftp_user_edit, 1)
        auth_box.addWidget(self.ftp_pass_edit, 1)
        grid.addLayout(auth_box, 1, 3)

        grid.addWidget(_lbl('Local LAN IP:'), 2, 0)
        grid.addLayout(lan_ip_box, 2, 1)
        grid.addWidget(_lbl('HTTP / RPI Ports:'), 2, 2)
        ports_box = QHBoxLayout()
        ports_box.setContentsMargins(0, 0, 0, 0)
        ports_box.setSpacing(6)
        ports_box.addWidget(_lbl('HTTP'))
        ports_box.addWidget(self.http_port_spin)
        ports_box.addSpacing(8)
        ports_box.addWidget(_lbl('RPI'))
        ports_box.addWidget(self.rpi_port_spin)
        ports_box.addStretch()
        grid.addLayout(ports_box, 2, 3)

        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        target_layout.addLayout(grid)

        # Discovered Consoles selector row (hidden until Scan LAN finds 1+ consoles)
        self.discovered_row_widget = QWidget()
        self.discovered_row_widget.setStyleSheet('background: transparent;')
        disc_row = QHBoxLayout(self.discovered_row_widget)
        disc_row.setContentsMargins(0, 2, 0, 0)
        disc_row.setSpacing(8)
        disc_lbl = QLabel('Discovered:')
        disc_lbl.setStyleSheet('color: #6ee7b7; font-size: 12px; font-weight: 700;')
        self.discovered_combo = QComboBox()
        self.discovered_combo.currentIndexChanged.connect(self._on_discovered_console_selected)
        disc_row.addWidget(disc_lbl)
        disc_row.addWidget(self.discovered_combo, 1)
        self.discovered_row_widget.setVisible(False)
        target_layout.addWidget(self.discovered_row_widget)
        layout.addWidget(target_card)

        # Card 3: FTP Upload (/data/pkg/)
        ftp_card = QFrame()
        ftp_card.setObjectName('Card')
        ftp_layout = QVBoxLayout(ftp_card)
        ftp_layout.setContentsMargins(12, 10, 12, 10)
        ftp_layout.setSpacing(8)

        ftp_head = QHBoxLayout()
        ftp_title = QLabel('FTP Upload (Passive Mode → /data/pkg/)')
        ftp_title.setStyleSheet('font-weight: 700; color: #f8fafc;')
        self.ftp_badge = CompatibilityBadge('Idle')
        ftp_head.addWidget(ftp_title)
        ftp_head.addSpacing(8)
        ftp_head.addWidget(self.ftp_badge)
        ftp_head.addStretch()
        ftp_layout.addLayout(ftp_head)

        ftp_actions = QHBoxLayout()
        ftp_actions.setSpacing(8)
        self.test_ftp_btn = QPushButton('Test Connection')
        self.test_ftp_btn.clicked.connect(self.start_ftp_test)
        self.send_ftp_btn = QPushButton('Send via FTP')
        self.send_ftp_btn.setObjectName('PrimaryButton')
        self.send_ftp_btn.clicked.connect(self.start_ftp_upload)
        self.cancel_ftp_btn = QPushButton('Cancel')
        self.cancel_ftp_btn.setObjectName('DangerButton')
        self.cancel_ftp_btn.setEnabled(False)
        self.cancel_ftp_btn.clicked.connect(self.cancel_ftp_upload)
        self.ftp_stats_label = QLabel('Ready to upload.')
        self.ftp_stats_label.setStyleSheet(
            'color: #fdba74; font-family: "Cascadia Code", "Consolas", monospace; font-size: 11px;'
        )
        ftp_actions.addWidget(self.test_ftp_btn)
        ftp_actions.addWidget(self.send_ftp_btn)
        ftp_actions.addWidget(self.cancel_ftp_btn)
        ftp_actions.addSpacing(8)
        ftp_actions.addWidget(self.ftp_stats_label, 1)
        ftp_layout.addLayout(ftp_actions)
        layout.addWidget(ftp_card)

        # Card 4: HTTP Stream & Remote Package Installer
        http_card = QFrame()
        http_card.setObjectName('Card')
        http_layout = QVBoxLayout(http_card)
        http_layout.setContentsMargins(12, 10, 12, 10)
        http_layout.setSpacing(8)

        http_head = QHBoxLayout()
        http_title = QLabel('HTTP Stream & Remote Package Installer (RPI / DPI)')
        http_title.setStyleSheet('font-weight: 700; color: #f8fafc;')
        self.http_badge = CompatibilityBadge('Server Stopped')
        self.http_stats_label = QLabel('Served: 0.0 MiB · 0 requests')
        self.http_stats_label.setStyleSheet(
            'color: #94a3b8; font-family: "Cascadia Code", "Consolas", monospace; font-size: 11px;'
        )
        http_head.addWidget(http_title)
        http_head.addSpacing(8)
        http_head.addWidget(self.http_badge)
        http_head.addStretch()
        http_head.addWidget(self.http_stats_label)
        http_layout.addLayout(http_head)

        url_row = QHBoxLayout()
        url_row.setSpacing(8)
        self.http_url_edit = QLineEdit('')
        self.http_url_edit.setReadOnly(True)
        self.http_url_edit.setPlaceholderText('Select a .pkg to generate its direct HTTP URL')
        self.copy_url_btn = QPushButton('Copy URL')
        self.copy_url_btn.setEnabled(False)
        self.copy_url_btn.clicked.connect(self.copy_http_url)
        url_row.addWidget(self.http_url_edit, 1)
        url_row.addWidget(self.copy_url_btn)
        http_layout.addLayout(url_row)

        http_actions = QHBoxLayout()
        http_actions.setSpacing(8)
        self.http_toggle_btn = QPushButton('Start HTTP Server')
        self.http_toggle_btn.clicked.connect(self.toggle_http_server)
        self.push_rpi_btn = QPushButton('Push to Remote Package Installer')
        self.push_rpi_btn.setObjectName('PrimaryButton')
        self.push_rpi_btn.clicked.connect(self.start_rpi_push)
        http_actions.addWidget(self.http_toggle_btn)
        http_actions.addWidget(self.push_rpi_btn)
        http_actions.addStretch()
        http_layout.addLayout(http_actions)

        self.firewall_note = QLabel(
            'Windows Firewall note: Allow RB4DX PKGDX on Private networks when prompted so your '
            'PS4/PS5 can connect to the HTTP port. The server exposes ONLY the single selected .pkg file.'
        )
        self.firewall_note.setWordWrap(True)
        self.firewall_note.setStyleSheet('color: #94a3b8; font-size: 11px;')
        http_layout.addWidget(self.firewall_note)
        layout.addWidget(http_card)

        layout.addStretch(1)
        self.scroll_area.setWidget(container)
        outer.addWidget(self.scroll_area)

    # --- Settings & Readiness ---

    def collect_settings(self):
        """Persist non-sensitive LAN settings only (passwords are never stored)."""
        return {
            'lan_console_ip': self.console_ip_edit.text().strip(),
            'lan_ftp_port': int(self.ftp_port_spin.value()),
            'lan_ftp_dir': self.ftp_dir_edit.text().strip() or DEFAULT_FTP_DIR,
            'lan_http_port': int(self.http_port_spin.value()),
            'lan_rpi_port': int(self.rpi_port_spin.value()),
            'lan_auto_load_latest_build': self.auto_load_cb.isChecked(),
        }

    def is_transfer_active(self) -> bool:
        """Return True while an FTP upload or HTTP PKG server is actively running."""
        return (
            self._ftp_worker is not None
            or (self._http_server is not None and self._http_server.is_running)
        )

    def maybe_auto_load_built_pkg(self, pkg_path) -> bool:
        """Auto-fill PKG to Send after a build finishes, unless disabled or a transfer/server is active."""
        if not self.auto_load_cb.isChecked() or self.is_transfer_active():
            return False
        pkg = Path(pkg_path)
        if not pkg.is_file():
            return False
        self.set_selected_pkg(pkg)
        self.log_message.emit(f'[LAN] Auto-loaded newly built PKG: {pkg.name}')
        return True

    def get_readiness_prompt(self) -> tuple[str, bool]:
        if self._http_server is not None and self._http_server.is_running:
            return ('HTTP Server Active', True)
        if self.selected_pkg_path is None or not self.selected_pkg_path.is_file():
            return ('Select PKG to Send', False)
        if not self.console_ip_edit.text().strip():
            return ('Enter or Scan Console IP', False)
        return ('Ready to Send', True)

    def refresh_readiness(self, *, emit_readiness=True):
        has_pkg = self.selected_pkg_path is not None and self.selected_pkg_path.is_file()
        has_ip = bool(self.console_ip_edit.text().strip())
        ftp_busy = self._ftp_worker is not None
        test_busy = self._ftp_test_worker is not None
        rpi_busy = self._rpi_worker is not None
        scan_busy = self._scan_worker is not None
        http_running = self._http_server is not None and self._http_server.is_running

        self.scan_lan_btn.setText('Cancel Scan' if scan_busy else 'Scan LAN')
        self.scan_lan_btn.setEnabled(not ftp_busy)
        self.test_ftp_btn.setEnabled(has_ip and not ftp_busy and not test_busy)
        self.send_ftp_btn.setEnabled(has_pkg and has_ip and not ftp_busy and not test_busy)
        self.cancel_ftp_btn.setEnabled(ftp_busy)

        self.http_toggle_btn.setEnabled(has_pkg or http_running)
        self.http_toggle_btn.setText('Stop HTTP Server' if http_running else 'Start HTTP Server')
        self.copy_url_btn.setEnabled(bool(self.http_url_edit.text().strip()))
        self.push_rpi_btn.setEnabled(has_pkg and has_ip and not rpi_busy)
        self.http_port_spin.setEnabled(not http_running)
        if emit_readiness:
            self.readiness_changed.emit()

    # --- On-Demand PS4 / PS5 LAN Scan ---

    def _on_scan_lan_clicked(self):
        if self._scan_worker is not None:
            self.cancel_lan_scan()
        else:
            self.start_lan_scan()

    def start_lan_scan(self):
        """Run on-demand PS4/PS5 LAN discovery (Sony DDP UDP + TCP FTP/RPI probe) in a background thread."""
        if self._scan_worker is not None or self._ftp_worker is not None:
            return
        self._scan_cancel_event = threading.Event()
        cancel_ev = self._scan_cancel_event
        scanner = self._lan_scanner
        preferred_local_ip = self.lan_ip_edit.text().strip()
        if is_cgnat_or_non_lan_ip(preferred_local_ip):
            preferred_local_ip = ''

        self.busy_changed.emit(True)
        self.status_message.emit('Scanning local LAN for PS4 / PS5 consoles...')

        def _task(log_cb=None, progress_cb=None, cancel_check=None):
            if scanner is not None:
                return scanner(
                    local_ip=preferred_local_ip or None,
                    cancel_event=cancel_ev,
                    log_cb=log_cb,
                    progress_cb=progress_cb,
                )
            return discover_consoles_on_lan(
                local_ip=preferred_local_ip or None,
                subnet_fallback=True,
                cancel_event=cancel_ev,
                log_cb=log_cb,
                progress_cb=progress_cb,
            )

        self._scan_worker = WorkerThread(_task)
        self._scan_worker.log_line.connect(self.log_message.emit)
        self._scan_worker.progress.connect(self.progress_changed.emit)
        self._scan_worker.succeeded.connect(self._on_scan_done)
        self._scan_worker.failed.connect(self._on_scan_failed)
        self._scan_worker.finished.connect(self._clear_scan_worker)
        self.refresh_readiness(emit_readiness=False)
        self._scan_worker.start()

    def cancel_lan_scan(self):
        if self._scan_cancel_event is not None:
            self._scan_cancel_event.set()
        if self._scan_worker is not None:
            self._scan_worker.request_cancel()
            self.scan_lan_btn.setEnabled(False)
            self.status_message.emit('Canceling LAN scan...')

    def apply_discovered_console(self, console):
        """Fill Console IP, detected FTP port (if open), and matching Local LAN IP from a discovered console."""
        if console is None:
            return
        self.console_ip_edit.setText(console.ip)
        if console.preferred_ftp_port is not None:
            self.ftp_port_spin.setValue(int(console.preferred_ftp_port))
        self._lan_ip_user_overridden = False
        detected_lan = detect_local_lan_ip(console.ip)
        if detected_lan:
            self.lan_ip_edit.setText(detected_lan)
        self._update_http_url_preview()
        self.settings_changed.emit()
        self.refresh_readiness()

    def _on_discovered_console_selected(self, index):
        if index < 0:
            return
        console = self.discovered_combo.itemData(index)
        if console is not None:
            self.apply_discovered_console(console)

    def _on_scan_done(self, consoles):
        self.discovered_consoles = list(consoles or [])
        self.discovered_combo.blockSignals(True)
        self.discovered_combo.clear()
        for console in self.discovered_consoles:
            self.discovered_combo.addItem(format_discovered_console(console), console)
        self.discovered_combo.blockSignals(False)

        if not self.discovered_consoles:
            self.discovered_row_widget.setVisible(False)
            msg = (
                'No PS4/PS5 consoles found on LAN. Ensure GoldHEN/etaHEN FTP or Remote Play is enabled '
                'and RB4DX PKGDX is allowed through Windows Firewall on Private networks.'
            )
            self.log_message.emit(f'[LAN] {msg}')
            self.status_message.emit('No consoles found — enable GoldHEN/etaHEN FTP or check Firewall.')
            self.task_state_changed.emit('completed', 'Ready')
            return

        self.discovered_row_widget.setVisible(True)
        summary = ', '.join(format_discovered_console(c) for c in self.discovered_consoles[:5])
        self.log_message.emit(f'[LAN] Found {len(self.discovered_consoles)} console(s): {summary}')

        active_consoles = [c for c in self.discovered_consoles if c.has_active_service]
        if len(active_consoles) == 1:
            idx = self.discovered_consoles.index(active_consoles[0])
            self.discovered_combo.blockSignals(True)
            self.discovered_combo.setCurrentIndex(idx)
            self.discovered_combo.blockSignals(False)
            self.apply_discovered_console(active_consoles[0])
            self.status_message.emit(f'Selected {format_discovered_console(active_consoles[0])}')
        else:
            self.status_message.emit(f'Found {len(self.discovered_consoles)} console(s) — pick one from Discovered.')
        self.task_state_changed.emit('completed', 'Ready')

    def _on_scan_failed(self, err):
        if 'cancel' in str(err).lower():
            self.log_message.emit('[LAN] LAN scan canceled.')
            self.status_message.emit('LAN scan canceled.')
            self.task_state_changed.emit('canceled', 'Canceled')
            return
        self.error_message.emit(f'[LAN] Scan failed: {err}')
        self.task_state_changed.emit('failed', 'Failed')

    def _clear_scan_worker(self):
        self._scan_worker = None
        self._scan_cancel_event = None
        self.busy_changed.emit(False)
        self.refresh_readiness(emit_readiness=False)

    def _on_target_changed(self):
        self.refresh_readiness()

    def _on_lan_ip_edited_by_user(self, _text):
        self._lan_ip_user_overridden = True

    def _auto_refresh_lan_ip_if_allowed(self, target_ip=None, *, force_if_non_lan=False):
        if self._lan_ip_user_overridden and not (force_if_non_lan and is_cgnat_or_non_lan_ip(self.lan_ip_edit.text())):
            return
        target = str(target_ip if target_ip is not None else self.console_ip_edit.text()).strip()
        detected = detect_local_lan_ip(target)
        if detected and detected != self.lan_ip_edit.text().strip():
            self.lan_ip_edit.setText(detected)
            self._update_http_url_preview()

    def detect_lan_ip(self):
        self._lan_ip_user_overridden = False
        detected = detect_local_lan_ip(self.console_ip_edit.text().strip())
        self.lan_ip_edit.setText(detected)
        self.log_message.emit(f'[LAN] Detected local IPv4 address: {detected}')
        self._update_http_url_preview()

    # --- PKG Selection ---

    def _on_pkg_dropped(self, paths):
        if paths:
            self.set_selected_pkg(paths[0])

    def _browse_pkg(self):
        dist_dir = self._app_root / 'dist'
        start_dir = str(dist_dir if dist_dir.is_dir() else self._app_root)
        path, _ = QFileDialog.getOpenFileName(
            self, 'Select PS4 PKG to Send over LAN', start_dir, 'PS4 Packages (*.pkg)'
        )
        if path:
            self.set_selected_pkg(Path(path))

    def load_latest_build(self):
        latest = find_latest_dist_pkg(self._app_root)
        if latest is None:
            QMessageBox.information(
                self,
                'No Built PKG Found',
                f'No .pkg files were found under {self._app_root / "dist"}.\n'
                'Build a package first or click Browse... to select any .pkg.',
            )
            return None
        self.set_selected_pkg(latest)
        self.log_message.emit(f'[LAN] Loaded latest build from dist: {latest.name}')
        return latest

    def set_selected_pkg(self, path):
        pkg = Path(path).resolve()
        if not pkg.is_file():
            self.error_message.emit(f'PKG file not found: {pkg}')
            return
        if self._http_server is not None and self._http_server.is_running and self._http_server.pkg_path != pkg:
            self.stop_http_server()

        self.selected_pkg_path = pkg
        self.selected_pkg_info = inspect_pkg_file(pkg)
        self.pkg_drop.set_filled(True)
        self.pkg_label.setText(pkg.name)
        self.pkg_label.setStyleSheet('color: #f8fafc; font-weight: 600;')
        self.pkg_label.setToolTip(str(pkg))
        self.clear_pkg_btn.setVisible(True)

        size_txt = format_byte_size(pkg.stat().st_size)
        if self.selected_pkg_info and not self.selected_pkg_info.error:
            self.pkg_meta_label.setText(f'{format_pkg_summary(self.selected_pkg_info)} · {size_txt}')
        else:
            self.pkg_meta_label.setText(f'{pkg.name} · {size_txt}')
        self.pkg_meta_label.setVisible(True)
        self._update_http_url_preview()
        self.refresh_readiness()

    def clear_selected_pkg(self):
        if self._http_server is not None and self._http_server.is_running:
            self.stop_http_server()
        self.selected_pkg_path = None
        self.selected_pkg_info = None
        self.pkg_drop.set_filled(False)
        self.pkg_label.setText('Drop a .pkg here, click Browse..., or click Load Latest Build')
        self.pkg_label.setStyleSheet('color: #94a3b8; font-size: 12px;')
        self.pkg_label.setToolTip('')
        self.pkg_meta_label.setVisible(False)
        self.clear_pkg_btn.setVisible(False)
        self.http_url_edit.clear()
        self.refresh_readiness()

    def _update_http_url_preview(self):
        if self.selected_pkg_path is None:
            self.http_url_edit.clear()
            self.refresh_readiness()
            return
        lan_ip = self.lan_ip_edit.text().strip() or detect_local_lan_ip(self.console_ip_edit.text().strip())
        if self._http_server is not None and self._http_server.is_running:
            url = self._http_server.pkg_url(lan_ip)
        else:
            from urllib.parse import quote
            port = int(self.http_port_spin.value())
            url = f'http://{lan_ip}:{port}/{quote(self.selected_pkg_path.name, safe="")}'
        self.http_url_edit.setText(url)
        self.refresh_readiness()

    # --- FTP Actions ---

    def start_ftp_test(self):
        if self._ftp_test_worker is not None or self._ftp_worker is not None:
            return
        host = self.console_ip_edit.text().strip()
        port = int(self.ftp_port_spin.value())
        remote_dir = self.ftp_dir_edit.text().strip() or DEFAULT_FTP_DIR
        username = self.ftp_user_edit.text().strip()
        password = self.ftp_pass_edit.text()

        self.ftp_badge.set_state('idle', 'Testing FTP...')
        self.settings_changed.emit()

        def _task(log_cb=None, progress_cb=None, cancel_check=None):
            return test_ftp_connection(
                host, port, remote_dir=remote_dir, username=username, password=password,
            )

        self._ftp_test_worker = WorkerThread(_task)
        self._ftp_test_worker.succeeded.connect(self._on_ftp_test_done)
        self._ftp_test_worker.failed.connect(self._on_ftp_test_failed)
        self._ftp_test_worker.finished.connect(self._clear_ftp_test_worker)
        self.refresh_readiness()
        self._ftp_test_worker.start()

    def _on_ftp_test_done(self, res):
        if res.ok:
            if res.host and res.host != self._last_tested_console_ip:
                self._auto_refresh_lan_ip_if_allowed(res.host, force_if_non_lan=True)
                self._last_tested_console_ip = res.host
            self.ftp_badge.set_state('ok', f'Connected ({res.port})', res.welcome or res.message)
            self.ftp_stats_label.setText(res.message)
            self.log_message.emit(f'[FTP] {res.message}')
            self.task_state_changed.emit('completed', 'Connected')
            self.status_message.emit(f'Connected to {res.host}:{res.port}')
        else:
            self.ftp_badge.set_state('block', 'Unreachable', res.message)
            self.ftp_stats_label.setText(res.message)
            self.error_message.emit(res.message)
            self.task_state_changed.emit('failed', 'Failed')

    def _on_ftp_test_failed(self, err):
        self.ftp_badge.set_state('block', 'FTP Error', err)
        self.error_message.emit(f'FTP test failed: {err}')
        self.task_state_changed.emit('failed', 'Failed')

    def _clear_ftp_test_worker(self):
        self._ftp_test_worker = None
        self.refresh_readiness()

    def start_ftp_upload(self):
        if self._ftp_worker is not None or self.selected_pkg_path is None:
            return
        host = self.console_ip_edit.text().strip()
        if not host:
            QMessageBox.warning(self, 'Console IP Required', 'Enter your PS4/PS5 Console IP address first.')
            return
        pkg_path = self.selected_pkg_path
        port = int(self.ftp_port_spin.value())
        remote_dir = self.ftp_dir_edit.text().strip() or DEFAULT_FTP_DIR
        username = self.ftp_user_edit.text().strip()
        password = self.ftp_pass_edit.text()

        self.settings_changed.emit()
        self.ftp_badge.set_state('warn', 'Uploading...')
        self.ftp_stats_label.setText('Connecting...')
        self.busy_changed.emit(True)

        def _task(log_cb=None, progress_cb=None, cancel_check=None):
            return upload_pkg_via_ftp(
                pkg_path,
                host,
                port,
                remote_dir=remote_dir,
                username=username,
                password=password,
                log_cb=log_cb,
                progress_cb=progress_cb,
                cancel_check=cancel_check,
            )

        self._ftp_worker = WorkerThread(_task)
        self._ftp_worker.log_line.connect(self.log_message.emit)
        self._ftp_worker.progress.connect(self._on_ftp_progress)
        self._ftp_worker.succeeded.connect(self._on_ftp_done)
        self._ftp_worker.failed.connect(self._on_ftp_failed)
        self._ftp_worker.finished.connect(self._clear_ftp_worker)
        self.refresh_readiness()
        self._ftp_worker.start()

    def _on_ftp_progress(self, cur, tot, label):
        self.ftp_stats_label.setText(label)
        self.progress_changed.emit(cur, tot, label)

    def _on_ftp_done(self, res):
        msg = f'Uploaded {format_byte_size(res.bytes_sent)} in {format_eta(res.elapsed_seconds)} ({res.avg_mb_per_s:.1f} MB/s)'
        self.ftp_badge.set_state('ok', 'FTP Complete', res.remote_path)
        self.ftp_stats_label.setText(msg)
        self.status_message.emit(f'FTP upload complete: {res.remote_path}')
        self.task_state_changed.emit('completed', 'Transfer Complete')

    def _on_ftp_failed(self, err):
        if 'cancel' in err.lower():
            self.ftp_badge.set_state('idle', 'Canceled')
            self.ftp_stats_label.setText('Upload canceled.')
            self.status_message.emit('FTP upload canceled.')
            self.task_state_changed.emit('canceled', 'Canceled')
        else:
            self.ftp_badge.set_state('block', 'FTP Failed', err)
            self.ftp_stats_label.setText(err if len(err) <= 95 else err[:92] + '...')
            self.error_message.emit(f'FTP upload failed: {err}')
            self.task_state_changed.emit('failed', 'Failed')

    def cancel_ftp_upload(self):
        if self._ftp_worker is not None:
            self._ftp_worker.request_cancel()
            self.ftp_stats_label.setText('Cancelling FTP upload...')
            self.cancel_ftp_btn.setEnabled(False)

    def _clear_ftp_worker(self):
        self._ftp_worker = None
        self.busy_changed.emit(False)
        self.refresh_readiness(emit_readiness=False)

    # --- HTTP Server & Remote Package Installer Actions ---

    def start_http_server(self, *, bind_host='0.0.0.0'):
        if self.selected_pkg_path is None or not self.selected_pkg_path.is_file():
            raise FileNotFoundError('Select a .pkg file before starting the HTTP server.')
        if self._http_server is not None and self._http_server.is_running:
            return self._http_server.pkg_url(self.lan_ip_edit.text().strip())

        port = int(self.http_port_spin.value())
        server = SingleFilePkgServer(
            self.selected_pkg_path,
            port=port,
            bind_host=bind_host,
        )
        server.start()
        self._http_server = server
        lan_ip = self.lan_ip_edit.text().strip() or detect_local_lan_ip(self.console_ip_edit.text().strip())
        if not self.lan_ip_edit.text().strip():
            self.lan_ip_edit.setText(lan_ip)
        url = server.pkg_url(lan_ip)
        self.http_url_edit.setText(url)
        self.http_badge.set_state('ok', f'Serving on :{server.actual_port}', url)
        self._http_stats_timer.start()
        self._poll_http_stats()
        self.log_message.emit(f'[HTTP] Serving {self.selected_pkg_path.name} at {url}')
        self.task_state_changed.emit('completed', 'HTTP Ready')
        self.status_message.emit(f'HTTP server running on port {server.actual_port}.')
        self.settings_changed.emit()
        self.refresh_readiness()
        return url

    def stop_http_server(self):
        self._http_stats_timer.stop()
        if self._http_server is not None:
            self._http_server.stop()
            self._http_server = None
            self.log_message.emit('[HTTP] Server stopped.')
        self.http_badge.set_state('idle', 'Server Stopped')
        self.refresh_readiness()

    def toggle_http_server(self):
        if self._http_server is not None and self._http_server.is_running:
            self.stop_http_server()
            return
        try:
            self.start_http_server()
        except Exception as exc:
            self.http_badge.set_state('block', 'Bind Failed', str(exc))
            self.error_message.emit(f'Could not start HTTP server on port {self.http_port_spin.value()}: {exc}')

    def _poll_http_stats(self):
        if self._http_server is None:
            return
        st = self._http_server.get_stats()
        active_suffix = f' · {st.active_downloads} active' if st.active_downloads > 0 else ''
        self.http_stats_label.setText(
            f'Served: {format_byte_size(st.bytes_served)} · {st.requests} request(s){active_suffix}'
        )

    def copy_http_url(self):
        url = self.http_url_edit.text().strip()
        if not url:
            return
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(url)
        self.copy_url_btn.setText('Copied!')
        self._copy_url_timer.start()

    def start_rpi_push(self):
        if self._rpi_worker is not None or self.selected_pkg_path is None:
            return
        console_ip = self.console_ip_edit.text().strip()
        if not console_ip:
            QMessageBox.warning(self, 'Console IP Required', 'Enter your PS4/PS5 Console IP address first.')
            return
        try:
            pkg_url = self.start_http_server()
        except Exception as exc:
            self.error_message.emit(f'Could not start HTTP server for RPI push: {exc}')
            return

        rpi_port = int(self.rpi_port_spin.value())
        self.settings_changed.emit()
        self.status_message.emit(f'Pushing PKG URL to Remote Package Installer ({console_ip}:{rpi_port})...')
        self.log_message.emit(f'[RPI] POST http://{console_ip}:{rpi_port}/api/install -> {pkg_url}')

        def _task(log_cb=None, progress_cb=None, cancel_check=None):
            return push_to_remote_package_installer(console_ip, pkg_url, rpi_port=rpi_port)

        self._rpi_worker = WorkerThread(_task)
        self._rpi_worker.succeeded.connect(self._on_rpi_done)
        self._rpi_worker.failed.connect(self._on_rpi_failed)
        self._rpi_worker.finished.connect(self._clear_rpi_worker)
        self.refresh_readiness()
        self._rpi_worker.start()

    def _on_rpi_done(self, res):
        if res.ok:
            self.log_message.emit(f'[RPI] {res.message}')
            self.status_message.emit(res.message)
        else:
            self.error_message.emit(f'[RPI] {res.message}')

    def _on_rpi_failed(self, err):
        self.error_message.emit(f'[RPI] Push failed: {err}')

    def _clear_rpi_worker(self):
        self._rpi_worker = None
        self.refresh_readiness()

    def shutdown_active_transfers(self):
        """Cleanly stop any running HTTP server, LAN scan, or FTP worker before app exit."""
        self.stop_http_server()
        if self._scan_cancel_event is not None:
            self._scan_cancel_event.set()
        if self._scan_worker is not None:
            self._scan_worker.request_cancel()
            self._scan_worker.wait(1500)
        if self._ftp_worker is not None:
            self._ftp_worker.request_cancel()
            self._ftp_worker.wait(2000)
        if self._ftp_test_worker is not None:
            self._ftp_test_worker.wait(1000)
        if self._rpi_worker is not None:
            self._rpi_worker.wait(1000)
