"""Main window assembling the 5 streamlined tabs and collapsed-by-default log drawer."""
from pathlib import Path
import base64
from PySide6.QtCore import QByteArray, QRect, Qt
from PySide6.QtGui import QIcon, QImage, QPixmap
from PySide6.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QLabel, QMainWindow, QTabWidget, QVBoxLayout, QWidget,
)
from ..common import BUNDLE_ROOT, ROOT
from . import GUI_VERSION
from .byo import ByoToolsSetupCard
from .settings import load_settings, resolve_settings_path, save_settings
from .tab_dlc import DlcMergerTab
from .tab_lan import LanSenderTab
from .tab_merger import GameMergerTab
from .tab_updater import UpdaterTab
from .tab_utilities import UtilitiesTab
from .theme import DARK_STYLESHEET
from .widgets import CollapsibleLogDrawer

BANNER_PATH = BUNDLE_ROOT / 'docs/images/banner.png'
APP_ICON_ICO = BUNDLE_ROOT / 'docs/images/app-icon.ico'
APP_ICON_PNG = BUNDLE_ROOT / 'docs/images/app-icon.png'


def load_app_icon():
    """Load the banner-styled application QIcon from bundled docs/images/."""
    for candidate in (APP_ICON_ICO, APP_ICON_PNG):
        if candidate.is_file():
            icon = QIcon(str(candidate))
            if not icon.isNull():
                return icon
    return QIcon()


def load_trimmed_banner_pixmap(path=BANNER_PATH):
    """Load docs/images/banner.png and trim uniform black top/bottom letterbox margins in memory."""
    if not path.is_file():
        return QPixmap()
    img = QImage(str(path))
    if img.isNull():
        return QPixmap()
    img = img.convertToFormat(QImage.Format_RGB32)
    w, h = img.width(), img.height()
    # Sample rows to find non-black logo bounds cleanly and quickly
    step_x = max(1, w // 256)
    top, bottom = 0, h - 1
    for y in range(h):
        if any((img.pixel(x, y) & 0xFFFFFF) > 0x101010 for x in range(0, w, step_x)):
            top = y
            break
    for y in range(h - 1, top, -1):
        if any((img.pixel(x, y) & 0xFFFFFF) > 0x101010 for x in range(0, w, step_x)):
            bottom = y
            break
    pad = max(16, (bottom - top) // 12)
    crop_top = max(0, top - pad)
    crop_bot = min(h - 1, bottom + pad)
    if crop_bot > crop_top:
        img = img.copy(QRect(0, crop_top, w, crop_bot - crop_top + 1))
    return QPixmap.fromImage(img)


MAJOR_COMPLETION_LABELS = frozenset({
    'Build Complete',
    'Transfer Complete',
    'Verified',
    'Complete',
})


class MainWindow(QMainWindow):
    def __init__(self, settings_path=None, app_root=None, *, dotnet_detector=None, setup_runner=None):
        super().__init__()
        self._app_root = Path(app_root) if app_root is not None else None
        self._settings_path = (
            Path(settings_path) if settings_path is not None
            else (resolve_settings_path(self._app_root) if self._app_root is not None else None)
        )
        self._dotnet_detector = dotnet_detector
        self._setup_runner = setup_runner
        self._active_workers = 0
        self._sticky_completion_badge = None
        self.settings = load_settings(self._settings_path) if self._settings_path else load_settings()
        if self._app_root is not None and not (self._settings_path and Path(self._settings_path).is_file()):
            self.settings['last_packager'] = str(self._app_root / 'inputs/tools/orbis-pub-cmd.exe')
        self.setWindowTitle(f'RB4DX PKGDX  v{GUI_VERSION}')
        app_icon = load_app_icon()
        if not app_icon.isNull():
            self.setWindowIcon(app_icon)
        self.setMinimumSize(940, 680)
        self.setStyleSheet(DARK_STYLESHEET)

        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(16, 12, 16, 10)
        root.setSpacing(8)

        self._banner_pixmap = load_trimmed_banner_pixmap()
        self.banner_frame = QFrame()
        self.banner_frame.setStyleSheet(
            'QFrame { background-color: #000000; border: 1px solid #242f45; border-radius: 8px; }'
        )
        banner_layout = QHBoxLayout(self.banner_frame)
        banner_layout.setContentsMargins(14, 6, 14, 6)
        self.banner_label = QLabel()
        self.banner_label.setAlignment(Qt.AlignCenter)
        self.banner_label.setStyleSheet('border: none; background: transparent;')
        if not self._banner_pixmap.isNull():
            self.banner_label.setFixedHeight(78)
            banner_layout.addWidget(self.banner_label, 1)
            root.addWidget(self.banner_frame)
            self._update_banner_pixmap()
        else:
            self.banner_label.setText('RB4DX PKGDX')
            self.banner_label.setStyleSheet('font-size: 18px; font-weight: 700; color: #f8fafc; border: none;')
            banner_layout.addWidget(self.banner_label)
            banner_layout.addStretch()
            root.addWidget(self.banner_frame)

        self.byo_card = ByoToolsSetupCard(
            root=self._app_root,
            dotnet_detector=self._dotnet_detector,
            setup_runner=self._setup_runner,
        )
        self.byo_card.refresh_visibility(configured_path=self.settings.get('last_packager'))
        root.addWidget(self.byo_card)

        self.tabs = QTabWidget()
        readiness_fn = lambda: self.byo_card.readiness
        self.updater_tab = UpdaterTab(self.settings, app_root=self._app_root, readiness_provider=readiness_fn)
        self.merger_tab = GameMergerTab(self.settings, app_root=self._app_root, readiness_provider=readiness_fn)
        self.dlc_tab = DlcMergerTab(self.settings, app_root=self._app_root, readiness_provider=readiness_fn)
        self.lan_tab = LanSenderTab(self.settings, app_root=self._app_root)
        self.utilities_tab = UtilitiesTab(self.settings, app_root=self._app_root)
        self.tabs.addTab(self.updater_tab, 'RB4DX Updater')
        self.tabs.addTab(self.merger_tab, 'Game Merger')
        self.tabs.addTab(self.dlc_tab, 'DLC Merger')
        self.tabs.addTab(self.lan_tab, 'LAN Sender')
        self.tabs.addTab(self.utilities_tab, 'Utilities')
        self.tabs.currentChanged.connect(self._on_tab_changed)
        root.addWidget(self.tabs, 1)

        # Collapsed by default; auto-expands only on error
        self.log_drawer = CollapsibleLogDrawer(
            expanded=bool(self.settings.get('log_drawer_open', False)),
            app_root=self._app_root,
            app_version=GUI_VERSION,
        )
        self.log_drawer.cleared.connect(self._on_log_cleared)
        root.addWidget(self.log_drawer)

        self.byo_card.packager_imported.connect(self._on_byo_packager_imported)
        self.byo_card.setup_completed.connect(self._on_first_time_setup_completed)
        self.byo_card.readiness_changed.connect(self._on_byo_readiness_changed)
        self.byo_card.log_message.connect(self.log_drawer.append_log)
        self.byo_card.status_message.connect(self.log_drawer.set_status)
        self.byo_card.error_message.connect(self.log_drawer.append_error)
        self.byo_card.progress_changed.connect(self.log_drawer.set_progress)
        self.byo_card.task_state_changed.connect(self._on_task_state_changed)
        self.updater_tab.packager_edit.textChanged.connect(
            lambda txt: self.byo_card.refresh_visibility(configured_path=txt.strip())
        )
        self.updater_tab.deluxe_source_changed.connect(self._on_updater_deluxe_changed)
        self.merger_tab.deluxe_source_changed.connect(self._on_merger_deluxe_changed)
        self.updater_tab.console_ip_changed.connect(self.lan_tab.set_console_ip)
        self.lan_tab.console_ip_changed.connect(self.updater_tab.set_console_ip)
        self.updater_tab.settings_changed.connect(self.persist_settings)
        self.updater_tab.jump_to_merger_requested.connect(lambda: self.tabs.setCurrentWidget(self.merger_tab))

        for tab in (self.updater_tab, self.merger_tab):
            tab.log_message.connect(self.log_drawer.append_log)
            tab.warning_message.connect(self.log_drawer.append_warning)
            tab.status_message.connect(self.log_drawer.set_status)
            tab.error_message.connect(self.log_drawer.append_error)
            tab.progress_changed.connect(self.log_drawer.set_progress)
            tab.task_state_changed.connect(self._on_task_state_changed)
            tab.readiness_changed.connect(lambda t=tab: self._on_tab_readiness_changed(t))
            tab.busy_changed.connect(self._on_worker_busy_changed)
            tab.build_pkg_created.connect(self.lan_tab.maybe_auto_load_built_pkg)
            tab.send_to_lan_requested.connect(self._on_send_to_lan_requested)

        self.dlc_tab.log_message.connect(self.log_drawer.append_log)
        self.dlc_tab.status_message.connect(self.log_drawer.set_status)
        self.dlc_tab.error_message.connect(self.log_drawer.append_error)
        self.dlc_tab.progress_changed.connect(self.log_drawer.set_progress)
        self.dlc_tab.task_state_changed.connect(self._on_task_state_changed)
        self.dlc_tab.readiness_changed.connect(lambda: self._on_tab_readiness_changed(self.dlc_tab))
        self.dlc_tab.busy_changed.connect(self._on_worker_busy_changed)
        self.dlc_tab.settings_changed.connect(self.persist_settings)
        self.dlc_tab.build_pkg_created.connect(self.lan_tab.maybe_auto_load_built_pkg)
        self.dlc_tab.send_to_lan_requested.connect(self._on_send_to_lan_requested)

        self.lan_tab.log_message.connect(self.log_drawer.append_log)
        self.lan_tab.status_message.connect(self.log_drawer.set_status)
        self.lan_tab.error_message.connect(self.log_drawer.append_error)
        self.lan_tab.progress_changed.connect(self.log_drawer.set_progress)
        self.lan_tab.task_state_changed.connect(self._on_task_state_changed)
        self.lan_tab.readiness_changed.connect(lambda: self._on_tab_readiness_changed(self.lan_tab))
        self.lan_tab.busy_changed.connect(self._on_worker_busy_changed)
        self.lan_tab.settings_changed.connect(self.persist_settings)

        self.utilities_tab.log_message.connect(self.log_drawer.append_log)
        self.utilities_tab.status_message.connect(self.log_drawer.set_status)
        self.utilities_tab.error_message.connect(self.log_drawer.append_error)
        self.utilities_tab.progress_changed.connect(self.log_drawer.set_progress)
        self.utilities_tab.task_state_changed.connect(self._on_task_state_changed)
        self.utilities_tab.readiness_changed.connect(lambda: self._on_tab_readiness_changed(self.utilities_tab))
        self.utilities_tab.busy_changed.connect(self._on_worker_busy_changed)

        self._restore_geometry()
        self._sync_footer_readiness(force=True)
        self.updater_tab.schedule_opt_in_launch_check()

    def _update_banner_pixmap(self):
        if self._banner_pixmap.isNull():
            return
        max_w = max(480, self.width() - 64)
        scaled = self._banner_pixmap.scaled(
            max_w, self.banner_label.height() or 78,
            Qt.KeepAspectRatio, Qt.SmoothTransformation,
        )
        self.banner_label.setPixmap(scaled)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._update_banner_pixmap()

    def _sync_footer_readiness(self, *, force: bool = False):
        """Update the footer progress bar to reflect the active tab's idle readiness prompt."""
        if self._active_workers > 0:
            return
        if not force and self._sticky_completion_badge:
            return
        if force:
            self._sticky_completion_badge = None
        current = self.tabs.currentWidget()
        if current is not None and hasattr(current, 'get_readiness_prompt'):
            label, ready = current.get_readiness_prompt()
            self.log_drawer.set_readiness_state(label, ready)

    def _on_tab_readiness_changed(self, tab):
        if self._active_workers > 0:
            return
        if tab is self.tabs.currentWidget():
            self._sync_footer_readiness(force=True)

    def _on_byo_readiness_changed(self):
        if self._active_workers == 0:
            self._sync_footer_readiness(force=True)

    def _on_log_cleared(self):
        self._sticky_completion_badge = None
        if self._active_workers == 0:
            self._sync_footer_readiness(force=True)

    def _on_task_state_changed(self, kind, label):
        if kind == 'completed':
            if label in MAJOR_COMPLETION_LABELS:
                self._sticky_completion_badge = label
                self.log_drawer.set_completed_state(label)
            else:
                # Helper tasks (Toolkit Ready, Nightly Ready, Connected, HTTP Ready, LAN Scan)
                # transition cleanly to the active tab's readiness state while keeping left status text intact.
                self._sticky_completion_badge = None
                if self._active_workers == 0:
                    self._sync_footer_readiness(force=True)
        elif kind == 'failed':
            self._sticky_completion_badge = label
            self.log_drawer.set_failed_state(label)
        elif kind == 'canceled':
            self._sticky_completion_badge = label
            self.log_drawer.set_canceled_state(label)
        else:
            self._sticky_completion_badge = None
            self._sync_footer_readiness(force=True)

    def _on_worker_busy_changed(self, busy):
        if busy:
            self._sticky_completion_badge = None
            self._active_workers += 1
            if self._active_workers == 1:
                work_root = (self._app_root or ROOT) / '.work'
                self.log_drawer.start_activity(work_root=work_root)
        else:
            if self._active_workers > 0:
                self._active_workers -= 1
            if self._active_workers == 0:
                self.log_drawer.stop_activity()
                if self._sticky_completion_badge is None:
                    self._sync_footer_readiness(force=True)
                self.notify_build_completed()

    def notify_build_completed(self):
        """Flash the Windows taskbar button once when a build finishes while unfocused."""
        if not self.isActiveWindow():
            QApplication.alert(self, 0)

    def _refresh_all_tabs_readiness(self):
        """Refresh readiness & action buttons across all tabs without requiring an app restart."""
        if (self.updater_tab._worker is None and self.updater_tab._download_worker is None
                and self.updater_tab._sync_worker is None and self.updater_tab._sync_scan_worker is None
                and self.merger_tab._worker is None and self.merger_tab._nightly_worker is None
                and self.dlc_tab._build_worker is None and self.lan_tab._ftp_worker is None
                and self.lan_tab._scan_worker is None):
            self._active_workers = 0
            self.log_drawer.stop_activity()
        self.updater_tab.refresh_readiness()
        self.merger_tab.refresh_readiness()
        self.dlc_tab.refresh_readiness()
        self.lan_tab.refresh_readiness()
        self.utilities_tab.refresh_packager_availability()
        self._sync_footer_readiness(force=True)

    def _on_first_time_setup_completed(self):
        self.byo_card.refresh_visibility(configured_path=self.settings.get('last_packager'))
        self._refresh_all_tabs_readiness()

    def _on_byo_packager_imported(self, installed_path):
        self.settings['last_packager'] = installed_path
        self.updater_tab.packager_edit.setText(installed_path)
        self.byo_card.refresh_visibility(configured_path=installed_path)
        self._refresh_all_tabs_readiness()
        self.persist_settings()
        self.log_drawer.append_log(f'Imported BYO packager into tools folder: {installed_path}')

    def _on_updater_deluxe_changed(self, path, nightly_badge):
        self.settings['saved_deluxe_source'] = path
        self.merger_tab.apply_external_deluxe_source(path, nightly_badge)
        self.persist_settings()

    def _on_merger_deluxe_changed(self, path, nightly_badge):
        self.settings['saved_deluxe_source'] = path
        self.updater_tab.apply_external_deluxe_source(path, nightly_badge)
        self.persist_settings()

    def _on_send_to_lan_requested(self, pkg_path):
        pkg = Path(pkg_path)
        if pkg.is_file():
            self.lan_tab.set_selected_pkg(pkg)
            self.tabs.setCurrentWidget(self.lan_tab)
            self.log_drawer.set_status(f'Loaded {pkg.name} in LAN Sender.')

    def _on_tab_changed(self, index):
        if index == self.tabs.indexOf(self.utilities_tab):
            self.utilities_tab.refresh_workspace()
            self.utilities_tab.refresh_packager_availability(emit_readiness=False)
        self._sync_footer_readiness(force=True)

    def _restore_geometry(self):
        encoded = self.settings.get('window_geometry') or ''
        if encoded:
            try:
                raw = base64.b64decode(encoded.encode('ascii'))
                self.restoreGeometry(QByteArray(raw))
                return
            except Exception:
                pass
        self.resize(1000, 660)

    def persist_settings(self):
        updated = dict(self.settings)
        updated.update(self.updater_tab.collect_settings())
        updated.update(self.merger_tab.collect_settings())
        updated.update(self.dlc_tab.collect_settings())
        updated.update(self.lan_tab.collect_settings())
        updated.update(self.utilities_tab.collect_settings())
        updated['log_drawer_open'] = self.log_drawer.is_expanded()
        updated['window_geometry'] = base64.b64encode(bytes(self.saveGeometry())).decode('ascii')
        if self._settings_path:
            save_settings(updated, self._settings_path)
        else:
            save_settings(updated)

    def closeEvent(self, event):
        self.lan_tab.shutdown_active_transfers()
        self.persist_settings()
        super().closeEvent(event)
