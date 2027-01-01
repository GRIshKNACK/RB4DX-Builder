"""Tab 2 — Dedicated Universal Base (gd) + Update (gp) Game Merger with optional RB4DX apply."""
from pathlib import Path
import os
from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QCheckBox, QFileDialog, QFrame, QHBoxLayout, QLabel, QMessageBox,
    QPushButton, QVBoxLayout, QWidget,
)
from ..common import ROOT
from .byo import check_toolchain_cache_readiness, is_packager_installed
from .inspector import (
    evaluate_compatibility, format_pkg_summary, inspect_pkg_file,
    resolve_profile_for_pkgs, route_dropped_game_pkgs,
)
from .lan_sender import find_newest_pkg_in_path
from .preflight import (
    check_workspace_disk_space, confirm_disk_space_or_warn, estimate_game_merge_required_bytes,
)
from .rb4dx_nightly import download_nightly_rb4dx_to_inputs
from .universal import run_builder_task
from .widgets import CollapsibleSection, CompatibilityBadge, DropZoneFrame, WorkerThread, show_error_dialog

MISSING_RB4DX_ZIP_HINT = (
    'Click "Get Nightly" or "Browse ZIP" to add RB4DX-PS4.zip, '
    'or uncheck "Also apply RB4DX" to merge stock.'
)


class _MergeSlotWidget(DropZoneFrame):
    browse_clicked = Signal()
    clear_clicked = Signal()

    def __init__(self, title, empty_hint, parent=None):
        super().__init__(accept_dirs=False, extensions={'.pkg'}, parent=parent)
        self._empty_hint = empty_hint

        top = QHBoxLayout()
        top.setSpacing(6)
        self.title_label = QLabel(title)
        self.title_label.setStyleSheet('font-weight: 700; color: #e2e8f0;')
        browse_btn = QPushButton('Browse')
        browse_btn.clicked.connect(self.browse_clicked.emit)
        self.clear_btn = QPushButton('×')
        self.clear_btn.setObjectName('ClearButton')
        self.clear_btn.setVisible(False)
        self.clear_btn.clicked.connect(self.clear_clicked.emit)
        top.addWidget(self.title_label, 1)
        top.addWidget(browse_btn)
        top.addWidget(self.clear_btn)
        self._layout.addLayout(top)

        self.file_label = QLabel(empty_hint)
        self.file_label.setStyleSheet('color: #94a3b8; font-size: 12px;')
        self.file_label.setWordWrap(True)
        self._layout.addWidget(self.file_label)

        self.summary_label = QLabel('')
        self.summary_label.setStyleSheet('color: #7dd3fc; font-size: 12px; font-weight: 600;')
        self.summary_label.setVisible(False)
        self._layout.addWidget(self.summary_label)

        self.hint_label = QLabel('')
        self.hint_label.setStyleSheet('color: #fcd34d; font-size: 11px;')
        self.hint_label.setWordWrap(True)
        self.hint_label.setVisible(False)
        self._layout.addWidget(self.hint_label)

    def set_pkg(self, pkg, inline_hint=''):
        if pkg is None:
            self.set_filled(False)
            self.file_label.setText(self._empty_hint)
            self.file_label.setStyleSheet('color: #94a3b8; font-size: 12px;')
            self.summary_label.setVisible(False)
            self.hint_label.setVisible(False)
            self.clear_btn.setVisible(False)
            return
        self.set_filled(True)
        self.file_label.setText(pkg.path.name)
        self.file_label.setStyleSheet('color: #f8fafc; font-weight: 600;')
        self.summary_label.setText(format_pkg_summary(pkg))
        self.summary_label.setVisible(True)
        if inline_hint:
            self.hint_label.setText(inline_hint)
            self.hint_label.setVisible(True)
        else:
            self.hint_label.setVisible(False)
        self.clear_btn.setVisible(True)
        self.setToolTip(f'{pkg.path}\nCONTENT_ID: {pkg.content_id or "—"}')


class GameMergerTab(QWidget):
    log_message = Signal(str)
    warning_message = Signal(str)
    status_message = Signal(str)
    error_message = Signal(str)
    progress_changed = Signal(int, int, str)
    task_state_changed = Signal(str, str)
    readiness_changed = Signal()
    busy_changed = Signal(bool)
    deluxe_source_changed = Signal(str, str)  # (path, nightly_badge_text)
    build_pkg_created = Signal(str)
    send_to_lan_requested = Signal(str)

    def __init__(self, settings, *, app_root=None, nightly_downloader=None, readiness_provider=None, parent=None):
        super().__init__(parent)
        self.settings = settings
        self._app_root = Path(app_root) if app_root is not None else None
        self._nightly_downloader = nightly_downloader
        self._readiness_provider = readiness_provider
        self.base_pkg = None
        self.update_pkg = None
        self.deluxe_path = None
        self.last_output_dir = None
        self.last_output_pkg = None
        self._build_warnings = []
        self._worker = None
        self._nightly_worker = None

        self._build_ui()
        self._restore_saved_deluxe()
        self._refresh_state()

    def _effective_root(self):
        return self._app_root if self._app_root is not None else ROOT

    def _restore_saved_deluxe(self):
        saved = str(self.settings.get('saved_deluxe_source') or '').strip()
        if saved and Path(saved).exists():
            self._set_deluxe(Path(saved), emit_sync=False)
            return
        default_zip = self._effective_root() / 'inputs/RB4DX-PS4.zip'
        if default_zip.is_file():
            self._set_deluxe(default_zip, emit_sync=False)

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 12)
        layout.setSpacing(12)

        top = QHBoxLayout()
        intro = QLabel('Merge any separate PS4 Base (gd) + Update (gp) PKG pair into a single standalone pkg_ps4_app.')
        intro.setStyleSheet('color: #94a3b8; font-size: 12px;')
        self.compat_badge = CompatibilityBadge('Awaiting Pair')
        top.addWidget(intro, 1)
        top.addWidget(self.compat_badge)
        layout.addLayout(top)

        # Two independent drop slots
        slots = QHBoxLayout()
        slots.setSpacing(12)
        self.base_slot = _MergeSlotWidget('Base Game PKG (gd)', 'Drop Base (gd) PKG here')
        self.base_slot.paths_dropped.connect(lambda p: self._handle_drop(p, 'base'))
        self.base_slot.browse_clicked.connect(lambda: self._browse('base'))
        self.base_slot.clear_clicked.connect(self._clear_base)

        self.update_slot = _MergeSlotWidget('Update PKG (gp)', 'Drop Update (gp) PKG here')
        self.update_slot.paths_dropped.connect(lambda p: self._handle_drop(p, 'update'))
        self.update_slot.browse_clicked.connect(lambda: self._browse('update'))
        self.update_slot.clear_clicked.connect(self._clear_update)

        slots.addWidget(self.base_slot, 1)
        slots.addWidget(self.update_slot, 1)
        layout.addLayout(slots)

        # Optional RB4DX toggle for unmerged CUSA02084 v02.21 pairs
        opt_card = QFrame()
        opt_card.setObjectName('Card')
        opt_layout = QVBoxLayout(opt_card)
        opt_layout.setContentsMargins(12, 10, 12, 10)
        opt_layout.setSpacing(8)

        self.apply_rb4dx_cb = QCheckBox('Also apply RB4DX (CUSA02084 v02.21)')
        self.apply_rb4dx_cb.setChecked(bool(self.settings.get('apply_rb4dx_on_merge', False)))
        self.apply_rb4dx_cb.toggled.connect(self._refresh_state)
        opt_layout.addWidget(self.apply_rb4dx_cb)

        self.dx_row_widget = QWidget()
        dx_outer = QVBoxLayout(self.dx_row_widget)
        dx_outer.setContentsMargins(0, 0, 0, 0)
        dx_outer.setSpacing(6)

        dx_row = QHBoxLayout()
        dx_row.setContentsMargins(0, 0, 0, 0)
        dx_row.setSpacing(8)
        dx_row.addWidget(QLabel('RB4DX ZIP / Folder:'))
        self.dx_label = QLabel('None selected')
        self.dx_label.setStyleSheet('color: #94a3b8; font-size: 12px;')
        self.dx_nightly_badge = CompatibilityBadge('')
        self.dx_nightly_badge.setVisible(False)
        self.get_nightly_btn = QPushButton('Get Nightly')
        self.get_nightly_btn.setToolTip('Download latest RB4DX-PS4.zip from GitHub Releases into inputs/RB4DX-PS4.zip')
        self.get_nightly_btn.clicked.connect(self.start_get_nightly)
        self.browse_dx_btn = QPushButton('Browse ZIP')
        self.browse_dx_btn.clicked.connect(self._browse_deluxe)
        dx_row.addWidget(self.dx_label, 1)
        dx_row.addWidget(self.dx_nightly_badge)
        dx_row.addWidget(self.get_nightly_btn)
        dx_row.addWidget(self.browse_dx_btn)
        dx_outer.addLayout(dx_row)
        opt_layout.addWidget(self.dx_row_widget)
        layout.addWidget(opt_card)

        # Collapsed-by-default Advanced Build Options (preserves Standalone App = True default)
        self.advanced_section = CollapsibleSection('Advanced Build Options', collapsed=True)
        flags_row = QHBoxLayout()
        flags_row.setContentsMargins(0, 0, 0, 0)
        flags_row.setSpacing(14)
        self.standalone_app_cb = QCheckBox('Standalone App (--standalone-app)')
        self.standalone_app_cb.setChecked(bool(self.settings.get('standalone_app', True)))
        self.standalone_app_cb.toggled.connect(self._refresh_state)
        self.allow_sfo_mismatch_cb = QCheckBox('Allow SFO Mismatch (--allow-sfo-mismatch)')
        self.allow_sfo_mismatch_cb.setChecked(bool(self.settings.get('allow_sfo_mismatch', False)))
        self.allow_sfo_mismatch_cb.toggled.connect(self._update_advanced_badge)
        self.keep_redundant_files_cb = QCheckBox('Keep Redundant Files (--keep-redundant-files)')
        self.keep_redundant_files_cb.setChecked(bool(self.settings.get('keep_redundant_files', False)))
        self.keep_redundant_files_cb.toggled.connect(self._update_advanced_badge)
        flags_row.addWidget(self.standalone_app_cb)
        flags_row.addWidget(self.allow_sfo_mismatch_cb)
        flags_row.addWidget(self.keep_redundant_files_cb)
        flags_row.addStretch()
        self.advanced_section.body_layout.addLayout(flags_row)
        layout.addWidget(self.advanced_section)

        self.warning_banner = QLabel('')
        self.warning_banner.setStyleSheet(
            'background-color: #451a03; color: #fcd34d; border: 1px solid #f59e0b; '
            'border-radius: 6px; padding: 6px 10px; font-size: 12px;'
        )
        self.warning_banner.setWordWrap(True)
        self.warning_banner.setVisible(False)
        layout.addWidget(self.warning_banner)

        # Inline blocker hint shown whenever Also apply RB4DX is checked with no RB4DX ZIP selected
        self.merge_blocker_hint = QLabel(MISSING_RB4DX_ZIP_HINT)
        self.merge_blocker_hint.setStyleSheet(
            'color: #fcd34d; font-size: 12px; font-weight: 600;'
        )
        self.merge_blocker_hint.setWordWrap(True)
        self.merge_blocker_hint.setVisible(False)
        layout.addWidget(self.merge_blocker_hint)

        # Actions
        act = QHBoxLayout()
        act.setSpacing(10)
        self.merge_btn = QPushButton('Merge Standalone PKG')
        self.merge_btn.setObjectName('PrimaryButton')
        self.merge_btn.clicked.connect(self._start_merge)
        self.cancel_btn = QPushButton('Cancel')
        self.cancel_btn.setObjectName('DangerButton')
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self._cancel)
        self.open_out_btn = QPushButton('Open Output Folder')
        self.open_out_btn.setEnabled(False)
        self.open_out_btn.clicked.connect(self._open_output)
        self.send_to_lan_btn = QPushButton('Send to LAN')
        self.send_to_lan_btn.setEnabled(False)
        self.send_to_lan_btn.setToolTip('Load the built PKG into LAN Sender and switch to the LAN Sender tab')
        self.send_to_lan_btn.clicked.connect(self._send_to_lan)
        act.addWidget(self.merge_btn)
        act.addWidget(self.cancel_btn)
        act.addStretch()
        act.addWidget(self.open_out_btn)
        act.addWidget(self.send_to_lan_btn)
        layout.addLayout(act)
        layout.addStretch()

    def collect_settings(self):
        data = {
            'apply_rb4dx_on_merge': self.apply_rb4dx_cb.isChecked(),
            'standalone_app': self.standalone_app_cb.isChecked(),
            'allow_sfo_mismatch': self.allow_sfo_mismatch_cb.isChecked(),
            'keep_redundant_files': self.keep_redundant_files_cb.isChecked(),
        }
        if self.deluxe_path:
            data['saved_deluxe_source'] = str(self.deluxe_path)
        return data

    def _is_setup_ready(self) -> bool:
        if self._readiness_provider is not None:
            status = self._readiness_provider()
            if status is not None:
                return bool(status.packager.ready and status.toolchain.ready)
        root = self._effective_root()
        packager = self.settings.get('last_packager')
        return bool(
            is_packager_installed(root=root, configured_path=packager)
            and check_toolchain_cache_readiness(root=root).ready
        )

    def get_readiness_prompt(self) -> tuple[str, bool]:
        if not self._is_setup_ready():
            return ('Setup Required', False)
        if self.base_pkg is None and self.update_pkg is None:
            return ('Select Base & Update PKGs', False)
        if self.base_pkg is None:
            return ('Select Base PKG', False)
        if self.update_pkg is None:
            return ('Select Update PKG', False)
        apply_dx = self.apply_rb4dx_cb.isChecked()
        if apply_dx and not self.deluxe_path:
            return ('Select or Download RB4DX', False)
        mode = (
            ('rb4dx_standalone' if self.standalone_app_cb.isChecked() else 'rb4dx_patch')
            if apply_dx else 'universal_merge'
        )
        active = self._active_pkgs()
        profile_id = resolve_profile_for_pkgs(active, fallback=self.settings.get('profile_id', 'us-02.21'))
        res = evaluate_compatibility(mode, active, profile_id)
        if res.level not in ('ok', 'warn'):
            return (res.badge or 'Incompatible PKG Pair', False)
        return ('Ready to Merge RB4DX', True) if apply_dx else ('Ready to Merge', True)

    def refresh_readiness(self):
        """Re-evaluate readiness and button states (called after first-time setup or BYO import)."""
        if self._deluxe_missing_on_disk():
            self.deluxe_path = None
        elif self.deluxe_path is None:
            self._restore_saved_deluxe()
        self._refresh_state()

    def _deluxe_missing_on_disk(self):
        return self.deluxe_path is not None and not Path(self.deluxe_path).exists()

    def _active_pkgs(self):
        return [p for p in (self.base_pkg, self.update_pkg) if p is not None]

    def _handle_drop(self, paths, target_slot):
        inspected = [inspect_pkg_file(p) for p in paths[:2]]
        self.base_pkg, self.update_pkg, note = route_dropped_game_pkgs(
            self.base_pkg, self.update_pkg, inspected, target_slot=target_slot
        )
        if paths:
            self.settings['last_game_dir'] = str(Path(paths[0]).parent)
        self.base_slot.set_pkg(self.base_pkg)
        hint = ''
        if self.update_pkg is not None and self.update_pkg.role in ('base', 'standalone_merged'):
            hint = f'Standalone v{self.update_pkg.effective_version} remaster (gd) — can also be used alone in Tab 1 (RB4DX Updater)'
        self.update_slot.set_pkg(self.update_pkg, inline_hint=hint)
        if note:
            self.log_message.emit(note)
            self.status_message.emit(note)
        self._refresh_state()

    def _browse(self, target_slot):
        start_dir = self.settings.get('last_game_dir', str(self._effective_root() / 'inputs'))
        files, _ = QFileDialog.getOpenFileNames(
            self, 'Select Base or Update PKG', start_dir, 'PS4 Packages (*.pkg)'
        )
        if files:
            self._handle_drop([Path(f) for f in files[:2]], target_slot)

    def _clear_base(self):
        self.base_pkg = None
        self.base_slot.set_pkg(None)
        self._refresh_state()

    def _clear_update(self):
        self.update_pkg = None
        self.update_slot.set_pkg(None)
        self._refresh_state()

    def _set_deluxe(self, path, *, nightly_badge='', emit_sync=True):
        self.deluxe_path = Path(path) if path else None
        if self.deluxe_path is not None:
            self.dx_label.setText(self.deluxe_path.name)
            self.dx_label.setToolTip(str(self.deluxe_path))
            self.settings['saved_deluxe_source'] = str(self.deluxe_path)
            if nightly_badge:
                self.dx_nightly_badge.set_state('ok', nightly_badge, str(self.deluxe_path))
                self.dx_nightly_badge.setVisible(True)
            else:
                self.dx_nightly_badge.setVisible(False)
        else:
            self.dx_label.setText('None selected')
            self.dx_label.setToolTip('')
            self.dx_nightly_badge.setVisible(False)
        self._refresh_state()
        if emit_sync and self.deluxe_path is not None:
            self.deluxe_source_changed.emit(str(self.deluxe_path), nightly_badge)

    def apply_external_deluxe_source(self, path, nightly_badge=''):
        """Sync RB4DX ZIP selection from another tab without re-emitting signal."""
        if path and Path(path).exists():
            self._set_deluxe(Path(path), nightly_badge=nightly_badge, emit_sync=False)

    def _browse_deluxe(self):
        start_dir = self.settings.get('last_deluxe_dir', str(self._effective_root() / 'inputs'))
        path, _ = QFileDialog.getOpenFileName(self, 'Select RB4DX-PS4.zip', start_dir, 'ZIP Archives (*.zip)')
        if path:
            self.settings['last_deluxe_dir'] = str(Path(path).parent)
            self._set_deluxe(Path(path), emit_sync=True)

    def start_get_nightly(self):
        """One-click on-demand download of latest RB4DX-PS4.zip into <app_root>/inputs/RB4DX-PS4.zip."""
        if self._nightly_worker is not None or self._worker is not None:
            return
        self.get_nightly_btn.setText('Downloading...')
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

        self._nightly_worker = WorkerThread(_task)
        self._nightly_worker.log_line.connect(self.log_message.emit)
        self._nightly_worker.progress.connect(self.progress_changed.emit)
        self._nightly_worker.succeeded.connect(self._on_nightly_done)
        self._nightly_worker.failed.connect(self._on_nightly_failed)
        self._nightly_worker.finished.connect(self._on_nightly_finished)
        self._refresh_state()
        self._nightly_worker.start()

    def _on_nightly_done(self, result):
        self._set_deluxe(result.path, nightly_badge=result.badge_text, emit_sync=True)
        self.status_message.emit(result.badge_text)
        self.task_state_changed.emit('completed', 'Nightly Ready')

    def _on_nightly_failed(self, err):
        if 'cancel' in str(err).lower():
            self.log_message.emit('RB4DX Nightly download canceled.')
            self.status_message.emit('Nightly download canceled.')
            self.task_state_changed.emit('canceled', 'Canceled')
            return
        self.error_message.emit(f'Nightly download failed: {err}')
        self.task_state_changed.emit('failed', 'Failed')
        show_error_dialog(self, 'RB4DX Nightly Download Failed', str(err), icon=QMessageBox.Warning)

    def _on_nightly_finished(self):
        self._nightly_worker = None
        self.get_nightly_btn.setText('Get Nightly')
        self.cancel_btn.setEnabled(self._worker is not None)
        self.busy_changed.emit(False)
        self._refresh_state()

    def _update_advanced_badge(self):
        non_default = (
            (not self.standalone_app_cb.isChecked())
            or self.allow_sfo_mismatch_cb.isChecked()
            or self.keep_redundant_files_cb.isChecked()
        )
        self.advanced_section.set_badge('Custom' if non_default else '')

    def _refresh_state(self, *, emit_readiness=True):
        self._update_advanced_badge()
        apply_dx = self.apply_rb4dx_cb.isChecked()
        self.dx_row_widget.setVisible(apply_dx)
        if apply_dx:
            mode = 'rb4dx_standalone' if self.standalone_app_cb.isChecked() else 'rb4dx_patch'
        else:
            mode = 'universal_merge'
        active = self._active_pkgs()
        profile_id = resolve_profile_for_pkgs(active, fallback=self.settings.get('profile_id', 'us-02.21'))
        res = evaluate_compatibility(mode, active, profile_id)
        self.compat_badge.set_state(res.level, res.badge, res.detail)

        busy = self._worker is not None or self._nightly_worker is not None
        missing_dx = apply_dx and not self.deluxe_path

        # Highlight 'None selected' in amber and show inline blocker hint when RB4DX ZIP is missing
        if self.deluxe_path is not None:
            self.dx_label.setStyleSheet('color: #f8fafc; font-weight: 600; font-size: 12px;')
        elif apply_dx:
            self.dx_label.setStyleSheet('color: #fcd34d; font-weight: 700; font-size: 12px;')
        else:
            self.dx_label.setStyleSheet('color: #94a3b8; font-size: 12px;')

        self.merge_blocker_hint.setVisible(missing_dx)
        self.get_nightly_btn.setEnabled(not busy)
        self.browse_dx_btn.setEnabled(not busy)

        can_run = res.level in ('ok', 'warn') and not busy and not missing_dx
        self.merge_btn.setEnabled(can_run)
        if emit_readiness:
            self.readiness_changed.emit()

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

    def _start_merge(self):
        if self._worker is not None or self._nightly_worker is not None:
            return
        apply_dx = self.apply_rb4dx_cb.isChecked()
        active_pkgs = self._active_pkgs()
        required_bytes = estimate_game_merge_required_bytes(
            active_pkgs,
            apply_rb4dx=apply_dx,
            deluxe_path=self.deluxe_path if apply_dx else None,
        )
        disk_check = check_workspace_disk_space(required_bytes)
        if not disk_check.ok:
            if not confirm_disk_space_or_warn(self, disk_check, 'Game Merger'):
                self.log_message.emit(
                    f'Merge cancelled due to low disk space on {disk_check.drive_label} '
                    f'({disk_check.available_gb:.1f} GB free; {disk_check.required_gb:.1f} GB estimated).'
                )
                return
            self.warning_message.emit(
                f'WARNING: Proceeding with low disk space on {disk_check.drive_label} '
                f'({disk_check.available_gb:.1f} GB free; {disk_check.required_gb:.1f} GB estimated).'
            )
        if apply_dx:
            mode = 'rb4dx_standalone' if self.standalone_app_cb.isChecked() else 'rb4dx_patch'
        else:
            mode = 'universal_merge'
        self.last_output_dir = None
        self.last_output_pkg = None
        self._build_warnings = []
        self.warning_banner.setVisible(False)
        self.open_out_btn.setEnabled(False)
        self.send_to_lan_btn.setEnabled(False)
        self.merge_btn.setEnabled(False)
        self.cancel_btn.setEnabled(True)
        self.busy_changed.emit(True)

        packager = Path(self.settings.get('last_packager', str(self._effective_root() / 'inputs/tools/orbis-pub-cmd.exe')))
        standalone_app = self.standalone_app_cb.isChecked() if apply_dx else None
        allow_sfo_mismatch = self.allow_sfo_mismatch_cb.isChecked() if apply_dx else False
        keep_redundant_files = self.keep_redundant_files_cb.isChecked() if apply_dx else False

        def _task(log_cb=None, progress_cb=None, cancel_check=None):
            return run_builder_task(
                mode=mode,
                pkgs=self._active_pkgs(),
                deluxe_path=self.deluxe_path if apply_dx else None,
                packager_path=packager,
                fast_nightly_repack=False,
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
        self._worker.succeeded.connect(self._on_done)
        self._worker.failed.connect(self._on_failed)
        self._worker.finished.connect(self._on_finished)
        self._refresh_state()
        self._worker.start()

    def _cancel(self):
        if self._worker is not None:
            self._worker.request_cancel()
            self.cancel_btn.setEnabled(False)
        elif self._nightly_worker is not None:
            self._nightly_worker.request_cancel()
            self.cancel_btn.setEnabled(False)

    def _on_done(self, dest):
        dest_path = Path(dest)
        self.last_output_dir = dest_path.parent if dest_path.is_file() else dest_path
        self.last_output_pkg = find_newest_pkg_in_path(dest_path)
        self.open_out_btn.setEnabled(self.last_output_dir.exists())
        self.send_to_lan_btn.setEnabled(self.last_output_pkg is not None and self.last_output_pkg.is_file())
        warn_suffix = f' ({len(self._build_warnings)} warning(s))' if self._build_warnings else ''
        self.status_message.emit(f'Merged: {self.last_output_dir.name}{warn_suffix}')
        self.task_state_changed.emit('completed', 'Build Complete')
        if self.last_output_pkg is not None and self.last_output_pkg.is_file():
            self.build_pkg_created.emit(str(self.last_output_pkg))

    def _send_to_lan(self):
        if self.last_output_pkg is not None and self.last_output_pkg.is_file():
            self.send_to_lan_requested.emit(str(self.last_output_pkg))

    def _on_failed(self, err):
        if 'cancel' in str(err).lower():
            self.log_message.emit('Game merge canceled.')
            self.status_message.emit('Game merge canceled.')
            self.task_state_changed.emit('canceled', 'Canceled')
            return
        self.error_message.emit(f'Game merge failed: {err}')
        self.task_state_changed.emit('failed', 'Failed')
        show_error_dialog(self, 'Merge Failed', str(err))

    def _on_finished(self):
        self._worker = None
        self.cancel_btn.setEnabled(self._nightly_worker is not None)
        self.busy_changed.emit(False)
        self._refresh_state(emit_readiness=False)

    def _open_output(self):
        if self.last_output_dir and self.last_output_dir.exists():
            os.startfile(str(self.last_output_dir))
