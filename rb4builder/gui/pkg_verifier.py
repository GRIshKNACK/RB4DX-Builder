"""Lightweight standalone PS4 PKG inspector, npbind.dat validator, streaming SHA-256, and img_verify runner."""
from dataclasses import dataclass
from pathlib import Path
import hashlib
import importlib.util
import os
import re
import struct
import subprocess
import tempfile
from ..common import BUNDLE_ROOT, PKGTOOL_EXE, ROOT, environment, pkgtool_command, resolve_cache_dir
from .inspector import PkgInfo, detect_rb4dx_pkg_kind, inspect_pkg_file
from .universal import _stream_subprocess

NPBIND_ENTRY_ID = 0x00000403
NPBIND_MAGIC = bytes.fromhex('d294a018')
RB4_TITLE_IDS = {'CUSA02084', 'CUSA02901'}
SHA256_CHUNK_SIZE = 4 * 1024 * 1024  # 4 MiB chunks for responsive streaming of 10+ GB PKGs


@dataclass
class StatusBadgeInfo:
    level: str   # 'ok', 'warn', 'block', 'idle'
    badge: str
    detail: str


@dataclass
class StandalonePkgInspection:
    pkg_info: PkgInfo
    package_type: str
    rb4dx_status: StatusBadgeInfo
    npbind_status: StatusBadgeInfo


@dataclass
class PkgVerifyResult:
    ok: bool
    exit_code: int
    summary: str
    output: str


def resolve_packager_exe(configured_path=None, *, root=None) -> Path | None:
    """Resolve user-supplied orbis-pub-cmd.exe from settings or inputs/tools/ (dev or frozen)."""
    candidates = []
    if configured_path:
        p = Path(configured_path)
        if p.is_dir():
            p = p / 'orbis-pub-cmd.exe'
        candidates.append(p)
    base = Path(root) if root is not None else ROOT
    candidates.append(base / 'inputs/tools/orbis-pub-cmd.exe')
    for candidate in candidates:
        if candidate.is_file() and candidate.name.lower() == 'orbis-pub-cmd.exe':
            return candidate.resolve()
    return None


def resolve_pkgtool_exe(pkgtool_exe=None, *, root=None) -> Path | None:
    """Resolve native Windows PkgTool.Local.exe (dev or frozen, shared or portable cache)."""
    if pkgtool_exe is not None:
        p = Path(pkgtool_exe)
        return p if p.is_file() else None
    if root is not None:
        for candidate in (
            Path(root) / '.cache/tools/pkgtool-win-x64/PkgTool.Local.exe',
            resolve_cache_dir(root) / 'tools/pkgtool-win-x64/PkgTool.Local.exe',
        ):
            if candidate.is_file():
                return candidate
        return None
    return PKGTOOL_EXE if PKGTOOL_EXE.is_file() else None


def format_package_type(pkg_info: PkgInfo) -> str:
    """Return human-readable PS4 package category/type label."""
    if pkg_info is None or pkg_info.error:
        return 'Invalid / Unknown'
    cat = (pkg_info.category or '').strip().lower()
    if pkg_info.role == 'standalone_merged':
        return 'gd · Standalone App (pkg_ps4_app)'
    if pkg_info.role == 'base':
        return 'gd · Base App (pkg_ps4_app)'
    if pkg_info.role == 'update':
        return 'gp · Update Patch (pkg_ps4_patch)'
    if pkg_info.role == 'dlc':
        return 'ac · DLC / Add-On (pkg_ps4_ac_data)'
    return cat or 'Unknown'


def _load_restore_npbind_validator():
    """Load validate_npbind_bytes from core/static/restore_npbind.py (works in dev and frozen modes)."""
    for base in (BUNDLE_ROOT, ROOT):
        script = base / 'core/static/restore_npbind.py'
        if script.is_file():
            spec = importlib.util.spec_from_file_location('gui_restore_npbind', script)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod.validate_npbind_bytes
    return None


def read_pkg_entry_info(pkg_path: Path, target_entry_id: int) -> dict | None:
    """Inspect a PS4 PKG's 32-byte entry table for target_entry_id without extracting PFS data."""
    pkg_path = Path(pkg_path)
    if not pkg_path.is_file():
        return None
    size = pkg_path.stat().st_size
    with pkg_path.open('rb') as stream:
        header = stream.read(0x40)
        if len(header) < 0x40 or header[:4] != b'\x7fCNT':
            return None
        entry_count = struct.unpack_from('>I', header, 0x10)[0]
        table_offset = struct.unpack_from('>I', header, 0x18)[0]
        if entry_count == 0 or table_offset + entry_count * 32 > size:
            return None
        stream.seek(table_offset)
        table = stream.read(entry_count * 32)
        for idx in range(entry_count):
            eid, fn_off, flags1, flags2, data_off, data_sz = struct.unpack_from('>IIIIII', table, idx * 32)
            if eid == target_entry_id:
                encrypted = bool(flags1 & 0x80000000)
                raw = None
                if not encrypted and data_off + data_sz <= size:
                    stream.seek(data_off)
                    raw = stream.read(data_sz)
                return {
                    'index': idx,
                    'id': eid,
                    'flags1': flags1,
                    'flags2': flags2,
                    'encrypted': encrypted,
                    'offset': data_off,
                    'size': data_sz,
                    'raw_bytes': raw,
                }
    return None


def validate_npbind_data(binding: bytes, *, title_id: str = '', source_label: str = '') -> StatusBadgeInfo:
    """Validate raw npbind.dat bytes and return a structured UI status badge."""
    if binding is None:
        return StatusBadgeInfo('idle', 'Not Present / N/A', 'No NPBIND_DAT entry found in this PKG.')
    if not binding or not any(binding):
        return StatusBadgeInfo(
            'block',
            'Zeroed / Invalid',
            f'NPBIND_DAT is empty/all-zero ({len(binding)} bytes); trophies / NP binding were stripped.',
        )

    tid = str(title_id or '').strip().upper()
    if tid in RB4_TITLE_IDS:
        rb4_validator = _load_restore_npbind_validator()
        if rb4_validator is not None:
            try:
                rb4_validator(binding, source_label=source_label)
                return StatusBadgeInfo(
                    'ok',
                    'Valid',
                    f'Valid {len(binding)}-byte RB4 npbind.dat (NPWR09056_00, SHA-1 verified).',
                )
            except Exception as exc:
                return StatusBadgeInfo('block', 'Zeroed / Invalid', str(exc))

    # Generic PS4 NPBIND_DAT validation (magic 0xd294a018 + trailing 20-byte SHA-1 footer)
    magic = binding[:4].hex() if len(binding) >= 4 else binding.hex()
    if len(binding) < 24 or binding[:4] != NPBIND_MAGIC:
        return StatusBadgeInfo(
            'block',
            'Zeroed / Invalid',
            f'Invalid NPBIND_DAT header ({len(binding)} bytes, magic 0x{magic}, expected 0xd294a018).',
        )
    if hashlib.sha1(binding[:-20]).digest() != binding[-20:]:
        return StatusBadgeInfo(
            'block',
            'Zeroed / Invalid',
            f'NPBIND_DAT ({len(binding)} bytes) failed SHA-1 footer verification.',
        )
    m = re.search(rb'NPWR\d{5}_\d{2}', binding)
    comm_id = m.group(0).decode('ascii') if m else 'magic + SHA-1 OK'
    return StatusBadgeInfo(
        'ok',
        'Valid',
        f'Valid {len(binding)}-byte npbind.dat ({comm_id}).',
    )


def inspect_pkg_npbind(pkg_path: Path, *, pkg_info: PkgInfo | None = None, pkgtool_exe=None, root=None) -> StatusBadgeInfo:
    """Inspect a PKG's NPBIND_DAT entry without extracting the full PFS image."""
    pkg_path = Path(pkg_path)
    if pkg_info is not None and pkg_info.role == 'dlc':
        return StatusBadgeInfo('idle', 'Not Present / N/A', 'DLC packages (CATEGORY=ac) do not carry game npbind.dat.')

    entry = read_pkg_entry_info(pkg_path, NPBIND_ENTRY_ID)
    if entry is None:
        return StatusBadgeInfo('idle', 'Not Present / N/A', 'No NPBIND_DAT entry (0x0403) present in this PKG.')

    raw = entry.get('raw_bytes')
    if raw is not None and not entry['encrypted']:
        return validate_npbind_data(
            raw,
            title_id=pkg_info.title_id if pkg_info else '',
            source_label=pkg_path.name,
        )

    # Encrypted NPBIND_DAT (Enc? 3) — extract only this single metadata entry with native PkgTool.Local.exe
    tool = resolve_pkgtool_exe(pkgtool_exe, root=root)
    if tool is None:
        return StatusBadgeInfo(
            'warn',
            'Encrypted (Run Setup)',
            'NPBIND_DAT entry is present and encrypted; run First-Time Setup so PkgTool.Local.exe can verify it.',
        )
    creation = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    with tempfile.TemporaryDirectory(prefix='rb4dx-npbind-check-') as tmp_dir:
        out_file = Path(tmp_dir) / 'npbind.dat'
        cmd = pkgtool_command(
            'pkg_extractentry', '--passcode', '0' * 32,
            str(pkg_path), str(entry['index']), str(out_file),
            exe=tool,
        )
        try:
            res = subprocess.run(
                [str(a) for a in cmd],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding='utf-8', errors='replace',
                timeout=20, creationflags=creation,
            )
        except Exception as exc:
            return StatusBadgeInfo('warn', 'Unreadable', f'Could not run PkgTool.Local.exe: {exc}')
        if res.returncode != 0 or not out_file.is_file():
            detail = (res.stdout or '').strip() or f'pkg_extractentry exited with code {res.returncode}'
            return StatusBadgeInfo('warn', 'Encrypted / Locked', f'Could not decrypt NPBIND_DAT with zero passcode: {detail}')
        return validate_npbind_data(
            out_file.read_bytes(),
            title_id=pkg_info.title_id if pkg_info else '',
            source_label=pkg_path.name,
        )


def classify_rb4dx_status(pkg_info: PkgInfo, *, packager_path=None) -> StatusBadgeInfo:
    """Classify RB4DX status (RB4DX Patched / Stock / Non-RB4 / N/A) via lightweight inspection."""
    if pkg_info is None or pkg_info.error:
        return StatusBadgeInfo('block', 'Invalid PKG', pkg_info.error if pkg_info else 'No PKG loaded.')
    tid = (pkg_info.title_id or '').strip().upper()
    if tid not in RB4_TITLE_IDS or pkg_info.role == 'dlc':
        return StatusBadgeInfo(
            'idle',
            'Non-RB4 / N/A',
            'Not a Rock Band 4 game/update PKG (universal PS4 PKG or DLC).',
        )

    if pkg_info.role == 'standalone_merged':
        kind = detect_rb4dx_pkg_kind(pkg_info, packager=packager_path)
        if kind == 'rb4dx_patched':
            return StatusBadgeInfo(
                'ok',
                'RB4DX Patched',
                'Contains RB4DX/ Deluxe overlay assets or verified RB4DX build report.',
            )
        return StatusBadgeInfo(
            'idle',
            'Stock',
            'Unmodified Rock Band 4 standalone merged PKG (no RB4DX/ overlay detected).',
        )

    # Check update (gp) or base (gd v01.00) via fast sibling report or img_file_list if available
    if pkg_info.role == 'update':
        report_path = pkg_info.path.parent / 'build-report.json'
        if report_path.is_file():
            try:
                import json
                rep = json.loads(report_path.read_text(encoding='utf-8'))
                if rep.get('package', {}).get('output_name') == pkg_info.path.name:
                    return StatusBadgeInfo('ok', 'RB4DX Patched', 'Matched sibling RB4DX build-report.json.')
            except Exception:
                pass
        if packager_path and Path(packager_path).is_file():
            creation = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
            try:
                res = subprocess.run(
                    [str(packager_path), 'img_file_list', '--passcode', '0' * 32, str(pkg_info.path)],
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, encoding='utf-8', errors='replace',
                    timeout=15, creationflags=creation,
                )
                if res.returncode == 0 and 'rb4dx/' in (res.stdout or '').lower():
                    return StatusBadgeInfo('ok', 'RB4DX Patched', 'Detected RB4DX/ overlay inside update patch.')
            except Exception:
                pass
    return StatusBadgeInfo(
        'idle',
        'Stock',
        f'Unmodified Rock Band 4 {pkg_info.role} package (no RB4DX/ overlay detected).',
    )


def inspect_standalone_pkg(path, *, packager_path=None, pkgtool_exe=None, root=None) -> StandalonePkgInspection:
    """Perform full lightweight metadata + RB4DX + npbind.dat inspection on any PS4 PKG."""
    pkg_info = inspect_pkg_file(path)
    resolved_packager = resolve_packager_exe(packager_path, root=root)
    pkg_type = format_package_type(pkg_info)
    rb4dx_status = classify_rb4dx_status(pkg_info, packager_path=resolved_packager)
    if pkg_info.error:
        npbind_status = StatusBadgeInfo('idle', 'Not Present / N/A', pkg_info.error)
    else:
        npbind_status = inspect_pkg_npbind(
            pkg_info.path, pkg_info=pkg_info, pkgtool_exe=pkgtool_exe, root=root,
        )
    return StandalonePkgInspection(
        pkg_info=pkg_info,
        package_type=pkg_type,
        rb4dx_status=rb4dx_status,
        npbind_status=npbind_status,
    )


def compute_file_sha256_streaming(
    path,
    *,
    chunk_size: int = SHA256_CHUNK_SIZE,
    log_cb=None,
    progress_cb=None,
    cancel_check=None,
) -> str:
    """Compute SHA-256 of a large PKG in streaming chunks with throttled progress updates."""
    file_path = Path(path)
    if not file_path.is_file():
        raise FileNotFoundError(f'File not found: {file_path}')
    total = file_path.stat().st_size
    hasher = hashlib.sha256()
    done = 0
    last_pct = -1
    if progress_cb:
        progress_cb(0, max(1, total), f'Computing SHA-256 for {file_path.name}...')
    with file_path.open('rb') as stream:
        while True:
            if cancel_check and cancel_check():
                raise RuntimeError('SHA-256 calculation cancelled.')
            block = stream.read(chunk_size)
            if not block:
                break
            hasher.update(block)
            done += len(block)
            if progress_cb and total > 0:
                pct = int((done * 100) // total)
                if pct != last_pct:
                    last_pct = pct
                    progress_cb(done, total, f'Hashing {file_path.name} ({pct}%)...')
    digest = hasher.hexdigest()
    if progress_cb:
        progress_cb(1, 1, f'SHA-256 computed: {digest[:16]}...')
    if log_cb:
        log_cb(f'SHA-256 ({file_path.name}): {digest}')
    return digest


def build_img_verify_command(packager_path, pkg_path) -> list[str]:
    """Construct the orbis-pub-cmd.exe img_verify command with zero passcode and integrity check on."""
    return [
        str(packager_path),
        'img_verify',
        '--passcode', '0' * 32,
        '--format_check', 'off',
        '--integrity_check', 'on',
        str(pkg_path),
    ]


def run_pkg_integrity_verify(
    pkg_path,
    packager_path=None,
    *,
    root=None,
    log_cb=None,
    progress_cb=None,
    cancel_check=None,
) -> PkgVerifyResult:
    """Run orbis-pub-cmd.exe img_verify in a hidden child process and stream output live."""
    pkg = Path(pkg_path)
    if not pkg.is_file():
        raise RuntimeError(f'PKG file not found: {pkg}')
    tool = resolve_packager_exe(packager_path, root=root)
    if tool is None:
        raise RuntimeError(
            'orbis-pub-cmd.exe not found. Import Fake PKG Tools 3.87 via the First-Run BYO Setup Card '
            '(inputs\\tools\\orbis-pub-cmd.exe) to enable PKG integrity verification.'
        )
    cmd = build_img_verify_command(tool, pkg)
    if progress_cb:
        progress_cb(0, 0, f'Verifying {pkg.name} (img_verify)...')
    if log_cb:
        log_cb(f'Running img_verify on {pkg.name}...')
    try:
        output = _stream_subprocess(
            cmd,
            cwd=tool.parent,
            env=environment(),
            log_cb=log_cb,
            cancel_check=cancel_check,
        )
    except RuntimeError as exc:
        msg = str(exc)
        if 'cancelled' in msg.lower():
            raise
        if progress_cb:
            progress_cb(1, 1, f'Integrity verification failed for {pkg.name}.')
        return PkgVerifyResult(
            ok=False,
            exit_code=1,
            summary='Integrity Check Failed',
            output=msg,
        )
    if progress_cb:
        progress_cb(1, 1, f'Integrity verified: {pkg.name}')
    return PkgVerifyResult(
        ok=True,
        exit_code=0,
        summary='Integrity Verified (PASS)',
        output=output,
    )
