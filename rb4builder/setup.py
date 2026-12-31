from pathlib import Path, PurePosixPath
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tarfile
import urllib.request
from .common import (
    CLANG_EXE, LLD_EXE, LLVM_DIR, LLVM_VERSION, LOCK, OO_SDK_DIR, OO_SDK_WIN_BIN_DIR,
    PKGTOOL_DIR, PKGTOOL_EXE, ROOT,
    llvm_tool_path, pkgtool_command, read_json, run, sha256, wsl, write_json,
)

PREFERRED_UBUNTU_DISTROS = ('Ubuntu-24.04', 'Ubuntu-22.04', 'Ubuntu')
WSL_INSTALL_HINT = (
    'No Ubuntu WSL distribution is installed. Install Ubuntu 24.04 in an elevated PowerShell with:\n'
    '  wsl --install -d Ubuntu-24.04'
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
    'clang++.exe',
    'ld.lld.exe',
    'lld-link.exe',
    'llvm-objcopy.exe',
    'llvm-readelf.exe',
)
LLVM_RUNTIME_DLL_PREFIXES = (
    'api-ms-win-',
    'msvcp140',
    'vcruntime140',
    'ucrtbase',
    'concrt140',
)


def _should_extract_llvm_member(rel_posix):
    """Select required LLVM binaries, VC/CRT runtime DLLs, and lib/clang builtin headers."""
    if rel_posix.startswith('lib/clang/'):
        return True
    if rel_posix.startswith('bin/'):
        name = rel_posix[len('bin/'):]
        if '/' in name:
            return False
        lower = name.lower()
        if lower in LLVM_REQUIRED_BINS:
            return True
        if lower.endswith('.dll') and lower.startswith(LLVM_RUNTIME_DLL_PREFIXES):
            return True
    return False


def verify_llvm_native(llvm_dir=None):
    """Verify portable Windows clang.exe and ld.lld.exe execute natively and report LLVM 18."""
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


def setup_llvm(spec=None, *, cache_dir=None, destination=None):
    """Download, verify SHA256, extract, and validate portable Windows LLVM 18.1.8."""
    spec = spec or DEFAULT_LLVM_SPEC
    cache = Path(cache_dir) if cache_dir is not None else (ROOT / '.cache')
    cache.mkdir(parents=True, exist_ok=True)
    version = spec.get('version', LLVM_VERSION)
    archive = cache / f'clang+llvm-{version}-x86_64-pc-windows-msvc.tar.xz'
    dest = Path(destination) if destination is not None else LLVM_DIR
    marker = dest / '.source-sha256'
    if (marker.is_file()
            and marker.read_text(encoding='utf-8').strip() == spec['sha256']
            and all((dest / 'bin' / name).is_file() for name in LLVM_REQUIRED_BINS)):
        return verify_llvm_native(dest)

    if not archive.is_file() or sha256(archive) != spec['sha256']:
        partial = archive.with_name(archive.name + '.part')
        print(f'Downloading portable Windows LLVM {version} (~936 MB)...', flush=True)
        request = urllib.request.Request(spec['url'], headers={'User-Agent': 'RB4DX-Static-Builder/0.2'})
        with urllib.request.urlopen(request, timeout=300) as response, partial.open('wb') as output:
            shutil.copyfileobj(response, output, 1024 * 1024)
        if sha256(partial) != spec['sha256']:
            partial.unlink(missing_ok=True)
            raise RuntimeError('Portable Windows LLVM download does not match its pinned SHA256.')
        partial.replace(archive)

    print(f'Extracting portable Windows LLVM {version} into {dest}...', flush=True)
    dest.mkdir(parents=True, exist_ok=True)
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
            target = dest / Path(*relative.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with source.extractfile(member) as stream, target.open('wb') as output:
                shutil.copyfileobj(stream, output, 1024 * 1024)

    missing = [name for name in LLVM_REQUIRED_BINS if not (dest / 'bin' / name).is_file()]
    if missing:
        raise RuntimeError(f'Extracted LLVM toolchain is missing required binaries: {", ".join(missing)}')
    versions = verify_llvm_native(dest)
    marker.write_text(spec['sha256'] + '\n', encoding='utf-8')
    return versions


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
    """Publish PkgTool.Local natively for win-x64 into .cache/tools/pkgtool-win-x64/ and verify it."""
    library = Path(library) if library is not None else (ROOT / '.cache/liborbispkg')
    output = Path(output) if output is not None else PKGTOOL_DIR
    log = Path(log) if log is not None else (ROOT / '.cache/setup-dotnet.log')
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


def parse_wsl_distro_list(raw):
    """Parse `wsl -l -q` output (UTF-16LE with null bytes, UTF-8, or str) into clean distro names."""
    if isinstance(raw, bytes):
        if raw.startswith((b'\xff\xfe', b'\xfe\xff')):
            text = raw.decode('utf-16', errors='replace')
        elif b'\x00' in raw:
            text = raw.decode('utf-16-le', errors='replace')
        else:
            text = raw.decode('utf-8', errors='replace')
    else:
        text = str(raw or '')
    text = text.replace('\x00', '').lstrip('\ufeff')
    return [line.strip() for line in text.splitlines() if line.strip()]


def select_ubuntu_distro(distros):
    """Pick the best installed Ubuntu WSL distro, preferring Ubuntu-24.04 / Ubuntu-22.04 / Ubuntu."""
    cleaned = [name.strip() for name in (distros or []) if str(name).strip()]
    if not cleaned:
        raise RuntimeError(WSL_INSTALL_HINT)
    by_lower = {name.lower(): name for name in cleaned}
    for preferred in PREFERRED_UBUNTU_DISTROS:
        match = by_lower.get(preferred.lower())
        if match:
            return match
    for name in cleaned:
        if name.lower().startswith('ubuntu'):
            return name
    raise RuntimeError(
        f'No Ubuntu WSL distribution found (installed: {", ".join(cleaned)}).\n'
        'Install Ubuntu 24.04 with:\n'
        '  wsl --install -d Ubuntu-24.04\n'
        'or pass --distro <name> explicitly.'
    )


def detect_wsl_distro():
    """Run `wsl -l -q` and automatically select the preferred installed Ubuntu distro."""
    options = {'stdout': subprocess.PIPE, 'stderr': subprocess.PIPE}
    if os.name == 'nt':
        options['creationflags'] = subprocess.CREATE_NO_WINDOW
    try:
        result = subprocess.run(['wsl', '-l', '-q'], **options)
    except FileNotFoundError as exc:
        raise RuntimeError(
            'WSL (wsl.exe) is not installed or not on PATH.\n'
            'Install Ubuntu 24.04 in an elevated PowerShell with:\n'
            '  wsl --install -d Ubuntu-24.04'
        ) from exc
    distros = parse_wsl_distro_list(result.stdout or b'')
    if result.returncode != 0 and not distros:
        raise RuntimeError(WSL_INSTALL_HINT)
    return select_ubuntu_distro(distros)


def resolve_wsl_distro(distro=None):
    """Return an explicit WSL distro name if provided, otherwise auto-detect an installed Ubuntu distro."""
    if distro is not None and str(distro).strip():
        return str(distro).strip()
    return detect_wsl_distro()


def checkout(name, source):
    target = ROOT / '.cache' / name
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


def sysroot(spec):
    cache = ROOT / '.cache'
    cache.mkdir(exist_ok=True)
    archive = cache / 'toolchain-llvm-18.tar.gz'
    if not archive.is_file() or sha256(archive) != spec['sha256']:
        partial = archive.with_name(archive.name + '.part')
        print('Downloading OpenOrbis v0.5.4 headers (~159 MB)...', flush=True)
        request = urllib.request.Request(spec['url'], headers={'User-Agent': 'RB4DX-Static-Builder/0.1'})
        with urllib.request.urlopen(request, timeout=60) as response, partial.open('wb') as output:
            shutil.copyfileobj(response, output, 1024 * 1024)
        if sha256(partial) != spec['sha256']:
            raise RuntimeError('OpenOrbis download does not match its pinned SHA256.')
        partial.replace(archive)
    destination = cache / 'oo-sdk'
    marker = destination / '.source-sha256'
    win_bin_prefix = spec.get('win_bin_prefix', 'OpenOrbis/PS4Toolchain/bin/windows/')
    if (marker.is_file()
            and marker.read_text().strip() == spec['sha256']
            and (destination / 'include/stdio.h').is_file()
            and (destination / 'bin/windows/create-fself.exe').is_file()):
        return destination
    destination.mkdir(exist_ok=True)
    extract_roots = (
        (spec['prefix'], destination / 'include'),
        (win_bin_prefix, destination / 'bin/windows'),
    )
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
    if not (destination / 'include/stdio.h').is_file():
        raise RuntimeError('Sysroot does not contain stdio.h.')
    if not (destination / 'bin/windows/create-fself.exe').is_file():
        raise RuntimeError('OpenOrbis Windows toolchain binaries (bin/windows/create-fself.exe) missing.')
    marker.write_text(spec['sha256'] + '\n')
    return destination


def install(distro=None, skip_system_packages=False):
    if os.name != 'nt':
        raise RuntimeError('This version of the builder runs natively on Windows.')
    if sys.version_info < (3, 11):
        raise RuntimeError('Python 3.11 or later is required.')
    if not shutil.which('git'):
        raise RuntimeError('Install Git for Windows and reopen PowerShell.')
    windows_dotnet = detect_windows_dotnet_sdk()
    print(f'Using Windows .NET SDK: {windows_dotnet}', flush=True)
    lock = read_json(LOCK)
    for name, source in lock['repositories'].items():
        print(f'Preparing {name} at {source["commit"][:12]}...', flush=True)
        checkout(name, source)
    library = ROOT / '.cache/liborbispkg'
    patch = ROOT / 'patches/liborbispkg.patch'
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
    shutil.copyfile(ROOT / 'patches/PkgTool.Local.csproj', library / 'PkgTool.Local.csproj')
    oo_sdk = sysroot(lock['sysroot'])
    print('Preparing portable Windows LLVM 18.1.8...', flush=True)
    llvm_versions = setup_llvm(lock.get('llvm', DEFAULT_LLVM_SPEC))
    versions = {
        'clang': llvm_versions['clang'],
        'lld': llvm_versions['lld'],
        'dotnet': windows_dotnet,
    }
    print('Publishing native Windows PkgTool.Local.exe (win-x64)...', flush=True)
    pkgtool_binary = build_pkgtool_native(
        library=library,
        output=PKGTOOL_DIR,
        log=ROOT / '.cache/setup-dotnet.log',
        dotnet_version=windows_dotnet,
    )
    write_json(ROOT / '.cache/setup.json', {
        'mode': 'native-windows',
        'versions': versions,
        'llvm_dir': str(LLVM_DIR),
        'oo_sdk_win_bin': str(oo_sdk / 'bin/windows'),
        'pkgtool_exe': str(pkgtool_binary),
        'dependencies_lock_sha256': sha256(LOCK),
        'liborbispkg_patch_sha256': sha256(patch),
    })
    print('Dependencies ready (native Windows; no WSL required). Nothing was installed on the console.', flush=True)
