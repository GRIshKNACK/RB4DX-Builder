# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller onedir spec producing RB4DX-PKGDX.exe (GUI) + rb4dx-cli.exe (CLI) in one shared folder."""
from pathlib import Path
import sys

SPEC_DIR = Path(SPECPATH).resolve()
REPO_ROOT = SPEC_DIR.parent
for _p in (str(REPO_ROOT), str(SPEC_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)
from rb4builder.common import collect_core_script_imports
from version_info import build_vs_version_info

APP_ICON = str(REPO_ROOT / 'docs/images/app-icon.ico')
GUI_VERSION_INFO = build_vs_version_info(
    original_filename='RB4DX-PKGDX.exe',
    file_description='RB4DX PKGDX — Rock Band 4 Deluxe & PS4/PS5 PKG Builder',
    internal_name='RB4DX-PKGDX',
    repo_root=REPO_ROOT,
)
CLI_VERSION_INFO = build_vs_version_info(
    original_filename='rb4dx-cli.exe',
    file_description='RB4DX PKGDX Native Windows CLI Helper',
    internal_name='rb4dx-cli',
    repo_root=REPO_ROOT,
)

datas = [
    (str(REPO_ROOT / 'core'), 'core'),
    (str(REPO_ROOT / 'patches'), 'patches'),
    (str(REPO_ROOT / 'profiles'), 'profiles'),
    (str(REPO_ROOT / 'docs/images'), 'docs/images'),
    (str(REPO_ROOT / 'dependencies.lock.json'), '.'),
    (str(REPO_ROOT / 'global.json'), '.'),
    (str(REPO_ROOT / 'LICENSE'), '.'),
    (str(REPO_ROOT / 'THIRD_PARTY_NOTICES.md'), '.'),
]

_explicit_hiddenimports = [
    # Stdlib modules required by dynamically executed core/**/*.py scripts (runpy / --run-script)
    'base64',
    'ctypes',
    'datetime',
    'difflib',
    'hashlib',
    'json',
    'os',
    'pathlib',
    're',
    'shutil',
    'struct',
    'subprocess',
    'sys',
    'tempfile',
    'xml',
    'xml.etree',
    'xml.etree.ElementTree',
    # Third-party binary inspection libraries used by core/**/*.py
    'capstone',
    'capstone.x86',
    'capstone.x86_const',
    'elftools',
    'elftools.elf',
    'elftools.elf.elffile',
    'rb4builder.common',
    'rb4builder.inputs',
    'rb4builder.pipeline',
    'rb4builder.setup',
    'rb4builder.gui.byo',
    'rb4builder.gui.console_utils',
    'rb4builder.gui.dlc',
    'rb4builder.gui.inspector',
    'rb4builder.gui.lan_sender',
    'rb4builder.gui.main_window',
    'rb4builder.gui.pkg_verifier',
    'rb4builder.gui.preflight',
    'rb4builder.gui.rb4dx_nightly',
    'rb4builder.gui.rb4dx_sync',
    'rb4builder.gui.settings',
    'rb4builder.gui.tab_dlc',
    'rb4builder.gui.tab_lan',
    'rb4builder.gui.tab_merger',
    'rb4builder.gui.tab_updater',
    'rb4builder.gui.tab_utilities',
    'rb4builder.gui.theme',
    'rb4builder.gui.universal',
    'rb4builder.gui.updater',
    'rb4builder.gui.widgets',
]
hiddenimports = sorted(set(_explicit_hiddenimports) | set(collect_core_script_imports(REPO_ROOT / 'core')))

gui_a = Analysis(
    [str(REPO_ROOT / 'gui.py')],
    pathex=[str(REPO_ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['tkinter', 'matplotlib', 'numpy', 'scipy', 'pytest'],
    noarchive=False,
)
gui_pyz = PYZ(gui_a.pure)
gui_exe = EXE(
    gui_pyz,
    gui_a.scripts,
    [],
    exclude_binaries=True,
    name='RB4DX-PKGDX',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    icon=APP_ICON,
    version=GUI_VERSION_INFO,
)

cli_a = Analysis(
    [str(REPO_ROOT / 'builder.py')],
    pathex=[str(REPO_ROOT)],
    binaries=[],
    datas=[],
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['tkinter', 'matplotlib', 'numpy', 'scipy', 'pytest'],
    noarchive=False,
)
cli_pyz = PYZ(cli_a.pure)
cli_exe = EXE(
    cli_pyz,
    cli_a.scripts,
    [],
    exclude_binaries=True,
    name='rb4dx-cli',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    icon=APP_ICON,
    version=CLI_VERSION_INFO,
)

coll = COLLECT(
    gui_exe,
    gui_a.binaries,
    gui_a.datas,
    cli_exe,
    cli_a.binaries,
    cli_a.datas,
    strip=False,
    upx=False,
    name='RB4DX-PKGDX',
)
