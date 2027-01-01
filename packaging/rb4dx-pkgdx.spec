# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller onedir spec producing RB4DX-PKGDX.exe (GUI) + rb4dx-cli.exe (CLI) in one shared folder."""
from pathlib import Path

SPEC_DIR = Path(SPECPATH).resolve()
REPO_ROOT = SPEC_DIR.parent
APP_ICON = str(REPO_ROOT / 'docs/images/app-icon.ico')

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

hiddenimports = [
    'capstone',
    'capstone.x86',
    'capstone.x86_const',
    'elftools',
    'elftools.elf.elffile',
    'rb4builder.common',
    'rb4builder.inputs',
    'rb4builder.pipeline',
    'rb4builder.setup',
    'rb4builder.gui.byo',
    'rb4builder.gui.console_utils',
    'rb4builder.gui.dlc',
    'rb4builder.gui.inspector',
    'rb4builder.gui.main_window',
    'rb4builder.gui.preflight',
    'rb4builder.gui.settings',
    'rb4builder.gui.tab_dlc',
    'rb4builder.gui.tab_merger',
    'rb4builder.gui.tab_updater',
    'rb4builder.gui.tab_utilities',
    'rb4builder.gui.theme',
    'rb4builder.gui.universal',
    'rb4builder.gui.updater',
    'rb4builder.gui.widgets',
]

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
