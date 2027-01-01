"""First-run Bring-Your-Own (BYO) Fake PKG Tools 3.87 setup card and safe local importer.

Never bundles or auto-downloads orbis-pub-cmd.exe or CyB1K PS4-Fake-PKG-Tools-3.87.
"""
from pathlib import Path, PurePosixPath
import os
import shutil
import zipfile
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFileDialog, QFrame, QHBoxLayout, QLabel, QMessageBox, QPushButton, QVBoxLayout,
)
from ..common import LOCK, ROOT, read_json, sha256

CYB1K_RELEASES_URL = 'https://github.com/CyB1K/PS4-Fake-PKG-Tools-3.87/releases'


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
    """First-run card shown when inputs/tools/orbis-pub-cmd.exe is missing."""
    packager_imported = Signal(str)

    def __init__(self, root=None, parent=None):
        super().__init__(parent)
        self._root = Path(root) if root is not None else ROOT
        self.setObjectName('Card')
        self.setStyleSheet(
            'QFrame#Card { background-color: #1e293b; border: 1px solid #f59e0b; border-radius: 8px; }'
        )
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 10, 14, 10)
        layout.setSpacing(6)

        title = QLabel('First-Run Setup · Bring Your Own Packager (orbis-pub-cmd.exe)')
        title.setStyleSheet('font-weight: 700; color: #fcd34d; font-size: 13px; border: none;')
        layout.addWidget(title)

        desc = QLabel(
            'RB4DX PKGDX does not bundle or auto-download Fake PKG Tools. '
            'Download CyB1K PS4-Fake-PKG-Tools-3.87, then import the ZIP or orbis-pub-cmd.exe '
            '(with its DLLs and ext/ folder) into inputs\\tools\\.'
        )
        desc.setWordWrap(True)
        desc.setStyleSheet('color: #e2e8f0; font-size: 12px; border: none;')
        layout.addWidget(desc)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self.import_btn = QPushButton('Browse / Import into inputs/tools/')
        self.import_btn.setObjectName('PrimaryButton')
        self.import_btn.clicked.connect(self._browse_and_import)
        self.open_folder_btn = QPushButton('Open Tools Folder')
        self.open_folder_btn.clicked.connect(self._open_tools_folder)
        self.refresh_btn = QPushButton('Refresh')
        self.refresh_btn.clicked.connect(self.refresh_visibility)

        self.download_link = QLabel(
            f'<a href="{CYB1K_RELEASES_URL}" style="color: #7dd3fc;">'
            f'CyB1K PS4-Fake-PKG-Tools-3.87 Releases ↗</a>'
        )
        self.download_link.setOpenExternalLinks(True)
        self.download_link.setTextInteractionFlags(Qt.TextBrowserInteraction)
        self.download_link.setStyleSheet('font-size: 12px; border: none;')

        btn_row.addWidget(self.import_btn)
        btn_row.addWidget(self.open_folder_btn)
        btn_row.addWidget(self.refresh_btn)
        btn_row.addSpacing(8)
        btn_row.addWidget(self.download_link)
        btn_row.addStretch()
        layout.addLayout(btn_row)

        self.refresh_visibility()

    def refresh_visibility(self, configured_path=None):
        installed = is_packager_installed(root=self._root, configured_path=configured_path)
        self.setVisible(not installed)
        return not installed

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
            QMessageBox.critical(self, 'Import Failed', str(exc))
            return
        if not matches_sha:
            QMessageBox.warning(
                self,
                'Unverified Packager Version',
                f'Imported {installed}, but its SHA-256 does not match the validated Fake PKG Tools 3.87 build.\n'
                'Make sure you selected Fake PKG Tools 3.87.',
            )
        self.refresh_visibility()
        self.packager_imported.emit(str(installed))
