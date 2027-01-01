"""Windows EXE VSVersionInfo builder for PyInstaller builds of RB4DX PKGDX."""
from pathlib import Path
import os
import re

REPO_ROOT = Path(__file__).resolve().parents[1]
GUI_INIT_PATH = REPO_ROOT / 'rb4builder/gui/__init__.py'
PRODUCT_NAME = 'RB4DX PKGDX'
COMPANY_NAME = 'RB4DX PKGDX Contributors'
LEGAL_COPYRIGHT = 'Copyright (c) RB4DX PKGDX Contributors'


def read_app_version(repo_root: Path = REPO_ROOT) -> str:
    """Read version from APP_VERSION env override or rb4builder/gui/__init__.py."""
    env_ver = os.environ.get('APP_VERSION', '').strip().lstrip('vV')
    if env_ver and re.match(r'^\d+\.\d+\.\d+', env_ver):
        return env_ver
    init_file = Path(repo_root) / 'rb4builder/gui/__init__.py'
    if init_file.is_file():
        m = re.search(r"GUI_VERSION\s*=\s*['\"]([^'\"]+)['\"]", init_file.read_text(encoding='utf-8'))
        if m:
            return m.group(1).strip().lstrip('vV')
    return '0.2.0'


def parse_version_tuple(version_str: str) -> tuple[int, int, int, int]:
    """Convert a semver-like string (e.g. '0.2.1' or 'v0.2.1-beta') into a 4-int Windows tuple."""
    cleaned = str(version_str or '').strip().lstrip('vV')
    parts = [int(x) for x in re.findall(r'\d+', cleaned)[:4]]
    while len(parts) < 4:
        parts.append(0)
    return (parts[0], parts[1], parts[2], parts[3])


def build_version_metadata(
    *,
    original_filename: str,
    file_description: str,
    internal_name: str | None = None,
    version: str | None = None,
    repo_root: Path = REPO_ROOT,
) -> dict:
    """Build normalized Windows version metadata fields for an executable."""
    resolved_ver = str(version).strip().lstrip('vV') if version else read_app_version(repo_root)
    ver_tuple = parse_version_tuple(resolved_ver)
    dot_ver = '.'.join(str(x) for x in ver_tuple)
    stem = internal_name or Path(original_filename).stem
    return {
        'filevers': ver_tuple,
        'prodvers': ver_tuple,
        'strings': {
            'CompanyName': COMPANY_NAME,
            'FileDescription': file_description,
            'FileVersion': dot_ver,
            'InternalName': stem,
            'LegalCopyright': LEGAL_COPYRIGHT,
            'OriginalFilename': original_filename,
            'ProductName': PRODUCT_NAME,
            'ProductVersion': resolved_ver,
        },
    }


def build_vs_version_info(
    *,
    original_filename: str,
    file_description: str,
    internal_name: str | None = None,
    version: str | None = None,
    repo_root: Path = REPO_ROOT,
    vi_module=None,
):
    """Build a PyInstaller VSVersionInfo object for passing to EXE(..., version=...)."""
    if vi_module is None:
        from PyInstaller.utils.win32 import versioninfo as vi_module

    meta = build_version_metadata(
        original_filename=original_filename,
        file_description=file_description,
        internal_name=internal_name,
        version=version,
        repo_root=repo_root,
    )
    entries = [vi_module.StringStruct(k, v) for k, v in meta['strings'].items()]
    return vi_module.VSVersionInfo(
        ffi=vi_module.FixedFileInfo(
            filevers=meta['filevers'],
            prodvers=meta['prodvers'],
            mask=0x3F,
            flags=0x0,
            OS=0x40004,
            fileType=0x1,
            subtype=0x0,
            date=(0, 0),
        ),
        kids=[
            vi_module.StringFileInfo([
                vi_module.StringTable('040904B0', entries),
            ]),
            vi_module.VarFileInfo([
                vi_module.VarStruct('Translation', [1033, 1200]),
            ]),
        ],
    )
