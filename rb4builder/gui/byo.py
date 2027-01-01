"""First-run 3-item readiness checklist & Bring-Your-Own (BYO) Fake PKG Tools 3.87 setup card.

Checks live readiness for:
  1. orbis-pub-cmd.exe (strictly BYO — never bundled or auto-downloaded)
  2. Windows .NET 8+ SDK
  3. Native Toolchain Cache (PkgTool.Local.exe, portable LLVM 18.1.8, OpenOrbis SDK)
"""
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
import os
import shutil
import sys
import zipfile
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFileDialog, QFrame, QHBoxLayout, QLabel, QMessageBox, QPushButton, QVBoxLayout, QWidget,
)
from ..common import LOCK, ROOT, environment, is_portable_mode, read_json, resolve_cache_dir, sha256
from ..setup import LLVM_REQUIRED_BINS, detect_windows_dotnet_sdk
from .universal import _stream_subprocess
from .widgets import CompatibilityBadge, WorkerThread, show_error_dialog

CYB1K_RELEASES_URL = 'https://github.com/CyB1K/PS4-Fake-PKG-Tools-3.87/releases'


@dataclass
class ReadinessItem:
    key: str
    label: str
    ready: bool
    badge_text: str
    detail: str


@dataclass
class ReadinessStatus:
    packager: ReadinessItem
    dotnet: ReadinessItem
    toolchain: ReadinessItem

    @property
    def all_ready(self) -> bool:
        return self.packager.ready and self.dotnet.ready and self.toolchain.ready

    @property
    def needs_setup(self) -> bool:
        return not self.toolchain.ready


def byo_tools_dir(root=None):
    """Return the writable inputs/tools/ directory where users place orbis-pub-cmd.exe."""
    base = Path(root) if root is not None else ROOT
    return base / 'inputs/tools'


def is_packager_installed(root=None, configured_path=None):
    """Return True if orbis-pub-cmd.exe exists in inputs/tools/ (or at an explicit configured path)."""
    default_exe = byo_tools_dir(root) / 'orbis-pub-cmd.exe'
    if default_exe.is_file():
        return True
    if configured_path:
        candidate = Path(configured_path)
        if candidate.is_file() and candidate.name.lower() == 'orbis-pub-cmd.exe':
            return True
    return False


def check_packager_readiness(root=None, configured_path=None) -> ReadinessItem:
    """Check whether user-supplied orbis-pub-cmd.exe is installed locally (strictly BYO)."""
    installed = is_packager_installed(root=root, configured_path=configured_path)
    if installed:
        return ReadinessItem(
            key='packager',
            label='orbis-pub-cmd.exe',
            ready=True,
            badge_text='orbis-pub-cmd.exe · Ready',
            detail='User-supplied Fake PKG Tools packager detected.',
        )
    return ReadinessItem(
        key='packager',
        label='orbis-pub-cmd.exe',
        ready=False,
        badge_text='orbis-pub-cmd.exe · Missing (BYO)',
        detail='Bring-Your-Own packager required. Never bundled or auto-downloaded.',
    )


def check_dotnet_readiness(detector=None) -> ReadinessItem:
    """Check whether Windows .NET 8+ SDK is available on the host."""
    detect_fn = detector or detect_windows_dotnet_sdk
    try:
        version = str(detect_fn() or '').strip()
    except Exception as exc:
        return ReadinessItem(
            key='dotnet',
            label='.NET 8 SDK',
            ready=False,
            badge_text='.NET 8 SDK · Missing',
            detail=str(exc) or 'Install .NET 8 SDK: winget install Microsoft.DotNet.SDK.8',
        )
    return ReadinessItem(
        key='dotnet',
        label='.NET 8 SDK',
        ready=True,
        badge_text=f'.NET SDK · {version or "Ready"}',
        detail=f'Windows .NET SDK {version} detected.',
    )


def check_toolchain_cache_readiness(root=None, *, cache_dir=None) -> ReadinessItem:
    """Check whether the native Windows toolchain cache (PkgTool, LLVM 18, OpenOrbis) is ready."""
    base = Path(root) if root is not None else ROOT
    cache = Path(cache_dir) if cache_dir is not None else resolve_cache_dir(base)
    # Also recognize a local <root>/.cache when tests stage artifacts directly under app_root/.cache
    if cache_dir is None and not (cache / 'setup.json').is_file() and (base / '.cache/setup.json').is_file():
        cache = base / '.cache'

    missing = []
    if not (cache / 'tools/pkgtool-win-x64/PkgTool.Local.exe').is_file():
        missing.append('PkgTool.Local.exe')

    # Accept cached portable LLVM, or a validated system LLVM 18.x recorded in setup.json (non-portable only)
    portable = is_portable_mode(base)
    llvm_ready = False
    setup_json_path = cache / 'setup.json'
    llvm_bin = cache / 'tools/llvm-18.1.8/bin'
    if all((llvm_bin / name).is_file() for name in LLVM_REQUIRED_BINS):
        llvm_ready = True
    elif not portable and setup_json_path.is_file():
        try:
            recorded = read_json(setup_json_path).get('llvm_dir')
            if recorded:
                rec_bin = Path(recorded) / 'bin'
                if ((rec_bin / 'clang.exe').is_file()
                        and (rec_bin / 'ld.lld.exe').is_file()
                        and (rec_bin / 'lld-link.exe').is_file()):
                    llvm_ready = True
        except Exception:
            pass
    if not llvm_ready:
        missing.append('LLVM 18.1.8')

    if not ((cache / 'oo-sdk/include/stdio.h').is_file()
            and (cache / 'oo-sdk/bin/windows/create-fself.exe').is_file()):
        missing.append('OpenOrbis SDK')
    if not setup_json_path.is_file():
        missing.append('setup.json')
    if not missing:
        return ReadinessItem(
            key='toolchain',
            label='Native Toolchain Cache',
            ready=True,
            badge_text='Native Toolchain · Ready',
            detail=f'PkgTool.Local.exe, LLVM 18, and OpenOrbis SDK are ready ({cache}).',
        )
    return ReadinessItem(
        key='toolchain',
        label='Native Toolchain Cache',
        ready=False,
        badge_text='Native Toolchain · Not Set Up',
        detail='Missing cached components: ' + ', '.join(missing) + '. Click Run First-Time Setup.',
    )


def evaluate_readiness(root=None, configured_path=None, dotnet_detector=None) -> ReadinessStatus:
    """Evaluate all 3 first-run readiness prerequisites."""
    return ReadinessStatus(
        packager=check_packager_readiness(root=root, configured_path=configured_path),
        dotnet=check_dotnet_readiness(detector=dotnet_detector),
        toolchain=check_toolchain_cache_readiness(root=root),
    )


def build_setup_cli_command(root=None):
    """Construct the native setup command for unfrozen Python or frozen PyInstaller builds."""
    base = Path(root) if root is not None else ROOT
    if getattr(sys, 'frozen', False):
        return [str(base / 'rb4dx-cli.exe'), 'setup']
    return [sys.executable, str(base / 'builder.py'), 'setup']


def run_native_first_time_setup(*, root=None, log_cb=None, progress_cb=None, cancel_check=None):
    """Run native Windows toolchain setup (PkgTool + LLVM 18.1.8 + OpenOrbis SDK) with live logs."""
    base = Path(root) if root is not None else ROOT
    cmd = build_setup_cli_command(base)
    milestones = [
        ('Using Windows .NET SDK', (1, 5, 'Checking Windows .NET SDK...')),
        ('Preparing ', (2, 5, 'Preparing pinned dependency checkouts...')),
        ('OpenOrbis', (3, 5, 'Preparing OpenOrbis SDK headers & tools...')),
        ('LLVM 18.1.8', (4, 5, 'Preparing portable Windows LLVM 18.1.8...')),
        ('PkgTool.Local.exe', (5, 5, 'Building native Windows PkgTool.Local.exe...')),
    ]

    def _on_line(line):
        if log_cb:
            log_cb(line)
        if progress_cb:
            for needle, (cur, tot, msg) in milestones:
                if needle in line:
                    progress_cb(cur, tot, msg)
                    break

    if progress_cb:
        progress_cb(0, 5, 'Starting native first-time setup...')
    _stream_subprocess(
        cmd,
        cwd=base,
        env=environment(),
        log_cb=_on_line,
        cancel_check=cancel_check,
    )
    if progress_cb:
        progress_cb(5, 5, 'Native toolchain setup complete.')
    return True


def _copy_directory_contents(src_dir, dst_dir):
    src_dir = Path(src_dir).resolve()
    dst_dir = Path(dst_dir).resolve()
    dst_dir.mkdir(parents=True, exist_ok=True)
    if src_dir == dst_dir:
        return
    for item in src_dir.iterdir():
        target = dst_dir / item.name
        if item.is_dir():
            if target.exists():
                shutil.rmtree(target)
            shutil.copytree(item, target)
        elif item.is_file():
            shutil.copy2(item, target)


def import_packager_into_tools(source, *, root=None):
    """Import user-supplied orbis-pub-cmd.exe (from .exe, folder, or .zip) into inputs/tools/.

    Copies sibling DLLs and ext/ alongside orbis-pub-cmd.exe so Fake PKG Tools 3.87 runs cleanly.
    Returns (installed_exe_path, matches_validated_sha256).
    """
    src = Path(source).resolve()
    if not src.exists():
        raise ValueError(f'Selected packager path does not exist: {src}')

    tools_dir = byo_tools_dir(root)
    tools_dir.mkdir(parents=True, exist_ok=True)

    if src.is_dir():
        matches = sorted(p for p in src.rglob('orbis-pub-cmd.exe') if p.is_file())
        if not matches:
            raise ValueError(f'No orbis-pub-cmd.exe found inside folder: {src}')
        _copy_directory_contents(matches[0].parent, tools_dir)
    elif src.suffix.lower() == '.zip':
        with zipfile.ZipFile(src, 'r') as zf:
            exe_entries = [
                info for info in zf.infolist()
                if not info.is_dir() and PurePosixPath(info.filename.replace('\\', '/')).name.lower() == 'orbis-pub-cmd.exe'
            ]
            if not exe_entries:
                raise ValueError(f'No orbis-pub-cmd.exe found inside ZIP archive: {src.name}')
            exe_rel = PurePosixPath(exe_entries[0].filename.replace('\\', '/'))
            prefix_parts = exe_rel.parts[:-1]
            for info in zf.infolist():
                if info.is_dir():
                    continue
                norm = PurePosixPath(info.filename.replace('\\', '/'))
                if '..' in norm.parts or norm.is_absolute():
                    raise ValueError(f'Unsafe path in ZIP archive: {info.filename}')
                if len(norm.parts) <= len(prefix_parts) or norm.parts[:len(prefix_parts)] != prefix_parts:
                    continue
                sub_parts = norm.parts[len(prefix_parts):]
                target = tools_dir.joinpath(*sub_parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, 'r') as stream, target.open('wb') as out:
                    shutil.copyfileobj(stream, out, 1024 * 1024)
    elif src.name.lower() == 'orbis-pub-cmd.exe':
        _copy_directory_contents(src.parent, tools_dir)
    else:
        raise ValueError(
            'Select orbis-pub-cmd.exe, a folder containing it, or a Fake PKG Tools 3.87 .zip archive.'
        )

    installed = tools_dir / 'orbis-pub-cmd.exe'
    if not installed.is_file():
        raise RuntimeError(f'Import finished but {installed} is missing.')

    expected_sha = ''
    try:
        expected_sha = read_json(LOCK).get('packager_sha256', '')
    except Exception:
        pass
    matches_sha = bool(expected_sha) and (sha256(installed) == expected_sha)
    return installed, matches_sha


class ByoToolsSetupCard(QFrame):
    """Compact 3-item first-run readiness checklist card (BYO packager, .NET 8 SDK, Native Toolchain)."""
    packager_imported = Signal(str)
    setup_completed = Signal()
    readiness_changed = Signal()
    log_message = Signal(str)
    status_message = Signal(str)
    error_message = Signal(str)
    progress_changed = Signal(int, int, str)
    task_state_changed = Signal(str, str)

    def __init__(self, root=None, *, dotnet_detector=None, setup_runner=None, parent=None):
        super().__init__(parent)
        self._root = Path(root) if root is not None else ROOT
        self._dotnet_detector = dotnet_detector
        self._setup_runner = setup_runner
        self._configured_path = None
        self._setup_worker = None
        self._setup_succeeded = False
        self.readiness = None

        self.setObjectName('Card')
        self.setStyleSheet(
            'QFrame#Card { background-color: #161f2b; border: 1px solid #f59e0b; border-radius: 8px; }'
        )
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(6)

        # Row 1: Compact 3-item readiness status pills + Run First-Time Setup / Refresh
        top_row = QHBoxLayout()
        top_row.setSpacing(8)
        title = QLabel('First-Run Readiness')
        title.setStyleSheet('font-weight: 700; color: #fcd34d; font-size: 12px; border: none;')
        top_row.addWidget(title)

        self.packager_badge = CompatibilityBadge('orbis-pub-cmd.exe')
        self.dotnet_badge = CompatibilityBadge('.NET 8 SDK')
        self.toolchain_badge = CompatibilityBadge('Native Toolchain')
        top_row.addWidget(self.packager_badge)
        top_row.addWidget(self.dotnet_badge)
        top_row.addWidget(self.toolchain_badge)
        top_row.addStretch()

        self.run_setup_btn = QPushButton('Run First-Time Setup')
        self.run_setup_btn.setObjectName('PrimaryButton')
        self.run_setup_btn.clicked.connect(self.start_first_time_setup)
        self.refresh_btn = QPushButton('Refresh')
        self.refresh_btn.clicked.connect(lambda: self.refresh_visibility(self._configured_path))
        top_row.addWidget(self.run_setup_btn)
        top_row.addWidget(self.refresh_btn)
        layout.addLayout(top_row)

        # Row 2: BYO packager guidance & local import controls (hidden once orbis-pub-cmd.exe is installed)
        self.byo_actions_widget = QWidget()
        self.byo_actions_widget.setStyleSheet('background: transparent; border: none;')
        byo_outer = QVBoxLayout(self.byo_actions_widget)
        byo_outer.setContentsMargins(0, 2, 0, 0)
        byo_outer.setSpacing(5)

        desc = QLabel(
            'RB4DX PKGDX never bundles or auto-downloads Fake PKG Tools. '
            'Download CyB1K PS4-Fake-PKG-Tools-3.87 and import the ZIP or orbis-pub-cmd.exe '
            '(with its DLLs and ext/ folder) into inputs\\tools\\.'
        )
        desc.setWordWrap(True)
        desc.setStyleSheet('color: #cbd5e1; font-size: 11px; border: none;')
        byo_outer.addWidget(desc)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 0, 0, 0)
        btn_row.setSpacing(8)
        self.import_btn = QPushButton('Browse / Import into inputs/tools/')
        self.import_btn.clicked.connect(self._browse_and_import)
        self.open_folder_btn = QPushButton('Open Tools Folder')
        self.open_folder_btn.clicked.connect(self._open_tools_folder)

        self.download_link = QLabel(
            f'<a href="{CYB1K_RELEASES_URL}" style="color: #7dd3fc;">'
            f'CyB1K PS4-Fake-PKG-Tools-3.87 Releases ↗</a>'
        )
        self.download_link.setOpenExternalLinks(True)
        self.download_link.setTextInteractionFlags(Qt.TextBrowserInteraction)
        self.download_link.setStyleSheet('font-size: 12px; border: none;')

        btn_row.addWidget(self.import_btn)
        btn_row.addWidget(self.open_folder_btn)
        btn_row.addSpacing(8)
        btn_row.addWidget(self.download_link)
        btn_row.addStretch()
        byo_outer.addLayout(btn_row)
        layout.addWidget(self.byo_actions_widget)

        self.refresh_visibility()

    def refresh_visibility(self, configured_path=None):
        if configured_path is not None:
            self._configured_path = configured_path
        status = evaluate_readiness(
            root=self._root,
            configured_path=self._configured_path,
            dotnet_detector=self._dotnet_detector,
        )
        self.readiness = status

        self.packager_badge.set_state(
            'ok' if status.packager.ready else 'warn',
            status.packager.badge_text,
            status.packager.detail,
        )
        self.dotnet_badge.set_state(
            'ok' if status.dotnet.ready else 'block',
            status.dotnet.badge_text,
            status.dotnet.detail,
        )
        self.toolchain_badge.set_state(
            'ok' if status.toolchain.ready else 'warn',
            status.toolchain.badge_text,
            status.toolchain.detail,
        )

        self.byo_actions_widget.setVisible(not status.packager.ready)
        busy = self._setup_worker is not None
        self.run_setup_btn.setVisible(status.needs_setup)
        self.run_setup_btn.setEnabled(not busy and status.dotnet.ready)
        if not status.dotnet.ready:
            self.run_setup_btn.setToolTip(status.dotnet.detail)
        else:
            self.run_setup_btn.setToolTip('Download & build native PkgTool.Local.exe, LLVM 18.1.8, and OpenOrbis SDK.')

        visible = not status.all_ready
        self.setVisible(visible)
        self.readiness_changed.emit()
        return visible

    def start_first_time_setup(self):
        if self._setup_worker is not None:
            return
        self.run_setup_btn.setEnabled(False)
        self.run_setup_btn.setText('Setting Up...')
        self.refresh_btn.setEnabled(False)
        self.status_message.emit('Running native first-time setup...')
        self.log_message.emit('Starting native Windows toolchain setup (PkgTool + LLVM 18.1.8 + OpenOrbis SDK)...')

        runner = self._setup_runner
        root = self._root

        def _task(log_cb=None, progress_cb=None, cancel_check=None):
            if runner is not None:
                return runner(root=root, log_cb=log_cb, progress_cb=progress_cb, cancel_check=cancel_check)
            return run_native_first_time_setup(
                root=root, log_cb=log_cb, progress_cb=progress_cb, cancel_check=cancel_check,
            )

        self._setup_succeeded = False
        self._setup_worker = WorkerThread(_task)
        self._setup_worker.log_line.connect(self.log_message.emit)
        self._setup_worker.progress.connect(self.progress_changed.emit)
        self._setup_worker.succeeded.connect(self._on_setup_succeeded)
        self._setup_worker.failed.connect(self._on_setup_failed)
        self._setup_worker.finished.connect(self._on_setup_finished)
        self._setup_worker.start()

    def _on_setup_succeeded(self, _res):
        self._setup_succeeded = True
        self.log_message.emit('Native first-time setup completed successfully.')
        self.status_message.emit('Native toolchain cache ready.')
        self.task_state_changed.emit('completed', 'Toolkit Ready')

    def _on_setup_failed(self, err):
        self._setup_succeeded = False
        if 'cancel' in str(err).lower():
            self.log_message.emit('First-time setup canceled.')
            self.status_message.emit('First-time setup canceled.')
            self.task_state_changed.emit('canceled', 'Canceled')
            return
        self.error_message.emit(f'First-time setup failed: {err}')
        self.task_state_changed.emit('failed', 'Failed')
        show_error_dialog(self, 'First-Time Setup Failed', str(err))

    def _on_setup_finished(self):
        self._setup_worker = None
        self.run_setup_btn.setText('Run First-Time Setup')
        self.refresh_btn.setEnabled(True)
        self.refresh_visibility(self._configured_path)
        if self._setup_succeeded:
            self._setup_succeeded = False
            self.setup_completed.emit()

    def _open_tools_folder(self):
        folder = byo_tools_dir(self._root)
        folder.mkdir(parents=True, exist_ok=True)
        if os.name == 'nt':
            os.startfile(str(folder))

    def _browse_and_import(self):
        path, _ = QFileDialog.getOpenFileName(
            self,
            'Select orbis-pub-cmd.exe or Fake PKG Tools 3.87 ZIP',
            str(self._root),
            'Packager / Archive (orbis-pub-cmd.exe *.zip);;All Files (*.*)',
        )
        if not path:
            return
        try:
            installed, matches_sha = import_packager_into_tools(path, root=self._root)
        except Exception as exc:
            show_error_dialog(self, 'Import Failed', str(exc))
            return
        if not matches_sha:
            QMessageBox.warning(
                self,
                'Unverified Packager Version',
                f'Imported {installed}, but its SHA-256 does not match the validated Fake PKG Tools 3.87 build.\n'
                'Make sure you selected Fake PKG Tools 3.87.',
            )
        self.refresh_visibility(str(installed))
        self.packager_imported.emit(str(installed))
