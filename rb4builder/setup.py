from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
import hashlib
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import threading
import time
import urllib.request
import uuid
import zipfile
from .common import (
    BUNDLE_ROOT, CACHE_DIR, CLANG_EXE, LLD_EXE, LLVM_DIR, LLVM_VERSION, LOCK, OO_SDK_DIR, OO_SDK_WIN_BIN_DIR,
    PKGTOOL_DIR, PKGTOOL_EXE, ROOT,
    is_portable_mode, llvm_tool_path, pkgtool_command, read_json, run, sha256, write_json,
)

DOTNET_INSTALL_HINT = (
    'Windows .NET 8+ SDK is required to build native PkgTool.Local.exe.\n'
    'Install the .NET 8 SDK on Windows with:\n'
    '  winget install Microsoft.DotNet.SDK.8\n'
    'and reopen PowerShell.'
)
NUGET_V3_SOURCE = 'https://api.nuget.org/v3/index.json'
PKGTOOL_REQUIRED_VERBS = (
    'pkg_extractfile',
    'pkg_recovergame',
    'pkg_restorenpbind',
    'pkg_verifyfiles',
)
DEFAULT_LLVM_SPEC = {
    'version': LLVM_VERSION,
    'url': 'https://github.com/llvm/llvm-project/releases/download/llvmorg-18.1.8/clang+llvm-18.1.8-x86_64-pc-windows-msvc.tar.xz',
    'sha256': '22c5907db053026cc2a8ff96d21c0f642a90d24d66c23c6d28ee7b1d572b82e8',
}
LLVM_REQUIRED_BINS = (
    'clang.exe',
    'ld.lld.exe',
    'lld-link.exe',
    'llvm-objcopy.exe',
    'llvm-readelf.exe',
)
LLVM_OPTIONAL_BINS = (
    'clang++.exe',
)
LLVM_RUNTIME_DLL_PREFIXES = (
    'api-ms-win-',
    'msvcp140',
    'vcruntime140',
    'ucrtbase',
    'concrt140',
)
SYSTEM_LLVM_BIN_DIRS = (
    Path(r'C:\Program Files\LLVM\bin'),
)
DOWNLOAD_CHUNK_SIZE = 256 * 1024
_LOG_LOCK = threading.Lock()


def _log(msg):
    with _LOG_LOCK:
        print(msg, flush=True)


def _is_valid_sha256(value):
    s = str(value or '').strip().lower()
    return len(s) == 64 and all(c in '0123456789abcdef' for c in s)


def _should_extract_llvm_member(rel_posix):
    """Select required LLVM binaries, VC/CRT runtime DLLs, and lib/clang builtin headers."""
    if rel_posix.startswith('lib/clang/'):
        return True
    if rel_posix.startswith('bin/'):
        name = rel_posix[len('bin/'):]
        if '/' in name:
            return False
        lower = name.lower()
        if lower in LLVM_REQUIRED_BINS or lower in LLVM_OPTIONAL_BINS:
            return True
        if lower.endswith('.dll') and lower.startswith(LLVM_RUNTIME_DLL_PREFIXES):
            return True
    return False


def _download_file_verified(url, dest_path, expected_sha256, *, label='Download', timeout=300, opener=None):
    """Stream-download to a .part file with throttled MB/s progress, SHA-256 verify, and atomic replace."""
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    expected = str(expected_sha256 or '').strip().lower()
    if not _is_valid_sha256(expected):
        raise RuntimeError(f'{label} is missing a pinned 64-char SHA-256.')
    if dest.is_file() and sha256(dest) == expected:
        return dest

    partial = dest.with_name(dest.name + '.part')
    open_fn = opener or (lambda u: urllib.request.urlopen(
        urllib.request.Request(u, headers={'User-Agent': 'RB4DX-Static-Builder/0.3'}),
        timeout=timeout,
    ))

    started = time.monotonic()
    last_report = started
    downloaded = 0
    hasher = hashlib.sha256()
    try:
        with open_fn(url) as response, partial.open('wb') as output:
            hdrs = getattr(response, 'headers', None)
            total = 0
            if hdrs is not None:
                try:
                    total = int(hdrs.get('Content-Length') or 0)
                except (TypeError, ValueError):
                    total = 0
            if total > 0:
                _log(f'[{label}] Downloading ({total / (1024 ** 2):.1f} MB)...')
            else:
                _log(f'[{label}] Downloading...')
            while True:
                chunk = response.read(DOWNLOAD_CHUNK_SIZE)
                if not chunk:
                    break
                output.write(chunk)
                hasher.update(chunk)
                downloaded += len(chunk)
                now = time.monotonic()
                if now - last_report >= 1.0:
                    elapsed = max(0.05, now - started)
                    speed = (downloaded / (1024 ** 2)) / elapsed
                    if total > 0:
                        pct = min(100, int((downloaded * 100) // total))
                        _log(
                            f'[{label}] {downloaded / (1024 ** 2):.1f} / {total / (1024 ** 2):.1f} MB '
                            f'({pct}%) · {speed:.1f} MB/s'
                        )
                    else:
                        _log(f'[{label}] {downloaded / (1024 ** 2):.1f} MB · {speed:.1f} MB/s')
                    last_report = now

        actual = hasher.hexdigest()
        if actual != expected:
            partial.unlink(missing_ok=True)
            raise RuntimeError(
                f'{label} download does not match its pinned SHA256 '
                f'(got {actual}, expected {expected}).'
            )
        partial.replace(dest)
        elapsed = max(0.05, time.monotonic() - started)
        speed = (downloaded / (1024 ** 2)) / elapsed
        _log(f'[{label}] Downloaded {downloaded / (1024 ** 2):.1f} MB in {elapsed:.1f}s ({speed:.1f} MB/s) — SHA-256 OK.')
        return dest
    except Exception:
        partial.unlink(missing_ok=True)
        raise


def verify_llvm_native(llvm_dir=None):
    """Verify portable/system Windows clang.exe and ld.lld.exe execute natively and report LLVM 18."""
    base = Path(llvm_dir) if llvm_dir is not None else LLVM_DIR
    clang_exe = llvm_tool_path('clang.exe', base)
    lld_exe = llvm_tool_path('ld.lld.exe', base)
    for label, binary in (('clang.exe', clang_exe), ('ld.lld.exe', lld_exe)):
        if not binary.is_file():
            raise RuntimeError(f'Portable Windows LLVM binary missing: {binary}')
    clang_ver = run([str(clang_exe), '--version'], cwd=base, capture=True)
    lld_ver = run([str(lld_exe), '--version'], cwd=base, capture=True)
    if '18.' not in clang_ver.splitlines()[0]:
        raise RuntimeError(f'Portable Windows clang.exe must be LLVM 18 (found: {clang_ver.splitlines()[0]}).')
    if '18.' not in lld_ver.splitlines()[0]:
        raise RuntimeError(f'Portable Windows ld.lld.exe must be LLD 18 (found: {lld_ver.splitlines()[0]}).')
    return {'clang': clang_ver, 'lld': lld_ver}


def detect_system_llvm_18(*, extra_bin_dirs=None, which_fn=None, verify_fn=None):
    """Detect a pre-installed system LLVM 18.x toolchain in C:\\Program Files\\LLVM\\bin or PATH."""
    which = which_fn or shutil.which
    verify = verify_fn or verify_llvm_native
    candidates = []
    for d in (extra_bin_dirs or ()):
        candidates.append(Path(d))
    for d in SYSTEM_LLVM_BIN_DIRS:
        candidates.append(d)
    for exe_name in ('clang.exe', 'clang'):
        found = which(exe_name)
        if found:
            candidates.append(Path(found).resolve().parent)

    seen = set()
    for bin_dir in candidates:
        try:
            norm = str(bin_dir.resolve()).lower()
        except OSError:
            norm = str(bin_dir).lower()
        if norm in seen:
            continue
        seen.add(norm)
        if not bin_dir.is_dir():
            continue
        if not all((bin_dir / name).is_file() for name in ('clang.exe', 'ld.lld.exe', 'lld-link.exe')):
            continue
        llvm_root = bin_dir.parent
        try:
            versions = verify(llvm_root)
        except Exception:
            continue
        return llvm_root, versions
    return None


def _replace_dir_atomically(staging_dir, dest_dir):
    """Atomically swap staging_dir into dest_dir, restoring backup if rename fails."""
    staging = Path(staging_dir)
    dest = Path(dest_dir)
    dest.parent.mkdir(parents=True, exist_ok=True)
    backup = None
    if dest.exists():
        backup = dest.with_name(f'{dest.name}.old-{uuid.uuid4().hex[:6]}')
        dest.rename(backup)
    try:
        staging.rename(dest)
    except Exception:
        if backup is not None and backup.exists() and not dest.exists():
            backup.rename(dest)
        raise
    if backup is not None and backup.exists():
        shutil.rmtree(backup, ignore_errors=True)


def _extract_minimal_llvm_zip(archive, staging_dir):
    """Extract pre-trimmed minimal LLVM ZIP with path-traversal and symlink guards."""
    staging = Path(staging_dir)
    staging.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive, 'r') as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            if stat.S_ISLNK(info.external_attr >> 16):
                raise RuntimeError('Minimal LLVM ZIP contains an unexpected symlink: ' + info.filename)
            rel = PurePosixPath(info.filename.replace('\\', '/'))
            if rel.is_absolute() or '..' in rel.parts or not rel.parts:
                raise RuntimeError('Unexpected path in minimal LLVM ZIP: ' + info.filename)
            target = staging.joinpath(*rel.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info, 'r') as stream, target.open('wb') as out:
                shutil.copyfileobj(stream, out, 1024 * 1024)


def _extract_upstream_llvm_tar_xz(archive, staging_dir, version=LLVM_VERSION, *, use_native_tar=True):
    """Extract only required LLVM binaries/DLLs/headers using fast Windows tar.exe or Python tarfile."""
    staging = Path(staging_dir)
    staging.mkdir(parents=True, exist_ok=True)
    top_dir = f'clang+llvm-{version}-x86_64-pc-windows-msvc'

    tar_bin = shutil.which('tar.exe') or shutil.which('tar') if (use_native_tar and os.name == 'nt') else None
    if tar_bin:
        patterns = [
            f'{top_dir}/bin/clang.exe',
            f'{top_dir}/bin/ld.lld.exe',
            f'{top_dir}/bin/lld-link.exe',
            f'{top_dir}/bin/llvm-objcopy.exe',
            f'{top_dir}/bin/llvm-readelf.exe',
            f'{top_dir}/bin/api-ms-win-*.dll',
            f'{top_dir}/bin/msvcp140*.dll',
            f'{top_dir}/bin/vcruntime140*.dll',
            f'{top_dir}/bin/ucrtbase.dll',
            f'{top_dir}/bin/concrt140.dll',
            f'{top_dir}/lib/clang/18/include',
        ]
        options = {'stdout': subprocess.PIPE, 'stderr': subprocess.STDOUT}
        if os.name == 'nt':
            options['creationflags'] = subprocess.CREATE_NO_WINDOW
        res = subprocess.run(
            [tar_bin, '-xf', str(archive), '-C', str(staging), '--strip-components=1', *patterns],
            **options,
        )
        if res.returncode == 0 and all((staging / 'bin' / name).is_file() for name in LLVM_REQUIRED_BINS):
            return

    # Fallback: selective Python tarfile extraction
    with tarfile.open(archive, 'r:xz') as source:
        for member in source:
            parts = PurePosixPath(member.name).parts
            if len(parts) < 2:
                continue
            relative = PurePosixPath(*parts[1:])
            rel_posix = relative.as_posix()
            if not _should_extract_llvm_member(rel_posix):
                continue
            if relative.is_absolute() or '..' in relative.parts or '\\' in str(relative):
                raise RuntimeError('Unexpected path in LLVM archive: ' + member.name)
            if member.isdir():
                continue
            if not member.isfile():
                raise RuntimeError('LLVM archive contains an unexpected symlink or special file: ' + member.name)
            target = staging / Path(*relative.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with source.extractfile(member) as stream, target.open('wb') as output:
                shutil.copyfileobj(stream, output, 1024 * 1024)


def setup_llvm(
    spec=None,
    *,
    minimal_spec=None,
    cache_dir=None,
    destination=None,
    allow_system_llvm=False,
    portable_mode=None,
    app_root=None,
    env=None,
    system_detector=None,
    opener=None,
    use_native_tar=True,
):
    """3-Tier LLVM 18.1.8 setup:
      0. Reuse already-populated cached destination when marker SHA-256 and required bins match.
      1. (When allow_system_llvm=True and NOT portable_mode) Reuse pre-installed system LLVM 18.x (Program Files or PATH).
      2. Download & verify pre-trimmed minimal .zip into atomic staging dir.
      3. Automatic fallback to official upstream .tar.xz with fast selective extraction.
    """
    spec = spec or DEFAULT_LLVM_SPEC
    cache = Path(cache_dir) if cache_dir is not None else CACHE_DIR
    cache.mkdir(parents=True, exist_ok=True)
    version = spec.get('version', LLVM_VERSION)
    dest = Path(destination) if destination is not None else (cache / f'tools/llvm-{version}')
    marker = dest / '.source-sha256'
    if portable_mode is None and (app_root is not None or env is not None):
        portable_mode = is_portable_mode(app_root, env=env)
    portable = bool(portable_mode)

    valid_markers = {str(spec.get('sha256') or '').strip().lower()}
    if isinstance(minimal_spec, dict) and _is_valid_sha256(minimal_spec.get('sha256')):
        valid_markers.add(minimal_spec['sha256'].strip().lower())

    # Tier 0: Already cached and valid
    if (marker.is_file()
            and marker.read_text(encoding='utf-8').strip().lower() in valid_markers
            and all((dest / 'bin' / name).is_file() for name in LLVM_REQUIRED_BINS)):
        versions = verify_llvm_native(dest)
        return {**versions, 'llvm_dir': str(dest), 'source': 'cached'}

    # Tier 1: System LLVM 18.x reuse (skipped in portable mode so the folder stays 100% self-contained)
    if allow_system_llvm and portable:
        _log('[LLVM] Portable mode active — skipping host system LLVM reuse to keep toolchain self-contained.')
    elif allow_system_llvm:
        detector = system_detector or detect_system_llvm_18
        detected = detector()
        if detected is not None:
            sys_root, versions = detected
            _log(f'[LLVM] Reusing compatible system LLVM 18.x at {sys_root}')
            return {**versions, 'llvm_dir': str(sys_root), 'source': 'system'}

    # Tier 2: Pinned minimal Windows ZIP (fast path)
    if (isinstance(minimal_spec, dict)
            and minimal_spec.get('url')
            and _is_valid_sha256(minimal_spec.get('sha256'))):
        min_sha = minimal_spec['sha256'].strip().lower()
        min_archive = cache / f'llvm-{version}-win64-minimal.zip'
        staging = dest.with_name(f'{dest.name}.staging-{uuid.uuid4().hex[:6]}')
        try:
            _download_file_verified(
                minimal_spec['url'], min_archive, min_sha,
                label=f'LLVM {version} Minimal', opener=opener,
            )
            _log(f'Extracting minimal Windows LLVM {version} into {dest}...')
            _extract_minimal_llvm_zip(min_archive, staging)
            missing = [name for name in LLVM_REQUIRED_BINS if not (staging / 'bin' / name).is_file()]
            if missing:
                raise RuntimeError(f'Minimal LLVM ZIP missing required binaries: {", ".join(missing)}')
            versions = verify_llvm_native(staging)
            (staging / '.source-sha256').write_text(min_sha + '\n', encoding='utf-8')
            _replace_dir_atomically(staging, dest)
            return {**versions, 'llvm_dir': str(dest), 'source': 'minimal-zip'}
        except Exception as exc:
            shutil.rmtree(staging, ignore_errors=True)
            _log(f'WARNING: Minimal LLVM ZIP setup failed ({exc}); falling back to official upstream LLVM archive...')

    # Tier 3: Official upstream .tar.xz with fast selective extraction
    archive = cache / f'clang+llvm-{version}-x86_64-pc-windows-msvc.tar.xz'
    _download_file_verified(
        spec['url'], archive, spec['sha256'],
        label=f'LLVM {version} Upstream', opener=opener,
    )
    _log(f'Extracting portable Windows LLVM {version} into {dest}...')
    staging = dest.with_name(f'{dest.name}.staging-{uuid.uuid4().hex[:6]}')
    try:
        _extract_upstream_llvm_tar_xz(archive, staging, version=version, use_native_tar=use_native_tar)
        missing = [name for name in LLVM_REQUIRED_BINS if not (staging / 'bin' / name).is_file()]
        if missing:
            raise RuntimeError(f'Extracted LLVM toolchain is missing required binaries: {", ".join(missing)}')
        versions = verify_llvm_native(staging)
        (staging / '.source-sha256').write_text(spec['sha256'].strip().lower() + '\n', encoding='utf-8')
        _replace_dir_atomically(staging, dest)
        return {**versions, 'llvm_dir': str(dest), 'source': 'upstream-tar-xz'}
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def parse_dotnet_major(version_text):
    """Parse major version integer from `dotnet --version` output (e.g. '8.0.404' -> 8)."""
    first_line = str(version_text or '').strip().splitlines()
    if not first_line:
        return None
    match = re.match(r'^(\d+)\.\d+', first_line[0].strip())
    return int(match.group(1)) if match else None


def detect_windows_dotnet_sdk(cwd=ROOT):
    """Verify the Windows host has a .NET 8+ SDK installed and return its version string."""
    options = {'cwd': str(cwd), 'stdout': subprocess.PIPE, 'stderr': subprocess.STDOUT}
    if os.name == 'nt':
        options['creationflags'] = subprocess.CREATE_NO_WINDOW
    try:
        result = subprocess.run(['dotnet', '--version'], **options)
    except FileNotFoundError as exc:
        raise RuntimeError(DOTNET_INSTALL_HINT) from exc
    output = (result.stdout or b'').decode('utf-8', errors='replace').strip()
    if result.returncode != 0:
        detail = f'\ndotnet --version failed (exit code {result.returncode}):\n{output}' if output else ''
        raise RuntimeError(DOTNET_INSTALL_HINT + detail)
    version = output.splitlines()[0].strip() if output else ''
    major = parse_dotnet_major(version)
    if major is None or major < 8:
        raise RuntimeError(
            f'Windows .NET 8+ SDK is required (found {version or "unknown"}).\n'
            f'{DOTNET_INSTALL_HINT}'
        )
    return version


def verify_pkgtool_native(exe=None):
    """Verify the native Windows PkgTool.Local.exe runs directly on Windows and exposes patched verbs."""
    binary = Path(exe) if exe is not None else PKGTOOL_EXE
    if not binary.is_file():
        raise RuntimeError(f'Native PkgTool.Local.exe was not produced at: {binary}')
    help_text = run(pkgtool_command('--help', exe=binary), cwd=binary.parent, capture=True)
    missing = [verb for verb in PKGTOOL_REQUIRED_VERBS if verb not in help_text]
    if 'Usage:' not in help_text or missing:
        raise RuntimeError(
            f'Native PkgTool.Local.exe verification failed at {binary} '
            f'(missing verbs: {", ".join(missing) or "usage header"}).'
        )
    return help_text


def build_pkgtool_native(library=None, output=None, log=None, dotnet_version=None):
    """Publish PkgTool.Local natively for win-x64 into <cache>/tools/pkgtool-win-x64/ and verify it."""
    library = Path(library) if library is not None else (CACHE_DIR / 'liborbispkg')
    output = Path(output) if output is not None else PKGTOOL_DIR
    log = Path(log) if log is not None else (CACHE_DIR / 'setup-dotnet.log')
    output.mkdir(parents=True, exist_ok=True)
    major = parse_dotnet_major(dotnet_version) if dotnet_version else None

    base_args = [
        'dotnet', 'publish', 'PkgTool.Local.csproj',
        '-c', 'Release', '-r', 'win-x64',
    ]
    tail_args = ['-o', str(output), '--nologo', '-v', 'quiet', '/p:WarningLevel=0']
    attempts = [
        base_args + ['--self-contained', 'true', '/p:PublishSingleFile=true',
                     '--source', NUGET_V3_SOURCE] + tail_args,
        base_args + ['--self-contained', 'true', '/p:PublishSingleFile=true'] + tail_args,
        base_args + ['--self-contained', 'true', '--source', NUGET_V3_SOURCE] + tail_args,
        base_args + ['--self-contained', 'false']
        + ([f'/p:TargetFramework=net{major}.0'] if major and major > 8 else [])
        + tail_args,
    ]
    last_error = None
    for cmd in attempts:
        try:
            run(cmd, cwd=library, log=log)
            last_error = None
            break
        except RuntimeError as exc:
            last_error = exc
    if last_error is not None:
        raise last_error

    exe = output / 'PkgTool.Local.exe'
    verify_pkgtool_native(exe)
    return exe


def checkout(name, source, *, cache_dir=None):
    cache = Path(cache_dir) if cache_dir is not None else CACHE_DIR
    target = cache / name
    if not (target / '.git').exists():
        target.mkdir(parents=True, exist_ok=True)
        if any(target.iterdir()):
            raise RuntimeError(f'Dependency directory is not empty: {target}')
        run(['git', 'init', str(target)], capture=True)
        run(['git', '-C', target, 'config', 'core.autocrlf', 'false'], capture=True)
        run(['git', '-C', target, 'config', 'core.longpaths', 'true'], capture=True)
        run(['git', '-C', target, 'remote', 'add', 'origin', source['url']], capture=True)
        if name == 'openorbis':
            run(['git', '-C', target, 'sparse-checkout', 'set', 'include'], capture=True)
        run(['git', '-C', target, 'fetch', '--filter=blob:none', '--depth', '1', 'origin', source['commit']])
        run(['git', '-C', target, 'checkout', '--detach', 'FETCH_HEAD'], capture=True)
    actual = run(['git', '-C', target, 'rev-parse', 'HEAD'], capture=True)
    if actual != source['commit']:
        raise RuntimeError(f'Unexpected commit in {target}; keep that directory and re-prepare the cache.')
    dirty = run(['git', '-C', target, 'status', '--porcelain', '--untracked-files=no'], capture=True)
    if name != 'liborbispkg' and dirty:
        raise RuntimeError(f'Local changes found in dependency {name}:\n{dirty}')
    return target


def sysroot(spec, *, cache_dir=None, opener=None):
    cache = Path(cache_dir) if cache_dir is not None else CACHE_DIR
    cache.mkdir(parents=True, exist_ok=True)
    archive = cache / 'toolchain-llvm-18.tar.gz'
    destination = cache / 'oo-sdk'
    marker = destination / '.source-sha256'
    win_bin_prefix = spec.get('win_bin_prefix', 'OpenOrbis/PS4Toolchain/bin/windows/')
    if (marker.is_file()
            and marker.read_text(encoding='utf-8').strip() == spec['sha256']
            and (destination / 'include/stdio.h').is_file()
            and (destination / 'bin/windows/create-fself.exe').is_file()):
        return destination

    _download_file_verified(
        spec['url'], archive, spec['sha256'],
        label='OpenOrbis v0.5.4', timeout=120, opener=opener,
    )
    staging = destination.with_name(f'{destination.name}.staging-{uuid.uuid4().hex[:6]}')
    staging.mkdir(parents=True, exist_ok=True)
    extract_roots = (
        (spec['prefix'], staging / 'include'),
        (win_bin_prefix, staging / 'bin/windows'),
    )
    try:
        with tarfile.open(archive, 'r:gz') as source:
            for member in source:
                matched = None
                for prefix, base_out in extract_roots:
                    if member.name.startswith(prefix):
                        matched = (prefix, base_out)
                        break
                if matched is None:
                    continue
                prefix, base_out = matched
                relative = PurePosixPath(member.name[len(prefix):])
                if not relative.parts:
                    continue
                if relative.is_absolute() or '..' in relative.parts or '\\' in str(relative):
                    raise RuntimeError('Unexpected path in OpenOrbis archive.')
                if member.isdir():
                    continue
                if not member.isfile():
                    raise RuntimeError('OpenOrbis archive contains an unexpected symlink or special file.')
                target = base_out / Path(*relative.parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                with source.extractfile(member) as stream, target.open('wb') as output:
                    shutil.copyfileobj(stream, output)
        if not (staging / 'include/stdio.h').is_file():
            raise RuntimeError('Sysroot does not contain stdio.h.')
        if not (staging / 'bin/windows/create-fself.exe').is_file():
            raise RuntimeError('OpenOrbis Windows toolchain binaries (bin/windows/create-fself.exe) missing.')
        (staging / '.source-sha256').write_text(spec['sha256'] + '\n', encoding='utf-8')
        _replace_dir_atomically(staging, destination)
        return destination
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def install():
    if os.name != 'nt':
        raise RuntimeError('This version of the builder runs natively on Windows.')
    if sys.version_info < (3, 11):
        raise RuntimeError('Python 3.11 or later is required.')
    if not shutil.which('git'):
        raise RuntimeError('Install Git for Windows and reopen PowerShell.')
    windows_dotnet = detect_windows_dotnet_sdk()
    _log(f'Using Windows .NET SDK: {windows_dotnet}')
    _log(f'Using toolchain cache directory: {CACHE_DIR}')
    lock = read_json(LOCK)
    for name, source in lock['repositories'].items():
        _log(f'Preparing {name} at {source["commit"][:12]}...')
        checkout(name, source, cache_dir=CACHE_DIR)
    library = CACHE_DIR / 'liborbispkg'
    patch = BUNDLE_ROOT / 'patches/liborbispkg.patch'
    try:
        run(['git', '-C', library, 'apply', '--check', patch], capture=True)
    except RuntimeError:
        run(['git', '-C', library, 'apply', '--reverse', '--check', patch], capture=True)
    else:
        run(['git', '-C', library, 'apply', patch], capture=True)
    # Refuse unrelated tracked changes even if our patch itself was already applied.
    changed = run(['git', '-C', library, 'diff', '--name-only'], capture=True).splitlines()
    if set(changed) != {'LibOrbisPkg/PFS/PFSCReader.cs', 'PkgTool/Program.cs'}:
        raise RuntimeError('Unexpected changes in the local LibOrbisPkg checkout.')
    for name, expected in lock['local_overlay_text_sha256'].items():
        text = (library / name).read_text(encoding='utf-8')
        if hashlib.sha256(text.encode('utf-8')).hexdigest() != expected:
            raise RuntimeError('Modified dependency file content does not match expected SHA256: ' + name)
    shutil.copyfile(BUNDLE_ROOT / 'patches/PkgTool.Local.csproj', library / 'PkgTool.Local.csproj')

    portable = is_portable_mode(ROOT)
    _log('Preparing OpenOrbis SDK and Windows LLVM 18.1.8 concurrently...')
    with ThreadPoolExecutor(max_workers=2) as pool:
        sysroot_future = pool.submit(sysroot, lock['sysroot'], cache_dir=CACHE_DIR)
        llvm_future = pool.submit(
            setup_llvm,
            lock.get('llvm', DEFAULT_LLVM_SPEC),
            minimal_spec=lock.get('llvm_minimal_windows'),
            cache_dir=CACHE_DIR,
            destination=LLVM_DIR,
            allow_system_llvm=not portable,
            portable_mode=portable,
        )
        oo_sdk = sysroot_future.result()
        llvm_info = llvm_future.result()

    versions = {
        'clang': llvm_info['clang'],
        'lld': llvm_info['lld'],
        'dotnet': windows_dotnet,
    }
    _log('Publishing native Windows PkgTool.Local.exe (win-x64)...')
    pkgtool_binary = build_pkgtool_native(
        library=library,
        output=PKGTOOL_DIR,
        log=CACHE_DIR / 'setup-dotnet.log',
        dotnet_version=windows_dotnet,
    )
    write_json(CACHE_DIR / 'setup.json', {
        'mode': 'native-windows',
        'cache_dir': str(CACHE_DIR),
        'versions': versions,
        'llvm_dir': llvm_info.get('llvm_dir', str(LLVM_DIR)),
        'llvm_source': llvm_info.get('source', 'cached'),
        'oo_sdk_win_bin': str(oo_sdk / 'bin/windows'),
        'pkgtool_exe': str(pkgtool_binary),
        'dependencies_lock_sha256': sha256(LOCK),
        'liborbispkg_patch_sha256': sha256(patch),
    })
    _log('Dependencies ready (native Windows; no WSL required). Nothing was installed on the console.')
