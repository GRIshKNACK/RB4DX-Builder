"""Tab 3 — Focused DLC Merger (CATEGORY=ac -> combined pkg_ps4_ac_data PKG)."""
from pathlib import Path
import os
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QFileDialog, QFrame, QHBoxLayout, QHeaderView, QLabel,
    QLineEdit, QMessageBox, QPushButton, QSpinBox, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget,
)
from ..common import ROOT
from .byo import check_toolchain_cache_readiness, is_packager_installed
from .dlc import (
    build_dlc_merged_pkgs, dlc_item_matches_filter, export_song_list,
    inspect_dlc_pkg, is_rivals_expansion_cid, next_content_id,
    plan_dlc_batches, resolve_dlc_duplicates, resolve_initial_dlc_content_id,
)
from .lan_sender import find_newest_pkg_in_path
from .preflight import (
    check_workspace_disk_space, confirm_disk_space_or_warn, estimate_dlc_merge_required_bytes,
)
from .widgets import CollapsibleSection, DropZoneFrame, WorkerThread, show_error_dialog


class DlcMergerTab(QWidget):
    log_message = Signal(str)
    status_message = Signal(str)
    error_message = Signal(str)
    progress_changed = Signal(int, int, str)
    task_state_changed = Signal(str, str)
    readiness_changed = Signal()
    busy_changed = Signal(bool)
    settings_changed = Signal()
    build_pkg_created = Signal(str)
    send_to_lan_requested = Signal(str)

    def __init__(self, settings, *, app_root=None, readiness_provider=None, parent=None):
        super().__init__(parent)
        self.settings = settings
        self._app_root = Path(app_root) if app_root is not None else None
        self._readiness_provider = readiness_provider
        self.items = []
        self.last_output_dir = None
        self.last_output_pkg = None
        self._last_built_cid = str(self.settings.get('dlc_last_built_content_id') or '').strip()
        self._active_merge_cid = ''
        self._inspect_worker = None
        self._build_worker = None
        self._updating_table = False
        self._build_ui()

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 12)
        layout.setSpacing(10)

        # Toolbar
        toolbar = QHBoxLayout()
        toolbar.setSpacing(8)
        add_files_btn = QPushButton('Add Files')
        add_files_btn.clicked.connect(self._browse_files)
        add_folder_btn = QPushButton('Add Folder')
        add_folder_btn.clicked.connect(self._browse_folder)
        remove_btn = QPushButton('Remove')
        remove_btn.clicked.connect(self._remove_selected)
        clear_btn = QPushButton('Clear')
        clear_btn.clicked.connect(self._clear_all)
        self.export_btn = QPushButton('Export Song List...')
        self.export_btn.setEnabled(False)
        self.export_btn.clicked.connect(self._export_song_list)
        hint = QLabel('Drop PS4 DLC (.pkg) files or folders below — unlockers and duplicates auto-uncheck.')
        hint.setStyleSheet('color: #94a3b8; font-size: 12px;')
        toolbar.addWidget(add_files_btn)
        toolbar.addWidget(add_folder_btn)
        toolbar.addWidget(remove_btn)
        toolbar.addWidget(clear_btn)
        toolbar.addWidget(self.export_btn)
        toolbar.addSpacing(8)
        toolbar.addWidget(hint, 1)
        layout.addLayout(toolbar)

        # Single drag-and-drop list/table container with live search/filter bar
        self.drop_zone = DropZoneFrame(accept_dirs=True, extensions={'.pkg'})
        self.drop_zone.paths_dropped.connect(self._enqueue_paths)
        self.drop_zone._layout.setContentsMargins(6, 6, 6, 6)

        filter_row = QHBoxLayout()
        filter_row.setContentsMargins(2, 2, 2, 2)
        filter_row.setSpacing(6)
        self.filter_edit = QLineEdit()
        self.filter_edit.setPlaceholderText('Search songs, titles, artists, filenames, or Content IDs...')
        self.filter_edit.textChanged.connect(self._apply_filter)
        self.filter_clear_btn = QPushButton('×')
        self.filter_clear_btn.setObjectName('ClearButton')
        self.filter_clear_btn.setToolTip('Clear search filter')
        self.filter_clear_btn.setVisible(False)
        self.filter_clear_btn.clicked.connect(self.filter_edit.clear)
        self.filter_count_label = QLabel('')
        self.filter_count_label.setStyleSheet('color: #94a3b8; font-size: 12px; font-weight: 600;')
        filter_row.addWidget(self.filter_edit, 1)
        filter_row.addWidget(self.filter_clear_btn)
        filter_row.addSpacing(4)
        filter_row.addWidget(self.filter_count_label)
        self.drop_zone._layout.addLayout(filter_row)

        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(['Keep', 'Filename', 'Content ID', 'Songs / Size', 'Status'])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeToContents)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.itemChanged.connect(self._on_item_changed)
        self.drop_zone._layout.addWidget(self.table, 1)
        layout.addWidget(self.drop_zone, 1)

        # Simple Output Bar (Pack Name + Merge action visible; technical Content ID / Split tucked in Advanced)
        out_card = QFrame()
        out_card.setObjectName('Card')
        out_layout = QVBoxLayout(out_card)
        out_layout.setContentsMargins(12, 10, 12, 10)
        out_layout.setSpacing(8)

        cfg_row = QHBoxLayout()
        cfg_row.setSpacing(8)
        cfg_row.addWidget(QLabel('Pack Name:'))
        self.title_edit = QLineEdit(self.settings.get('dlc_pack_title', 'RB4DX Merged DLC Pack'))
        cfg_row.addWidget(self.title_edit, 1)
        out_layout.addLayout(cfg_row)

        self.advanced_section = CollapsibleSection('Advanced Packaging Options', collapsed=True)
        adv_row = QHBoxLayout()
        adv_row.setContentsMargins(0, 0, 0, 0)
        adv_row.setSpacing(8)
        adv_row.addWidget(QLabel('Content ID:'))
        initial_cid = resolve_initial_dlc_content_id(self.settings)
        self.cid_edit = QLineEdit(initial_cid)
        self.cid_edit.setToolTip('Auto-advances after each successful DLC merge; manual edits are preserved.')
        self.cid_edit.textChanged.connect(self._update_advanced_badge)
        adv_row.addWidget(self.cid_edit, 2)
        adv_row.addWidget(QLabel('Split (GiB):'))
        self.split_spin = QSpinBox()
        self.split_spin.setRange(0, 100)
        self.split_spin.setSpecialValueText('Off')
        self.split_spin.setValue(int(self.settings.get('dlc_max_split_gib', 20)))
        self.split_spin.valueChanged.connect(self._update_summary)
        adv_row.addWidget(self.split_spin)
        self.advanced_section.body_layout.addLayout(adv_row)
        out_layout.addWidget(self.advanced_section)

        act_row = QHBoxLayout()
        act_row.setSpacing(10)
        self.summary_label = QLabel('No DLC PKGs loaded.')
        self.summary_label.setStyleSheet('color: #94a3b8; font-weight: 600;')
        self.build_btn = QPushButton('Merge DLC')
        self.build_btn.setObjectName('PrimaryButton')
        self.build_btn.setEnabled(False)
        self.build_btn.clicked.connect(self._start_merge)
        self.cancel_btn = QPushButton('Cancel')
        self.cancel_btn.setObjectName('DangerButton')
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self._cancel_merge)
        self.open_out_btn = QPushButton('Open Output')
        self.open_out_btn.setEnabled(False)
        self.open_out_btn.clicked.connect(self._open_output)
        self.send_to_lan_btn = QPushButton('Send to LAN')
        self.send_to_lan_btn.setEnabled(False)
        self.send_to_lan_btn.setToolTip('Load the built DLC PKG into LAN Sender and switch to the LAN Sender tab')
        self.send_to_lan_btn.clicked.connect(self._send_to_lan)
        act_row.addWidget(self.summary_label, 1)
        act_row.addWidget(self.build_btn)
        act_row.addWidget(self.cancel_btn)
        act_row.addWidget(self.open_out_btn)
        act_row.addWidget(self.send_to_lan_btn)
        out_layout.addLayout(act_row)
        layout.addWidget(out_card)

    def collect_settings(self):
        return {
            'dlc_content_id': self.cid_edit.text().strip(),
            'dlc_last_built_content_id': self._last_built_cid,
            'dlc_pack_title': self.title_edit.text().strip(),
            'dlc_max_split_gib': self.split_spin.value(),
        }

    def _is_setup_ready(self) -> bool:
        if self._readiness_provider is not None:
            status = self._readiness_provider()
            if status is not None:
                return bool(status.packager.ready and status.toolchain.ready)
        root = self._app_root if self._app_root is not None else ROOT
        packager = self.settings.get('last_packager')
        return bool(
            is_packager_installed(root=root, configured_path=packager)
            and check_toolchain_cache_readiness(root=root).ready
        )

    def get_readiness_prompt(self) -> tuple[str, bool]:
        if not self._is_setup_ready():
            return ('Setup Required', False)
        if not self.items:
            return ('Add DLC PKGs', False)
        kept = [it for it in self.items if it.keep and not it.error and not is_rivals_expansion_cid(it.content_id)]
        if not kept:
            return ('Select Mergeable DLC', False)
        return ('Ready to Merge DLC', True)

    def refresh_readiness(self):
        """Re-evaluate DLC tab readiness/buttons after first-time setup or BYO packager import."""
        self._update_summary()

    def _browse_files(self):
        start_dir = self.settings.get('last_dlc_dir', str(ROOT / 'inputs'))
        files, _ = QFileDialog.getOpenFileNames(self, 'Add PS4 DLC PKGs', start_dir, 'PS4 Packages (*.pkg)')
        if files:
            self.settings['last_dlc_dir'] = str(Path(files[0]).parent)
            self._enqueue_paths([Path(f) for f in files])

    def _browse_folder(self):
        start_dir = self.settings.get('last_dlc_dir', str(ROOT / 'inputs'))
        folder = QFileDialog.getExistingDirectory(self, 'Add Folder of DLC PKGs', start_dir)
        if folder:
            self.settings['last_dlc_dir'] = folder
            self._enqueue_paths([Path(folder)])

    def _export_song_list(self):
        if not self.items:
            return
        start_dir = self.settings.get('last_dlc_dir', str(ROOT / 'dist'))
        default_path = str(Path(start_dir) / 'dlc-song-list.csv')
        dest, selected_filter = QFileDialog.getSaveFileName(
            self,
            'Export DLC Song List',
            default_path,
            'CSV Spreadsheet (*.csv);;Text File (*.txt)',
        )
        if not dest:
            return
        dest_path = Path(dest)
        if dest_path.suffix.lower() not in ('.csv', '.txt'):
            dest_path = dest_path.with_suffix('.txt' if 'txt' in (selected_filter or '').lower() else '.csv')
        try:
            count = export_song_list(self.items, dest_path)
            self.log_message.emit(f'Exported {count} song/entry row(s) to {dest_path}')
        except Exception as exc:
            self.error_message.emit(f'Song list export failed: {exc}')
            show_error_dialog(self, 'Export Failed', str(exc))

    def _enqueue_paths(self, paths):
        pkg_files = []
        existing = {it.path.resolve() for it in self.items}
        for p in paths:
            p = Path(p)
            if p.is_dir():
                for child in sorted(p.rglob('*.pkg')):
                    if child.resolve() not in existing:
                        pkg_files.append(child)
                        existing.add(child.resolve())
            elif p.is_file() and p.suffix.lower() == '.pkg' and p.resolve() not in existing:
                pkg_files.append(p)
                existing.add(p.resolve())
        if not pkg_files or self._inspect_worker is not None:
            return

        packager = self.settings.get('last_packager', str(ROOT / 'inputs/tools/orbis-pub-cmd.exe'))
        self.log_message.emit(f'Scanning {len(pkg_files)} DLC PKG(s)...')

        def _task(log_cb=None, progress_cb=None, cancel_check=None):
            found = []
            for idx, fp in enumerate(pkg_files, 1):
                if cancel_check and cancel_check():
                    break
                found.append(inspect_dlc_pkg(fp, packager=packager))
                if progress_cb:
                    progress_cb(idx, len(pkg_files), f'Scanned {fp.name}')
            return found

        self._inspect_worker = WorkerThread(_task)
        self._inspect_worker.progress.connect(self.progress_changed.emit)
        self._inspect_worker.succeeded.connect(self._on_inspected)
        self._inspect_worker.failed.connect(self._on_inspect_failed)
        self._inspect_worker.finished.connect(self._clear_inspect_worker)
        self._inspect_worker.start()

    def _clear_inspect_worker(self):
        self._inspect_worker = None

    def _on_inspect_failed(self, err):
        self.error_message.emit(f'DLC scan failed: {err}')
        self.task_state_changed.emit('failed', 'Failed')

    def _on_inspected(self, new_items):
        self.items.extend(new_items)
        resolve_dlc_duplicates(self.items)
        self._refresh_table()
        self.status_message.emit(f'Scanned {len(new_items)} DLC PKG(s).')
        self.task_state_changed.emit('completed', 'Ready')

    def _apply_filter(self, _text=None):
        """Hide non-matching rows in the view without altering underlying items or check states."""
        query = self.filter_edit.text().strip()
        self.filter_clear_btn.setVisible(bool(query))

        total_packs = len(self.items)
        total_songs = sum(len(it.song_shortnames) for it in self.items)
        visible_packs = 0
        visible_songs = 0

        for row, it in enumerate(self.items):
            matched = dlc_item_matches_filter(it, query)
            if row < self.table.rowCount():
                self.table.setRowHidden(row, not matched)
            if matched:
                visible_packs += 1
                visible_songs += len(it.song_shortnames)

        if not self.items:
            self.filter_count_label.setText('')
        elif total_songs > 0:
            if query:
                self.filter_count_label.setText(f'Showing {visible_songs} / {total_songs} songs')
            else:
                unit = 'song' if total_songs == 1 else 'songs'
                self.filter_count_label.setText(f'{total_songs} {unit}')
        else:
            if query:
                self.filter_count_label.setText(f'Showing {visible_packs} / {total_packs} packs')
            else:
                unit = 'pack' if total_packs == 1 else 'packs'
                self.filter_count_label.setText(f'{total_packs} {unit}')

    def _refresh_table(self):
        self._updating_table = True
        try:
            self.table.setRowCount(len(self.items))
            self.drop_zone.set_filled(bool(self.items))
            for row, it in enumerate(self.items):
                keep_item = QTableWidgetItem()
                keep_item.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                keep_item.setCheckState(Qt.Checked if it.keep else Qt.Unchecked)
                # Lock only hard errors and the Rivals expansion key; allow manual toggle on all other packs
                if it.error or is_rivals_expansion_cid(it.content_id):
                    keep_item.setFlags(Qt.ItemIsSelectable)
                self.table.setItem(row, 0, keep_item)

                if it.error:
                    status = it.error
                elif it.is_entitlement:
                    status = (
                        'Rivals key (install separately — skipped)'
                        if is_rivals_expansion_cid(it.content_id)
                        else 'Unlocker (excluded)'
                    )
                elif it.duplicate_songs:
                    status = f'Duplicate of {it.duplicate_of}'
                else:
                    status = 'Ready'

                size_mb = it.size / (1024 * 1024)
                if it.song_shortnames:
                    songs = ', '.join(it.song_shortnames[:2])
                    if len(it.song_shortnames) > 2:
                        songs += f' +{len(it.song_shortnames) - 2}'
                    songs_size = f'{songs} · {size_mb:.1f} MiB'
                else:
                    songs_size = f'{size_mb:.1f} MiB'

                for col, text in enumerate((it.path.name, it.content_id or '—', songs_size, status), 1):
                    cell = QTableWidgetItem(text)
                    if it.error and 'passcode' in it.error.lower():
                        cell.setForeground(Qt.yellow)
                    elif it.error or it.is_entitlement:
                        cell.setForeground(Qt.gray)
                    elif it.duplicate_songs:
                        cell.setForeground(Qt.yellow)
                    if it.entitlement_reason:
                        cell.setToolTip(it.entitlement_reason)
                    self.table.setItem(row, col, cell)
        finally:
            self._updating_table = False
        self._apply_filter()
        self._update_summary()

    def _on_item_changed(self, item):
        if self._updating_table or item.column() != 0:
            return
        row = item.row()
        if 0 <= row < len(self.items):
            self.items[row].keep = item.checkState() == Qt.Checked
            self._update_summary()

    def _update_advanced_badge(self):
        split_val = self.split_spin.value()
        cid_tail = self.cid_edit.text().strip()[-4:]
        if split_val != 20:
            self.advanced_section.set_badge(f'Split {"Off" if split_val == 0 else f"{split_val} GiB"}')
        elif cid_tail and cid_tail != '0001':
            self.advanced_section.set_badge(f'ID …{cid_tail}')
        else:
            self.advanced_section.set_badge('')

    def _update_summary(self, *, emit_readiness=True):
        self._update_advanced_badge()
        kept = [it for it in self.items if it.keep and not it.error and not is_rivals_expansion_cid(it.content_id)]
        excluded = sum(1 for it in self.items if it.is_entitlement and not it.keep)
        dupes = sum(1 for it in self.items if it.duplicate_songs)
        total_bytes = sum(it.size for it in kept)
        batches = plan_dlc_batches(self.items, max_split_bytes=self.split_spin.value() * (1024 ** 3))
        if not self.items:
            self.summary_label.setText('No DLC PKGs loaded.')
        else:
            self.summary_label.setText(
                f'{len(kept)} selected ({total_bytes / (1024**3):.2f} GiB → {len(batches)} PKG) · '
                f'{excluded} unlocker(s) · {dupes} duplicate(s)'
            )
        self.export_btn.setEnabled(bool(self.items))
        self.build_btn.setEnabled(bool(kept) and self._build_worker is None)
        if emit_readiness:
            self.readiness_changed.emit()

    def _remove_selected(self):
        rows = sorted({idx.row() for idx in self.table.selectionModel().selectedRows()}, reverse=True)
        for r in rows:
            self.items.pop(r)
        resolve_dlc_duplicates(self.items)
        self._refresh_table()

    def _clear_all(self):
        self.items = []
        self._refresh_table()

    def _start_merge(self):
        if self._build_worker is not None:
            return
        cid = self.cid_edit.text().strip()
        if len(cid) != 36:
            QMessageBox.warning(self, 'Invalid Content ID', 'PS4 Content ID must be 36 characters (e.g. UP8802-CUSA02084_00-RB4DXDLCMEGA0001).')
            return
        required_bytes = estimate_dlc_merge_required_bytes(self.items)
        disk_check = check_workspace_disk_space(required_bytes)
        if not disk_check.ok:
            if not confirm_disk_space_or_warn(self, disk_check, 'DLC Merger'):
                self.log_message.emit(
                    f'DLC merge cancelled due to low disk space on {disk_check.drive_label} '
                    f'({disk_check.available_gb:.1f} GB free; {disk_check.required_gb:.1f} GB estimated).'
                )
                return
            self.log_message.emit(
                f'WARNING: Proceeding with low disk space on {disk_check.drive_label} '
                f'({disk_check.available_gb:.1f} GB free; {disk_check.required_gb:.1f} GB estimated).'
            )
        self._active_merge_cid = cid
        self.last_output_dir = None
        self.last_output_pkg = None
        self.open_out_btn.setEnabled(False)
        self.send_to_lan_btn.setEnabled(False)
        self.build_btn.setEnabled(False)
        self.cancel_btn.setEnabled(True)
        self.busy_changed.emit(True)

        packager = self.settings.get('last_packager', str(ROOT / 'inputs/tools/orbis-pub-cmd.exe'))
        title = self.title_edit.text().strip() or 'RB4DX Merged DLC Pack'
        split_gib = self.split_spin.value()

        def _task(log_cb=None, progress_cb=None, cancel_check=None):
            return build_dlc_merged_pkgs(
                list(self.items),
                content_id_base=cid,
                pack_title=title,
                max_split_gib=split_gib,
                packager=packager,
                log_cb=log_cb,
                progress_cb=progress_cb,
                cancel_check=cancel_check,
            )

        self._build_worker = WorkerThread(_task)
        self._build_worker.log_line.connect(self.log_message.emit)
        self._build_worker.progress.connect(self.progress_changed.emit)
        self._build_worker.succeeded.connect(self._on_merge_done)
        self._build_worker.failed.connect(self._on_merge_failed)
        self._build_worker.finished.connect(self._on_merge_finished)
        self._build_worker.start()

    def _cancel_merge(self):
        if self._build_worker is not None:
            self._build_worker.request_cancel()
            self.cancel_btn.setEnabled(False)

    def _on_merge_done(self, payload):
        dest, outputs = payload
        dest_path = Path(dest)
        self.last_output_dir = dest_path.parent if dest_path.is_file() else dest_path
        self.last_output_pkg = find_newest_pkg_in_path(dest_path)
        if self.last_output_pkg is None and outputs:
            for entry in reversed(outputs):
                if isinstance(entry, dict):
                    cand = entry.get('path') or entry.get('pkg_path') or entry.get('output_pkg')
                    if cand:
                        resolved = find_newest_pkg_in_path(cand if Path(cand).is_absolute() else (self.last_output_dir / cand))
                        if resolved is not None:
                            self.last_output_pkg = resolved
                            break
        self.open_out_btn.setEnabled(self.last_output_dir.exists())
        self.send_to_lan_btn.setEnabled(self.last_output_pkg is not None and self.last_output_pkg.is_file())
        last_built = ''
        if outputs and isinstance(outputs[-1], dict) and outputs[-1].get('content_id'):
            last_built = str(outputs[-1]['content_id']).strip()
        elif self._active_merge_cid:
            last_built = self._active_merge_cid
        if len(last_built) == 36:
            self._last_built_cid = last_built
            next_cid = next_content_id(last_built, step=1)
            self.settings['dlc_last_built_content_id'] = last_built
            self.settings['dlc_content_id'] = next_cid
            self.cid_edit.setText(next_cid)
            self.settings_changed.emit()
            self.log_message.emit(f'Content ID advanced for next DLC pack: {next_cid}')
        self.status_message.emit(f'Merged {len(outputs)} DLC PKG(s)')
        self.task_state_changed.emit('completed', 'Build Complete')
        if self.last_output_pkg is not None and self.last_output_pkg.is_file():
            self.build_pkg_created.emit(str(self.last_output_pkg))

    def _send_to_lan(self):
        if self.last_output_pkg is not None and self.last_output_pkg.is_file():
            self.send_to_lan_requested.emit(str(self.last_output_pkg))

    def _on_merge_failed(self, err):
        if 'cancel' in str(err).lower():
            self.log_message.emit('DLC merge canceled.')
            self.status_message.emit('DLC merge canceled.')
            self.task_state_changed.emit('canceled', 'Canceled')
            return
        self.error_message.emit(f'DLC merge failed: {err}')
        self.task_state_changed.emit('failed', 'Failed')
        show_error_dialog(self, 'DLC Merge Failed', str(err))

    def _on_merge_finished(self):
        self._build_worker = None
        self.cancel_btn.setEnabled(False)
        self.busy_changed.emit(False)
        self._update_summary(emit_readiness=False)

    def _open_output(self):
        if self.last_output_dir and self.last_output_dir.exists():
            os.startfile(str(self.last_output_dir))
