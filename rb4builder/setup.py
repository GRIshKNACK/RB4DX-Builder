from pathlib import Path, PurePosixPath
import hashlib
import os
import shutil
import subprocess
import sys
import tarfile
import urllib.request
from .common import ROOT, LOCK, read_json, run, sha256, wsl, write_json

PREFERRED_UBUNTU_DISTROS = ('Ubuntu-24.04', 'Ubuntu-22.04', 'Ubuntu')
WSL_INSTALL_HINT = (
    'No Ubuntu WSL distribution is installed. Install Ubuntu 24.04 in an elevated PowerShell with:\n'
    '  wsl --install -d Ubuntu-24.04'
)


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
    if marker.is_file() and marker.read_text().strip() == spec['sha256']:
        return destination
    destination.mkdir(exist_ok=True)
    with tarfile.open(archive, 'r:gz') as source:
        for member in source:
            if not member.name.startswith(spec['prefix']):
                continue
            relative = PurePosixPath(member.name[len(spec['prefix']):])
            if relative.is_absolute() or '..' in relative.parts or '\\' in str(relative):
                raise RuntimeError('Unexpected path in OpenOrbis archive.')
            if member.isdir():
                continue
            if not member.isfile():
                raise RuntimeError('OpenOrbis headers contain an unexpected symlink or special file.')
            target = destination / 'include' / Path(*relative.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            with source.extractfile(member) as stream, target.open('wb') as output:
                shutil.copyfileobj(stream, output)
    if not (destination / 'include/stdio.h').is_file():
        raise RuntimeError('Sysroot does not contain stdio.h.')
    marker.write_text(spec['sha256'] + '\n')
    return destination


def install(distro=None, skip_system_packages=False):
    if os.name != 'nt':
        raise RuntimeError('This version of the builder runs on Windows with Ubuntu WSL.')
    if sys.version_info < (3, 11):
        raise RuntimeError('Python 3.11 or later is required.')
    if not shutil.which('git'):
        raise RuntimeError('Install Git for Windows and reopen PowerShell.')
    distro = resolve_wsl_distro(distro)
    print(f'Using WSL distribution: {distro}', flush=True)
    wsl(distro, 'true', capture=True)
    if not skip_system_packages:
        print('Preparing compilers and .NET 8 in WSL (sudo may prompt for your password)...', flush=True)
        wsl(distro, 'sudo', 'apt-get', 'update', interactive=True)
        wsl(distro, 'sudo', 'apt-get', 'install', '-y', 'clang-18', 'lld-18', 'dotnet-sdk-8.0', interactive=True)
    versions = {name: wsl(distro, executable, '--version', capture=True)
                for name, executable in (('clang', 'clang-18'), ('lld', 'ld.lld-18'), ('dotnet', 'dotnet'))}
    if '18.' not in versions['clang'].splitlines()[0]:
        raise RuntimeError('Compiler must be Clang 18.')
    if not versions['dotnet'].startswith('8.'):
        raise RuntimeError('Select a .NET 8 SDK in WSL; found ' + versions['dotnet'])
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
    sysroot(lock['sysroot'])
    output = ROOT / '.cache/pkgtool'
    output.mkdir(exist_ok=True)
    wsl(distro, 'dotnet', 'build', 'PkgTool.Local.csproj', '-c', 'Release', '-o', '../pkgtool',
        '--nologo', '-v', 'quiet', '/p:WarningLevel=0', cwd=library,
        log=ROOT / '.cache/setup-dotnet.log')
    write_json(ROOT / '.cache/setup.json', {'distro': distro, 'versions': versions,
               'dependencies_lock_sha256': sha256(LOCK),
               'liborbispkg_patch_sha256': sha256(patch)})
    print('Dependencies ready. Nothing was installed on the console.', flush=True)
