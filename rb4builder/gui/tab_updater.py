"""Tab 1 — Clean 1-PKG RB4DX Updater workflow (Stock Merged or Already-Patched RB4DX PKG)."""
from pathlib import Path
import os
import threading
from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFileDialog, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QMessageBox, QPushButton, QScrollArea, QVBoxLayout, QWidget,
)
from ..common import ROOT
from .byo import check_toolchain_cache_readiness, is_packager_installed
from .inspector import (
    PROFILES, can_safely_replace_in_place, evaluate_compatibility,
    format_pkg_summary, inspect_pkg_file, pinned_plugin_commit,
    resolve_profile_for_pkgs,
)
from .lan_sender import (
    DEFAULT_FTP_PORT, discover_consoles_on_lan, find_newest_pkg_in_path,
    format_discovered_console, format_eta,
)
from .preflight import (
    check_workspace_disk_space, confirm_disk_space_or_warn, estimate_rb4dx_update_required_bytes,
)
from .rb4dx_nightly import download_nightly_rb4dx_to_inputs
from .rb4dx_sync import (
    check_download_and_sync_to_console, check_nightly_update_status,
)
from .universal import get_compiled_eboot_cache, run_rb4dx_updater_task
from .updater import (
    check_github_updates, download_nightly_asset, load_nightly_cache_meta,
)
from .widgets import (
    CollapsibleSection, CompatibilityBadge, DropZoneFrame, WorkerThread,
    format_byte_size, show_error_dialog,
)


class UpdaterTab(QWidget):
    log_message = Signal(str)
    warning_message = Signal(str)
    status_message = Signal(str)
    error_message = Signal(str)
    progress_changed = Signal(int, int, str)
    task_state_changed = Signal(str, str)
    readiness_changed = Signal()
    busy_changed = Signal(bool)
    settings_changed = Signal()
    deluxe_source_changed = Signal(str, str)  # (path, nightly_badge_text)
    console_ip_changed = Signal(str)
    jump_to_merger_requested = Signal()
    build_pkg_created = Signal(str)
    send_to_lan_requested = Signal(str)

    def __init__(
        self,
        settings,
        *,
        app_root=None,
        nightly_downloader=None,
        readiness_provider=None,
        sync_runner=None,
        lan_scanner=None,
        nightly_status_checker=None,
        confirm_close_cb=None,
        parent=None,
    ):
        super().__init__(parent)
        self.settings = settings
        self._app_root = Path(app_root) if app_root is not None else None
        self._nightly_downloader = nightly_downloader
        self._readiness_provider = readiness_provider
        self._sync_runner = sync_runner
        self._lan_scanner = lan_scanner
        self._nightly_status_checker = nightly_status_checker
        self._confirm_close_cb = confirm_close_cb
        self.pkg_info = None
        self.deluxe_path = None
        self.latest_ps4_asset = None
        self.plugin_upstream_changed = False
        self.last_output_dir = None
        self.last_output_pkg = None
        self._build_warnings = []
        self._worker = None
        self._update_worker = None
        self._download_worker = None
        self._sync_worker = None
        self._sync_scan_worker = None
        self._sync_scan_cancel = None
        self._launch_check_worker = None
        self._last_sync_result = None

        self._build_ui()
        self._restore_saved_inputs()

    def _effective_root(self):
        return self._app_root if self._app_root is not None else ROOT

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
        layout.setContentsMargins(16, 14, 16, 12)
        layout.setSpacing(12)

        # Section 1: Single Saved Merged RB4 v02.21 PKG Slot
        self.pkg_drop = DropZoneFrame(accept_dirs=False, extensions={'.pkg'})
        self.pkg_drop.paths_dropped.connect(self._on_pkg_dropped)

        pkg_top = QHBoxLayout()
        pkg_top.setSpacing(8)
        pkg_title = QLabel('Merged RB4 v02.21 PKG')
        pkg_title.setStyleSheet('font-weight: 700; color: #f8fafc;')
        self.compat_badge = CompatibilityBadge('Awaiting PKG')
        self.browse_pkg_btn = QPushButton('Browse')
        self.browse_pkg_btn.clicked.connect(self._browse_pkg)
        self.clear_pkg_btn = QPushButton('×')
        self.clear_pkg_btn.setObjectName('ClearButton')
        self.clear_pkg_btn.setVisible(False)
        self.clear_pkg_btn.clicked.connect(self._clear_pkg)
        pkg_top.addWidget(pkg_title)
        pkg_top.addSpacing(6)
        pkg_top.addWidget(self.compat_badge)
        pkg_top.addStretch()
        pkg_top.addWidget(self.browse_pkg_btn)
        pkg_top.addWidget(self.clear_pkg_btn)
        self.pkg_drop._layout.addLayout(pkg_top)

        self.pkg_file_label = QLabel('Drop a stock merged RB4 v02.21 PKG or an already-built RB4DX PKG here (saved for future updates)')
        self.pkg_file_label.setStyleSheet('color: #94a3b8; font-size: 12px;')
        self.pkg_file_label.setWordWrap(True)
        self.pkg_drop._layout.addWidget(self.pkg_file_label)

        self.pkg_summary_label = QLabel('')
        self.pkg_summary_label.setStyleSheet('color: #7dd3fc; font-size: 12px; font-weight: 600;')
        self.pkg_summary_label.setVisible(False)
        self.pkg_drop._layout.addWidget(self.pkg_summary_label)

        self.plugin_warn_label = QLabel('')
        self.plugin_warn_label.setStyleSheet('color: #fcd34d; font-size: 12px;')
        self.plugin_warn_label.setWordWrap(True)
        self.plugin_warn_label.setVisible(False)
        self.pkg_drop._layout.addWidget(self.plugin_warn_label)

        layout.addWidget(self.pkg_drop)

        # Section 2: RB4DX Nightly Assets
        dx_card = QFrame()
        dx_card.setObjectName('Card')
        dx_layout = QVBoxLayout(dx_card)
        dx_layout.setContentsMargins(12, 10, 12, 10)
        dx_layout.setSpacing(8)

        self.deluxe_drop = DropZoneFrame(accept_dirs=True, extensions={'.zip'})
        self.deluxe_drop.paths_dropped.connect(self._on_deluxe_dropped)
        dx_top = QHBoxLayout()
        dx_top.setSpacing(6)
        dx_title = QLabel('RB4DX Nightly')
        dx_title.setStyleSheet('font-weight: 700; color: #f8fafc;')
        self.deluxe_file_label = QLabel('Drop local RB4DX-PS4.zip or click Get Nightly')
        self.deluxe_file_label.setStyleSheet('color: #94a3b8; font-size: 12px;')
        self.dx_nightly_badge = CompatibilityBadge('')
        self.dx_nightly_badge.setVisible(False)
        self.get_nightly_btn = QPushButton('Get Nightly')
        self.get_nightly_btn.setToolTip('Download latest RB4DX-PS4.zip from GitHub Releases into inputs/RB4DX-PS4.zip')
        self.get_nightly_btn.clicked.connect(self.start_get_nightly)
        self.browse_dx_zip_btn = QPushButton('Browse ZIP')
        self.browse_dx_zip_btn.clicked.connect(self._browse_deluxe_zip)
        self.browse_dx_dir_btn = QPushButton('Folder')
        self.browse_dx_dir_btn.clicked.connect(self._browse_deluxe_dir)
        self.clear_dx_btn = QPushButton('×')
        self.clear_dx_btn.setObjectName('ClearButton')
        self.clear_dx_btn.setVisible(False)
        self.clear_dx_btn.clicked.connect(self._clear_deluxe)
        dx_top.addWidget(dx_title)
        dx_top.addSpacing(8)
        dx_top.addWidget(self.deluxe_file_label, 1)
        dx_top.addWidget(self.dx_nightly_badge)
        dx_top.addWidget(self.get_nightly_btn)
        dx_top.addWidget(self.browse_dx_zip_btn)
        dx_top.addWidget(self.browse_dx_dir_btn)
        dx_top.addWidget(self.clear_dx_btn)
        self.deluxe_drop._layout.addLayout(dx_top)
        dx_layout.addWidget(self.deluxe_drop)

        upd_row = QHBoxLayout()
        upd_row.setSpacing(8)
        self.check_updates_btn = QPushButton('Check for Updates')
        self.check_updates_btn.clicked.connect(self._check_updates)
        self.download_nightly_btn = QPushButton('Download Latest')
        self.download_nightly_btn.setEnabled(False)
        self.download_nightly_btn.clicked.connect(self._download_latest_nightly)
        self.nightly_status_label = QLabel('Checks GitHub rolling nightly (never auto-downloads).')
        self.nightly_status_label.setStyleSheet('color: #94a3b8; font-size: 12px;')
        upd_row.addWidget(self.check_updates_btn)
        upd_row.addWidget(self.download_nightly_btn)
        upd_row.addWidget(self.nightly_status_label, 1)
        dx_layout.addLayout(upd_row)
        layout.addWidget(dx_card)

        # Section 3: Primary Action Row + Replace Guard + Rivals Note
        act_row = QHBoxLayout()
        act_row.setSpacing(10)
        self.build_btn = QPushButton('Update RB4DX PKG')
        self.build_btn.setObjectName('PrimaryButton')
        self.build_btn.clicked.connect(self._start_update)
        self.cancel_btn = QPushButton('Cancel')
        self.cancel_btn.setObjectName('DangerButton')
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self._cancel_build)
        self.replace_cb = QCheckBox('Replace existing RB4DX PKG after verification')
        self.replace_cb.setChecked(bool(self.settings.get('replace_existing_pkg', False)))
        self.open_out_btn = QPushButton('Open Output Folder')
        self.open_out_btn.setEnabled(False)
        self.open_out_btn.clicked.connect(self._open_output)
        self.send_to_lan_btn = QPushButton('Send to LAN')
        self.send_to_lan_btn.setEnabled(False)
        self.send_to_lan_btn.setToolTip('Load the built PKG into LAN Sender and switch to the LAN Sender tab')
        self.send_to_lan_btn.clicked.connect(self._send_to_lan)
        act_row.addWidget(self.build_btn)
        act_row.addWidget(self.cancel_btn)
        act_row.addSpacing(8)
        act_row.addWidget(self.replace_cb)
        act_row.addStretch()
        act_row.addWidget(self.open_out_btn)
        act_row.addWidget(self.send_to_lan_btn)
        layout.addLayout(act_row)

        rivals_note = QLabel(
            'Rivals Expansion (RBEXPANSIONPACK1) is installed once separately on console and persists across RB4DX game updates.'
        )
        rivals_note.setStyleSheet('color: #64748b; font-size: 11px;')
        rivals_note.setWordWrap(True)
        layout.addWidget(rivals_note)

        self.warning_banner = QLabel('')
        self.warning_banner.setStyleSheet(
            'background-color: #451a03; color: #fcd34d; border: 1px solid #f59e0b; '
            'border-radius: 6px; padding: 6px 10px; font-size: 12px;'
        )
        self.warning_banner.setWordWrap(True)
        self.warning_banner.setVisible(False)
        layout.addWidget(self.warning_banner)

        # Section 4: Collapsed Advanced Build Options Drawer (closed by default)
        self.advanced_section = CollapsibleSection(
            'Advanced Build Options', collapsed=not bool(self.settings.get('advanced_open', False))
        )
        adv = self.advanced_section.body_layout

        adv_row1 = QHBoxLayout()
        adv_row1.setSpacing(8)
        adv_row1.addWidget(QLabel('Profile:'))
        self.profile_combo = QComboBox()
        for key, prof in PROFILES.items():
            self.profile_combo.addItem(prof['label'], key)
        pidx = self.profile_combo.findData(self.settings.get('profile_id', 'us-02.21'))
        if pidx >= 0:
            self.profile_combo.setCurrentIndex(pidx)
        self.profile_combo.currentIndexChanged.connect(self._refresh_state)
        adv_row1.addWidget(self.profile_combo, 1)
        self.plugin_status_badge = CompatibilityBadge(f'Plugin: {pinned_plugin_commit()[:7]}')
        adv_row1.addWidget(self.plugin_status_badge)
        adv.addLayout(adv_row1)

        adv_row2 = QHBoxLayout()
        adv_row2.setSpacing(8)
        adv_row2.addWidget(QLabel('orbis-pub-cmd.exe:'))
        self.packager_edit = QLineEdit(self.settings.get('last_packager', str(ROOT / 'inputs/tools/orbis-pub-cmd.exe')))
        adv_row2.addWidget(self.packager_edit, 1)
        browse_tool = QPushButton('Browse')
        browse_tool.clicked.connect(self._browse_packager)
        adv_row2.addWidget(browse_tool)
        adv.addLayout(adv_row2)

        adv_row3 = QHBoxLayout()
        adv_row3.setSpacing(14)
        self.keep_staging_cb = QCheckBox('Keep extracted game staging cache (~11 GB) for fast asset-only repacks')
        self.keep_staging_cb.setChecked(bool(self.settings.get('keep_staging_cache', False)))
        self.keep_staging_cb.toggled.connect(self._update_advanced_badge)
        adv_row3.addWidget(self.keep_staging_cb)
        adv_row3.addStretch()
        adv.addLayout(adv_row3)

        adv_row4 = QHBoxLayout()
        adv_row4.setSpacing(14)
        self.standalone_app_cb = QCheckBox('Standalone App (--standalone-app)')
        self.standalone_app_cb.setChecked(bool(self.settings.get('standalone_app', True)))
        self.standalone_app_cb.toggled.connect(self._update_advanced_badge)
        self.allow_sfo_mismatch_cb = QCheckBox('Allow SFO Mismatch (--allow-sfo-mismatch)')
        self.allow_sfo_mismatch_cb.setChecked(bool(self.settings.get('allow_sfo_mismatch', False)))
        self.allow_sfo_mismatch_cb.toggled.connect(self._update_advanced_badge)
        self.keep_redundant_files_cb = QCheckBox('Keep Redundant Files (--keep-redundant-files)')
        self.keep_redundant_files_cb.setChecked(bool(self.settings.get('keep_redundant_files', False)))
        self.keep_redundant_files_cb.toggled.connect(self._update_advanced_badge)
        adv_row4.addWidget(self.standalone_app_cb)
        adv_row4.addWidget(self.allow_sfo_mismatch_cb)
        adv_row4.addWidget(self.keep_redundant_files_cb)
        adv_row4.addStretch()
        adv.addLayout(adv_row4)

        self.eboot_cache_label = QLabel('')
        self.eboot_cache_label.setStyleSheet('color: #94a3b8; font-size: 11px;')
        adv.addWidget(self.eboot_cache_label)
        layout.addWidget(self.advanced_section)

        # Section 5: Compact Live Console Sync (No Re-Merge) Card
        sync_card = QFrame()
        sync_card.setObjectName('Card')
        sync_layout = QVBoxLayout(sync_card)
        sync_layout.setContentsMargins(12, 10, 12, 10)
        sync_layout.setSpacing(8)

        sync_hdr = QHBoxLayout()
        sync_hdr.setSpacing(8)
        sync_title = QLabel('Live Console Sync (No Re-Merge)')
        sync_title.setStyleSheet('font-weight: 700; color: #f8fafc;')
        self.sync_status_badge = CompatibilityBadge('Not synced yet')
        sync_hdr.addWidget(sync_title)
        sync_hdr.addSpacing(6)
        sync_hdr.addWidget(self.sync_status_badge)
        sync_hdr.addStretch()
        sync_layout.addLayout(sync_hdr)

        sync_desc = QLabel(
            'Push changed RB4DX Nightly assets directly to your PS4/PS5 over FTP '
            '(Standalone /data/RB4DX/override/ or GoldHEN/nexHEN plugin mode) without re-merging.'
        )
        sync_desc.setStyleSheet('color: #94a3b8; font-size: 11px;')
        sync_desc.setWordWrap(True)
        sync_layout.addWidget(sync_desc)

        sync_row = QHBoxLayout()
        sync_row.setSpacing(8)
        ip_lbl = QLabel('Console IP:')
        ip_lbl.setStyleSheet('color: #94a3b8; font-size: 12px; font-weight: 600;')
        saved_ip = str(self.settings.get('lan_console_ip') or self.settings.get('ps5_ip') or '').strip()
        self.sync_ip_edit = QLineEdit(saved_ip)
        self.sync_ip_edit.setPlaceholderText('e.g. 192.168.1.50 (synced with LAN Sender)')
        self.sync_ip_edit.textChanged.connect(self._on_sync_ip_changed)
        self.sync_scan_btn = QPushButton('Scan LAN')
        self.sync_scan_btn.setToolTip('On-demand scan for PS4 / PS5 consoles on your local LAN')
        self.sync_scan_btn.clicked.connect(self._on_sync_scan_clicked)
        self.sync_btn = QPushButton('Check && Sync to Console')
        self.sync_btn.setObjectName('PrimaryButton')
        self.sync_btn.setToolTip('Check GitHub for newer RB4DX Nightly and FTP-sync only changed assets')
        self.sync_btn.clicked.connect(self.start_console_sync)
        self.sync_cancel_btn = QPushButton('Cancel')
        self.sync_cancel_btn.setObjectName('DangerButton')
        self.sync_cancel_btn.setEnabled(False)
        self.sync_cancel_btn.clicked.connect(self._cancel_sync)
        sync_row.addWidget(ip_lbl)
        sync_row.addWidget(self.sync_ip_edit, 1)
        sync_row.addWidget(self.sync_scan_btn)
        sync_row.addWidget(self.sync_btn)
        sync_row.addWidget(self.sync_cancel_btn)
        sync_layout.addLayout(sync_row)

        # Inline advisory / update banner (hidden unless update detected or PRX binary changed)
        self.sync_advisory_frame = QFrame()
        self.sync_advisory_frame.setStyleSheet(
            'QFrame { background-color: #451a03; border: 1px solid #f59e0b; border-radius: 6px; }'
        )
        adv_banner_row = QHBoxLayout(self.sync_advisory_frame)
        adv_banner_row.setContentsMargins(10, 6, 10, 6)
        adv_banner_row.setSpacing(8)
        self.sync_advisory_label = QLabel('')
        self.sync_advisory_label.setStyleSheet('color: #fcd34d; font-size: 12px; border: none; background: transparent;')
        self.sync_advisory_label.setWordWrap(True)
        self.jump_to_merger_btn = QPushButton('Open Game Merger')
        self.jump_to_merger_btn.setVisible(False)
        self.jump_to_merger_btn.clicked.connect(self.jump_to_merger_requested.emit)
        adv_banner_row.addWidget(self.sync_advisory_label, 1)
        adv_banner_row.addWidget(self.jump_to_merger_btn)
        self.sync_advisory_frame.setVisible(False)
        sync_layout.addWidget(self.sync_advisory_frame)

        # Collapsed Advanced Sync Options drawer
        self.sync_advanced_section = CollapsibleSection('Advanced Sync Options', collapsed=True)
        sadv = self.sync_advanced_section.body_layout

        smode_row = QHBoxLayout()
        smode_row.setSpacing(8)
        smode_lbl = QLabel('Sync Mode:')
        smode_lbl.setStyleSheet('color: #94a3b8; font-size: 12px; font-weight: 600;')
        self.sync_mode_combo = QComboBox()
        self.sync_mode_combo.addItem('Auto (Detect Console Layout)', 'auto')
        self.sync_mode_combo.addItem('Standalone Override (/data/RB4DX/override/)', 'standalone_override')
        self.sync_mode_combo.addItem('HEN Plugin (/data/GoldHEN/RB4DX/)', 'hen_plugin')
        saved_sync_mode = str(self.settings.get('rb4dx_sync_mode') or 'auto').strip().lower()
        sm_idx = self.sync_mode_combo.findData(saved_sync_mode)
        if sm_idx >= 0:
            self.sync_mode_combo.setCurrentIndex(sm_idx)
        self.sync_mode_combo.currentIndexChanged.connect(self._on_sync_option_changed)
        smode_row.addWidget(smode_lbl)
        smode_row.addWidget(self.sync_mode_combo, 1)
        sadv.addLayout(smode_row)

        self.auto_check_nightly_cb = QCheckBox('Check for RB4DX Nightly updates on launch (opt-in)')
        self.auto_check_nightly_cb.setChecked(bool(self.settings.get('rb4dx_auto_check_nightly', False)))
        self.auto_check_nightly_cb.toggled.connect(self._on_sync_option_changed)
        sadv.addWidget(self.auto_check_nightly_cb)

        sflags_row = QHBoxLayout()
        sflags_row.setSpacing(14)
        self.force_full_sync_cb = QCheckBox('Force full asset resync')
        self.force_full_sync_cb.setChecked(False)
        self.force_full_sync_cb.toggled.connect(self._update_sync_advanced_badge)
        self.remove_obsolete_sync_cb = QCheckBox('Remove obsolete synced files')
        self.remove_obsolete_sync_cb.setChecked(False)
        self.remove_obsolete_sync_cb.toggled.connect(self._update_sync_advanced_badge)
        sflags_row.addWidget(self.force_full_sync_cb)
        sflags_row.addWidget(self.remove_obsolete_sync_cb)
        sflags_row.addStretch()
        sadv.addLayout(sflags_row)

        sync_layout.addWidget(self.sync_advanced_section)
        layout.addWidget(sync_card)
        layout.addStretch()

        self.scroll_area.setWidget(container)
        outer.addWidget(self.scroll_area)
        self._refresh_sync_badge()

    def _restore_saved_inputs(self):
        base = self._effective_root()
        saved_pkg = self.settings.get('saved_rb4_pkg') or ''
        if saved_pkg and Path(saved_pkg).is_file():
            self._set_pkg(Path(saved_pkg), silent=True)
        elif (base / 'inputs/update.pkg').is_file():
            self._set_pkg(base / 'inputs/update.pkg', silent=True)

        saved_dx = self.settings.get('saved_deluxe_source') or ''
        if saved_dx and Path(saved_dx).exists():
            self._set_deluxe(Path(saved_dx), emit_sync=False)
        elif (base / 'inputs/RB4DX-PS4.zip').is_file():
            self._set_deluxe(base / 'inputs/RB4DX-PS4.zip', emit_sync=False)

        self._refresh_eboot_cache_label()
        self._refresh_state()

    def _is_setup_ready(self) -> bool:
        if self._readiness_provider is not None:
            status = self._readiness_provider()
            if status is not None:
                return bool(status.packager.ready and status.toolchain.ready)
        root = self._effective_root()
        packager = self.packager_edit.text().strip() if hasattr(self, 'packager_edit') else self.settings.get('last_packager')
        return bool(
            is_packager_installed(root=root, configured_path=packager)
            and check_toolchain_cache_readiness(root=root).ready
        )

    def get_readiness_prompt(self) -> tuple[str, bool]:
        if not self._is_setup_ready():
            return ('Setup Required', False)
        if self.pkg_info is None:
            return ('Select Update PKG', False)
        if self.pkg_info.role in ('base', 'update'):
            return ('Use Game Merger First', False)
        if self.deluxe_path is None:
            return ('Select or Download RB4DX', False)
        res = evaluate_compatibility('rb4dx_standalone', [self.pkg_info], self.current_profile())
        if res.level not in ('ok', 'warn'):
            return (res.badge or 'Incompatible PKG', False)
        return ('Ready to Build', True)

    def refresh_readiness(self):
        """Re-evaluate readiness and button states after first-time setup or BYO packager import."""
        self._refresh_eboot_cache_label()
        self._refresh_state()

    def _refresh_eboot_cache_label(self):
        cached = get_compiled_eboot_cache()
        if cached:
            self.eboot_cache_label.setText(
                f"Compiled eboot.bin cache (~30 MB): Ready ({cached['output_sha256'][:12]}… · commit {cached['plugin_commit'][:7]})"
            )
        else:
            self.eboot_cache_label.setText(
                'Compiled eboot.bin cache (~30 MB): Populated automatically on first build.'
            )

    def current_profile(self):
        return self.profile_combo.currentData()

    def collect_settings(self):
        return {
            'saved_rb4_pkg': str(self.pkg_info.path) if self.pkg_info else '',
            'saved_deluxe_source': str(self.deluxe_path) if self.deluxe_path else '',
            'profile_id': self.current_profile(),
            'last_packager': self.packager_edit.text().strip(),
            'keep_staging_cache': self.keep_staging_cb.isChecked(),
            'replace_existing_pkg': self.replace_cb.isChecked() if self.replace_cb.isEnabled() else False,
            'standalone_app': self.standalone_app_cb.isChecked(),
            'allow_sfo_mismatch': self.allow_sfo_mismatch_cb.isChecked(),
            'keep_redundant_files': self.keep_redundant_files_cb.isChecked(),
            'advanced_open': self.advanced_section.is_expanded(),
            'rb4dx_auto_check_nightly': self.auto_check_nightly_cb.isChecked(),
            'rb4dx_sync_mode': str(self.sync_mode_combo.currentData() or 'auto'),
            'rb4dx_last_synced_tag': str(self.settings.get('rb4dx_last_synced_tag') or ''),
            'rb4dx_last_synced_published_at': str(self.settings.get('rb4dx_last_synced_published_at') or ''),
        }

    def _set_pkg(self, path, silent=False):
        if path is None:
            self.pkg_info = None
            self.pkg_drop.set_filled(False)
            self.pkg_file_label.setText(
                'Drop a stock merged RB4 v02.21 PKG or an already-built RB4DX PKG here (saved for future updates)'
            )
            self.pkg_file_label.setStyleSheet('color: #94a3b8; font-size: 12px;')
            self.pkg_summary_label.setVisible(False)
            self.clear_pkg_btn.setVisible(False)
            self._refresh_state()
            return

        info = inspect_pkg_file(path)
        self.pkg_info = info
        self.pkg_drop.set_filled(True)
        self.pkg_file_label.setText(info.path.name)
        self.pkg_file_label.setStyleSheet('color: #f8fafc; font-weight: 600;')
        self.pkg_file_label.setToolTip(str(info.path))
        self.pkg_summary_label.setText(format_pkg_summary(info))
        self.pkg_summary_label.setVisible(True)
        self.clear_pkg_btn.setVisible(True)
        self.settings['last_game_dir'] = str(info.path.parent)
        self.settings['saved_rb4_pkg'] = str(info.path)
        matched_profile = resolve_profile_for_pkgs([info], fallback=self.current_profile())
        if matched_profile != self.current_profile():
            pidx = self.profile_combo.findData(matched_profile)
            if pidx >= 0:
                self.profile_combo.blockSignals(True)
                self.profile_combo.setCurrentIndex(pidx)
                self.profile_combo.blockSignals(False)
                self.settings['profile_id'] = matched_profile
        if not silent:
            self.log_message.emit(f'Loaded {info.path.name}: {format_pkg_summary(info)}')
            if info.role in ('base', 'update'):
                self.status_message.emit('Separate Base/Update PKG detected — use Tab 2 (Game Merger) to merge first.')
        self._refresh_state()

    def _update_advanced_badge(self):
        non_default = (
            (not self.standalone_app_cb.isChecked())
            or self.allow_sfo_mismatch_cb.isChecked()
            or self.keep_redundant_files_cb.isChecked()
            or self.keep_staging_cb.isChecked()
        )
        self.advanced_section.set_badge('Custom' if non_default else '')

    def _refresh_state(self, *, emit_readiness=True):
        self._update_advanced_badge()
        # Evaluate compatibility for single standalone RB4DX workflow
        if self.pkg_info is None:
            self.compat_badge.set_state('idle', 'Awaiting PKG', 'Drop a merged RB4 v02.21 PKG.')
            can_build = False
        elif self.pkg_info.role in ('base', 'update'):
            self.compat_badge.set_state(
                'warn', 'Use Tab 2 (Game Merger)',
                'This is an unmerged Base or Update PKG. Merge Base + Update in Tab 2 first.'
            )
            can_build = False
        else:
            res = evaluate_compatibility('rb4dx_standalone', [self.pkg_info], self.current_profile())
            badge_txt = (
                'Ready · Asset-Only Repack'
                if (res.level == 'ok' and self.pkg_info.rb4dx_kind == 'rb4dx_patched')
                else ('Ready · Stock Merged' if res.level == 'ok' else res.badge)
            )
            self.compat_badge.set_state(res.level, badge_txt, res.detail)
            can_build = res.level in ('ok', 'warn') and self.deluxe_path is not None and self._worker is None

        # Safe-overwrite guard: disabled on stock unpatched PKGs
        allow_replace, replace_tip = can_safely_replace_in_place(self.pkg_info)
        self.replace_cb.setEnabled(allow_replace)
        self.replace_cb.setToolTip(replace_tip)
        if not allow_replace:
            self.replace_cb.setChecked(False)

        # Plugin-change warning when input is already-patched RB4DX
        if self.plugin_upstream_changed and self.pkg_info and self.pkg_info.rb4dx_kind == 'rb4dx_patched':
            self.plugin_warn_label.setText(
                'Upstream RB4DX-Plugin code changed — asset-only repack keeps the existing eboot.bin; '
                'select a stock v02.21 PKG to recompile if you update the pinned plugin.'
            )
            self.plugin_warn_label.setVisible(True)
        else:
            self.plugin_warn_label.setVisible(False)

        busy = (
            self._worker is not None
            or self._download_worker is not None
            or self._sync_worker is not None
        )
        scan_busy = self._sync_scan_worker is not None
        self.get_nightly_btn.setEnabled(not busy)
        self.browse_dx_zip_btn.setEnabled(not busy)
        self.browse_dx_dir_btn.setEnabled(not busy)
        self.build_btn.setEnabled(can_build and not busy)
        self.sync_btn.setEnabled(not busy and not scan_busy)
        self.sync_scan_btn.setText('Cancel Scan' if scan_busy else 'Scan LAN')
        self.sync_scan_btn.setEnabled(not busy)
        self.sync_cancel_btn.setEnabled(self._sync_worker is not None)
        self._update_sync_advanced_badge()
        if emit_readiness:
            self.readiness_changed.emit()

    def _on_pkg_dropped(self, paths):
        if paths:
            self._set_pkg(paths[0])

    def _browse_pkg(self):
        start_dir = self.settings.get('last_game_dir', str(ROOT / 'inputs'))
        path, _ = QFileDialog.getOpenFileName(
            self, 'Select Merged RB4 v02.21 PKG', start_dir, 'PS4 Packages (*.pkg)'
        )
        if path:
            self._set_pkg(Path(path))

    def _clear_pkg(self):
        self._set_pkg(None)

    def _set_deluxe(self, path, *, nightly_badge='', emit_sync=True):
        self.deluxe_path = Path(path) if path else None
        if self.deluxe_path is None:
            self.deluxe_drop.set_filled(False)
            self.deluxe_file_label.setText('Drop local RB4DX-PS4.zip or click Get Nightly')
            self.deluxe_file_label.setStyleSheet('color: #94a3b8; font-size: 12px;')
            self.dx_nightly_badge.setVisible(False)
            self.clear_dx_btn.setVisible(False)
        else:
            self.deluxe_drop.set_filled(True)
            size_txt = f' ({self.deluxe_path.stat().st_size / (1024**2):.0f} MiB)' if self.deluxe_path.is_file() else ' (folder)'
            self.deluxe_file_label.setText(self.deluxe_path.name + size_txt)
            self.deluxe_file_label.setStyleSheet('color: #f8fafc; font-weight: 600;')
            self.deluxe_file_label.setToolTip(str(self.deluxe_path))
            self.settings['saved_deluxe_source'] = str(self.deluxe_path)
            if nightly_badge:
                self.dx_nightly_badge.set_state('ok', nightly_badge, str(self.deluxe_path))
                self.dx_nightly_badge.setVisible(True)
            else:
                self.dx_nightly_badge.setVisible(False)
            self.clear_dx_btn.setVisible(True)
        self._refresh_state()
        if emit_sync and self.deluxe_path is not None:
            self.deluxe_source_changed.emit(str(self.deluxe_path), nightly_badge)

    def apply_external_deluxe_source(self, path, nightly_badge=''):
        """Sync RB4DX ZIP selection from Game Merger tab without re-emitting signal."""
        if path and Path(path).exists():
            self._set_deluxe(Path(path), nightly_badge=nightly_badge, emit_sync=False)

    def _on_deluxe_dropped(self, paths):
        if paths:
            self.settings['last_deluxe_dir'] = str(Path(paths[0]).parent)
            self._set_deluxe(paths[0])
            self.log_message.emit(f'Selected RB4DX Nightly: {paths[0]}')

    def _browse_deluxe_zip(self):
        start_dir = self.settings.get('last_deluxe_dir', str(ROOT / 'inputs'))
        path, _ = QFileDialog.getOpenFileName(self, 'Select RB4DX-PS4.zip', start_dir, 'ZIP Archives (*.zip)')
        if path:
            self._on_deluxe_dropped([Path(path)])

    def _browse_deluxe_dir(self):
        start_dir = self.settings.get('last_deluxe_dir', str(ROOT / 'inputs'))
        path = QFileDialog.getExistingDirectory(self, 'Select Extracted RB4DX Folder', start_dir)
        if path:
            self._on_deluxe_dropped([Path(path)])

    def _clear_deluxe(self):
        self._set_deluxe(None)

    def _browse_packager(self):
        path, _ = QFileDialog.getOpenFileName(
            self, 'Locate orbis-pub-cmd.exe', str(Path(self.packager_edit.text()).parent), 'Executables (*.exe)'
        )
        if path:
            self.packager_edit.setText(path)

    def _check_updates(self):
        if self._update_worker is not None:
            return
        self.check_updates_btn.setEnabled(False)
        self.nightly_status_label.setText('Checking GitHub...')
        local_meta = load_nightly_cache_meta().get('latest')
        if not local_meta and self.deluxe_path and self.deluxe_path.is_file():
            local_meta = {'name': self.deluxe_path.name, 'size': self.deluxe_path.stat().st_size}

        def _task(log_cb=None, progress_cb=None, cancel_check=None):
            return check_github_updates(pinned_plugin_commit(), local_meta=local_meta)

        self._update_worker = WorkerThread(_task)
        self._update_worker.succeeded.connect(self._on_updates_checked)
        self._update_worker.failed.connect(self._on_updates_failed)
        self._update_worker.finished.connect(self._clear_update_worker)
        self._update_worker.start()

    def _clear_update_worker(self):
        self._update_worker = None
        self.check_updates_btn.setEnabled(True)

    def _on_updates_checked(self, payload):
        nightly, plugin = payload
        asset = nightly.primary_ps4_asset
        self.latest_ps4_asset = asset
        self.plugin_upstream_changed = plugin.changed
        self.download_nightly_btn.setEnabled(asset is not None and self._download_worker is None)

        if asset is not None:
            ts = asset.updated_at.replace('T', ' ').replace('Z', ' UTC') if asset.updated_at else 'unknown'
            size_mb = asset.size / (1024 * 1024)
            state = 'Up to date' if asset.matches_local else 'Update available'
            self.nightly_status_label.setText(
                f'{asset.name} · {ts} · {size_mb:.1f} MiB · main {nightly.main_commit_short} ({state})'
            )
            self.nightly_status_label.setToolTip(
                f'Commit {nightly.main_commit_short}: {nightly.main_commit_message}\n{asset.download_url}'
            )
        else:
            self.nightly_status_label.setText('No PS4 ZIP asset found on latest release.')

        if plugin.changed:
            self.plugin_status_badge.set_state(
                'warn', f'Plugin: upstream {plugin.latest_short} != {plugin.pinned_sha[:7]}', plugin.warning
            )
            self.log_message.emit('WARNING: ' + plugin.warning)
        else:
            self.plugin_status_badge.set_state('ok', f'Plugin: {plugin.pinned_sha[:7]} (up to date)')

        self._refresh_state()

    def _on_updates_failed(self, err):
        self.nightly_status_label.setText('Update check failed.')
        self.error_message.emit(f'GitHub update check failed: {err}')

    def start_get_nightly(self):
        """One-click on-demand download of latest RB4DX-PS4.zip into <app_root>/inputs/RB4DX-PS4.zip."""
        if self._download_worker is not None or self._worker is not None:
            return
        self.get_nightly_btn.setText('Downloading...')
        self.download_nightly_btn.setEnabled(False)
        self.cancel_btn.setEnabled(True)
        self.busy_changed.emit(True)

        downloader = self._nightly_downloader
        app_root = self._effective_root()

        def _task(log_cb=None, progress_cb=None, cancel_check=None):
            if downloader is not None:
                return downloader(
                    app_root=app_root,
                    log_cb=log_cb,
                    progress_cb=progress_cb,
                    cancel_check=cancel_check,
                )
            return download_nightly_rb4dx_to_inputs(
                app_root=app_root,
                log_cb=log_cb,
                progress_cb=progress_cb,
                cancel_check=cancel_check,
            )

        self._download_worker = WorkerThread(_task)
        self._download_worker.log_line.connect(self.log_message.emit)
        self._download_worker.progress.connect(self.progress_changed.emit)
        self._download_worker.succeeded.connect(self._on_quick_nightly_downloaded)
        self._download_worker.failed.connect(self._on_download_failed)
        self._download_worker.finished.connect(self._clear_download_worker)
        self._refresh_state()
        self._download_worker.start()

    def _on_quick_nightly_downloaded(self, result):
        self._set_deluxe(result.path, nightly_badge=result.badge_text, emit_sync=True)
        self.nightly_status_label.setText(result.badge_text)
        self.status_message.emit(result.badge_text)
        self.task_state_changed.emit('completed', 'Nightly Ready')

    def _download_latest_nightly(self):
        if self.latest_ps4_asset is None or self._download_worker is not None or self._worker is not None:
            return
        self.start_get_nightly()

    def _clear_download_worker(self):
        self._download_worker = None
        self.get_nightly_btn.setText('Get Nightly')
        self.download_nightly_btn.setEnabled(self.latest_ps4_asset is not None)
        self.cancel_btn.setEnabled(self._worker is not None)
        self.busy_changed.emit(False)
        self._refresh_state()

    def _on_nightly_downloaded(self, entry):
        self._set_deluxe(entry['path'], nightly_badge=f"{entry['name']} · Nightly updated", emit_sync=True)
        self.log_message.emit(f"Downloaded {entry['name']} (SHA-256: {entry['sha256']})")
        self.status_message.emit(f"Downloaded {entry['name']}")
        self.task_state_changed.emit('completed', 'Nightly Ready')

    def _on_download_failed(self, err):
        if 'cancel' in str(err).lower():
            self.log_message.emit('RB4DX Nightly download canceled.')
            self.status_message.emit('Nightly download canceled.')
            self.task_state_changed.emit('canceled', 'Canceled')
            return
        self.error_message.emit(f'Nightly download failed: {err}')
        self.task_state_changed.emit('failed', 'Failed')
        show_error_dialog(self, 'RB4DX Nightly Download Failed', str(err), icon=QMessageBox.Warning)

    def _handle_worker_log(self, line):
        if line.strip().startswith('WARNING:'):
            self._build_warnings.append(line.strip())
            self.warning_banner.setText(
                f'{len(self._build_warnings)} non-fatal warning(s) recorded (see build-report.json / log): '
                f'{self._build_warnings[-1]}'
            )
            self.warning_banner.setVisible(True)
            self.warning_message.emit(line)
        else:
            self.log_message.emit(line)

    def _start_update(self):
        if self._worker is not None:
            return
        is_repack = bool(self.pkg_info and self.pkg_info.rb4dx_kind == 'rb4dx_patched')
        required_bytes = estimate_rb4dx_update_required_bytes(
            self.pkg_info,
            deluxe_path=self.deluxe_path,
            asset_only_repack=is_repack,
        )
        disk_check = check_workspace_disk_space(required_bytes)
        if not disk_check.ok:
            if not confirm_disk_space_or_warn(self, disk_check, 'RB4DX Updater'):
                self.log_message.emit(
                    f'Update cancelled due to low disk space on {disk_check.drive_label} '
                    f'({disk_check.available_gb:.1f} GB free; {disk_check.required_gb:.1f} GB estimated).'
                )
                return
            self.warning_message.emit(
                f'WARNING: Proceeding with low disk space on {disk_check.drive_label} '
                f'({disk_check.available_gb:.1f} GB free; {disk_check.required_gb:.1f} GB estimated).'
            )
        replace = self.replace_cb.isEnabled() and self.replace_cb.isChecked()
        self.last_output_dir = None
        self.last_output_pkg = None
        self._build_warnings = []
        self.warning_banner.setVisible(False)
        self.open_out_btn.setEnabled(False)
        self.send_to_lan_btn.setEnabled(False)
        self.build_btn.setEnabled(False)
        self.cancel_btn.setEnabled(True)
        self.busy_changed.emit(True)

        pkg_info = self.pkg_info
        deluxe_path = self.deluxe_path
        packager = Path(self.packager_edit.text().strip())
        keep_cache = self.keep_staging_cb.isChecked()
        standalone_app = self.standalone_app_cb.isChecked()
        allow_sfo_mismatch = self.allow_sfo_mismatch_cb.isChecked()
        keep_redundant_files = self.keep_redundant_files_cb.isChecked()

        def _task(log_cb=None, progress_cb=None, cancel_check=None):
            return run_rb4dx_updater_task(
                pkg_info=pkg_info,
                deluxe_path=deluxe_path,
                packager_path=packager,
                keep_staging_cache=keep_cache,
                replace_in_place=replace,
                standalone_app=standalone_app,
                allow_sfo_mismatch=allow_sfo_mismatch,
                keep_redundant_files=keep_redundant_files,
                log_cb=log_cb,
                step_cb=progress_cb,
                cancel_check=cancel_check,
            )

        self._worker = WorkerThread(_task)
        self._worker.log_line.connect(self._handle_worker_log)
        self._worker.progress.connect(self.progress_changed.emit)
        self._worker.succeeded.connect(self._on_build_done)
        self._worker.failed.connect(self._on_build_failed)
        self._worker.finished.connect(self._on_build_finished)
        self._worker.start()

    def _cancel_build(self):
        if self._worker is not None:
            self._worker.request_cancel()
            self.cancel_btn.setEnabled(False)
        elif self._download_worker is not None:
            self._download_worker.request_cancel()
            self.cancel_btn.setEnabled(False)

    def _on_build_done(self, dest):
        dest_path = Path(dest)
        self.last_output_dir = dest_path.parent if dest_path.is_file() else dest_path
        self.last_output_pkg = find_newest_pkg_in_path(dest_path)
        self.open_out_btn.setEnabled(self.last_output_dir.exists())
        self.send_to_lan_btn.setEnabled(self.last_output_pkg is not None and self.last_output_pkg.is_file())
        warn_suffix = f' ({len(self._build_warnings)} warning(s))' if self._build_warnings else ''
        self.status_message.emit(f'Update complete: {self.last_output_dir.name}{warn_suffix}')
        self.task_state_changed.emit('completed', 'Build Complete')
        self._refresh_eboot_cache_label()
        if self.last_output_pkg is not None and self.last_output_pkg.is_file():
            self.build_pkg_created.emit(str(self.last_output_pkg))

    def _send_to_lan(self):
        if self.last_output_pkg is not None and self.last_output_pkg.is_file():
            self.send_to_lan_requested.emit(str(self.last_output_pkg))

    def _on_build_failed(self, err):
        if 'cancel' in str(err).lower():
            self.log_message.emit('RB4DX update canceled.')
            self.status_message.emit('RB4DX update canceled.')
            self.task_state_changed.emit('canceled', 'Canceled')
            return
        self.error_message.emit(f'RB4DX update failed: {err}')
        self.task_state_changed.emit('failed', 'Failed')
        show_error_dialog(self, 'Update Failed', str(err))

    def _on_build_finished(self):
        self._worker = None
        self.cancel_btn.setEnabled(False)
        self.busy_changed.emit(False)
        self._refresh_state(emit_readiness=False)

    def _open_output(self):
        if self.last_output_dir and self.last_output_dir.exists():
            os.startfile(str(self.last_output_dir))

    # --- Live Console Sync (FTP Delta) & Opt-In Launch Update Check ---

    def _refresh_sync_badge(self):
        pub = str(self.settings.get('rb4dx_last_synced_published_at') or '').strip()
        tag = str(self.settings.get('rb4dx_last_synced_tag') or '').strip()
        if pub and len(pub) >= 10:
            self.sync_status_badge.set_state('ok', f'Synced: {pub[:10]}', f'Last synced release: {tag or pub}')
        elif tag:
            self.sync_status_badge.set_state('ok', f'Synced: {tag}', f'Last synced release: {tag}')
        else:
            self.sync_status_badge.set_state('idle', 'Not synced yet', 'No console delta sync recorded yet.')

    def _update_sync_advanced_badge(self):
        if not hasattr(self, 'sync_advanced_section'):
            return
        mode = str(self.sync_mode_combo.currentData() or 'auto')
        parts = []
        if mode == 'standalone_override':
            parts.append('Override')
        elif mode == 'hen_plugin':
            parts.append('HEN Plugin')
        if self.auto_check_nightly_cb.isChecked():
            parts.append('Auto-Check')
        if self.force_full_sync_cb.isChecked() or self.remove_obsolete_sync_cb.isChecked():
            parts.append('Custom')
        self.sync_advanced_section.set_badge(' · '.join(parts))

    def _on_sync_option_changed(self):
        self._update_sync_advanced_badge()
        self.settings['rb4dx_sync_mode'] = str(self.sync_mode_combo.currentData() or 'auto')
        self.settings['rb4dx_auto_check_nightly'] = self.auto_check_nightly_cb.isChecked()
        self.settings_changed.emit()

    def _on_sync_ip_changed(self, text):
        cleaned = str(text or '').strip()
        self.settings['lan_console_ip'] = cleaned
        self.console_ip_changed.emit(cleaned)

    def set_console_ip(self, ip: str):
        """Sync Console IP from LAN Sender tab without signal loops."""
        cleaned = str(ip or '').strip()
        if cleaned != self.sync_ip_edit.text().strip():
            self.sync_ip_edit.blockSignals(True)
            self.sync_ip_edit.setText(cleaned)
            self.sync_ip_edit.blockSignals(False)
            self.settings['lan_console_ip'] = cleaned

    def schedule_opt_in_launch_check(self):
        """Strictly opt-in: only runs a background Nightly check if rb4dx_auto_check_nightly is True."""
        if not bool(self.settings.get('rb4dx_auto_check_nightly', False)):
            return
        QTimer.singleShot(400, self.run_background_nightly_check)

    def run_background_nightly_check(self):
        """Non-blocking check for a newer RB4DX Nightly (never auto-downloads or uploads)."""
        if self._launch_check_worker is not None:
            return
        last_tag = str(self.settings.get('rb4dx_last_synced_tag') or '')
        last_pub = str(self.settings.get('rb4dx_last_synced_published_at') or '')
        checker = self._nightly_status_checker

        def _task(log_cb=None, progress_cb=None, cancel_check=None):
            if checker is not None:
                return checker(last_tag, last_pub)
            return check_nightly_update_status(last_tag, last_pub)

        self._launch_check_worker = WorkerThread(_task)
        self._launch_check_worker.succeeded.connect(self._on_background_nightly_checked)
        self._launch_check_worker.failed.connect(self._on_background_nightly_failed)
        self._launch_check_worker.finished.connect(self._clear_launch_check_worker)
        self._launch_check_worker.start()

    def _clear_launch_check_worker(self):
        self._launch_check_worker = None

    def _on_background_nightly_checked(self, status):
        if status and getattr(status, 'update_available', False):
            date_part = (
                status.latest_published_at[:10]
                if len(getattr(status, 'latest_published_at', '') or '') >= 10
                else (getattr(status, 'latest_tag', '') or 'latest')
            )
            self.sync_status_badge.set_state('warn', f'Update Available ({date_part})', status.summary)
            self.sync_advisory_label.setText(
                f'{status.summary} — click "Check & Sync to Console" to push only changed files.'
            )
            self.jump_to_merger_btn.setVisible(False)
            self.sync_advisory_frame.setVisible(True)
            self.log_message.emit(f'[Sync] {status.summary}')
        else:
            self._refresh_sync_badge()

    def _on_background_nightly_failed(self, _err):
        # Silent on startup so offline/rate-limit errors never disrupt launch.
        pass

    def _on_sync_scan_clicked(self):
        if self._sync_scan_worker is not None:
            if self._sync_scan_cancel is not None:
                self._sync_scan_cancel.set()
            self._sync_scan_worker.request_cancel()
            self.sync_scan_btn.setEnabled(False)
            return
        if self._sync_worker is not None or self._worker is not None:
            return
        self._sync_scan_cancel = threading.Event()
        cancel_ev = self._sync_scan_cancel
        scanner = self._lan_scanner
        self.busy_changed.emit(True)
        self.status_message.emit('Scanning local LAN for PS4 / PS5 consoles...')

        def _task(log_cb=None, progress_cb=None, cancel_check=None):
            if scanner is not None:
                return scanner(cancel_event=cancel_ev, log_cb=log_cb, progress_cb=progress_cb)
            return discover_consoles_on_lan(
                subnet_fallback=True, cancel_event=cancel_ev, log_cb=log_cb, progress_cb=progress_cb
            )

        self._sync_scan_worker = WorkerThread(_task)
        self._sync_scan_worker.log_line.connect(self.log_message.emit)
        self._sync_scan_worker.progress.connect(self.progress_changed.emit)
        self._sync_scan_worker.succeeded.connect(self._on_sync_scan_done)
        self._sync_scan_worker.failed.connect(self._on_sync_scan_failed)
        self._sync_scan_worker.finished.connect(self._clear_sync_scan_worker)
        self._refresh_state(emit_readiness=False)
        self._sync_scan_worker.start()

    def _on_sync_scan_done(self, consoles):
        found = list(consoles or [])
        if not found:
            self.status_message.emit('No consoles found on LAN — enable GoldHEN/etaHEN FTP or enter IP.')
            self.task_state_changed.emit('completed', 'Ready')
            return
        chosen = next((c for c in found if getattr(c, 'has_active_service', False)), found[0])
        self.sync_ip_edit.setText(chosen.ip)
        if getattr(chosen, 'preferred_ftp_port', None) is not None:
            self.settings['lan_ftp_port'] = int(chosen.preferred_ftp_port)
        self.settings_changed.emit()
        self.status_message.emit(f'Found {format_discovered_console(chosen)}')
        self.task_state_changed.emit('completed', 'Ready')

    def _on_sync_scan_failed(self, err):
        if 'cancel' in str(err).lower():
            self.status_message.emit('LAN scan canceled.')
            self.task_state_changed.emit('canceled', 'Canceled')
            return
        self.error_message.emit(f'[Sync] LAN scan failed: {err}')
        self.task_state_changed.emit('failed', 'Failed')

    def _clear_sync_scan_worker(self):
        self._sync_scan_worker = None
        self._sync_scan_cancel = None
        self.busy_changed.emit(False)
        self._refresh_state(emit_readiness=False)

    def _confirm_close_game_before_sync(self, console_ip: str) -> bool:
        if self._confirm_close_cb is not None:
            return bool(self._confirm_close_cb(console_ip))
        reply = QMessageBox.question(
            self,
            'Confirm Live Console Sync',
            f'Please make sure Rock Band 4 is closed on your console ({console_ip}) '
            'and FTP is enabled before syncing RB4DX assets.\n\n'
            'Your settings and customs in /data/RB4DX/ will not be touched.\n\n'
            'Proceed with Check & Sync?',
            QMessageBox.Yes | QMessageBox.Cancel,
            QMessageBox.Yes,
        )
        return reply == QMessageBox.Yes

    def start_console_sync(self):
        """Check GitHub for newer Nightly (if needed) and FTP-sync only changed RB4DX assets to console."""
        if self._sync_worker is not None or self._worker is not None or self._download_worker is not None:
            return
        console_ip = self.sync_ip_edit.text().strip()
        if not console_ip:
            QMessageBox.information(
                self,
                'Console IP Required',
                'Enter your PS4/PS5 Console IP or click "Scan LAN" before syncing.',
            )
            return
        if not self._confirm_close_game_before_sync(console_ip):
            return

        self.sync_advisory_frame.setVisible(False)
        self.jump_to_merger_btn.setVisible(False)
        self.busy_changed.emit(True)
        self.status_message.emit(f'Checking & syncing RB4DX assets to {console_ip}...')

        app_root = self._effective_root()
        local_bundle = self.deluxe_path
        ftp_port = int(self.settings.get('lan_ftp_port') or DEFAULT_FTP_PORT)
        sync_mode = str(self.sync_mode_combo.currentData() or 'auto')
        force_full = self.force_full_sync_cb.isChecked()
        remove_obsolete = self.remove_obsolete_sync_cb.isChecked()
        last_tag = str(self.settings.get('rb4dx_last_synced_tag') or '')
        last_pub = str(self.settings.get('rb4dx_last_synced_published_at') or '')
        runner = self._sync_runner

        def _task(log_cb=None, progress_cb=None, cancel_check=None):
            def _on_sync_progress(prog):
                if not progress_cb:
                    return
                label = (
                    f'Syncing {prog.file_index}/{prog.file_total} ({prog.percent}%) | '
                    f'{format_byte_size(prog.bytes_sent)} / {format_byte_size(prog.total_bytes)} | '
                    f'{prog.speed_mb_s:.1f} MB/s | ETA {format_eta(prog.eta_seconds)} | {prog.current_file}'
                )
                if prog.total_bytes > 0:
                    progress_cb(prog.percent, 100, label)
                else:
                    progress_cb(prog.file_index, max(1, prog.file_total), label)

            if runner is not None:
                return runner(
                    console_ip,
                    local_bundle_path=local_bundle,
                    last_synced_tag=last_tag,
                    last_synced_published_at=last_pub,
                    ftp_port=ftp_port,
                    sync_mode=sync_mode,
                    force_full=force_full,
                    remove_obsolete=remove_obsolete,
                    app_root=app_root,
                    log_cb=log_cb,
                    progress_cb=_on_sync_progress,
                    cancel_check=cancel_check,
                )
            return check_download_and_sync_to_console(
                console_ip,
                local_bundle_path=local_bundle,
                last_synced_tag=last_tag,
                last_synced_published_at=last_pub,
                ftp_port=ftp_port,
                sync_mode=sync_mode,
                force_full=force_full,
                remove_obsolete=remove_obsolete,
                app_root=app_root,
                log_cb=log_cb,
                progress_cb=_on_sync_progress,
                cancel_check=cancel_check,
            )

        self._sync_worker = WorkerThread(_task)
        self._sync_worker.log_line.connect(self.log_message.emit)
        self._sync_worker.progress.connect(self.progress_changed.emit)
        self._sync_worker.succeeded.connect(self._on_console_sync_done)
        self._sync_worker.failed.connect(self._on_console_sync_failed)
        self._sync_worker.finished.connect(self._clear_sync_worker)
        self._refresh_state(emit_readiness=False)
        self._sync_worker.start()

    def _cancel_sync(self):
        if self._sync_worker is not None:
            self._sync_worker.request_cancel()
            self.sync_cancel_btn.setEnabled(False)
            self.status_message.emit('Canceling console sync...')

    def _on_console_sync_done(self, payload):
        result, synced_bundle, badge_text = payload
        self._last_sync_result = result
        if synced_bundle and Path(synced_bundle).exists():
            self._set_deluxe(Path(synced_bundle), nightly_badge=badge_text or '', emit_sync=True)
        if result.release_tag:
            self.settings['rb4dx_last_synced_tag'] = result.release_tag
        if result.published_at:
            self.settings['rb4dx_last_synced_published_at'] = result.published_at
        self.settings_changed.emit()
        self._refresh_sync_badge()

        summary = (
            f'Console sync complete ({result.mode}): '
            f'{result.uploaded_count} uploaded, {result.unchanged_count} unchanged'
        )
        if result.removed_count:
            summary += f', {result.removed_count} removed'
        self.status_message.emit(summary)
        self.task_state_changed.emit('completed', 'Transfer Complete')

        if result.plugin_binary_changed:
            advisory = result.advisory_message or (
                'RB4DX-Plugin.prx changed in this Nightly. Assets were synced, '
                'but a one-time standalone PKG rebuild is recommended for new C++ plugin hooks.'
            )
            self.sync_advisory_label.setText(advisory)
            self.jump_to_merger_btn.setVisible(True)
            self.sync_advisory_frame.setVisible(True)
            self.warning_message.emit('WARNING: ' + advisory)

    def _on_console_sync_failed(self, err):
        if 'cancel' in str(err).lower():
            self.log_message.emit('[Sync] Console sync canceled (manifest left unchanged).')
            self.status_message.emit('Console sync canceled.')
            self.task_state_changed.emit('canceled', 'Canceled')
            return
        self.error_message.emit(f'[Sync] Console sync failed: {err}')
        self.task_state_changed.emit('failed', 'Failed')
        show_error_dialog(self, 'Console Sync Failed', str(err), icon=QMessageBox.Warning)

    def _clear_sync_worker(self):
        self._sync_worker = None
        self.busy_changed.emit(False)
        self._refresh_state(emit_readiness=False)
