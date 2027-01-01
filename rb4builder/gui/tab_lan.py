"""Tab 4 — Streamlined LAN PKG Sender (PS4/PS5 nexHEN Direct Install, FTP Upload, & Live Progress)."""
from pathlib import Path
import threading
from urllib.parse import quote
from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QFileDialog, QFrame, QGridLayout,
    QHBoxLayout, QLabel, QLineEdit, QMessageBox, QProgressBar, QPushButton,
    QScrollArea, QSpinBox, QVBoxLayout, QWidget,
)
from ..common import ROOT
from .inspector import format_pkg_summary, inspect_pkg_file
from .lan_sender import (
    DEFAULT_FTP_DIR, DEFAULT_FTP_PORT, DEFAULT_HTTP_PORT, DEFAULT_PS5_DPI_PORT,
    DEFAULT_RPI_PORT, NEXHEN_FTP_DIR, PS5_ETAHEN_FTP_PORT, SingleFilePkgServer,
    detect_local_lan_ip, discover_consoles_on_lan, find_latest_dist_pkg,
    format_discovered_console, format_eta, is_cgnat_or_non_lan_ip,
    push_to_nexhen_ps5_dpi, push_to_remote_package_installer,
    query_rpi_task_progress, resolve_direct_install_target, test_ftp_connection,
    upload_pkg_via_ftp,
)
from .widgets import (
    CollapsibleSection, CompatibilityBadge, DropZoneFrame, WorkerThread,
    format_byte_size,
)


def format_lan_pkg_meta_line(pkg_path: Path, pkg_info=None) -> str:
    """Format compact single-size PKG metadata line (never duplicates file size)."""
    if pkg_info is not None and not pkg_info.error:
        summary = format_pkg_summary(pkg_info)
        if 'GiB' in summary or 'MiB' in summary:
            return summary
        return f'{summary} · {format_byte_size(pkg_path.stat().st_size)}'
    return f'{pkg_path.name} · {format_byte_size(pkg_path.stat().st_size)}'


def format_http_telemetry_line(stats, *, state_note: str = '') -> str:
    """Format single-line live LAN transfer telemetry: '51% | 5.78 / 11.32 GiB | 48.2 MB/s | ETA 01:55 | ...'."""
    served = format_byte_size(stats.unique_bytes_served)
    total = format_byte_size(stats.total_bytes)
    parts = [
        f'{stats.percent}%',
        f'{served} / {total}',
        f'{stats.speed_mb_s:.1f} MB/s',
        f'ETA {format_eta(stats.eta_seconds)}',
    ]
    if state_note:
        parts.append(state_note)
    return ' | '.join(parts)


class LanSenderTab(QWidget):
    log_message = Signal(str)
    status_message = Signal(str)
    error_message = Signal(str)
    progress_changed = Signal(int, int, str)
    task_state_changed = Signal(str, str)
    readiness_changed = Signal()
    busy_changed = Signal(bool)
    settings_changed = Signal()
    console_ip_changed = Signal(str)

    def __init__(
        self,
        settings,
        *,
        app_root=None,
        lan_scanner=None,
        rpi_pusher=None,
        dpi_pusher=None,
        task_progress_querier=None,
        parent=None,
    ):
        super().__init__(parent)
        self.settings = settings
        self._app_root = Path(app_root) if app_root is not None else ROOT
        self._lan_scanner = lan_scanner
        self._rpi_pusher = rpi_pusher
        self._dpi_pusher = dpi_pusher
        self._task_progress_querier = task_progress_querier

        self.selected_pkg_path = None
        self.selected_pkg_info = None
        self.discovered_consoles = []
        self._selected_discovered = None
        self._lan_ip_user_overridden = False
        self._last_tested_console_ip = ''

        self._ftp_worker = None
        self._ftp_test_worker = None
        self._rpi_worker = None
        self._rpi_poll_worker = None
        self._scan_worker = None
        self._scan_cancel_event = None
        self._http_server = None
        self._active_rpi_task_id = ''
        self._active_install_target = ''
        self._http_transfer_completed = False
        self._rpi_poll_tick = 0
        self._last_rpi_progress = None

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

        # Card 1: PKG to Send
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
        self.pkg_meta_label.setStyleSheet('color: #7dd3fc; font-size: 11px; font-weight: 600;')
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

        # Card 2: Streamlined Console & Send Card + Inline Live Progress Panel
        send_card = QFrame()
        send_card.setObjectName('Card')
        send_layout = QVBoxLayout(send_card)
        send_layout.setContentsMargins(14, 12, 14, 12)
        send_layout.setSpacing(10)

        def _lbl(text):
            w = QLabel(text)
            w.setStyleSheet('color: #94a3b8; font-size: 12px; font-weight: 600;')
            return w

        # Row 1: Console IP + Scan LAN + Transfer Method
        row1 = QHBoxLayout()
        row1.setSpacing(8)
        saved_ip = str(self.settings.get('lan_console_ip') or self.settings.get('ps5_ip') or '').strip()
        self.console_ip_edit = QLineEdit(saved_ip)
        self.console_ip_edit.setPlaceholderText('e.g. 192.168.1.50 (PS4 / PS5)')
        self.console_ip_edit.textChanged.connect(self._on_target_changed)
        self.console_ip_edit.editingFinished.connect(self._auto_refresh_lan_ip_if_allowed)
        self.scan_lan_btn = QPushButton('Scan LAN')
        self.scan_lan_btn.setToolTip('On-demand scan for PS4 / PS5 consoles on your local LAN (DDP + FTP/RPI probe)')
        self.scan_lan_btn.clicked.connect(self._on_scan_lan_clicked)

        self.transfer_mode_combo = QComboBox()
        self.transfer_mode_combo.addItem('Direct Install — nexHEN / RPI (Recommended)', 'direct')
        self.transfer_mode_combo.addItem('FTP Upload (/data/pkg/)', 'ftp')
        saved_mode = str(self.settings.get('lan_transfer_mode') or 'direct').strip().lower()
        mode_idx = self.transfer_mode_combo.findData(saved_mode)
        if mode_idx >= 0:
            self.transfer_mode_combo.setCurrentIndex(mode_idx)
        self.transfer_mode_combo.currentIndexChanged.connect(self._on_transfer_mode_changed)

        row1.addWidget(_lbl('Console IP:'))
        row1.addWidget(self.console_ip_edit, 2)
        row1.addWidget(self.scan_lan_btn)
        row1.addSpacing(8)
        row1.addWidget(_lbl('Method:'))
        row1.addWidget(self.transfer_mode_combo, 2)
        send_layout.addLayout(row1)

        # Row 2: Discovered Consoles selector (hidden until Scan LAN finds 1+ consoles)
        self.discovered_row_widget = QWidget()
        self.discovered_row_widget.setStyleSheet('background: transparent;')
        disc_row = QHBoxLayout(self.discovered_row_widget)
        disc_row.setContentsMargins(0, 0, 0, 0)
        disc_row.setSpacing(8)
        disc_lbl = QLabel('Discovered:')
        disc_lbl.setStyleSheet('color: #6ee7b7; font-size: 12px; font-weight: 700;')
        self.discovered_combo = QComboBox()
        self.discovered_combo.currentIndexChanged.connect(self._on_discovered_console_selected)
        disc_row.addWidget(disc_lbl)
        disc_row.addWidget(self.discovered_combo, 1)
        self.discovered_row_widget.setVisible(False)
        send_layout.addWidget(self.discovered_row_widget)

        # Row 3: Single Primary Action + Stop/Cancel + Live Status Badge
        act_row = QHBoxLayout()
        act_row.setSpacing(10)
        self.primary_send_btn = QPushButton('Install on Console')
        self.primary_send_btn.setObjectName('PrimaryButton')
        self.primary_send_btn.clicked.connect(self.start_primary_action)
        self.stop_cancel_btn = QPushButton('Stop / Cancel')
        self.stop_cancel_btn.setObjectName('DangerButton')
        self.stop_cancel_btn.setEnabled(False)
        self.stop_cancel_btn.clicked.connect(self.stop_or_cancel_transfer)
        self.transfer_badge = CompatibilityBadge('Idle')
        act_row.addWidget(self.primary_send_btn)
        act_row.addWidget(self.stop_cancel_btn)
        act_row.addSpacing(6)
        act_row.addWidget(self.transfer_badge)
        act_row.addStretch()
        send_layout.addLayout(act_row)

        # Row 4: Dedicated Inline Live Transfer Progress Panel
        prog_frame = QFrame()
        prog_frame.setStyleSheet(
            'QFrame { background-color: #0b1019; border: 1px solid #242f45; border-radius: 8px; }'
        )
        prog_layout = QVBoxLayout(prog_frame)
        prog_layout.setContentsMargins(10, 8, 10, 8)
        prog_layout.setSpacing(5)

        self.inline_progress_bar = QProgressBar()
        self.inline_progress_bar.setRange(0, 100)
        self.inline_progress_bar.setValue(0)
        self.inline_progress_bar.setFormat('Idle')
        prog_layout.addWidget(self.inline_progress_bar)

        self.inline_telemetry_label = QLabel('Select a .pkg and Console IP, then click Install on Console.')
        self.inline_telemetry_label.setStyleSheet(
            'color: #fdba74; font-family: "Cascadia Code", "Consolas", monospace; '
            'font-size: 11px; border: none; background: transparent;'
        )
        prog_layout.addWidget(self.inline_telemetry_label)
        send_layout.addWidget(prog_frame)
        layout.addWidget(send_card)

        # Card 3: Collapsible Advanced Network & Manual Options (COLLAPSED by default)
        self.advanced_section = CollapsibleSection('Advanced Network & Manual Options', collapsed=True)
        adv = self.advanced_section.body_layout

        port_spin_style = 'QSpinBox { padding: 5px 6px; }'
        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(7)

        # Console Target (Auto / PS4 :12800 / PS5 :9090)
        self.console_target_combo = QComboBox()
        self.console_target_combo.addItem('Auto (PS4 :12800 / PS5 :9090)', 'auto')
        self.console_target_combo.addItem('PS4 nexHEN & GoldHEN (:12800)', 'ps4_rpi')
        self.console_target_combo.addItem('PS5 nexHEN & etaHEN (:9090)', 'ps5_dpi')
        saved_target = str(self.settings.get('lan_console_target') or 'auto').strip().lower()
        tidx = self.console_target_combo.findData(saved_target)
        if tidx >= 0:
            self.console_target_combo.setCurrentIndex(tidx)
        self.console_target_combo.currentIndexChanged.connect(self._on_console_target_changed)

        # Local LAN IP + Detect IP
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

        # HTTP Port + Installer Port (RPI 12800 / PS5 DPI 9090)
        self.http_port_spin = QSpinBox()
        self.http_port_spin.setRange(1024, 65535)
        self.http_port_spin.setValue(int(self.settings.get('lan_http_port', DEFAULT_HTTP_PORT)))
        self.http_port_spin.setMinimumWidth(92)
        self.http_port_spin.setStyleSheet(port_spin_style)
        self.http_port_spin.valueChanged.connect(self._update_http_url_preview)

        self.rpi_port_spin = QSpinBox()
        self.rpi_port_spin.setRange(1, 65535)
        self.rpi_port_spin.setValue(int(self.settings.get('lan_rpi_port', DEFAULT_RPI_PORT)))
        self.rpi_port_spin.setMinimumWidth(92)
        self.rpi_port_spin.setStyleSheet(port_spin_style)

        ports_box = QHBoxLayout()
        ports_box.setContentsMargins(0, 0, 0, 0)
        ports_box.setSpacing(6)
        ports_box.addWidget(_lbl('HTTP'))
        ports_box.addWidget(self.http_port_spin)
        ports_box.addSpacing(8)
        ports_box.addWidget(_lbl('Installer'))
        ports_box.addWidget(self.rpi_port_spin)
        ports_box.addStretch()

        # FTP Port + 2121 / 1337 presets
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

        # Remote Folder + /data/pkg/ & /data/nexHEN/pkgs/ presets
        self.ftp_dir_edit = QLineEdit(str(self.settings.get('lan_ftp_dir') or DEFAULT_FTP_DIR))
        self.ftp_dir_edit.setPlaceholderText('/data/pkg/')
        self.dir_pkg_btn = QPushButton('/data/pkg/')
        self.dir_pkg_btn.clicked.connect(lambda: self.ftp_dir_edit.setText(DEFAULT_FTP_DIR))
        self.dir_nexhen_btn = QPushButton('/data/nexHEN/pkgs/')
        self.dir_nexhen_btn.clicked.connect(lambda: self.ftp_dir_edit.setText(NEXHEN_FTP_DIR))
        ftp_dir_box = QHBoxLayout()
        ftp_dir_box.setContentsMargins(0, 0, 0, 0)
        ftp_dir_box.setSpacing(6)
        ftp_dir_box.addWidget(self.ftp_dir_edit, 1)
        ftp_dir_box.addWidget(self.dir_pkg_btn)
        ftp_dir_box.addWidget(self.dir_nexhen_btn)

        # Optional FTP Auth (never persisted)
        self.ftp_user_edit = QLineEdit('')
        self.ftp_user_edit.setPlaceholderText('anonymous')
        self.ftp_pass_edit = QLineEdit('')
        self.ftp_pass_edit.setEchoMode(QLineEdit.Password)
        self.ftp_pass_edit.setPlaceholderText('optional (never saved)')
        auth_box = QHBoxLayout()
        auth_box.setContentsMargins(0, 0, 0, 0)
        auth_box.setSpacing(6)
        auth_box.addWidget(self.ftp_user_edit, 1)
        auth_box.addWidget(self.ftp_pass_edit, 1)

        grid.addWidget(_lbl('Console Target:'), 0, 0)
        grid.addWidget(self.console_target_combo, 0, 1)
        grid.addWidget(_lbl('Local LAN IP:'), 0, 2)
        grid.addLayout(lan_ip_box, 0, 3)

        grid.addWidget(_lbl('Ports:'), 1, 0)
        grid.addLayout(ports_box, 1, 1)
        grid.addWidget(_lbl('FTP Port:'), 1, 2)
        grid.addLayout(ftp_port_box, 1, 3)

        grid.addWidget(_lbl('Remote Folder:'), 2, 0)
        grid.addLayout(ftp_dir_box, 2, 1)
        grid.addWidget(_lbl('FTP Login:'), 2, 2)
        grid.addLayout(auth_box, 2, 3)

        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        adv.addLayout(grid)

        # Manual URL + Copy URL row
        url_row = QHBoxLayout()
        url_row.setSpacing(8)
        self.http_url_edit = QLineEdit('')
        self.http_url_edit.setReadOnly(True)
        self.http_url_edit.setPlaceholderText('Select a .pkg to generate its direct HTTP URL')
        self.copy_url_btn = QPushButton('Copy URL')
        self.copy_url_btn.setEnabled(False)
        self.copy_url_btn.clicked.connect(self.copy_http_url)
        url_row.addWidget(_lbl('Direct URL:'))
        url_row.addWidget(self.http_url_edit, 1)
        url_row.addWidget(self.copy_url_btn)
        adv.addLayout(url_row)

        # Manual Actions Row (Test FTP, Start/Stop HTTP Server, status badges)
        manual_row = QHBoxLayout()
        manual_row.setSpacing(8)
        self.test_ftp_btn = QPushButton('Test FTP Connection')
        self.test_ftp_btn.clicked.connect(self.start_ftp_test)
        self.http_toggle_btn = QPushButton('Start HTTP Server')
        self.http_toggle_btn.clicked.connect(self.toggle_http_server)
        self.http_badge = CompatibilityBadge('Server Stopped')
        self.ftp_badge = CompatibilityBadge('FTP Idle')
        manual_row.addWidget(self.test_ftp_btn)
        manual_row.addWidget(self.http_toggle_btn)
        manual_row.addSpacing(6)
        manual_row.addWidget(self.http_badge)
        manual_row.addWidget(self.ftp_badge)
        manual_row.addStretch()
        adv.addLayout(manual_row)

        # Compact detail labels & firewall note
        self.http_stats_label = QLabel('Served: 0.0 MiB · 0 requests')
        self.http_stats_label.setStyleSheet(
            'color: #94a3b8; font-family: "Cascadia Code", "Consolas", monospace; font-size: 11px;'
        )
        self.ftp_stats_label = QLabel('FTP ready.')
        self.ftp_stats_label.setStyleSheet('color: #94a3b8; font-size: 11px;')
        stats_row = QHBoxLayout()
        stats_row.setSpacing(12)
        stats_row.addWidget(self.http_stats_label)
        stats_row.addWidget(self.ftp_stats_label, 1)
        adv.addLayout(stats_row)

        self.firewall_note = QLabel(
            'Windows Firewall note: Allow RB4DX PKGDX on Private networks when prompted so your '
            'PS4/PS5 can reach the HTTP port. Only the single selected .pkg is exposed.'
        )
        self.firewall_note.setWordWrap(True)
        self.firewall_note.setStyleSheet('color: #94a3b8; font-size: 11px;')
        adv.addWidget(self.firewall_note)

        # Compatibility aliases for any callers/tests referencing previous button names
        self.send_ftp_btn = self.primary_send_btn
        self.push_rpi_btn = self.primary_send_btn
        self.cancel_ftp_btn = self.stop_cancel_btn

        layout.addWidget(self.advanced_section)
        layout.addStretch(1)
        self.scroll_area.setWidget(container)
        outer.addWidget(self.scroll_area)

        self._update_advanced_badge()

    # --- Settings & Readiness ---

    def current_transfer_mode(self) -> str:
        return str(self.transfer_mode_combo.currentData() or 'direct')

    def current_console_target(self) -> str:
        return str(self.console_target_combo.currentData() or 'auto')

    def selected_discovered_console(self):
        ip = self.console_ip_edit.text().strip()
        if self._selected_discovered is not None and self._selected_discovered.ip == ip:
            return self._selected_discovered
        for c in self.discovered_consoles:
            if c.ip == ip:
                return c
        return None

    def collect_settings(self):
        """Persist non-sensitive LAN settings only (passwords are never stored)."""
        return {
            'lan_console_ip': self.console_ip_edit.text().strip(),
            'lan_ftp_port': int(self.ftp_port_spin.value()),
            'lan_ftp_dir': self.ftp_dir_edit.text().strip() or DEFAULT_FTP_DIR,
            'lan_http_port': int(self.http_port_spin.value()),
            'lan_rpi_port': int(self.rpi_port_spin.value()),
            'lan_transfer_mode': self.current_transfer_mode(),
            'lan_console_target': self.current_console_target(),
            'lan_auto_load_latest_build': self.auto_load_cb.isChecked(),
        }

    def _update_advanced_badge(self):
        target = self.current_console_target()
        if target == 'ps5_dpi':
            self.advanced_section.set_badge('PS5 :9090')
        elif target == 'ps4_rpi':
            self.advanced_section.set_badge('PS4 :12800')
        elif (int(self.http_port_spin.value()) != DEFAULT_HTTP_PORT
              or int(self.ftp_port_spin.value()) != DEFAULT_FTP_PORT
              or (self.ftp_dir_edit.text().strip() or DEFAULT_FTP_DIR) != DEFAULT_FTP_DIR):
            self.advanced_section.set_badge('Custom')
        else:
            self.advanced_section.set_badge('')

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
        mode = self.current_transfer_mode()

        self.scan_lan_btn.setText('Cancel Scan' if scan_busy else 'Scan LAN')
        self.scan_lan_btn.setEnabled(not ftp_busy)
        self.test_ftp_btn.setEnabled(has_ip and not ftp_busy and not test_busy)

        if mode == 'ftp':
            self.primary_send_btn.setText('Send via FTP')
            self.primary_send_btn.setEnabled(has_pkg and has_ip and not ftp_busy and not test_busy)
        else:
            self.primary_send_btn.setText('Install on Console')
            self.primary_send_btn.setEnabled(has_pkg and has_ip and not ftp_busy and not rpi_busy)

        self.stop_cancel_btn.setEnabled(ftp_busy or http_running or scan_busy)
        self.http_toggle_btn.setEnabled(has_pkg or http_running)
        self.http_toggle_btn.setText('Stop HTTP Server' if http_running else 'Start HTTP Server')
        self.copy_url_btn.setEnabled(bool(self.http_url_edit.text().strip()))
        self.http_port_spin.setEnabled(not http_running)
        self._update_advanced_badge()
        if emit_readiness:
            self.readiness_changed.emit()

    def _on_transfer_mode_changed(self):
        self.settings_changed.emit()
        self.refresh_readiness()

    def _on_console_target_changed(self):
        target = self.current_console_target()
        if target == 'ps5_dpi' and self.rpi_port_spin.value() == DEFAULT_RPI_PORT:
            self.rpi_port_spin.setValue(DEFAULT_PS5_DPI_PORT)
        elif target == 'ps4_rpi' and self.rpi_port_spin.value() == DEFAULT_PS5_DPI_PORT:
            self.rpi_port_spin.setValue(DEFAULT_RPI_PORT)
        self._update_advanced_badge()
        self.settings_changed.emit()

    def _on_target_changed(self):
        self.console_ip_changed.emit(self.console_ip_edit.text().strip())
        self.refresh_readiness()

    def set_console_ip(self, ip: str, *, ftp_port: int | None = None):
        """Sync Console IP (and optional FTP port) from another tab without signal loops."""
        cleaned = str(ip or '').strip()
        if cleaned != self.console_ip_edit.text().strip():
            self.console_ip_edit.blockSignals(True)
            self.console_ip_edit.setText(cleaned)
            self.console_ip_edit.blockSignals(False)
            self._auto_refresh_lan_ip_if_allowed(cleaned)
        if ftp_port is not None and int(ftp_port) != int(self.ftp_port_spin.value()):
            self.ftp_port_spin.setValue(int(ftp_port))
        self.refresh_readiness(emit_readiness=False)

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
        self._selected_discovered = console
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
        self._http_transfer_completed = False
        self._active_rpi_task_id = ''
        self._last_rpi_progress = None

        self.pkg_drop.set_filled(True)
        self.pkg_label.setText(pkg.name)
        self.pkg_label.setStyleSheet('color: #f8fafc; font-weight: 600;')
        self.pkg_label.setToolTip(str(pkg))
        self.clear_pkg_btn.setVisible(True)

        self.pkg_meta_label.setText(format_lan_pkg_meta_line(pkg, self.selected_pkg_info))
        self.pkg_meta_label.setVisible(True)
        self.inline_progress_bar.setRange(0, 100)
        self.inline_progress_bar.setValue(0)
        self.inline_progress_bar.setFormat('Ready')
        self.inline_telemetry_label.setText(
            f'Ready: {pkg.name} ({format_byte_size(pkg.stat().st_size)})'
        )
        self.transfer_badge.set_state('idle', 'Ready')
        self._update_http_url_preview()
        self.refresh_readiness()

    def clear_selected_pkg(self):
        if self._http_server is not None and self._http_server.is_running:
            self.stop_http_server()
        self.selected_pkg_path = None
        self.selected_pkg_info = None
        self._http_transfer_completed = False
        self._active_rpi_task_id = ''
        self.pkg_drop.set_filled(False)
        self.pkg_label.setText('Drop a .pkg here, click Browse..., or click Load Latest Build')
        self.pkg_label.setStyleSheet('color: #94a3b8; font-size: 12px;')
        self.pkg_label.setToolTip('')
        self.pkg_meta_label.setVisible(False)
        self.clear_pkg_btn.setVisible(False)
        self.http_url_edit.clear()
        self.inline_progress_bar.setRange(0, 100)
        self.inline_progress_bar.setValue(0)
        self.inline_progress_bar.setFormat('Idle')
        self.inline_telemetry_label.setText('Select a .pkg and Console IP, then click Install on Console.')
        self.transfer_badge.set_state('idle', 'Idle')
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
            port = int(self.http_port_spin.value())
            url = f'http://{lan_ip}:{port}/{quote(self.selected_pkg_path.name, safe="")}'
        self.http_url_edit.setText(url)
        self.refresh_readiness()

    # --- Primary Unified Action & Stop/Cancel ---

    def start_primary_action(self):
        if self.current_transfer_mode() == 'ftp':
            self.start_ftp_upload()
        else:
            self.start_direct_install()

    def stop_or_cancel_transfer(self):
        if self._ftp_worker is not None:
            self.cancel_ftp_upload()
        if self._scan_worker is not None:
            self.cancel_lan_scan()
        if self._http_server is not None and self._http_server.is_running:
            self.stop_http_server()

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
        self.refresh_readiness(emit_readiness=False)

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
        self.transfer_badge.set_state('warn', 'Uploading via FTP...')
        self.inline_progress_bar.setRange(0, 100)
        self.inline_progress_bar.setValue(0)
        self.inline_progress_bar.setFormat('%p%')
        self.inline_telemetry_label.setText(f'Connecting to FTP {host}:{port}...')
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
        self.refresh_readiness(emit_readiness=False)
        self._ftp_worker.start()

    def _on_ftp_progress(self, cur, tot, label):
        self.ftp_stats_label.setText(label)
        self.inline_progress_bar.setRange(0, 100)
        self.inline_progress_bar.setValue(max(0, min(100, int(cur))))
        self.inline_progress_bar.setFormat('%p%')
        self.inline_telemetry_label.setText(label)
        self.progress_changed.emit(cur, tot, label)

    def _on_ftp_done(self, res):
        msg = f'Uploaded {format_byte_size(res.bytes_sent)} in {format_eta(res.elapsed_seconds)} ({res.avg_mb_per_s:.1f} MB/s)'
        self.ftp_badge.set_state('ok', 'FTP Complete', res.remote_path)
        self.transfer_badge.set_state('ok', 'Transfer Complete', res.remote_path)
        self.ftp_stats_label.setText(msg)
        self.inline_progress_bar.setRange(0, 100)
        self.inline_progress_bar.setValue(100)
        self.inline_progress_bar.setFormat('Transfer Complete')
        self.inline_telemetry_label.setText(msg)
        self.status_message.emit(f'FTP upload complete: {res.remote_path}')
        self.task_state_changed.emit('completed', 'Transfer Complete')

    def _on_ftp_failed(self, err):
        if 'cancel' in err.lower():
            self.ftp_badge.set_state('idle', 'Canceled')
            self.transfer_badge.set_state('idle', 'Canceled')
            self.ftp_stats_label.setText('Upload canceled.')
            self.inline_progress_bar.setValue(0)
            self.inline_progress_bar.setFormat('Canceled')
            self.inline_telemetry_label.setText('FTP upload canceled.')
            self.status_message.emit('FTP upload canceled.')
            self.task_state_changed.emit('canceled', 'Canceled')
        else:
            self.ftp_badge.set_state('block', 'FTP Failed', err)
            self.transfer_badge.set_state('block', 'Transfer Failed', err)
            short = err if len(err) <= 95 else err[:92] + '...'
            self.ftp_stats_label.setText(short)
            self.inline_progress_bar.setValue(0)
            self.inline_progress_bar.setFormat('Failed')
            self.inline_telemetry_label.setText(short)
            self.error_message.emit(f'FTP upload failed: {err}')
            self.task_state_changed.emit('failed', 'Failed')

    def cancel_ftp_upload(self):
        if self._ftp_worker is not None:
            self._ftp_worker.request_cancel()
            self.ftp_stats_label.setText('Canceling FTP upload...')
            self.inline_telemetry_label.setText('Canceling FTP upload...')
            self.stop_cancel_btn.setEnabled(False)

    def _clear_ftp_worker(self):
        self._ftp_worker = None
        self.busy_changed.emit(False)
        self.refresh_readiness(emit_readiness=False)

    # --- HTTP Server & Direct Install (PS4 RPI :12800 / PS5 nexHEN DPI :9090) ---

    def start_http_server(self, *, bind_host='0.0.0.0', reset_stats=False):
        if self.selected_pkg_path is None or not self.selected_pkg_path.is_file():
            raise FileNotFoundError('Select a .pkg file before starting the HTTP server.')
        if self._http_server is not None and self._http_server.is_running:
            if reset_stats:
                self._http_server.reset_transfer_stats()
                self._http_transfer_completed = False
                self._last_rpi_progress = None
            return self._http_server.pkg_url(self.lan_ip_edit.text().strip())

        port = int(self.http_port_spin.value())
        server = SingleFilePkgServer(
            self.selected_pkg_path,
            port=port,
            bind_host=bind_host,
        )
        server.start()
        self._http_server = server
        self._http_transfer_completed = False
        self._last_rpi_progress = None
        lan_ip = self.lan_ip_edit.text().strip() or detect_local_lan_ip(self.console_ip_edit.text().strip())
        if not self.lan_ip_edit.text().strip():
            self.lan_ip_edit.setText(lan_ip)
        url = server.pkg_url(lan_ip)
        self.http_url_edit.setText(url)
        self.http_badge.set_state('ok', f'Serving on :{server.actual_port}', url)
        self.transfer_badge.set_state('ok', f'HTTP :{server.actual_port}', url)
        self.inline_progress_bar.setRange(0, 100)
        self.inline_progress_bar.setValue(0)
        self.inline_progress_bar.setFormat('Waiting for console...')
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
        self._active_rpi_task_id = ''
        self._last_rpi_progress = None
        if self._http_server is not None:
            self._http_server.stop()
            self._http_server = None
            self.log_message.emit('[HTTP] Server stopped.')
        self.http_badge.set_state('idle', 'Server Stopped')
        if self._ftp_worker is None:
            self.transfer_badge.set_state('idle', 'Idle')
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
        stats = self._http_server.get_transfer_stats()
        active_suffix = f' · {stats.active_requests} active' if stats.active_requests > 0 else ''
        self.http_stats_label.setText(
            f'Served: {format_byte_size(stats.unique_bytes_served)} / {format_byte_size(stats.total_bytes)} '
            f'· {stats.request_count} request(s){active_suffix}'
        )

        # Optionally poll PS4 RPI /api/get_task_progress every ~2s while task is active
        self._rpi_poll_tick += 1
        if (self._active_rpi_task_id
                and self._active_install_target == 'ps4_rpi'
                and not self._http_transfer_completed
                and self._rpi_poll_worker is None
                and self._rpi_poll_tick % 4 == 0):
            self._start_rpi_progress_poll()

        if self._ftp_worker is not None:
            return

        if stats.is_complete or (self._last_rpi_progress and self._last_rpi_progress.is_complete):
            if not self._http_transfer_completed:
                self._http_transfer_completed = True
                installed_msg = (
                    'Installed on console'
                    if (self._last_rpi_progress and self._last_rpi_progress.is_complete)
                    else 'Transfer Complete — check console notifications'
                )
                self.inline_progress_bar.setRange(0, 100)
                self.inline_progress_bar.setValue(100)
                self.inline_progress_bar.setFormat('Transfer Complete')
                self.transfer_badge.set_state('ok', 'Transfer Complete', installed_msg)
                self.inline_telemetry_label.setText(
                    f'100% | {format_byte_size(stats.total_bytes)} / {format_byte_size(stats.total_bytes)} | {installed_msg}'
                )
                self.log_message.emit(f'[LAN] {installed_msg} ({self.selected_pkg_path.name}).')
                self.status_message.emit(installed_msg)
                self.task_state_changed.emit('completed', 'Transfer Complete')
            return

        if stats.unique_bytes_served > 0 or stats.active_requests > 0:
            note = 'Console installing...' if self._active_install_target else 'Streaming to console...'
            line = format_http_telemetry_line(stats, state_note=note)
            self.inline_progress_bar.setRange(0, 100)
            self.inline_progress_bar.setValue(stats.percent)
            self.inline_progress_bar.setFormat('%p%')
            self.inline_telemetry_label.setText(line)
            self.transfer_badge.set_state('warn', f'Streaming ({stats.percent}%)', line)
            self.progress_changed.emit(stats.percent, 100, line)
        elif stats.running:
            self.inline_telemetry_label.setText(
                f'HTTP server ready on :{stats.port} — waiting for console to pull {self.selected_pkg_path.name}...'
            )

    def _start_rpi_progress_poll(self):
        console_ip = self.console_ip_edit.text().strip()
        task_id = self._active_rpi_task_id
        port = int(self.rpi_port_spin.value())
        querier = self._task_progress_querier

        def _task(log_cb=None, progress_cb=None, cancel_check=None):
            if querier is not None:
                return querier(console_ip, task_id, port=port)
            return query_rpi_task_progress(console_ip, task_id, port=port)

        self._rpi_poll_worker = WorkerThread(_task)
        self._rpi_poll_worker.succeeded.connect(self._on_rpi_progress_polled)
        self._rpi_poll_worker.finished.connect(self._clear_rpi_poll_worker)
        self._rpi_poll_worker.start()

    def _on_rpi_progress_polled(self, prog):
        if prog is not None:
            self._last_rpi_progress = prog

    def _clear_rpi_poll_worker(self):
        self._rpi_poll_worker = None

    def copy_http_url(self):
        url = self.http_url_edit.text().strip()
        if not url:
            return
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(url)
        self.copy_url_btn.setText('Copied!')
        self._copy_url_timer.start()

    def start_direct_install(self, *, bind_host='0.0.0.0'):
        """One-click Install on Console: auto-start HTTP server & push to PS4 (:12800) or PS5 (:9090)."""
        if self._rpi_worker is not None or self.selected_pkg_path is None:
            return
        console_ip = self.console_ip_edit.text().strip()
        if not console_ip:
            QMessageBox.warning(self, 'Console IP Required', 'Enter your PS4/PS5 Console IP address first.')
            return
        try:
            pkg_url = self.start_http_server(bind_host=bind_host, reset_stats=True)
        except Exception as exc:
            self.error_message.emit(f'Could not start HTTP server for direct install: {exc}')
            return

        discovered = self.selected_discovered_console()
        target_proto = resolve_direct_install_target(self.current_console_target(), discovered)
        self._active_install_target = target_proto
        self._active_rpi_task_id = ''
        self._last_rpi_progress = None
        self._http_transfer_completed = False

        configured_port = int(self.rpi_port_spin.value())
        if target_proto == 'ps5_dpi':
            effective_port = configured_port if configured_port != DEFAULT_RPI_PORT else DEFAULT_PS5_DPI_PORT
            proto_label = f'PS5 nexHEN/etaHEN DPI (tcp://{console_ip}:{effective_port})'
        else:
            effective_port = configured_port if configured_port != DEFAULT_PS5_DPI_PORT else DEFAULT_RPI_PORT
            proto_label = f'PS4 nexHEN/RPI (http://{console_ip}:{effective_port}/api/install)'

        self.settings_changed.emit()
        self.transfer_badge.set_state('warn', 'Sending request...')
        self.inline_telemetry_label.setText(f'Pushing PKG URL to {proto_label}...')
        self.status_message.emit(f'Pushing PKG URL to {proto_label}...')
        self.log_message.emit(f'[Direct Install] {proto_label} -> {pkg_url}')

        rpi_fn = self._rpi_pusher or push_to_remote_package_installer
        dpi_fn = self._dpi_pusher or push_to_nexhen_ps5_dpi

        def _task(log_cb=None, progress_cb=None, cancel_check=None):
            if target_proto == 'ps5_dpi':
                return dpi_fn(console_ip, pkg_url, port=effective_port)
            return rpi_fn(console_ip, pkg_url, rpi_port=effective_port)

        self._rpi_worker = WorkerThread(_task)
        self._rpi_worker.succeeded.connect(self._on_rpi_done)
        self._rpi_worker.failed.connect(self._on_rpi_failed)
        self._rpi_worker.finished.connect(self._clear_rpi_worker)
        self.refresh_readiness(emit_readiness=False)
        self._rpi_worker.start()

    def start_rpi_push(self):
        """Alias for start_direct_install()."""
        return self.start_direct_install()

    def _on_rpi_done(self, res):
        if res.ok:
            self._active_rpi_task_id = str(getattr(res, 'task_id', '') or '')
            self.log_message.emit(f'[Direct Install] {res.message}')
            self.status_message.emit(res.message)
            self.transfer_badge.set_state('ok', 'Console Installing', res.message)
            self.inline_telemetry_label.setText(f'{res.message} Streaming over HTTP...')
            self._poll_http_stats()
        else:
            self.transfer_badge.set_state('block', 'Push Failed', res.message)
            self.inline_telemetry_label.setText(res.message)
            self.error_message.emit(f'[Direct Install] {res.message}')
            self.task_state_changed.emit('failed', 'Failed')

    def _on_rpi_failed(self, err):
        self.transfer_badge.set_state('block', 'Push Failed', str(err))
        self.inline_telemetry_label.setText(f'Push failed: {err}')
        self.error_message.emit(f'[Direct Install] Push failed: {err}')
        self.task_state_changed.emit('failed', 'Failed')

    def _clear_rpi_worker(self):
        self._rpi_worker = None
        self.refresh_readiness(emit_readiness=False)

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
        if self._rpi_poll_worker is not None:
            self._rpi_poll_worker.wait(500)
