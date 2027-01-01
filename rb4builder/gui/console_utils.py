"""PS5 FTP log fetcher and safe workspace disk usage / cleanup utilities."""
from dataclasses import dataclass
from pathlib import Path
import ftplib
import io
import re
import shutil
from ..common import ROOT


@dataclass
class Ps5LogResult:
    connected: bool
    log_exists: bool
    log_text: str
    directory_entries: list[str]
    detected_base: str = ''
    hooks_active: bool = False
    error: str = ''


@dataclass
class CleanupEntry:
    category: str  # '.work', 'dist', '.cache/nightlies'
    name: str
    path: Path
    size_bytes: int
    protected_warning: bool = False


def fetch_ps5_static_log(ip, port=2121, timeout=10):
    """Connect to PS4 (GoldHEN/nexHEN) or PS5 FTP server and fetch /data/RB4DX/static.log + directory listing."""
    entries = []
    log_lines = []
    log_exists = False
    try:
        with ftplib.FTP() as ftp:
            ftp.connect(str(ip).strip(), int(port), timeout=timeout)
            ftp.login('anonymous', 'anonymous')
            try:
                entries = sorted(ftp.nlst('/data/RB4DX'))
            except ftplib.error_perm:
                return Ps5LogResult(
                    connected=True,
                    log_exists=False,
                    log_text='',
                    directory_entries=[],
                    error='/data/RB4DX does not exist on the console yet (game has not initialized RB4DX).',
                )
            buf = io.BytesIO()
            try:
                ftp.retrbinary('RETR /data/RB4DX/static.log', buf.write)
                log_exists = True
                log_text = buf.getvalue().decode('utf-8', errors='replace')
            except ftplib.error_perm:
                log_text = ''
    except Exception as exc:
        return Ps5LogResult(
            connected=False,
            log_exists=False,
            log_text='',
            directory_entries=[],
            error=f'FTP connection failed ({ip}:{port}): {exc}',
        )

    base_match = re.search(r'(?:base=|base addr:\s*)(0x[0-9a-fA-F]+)', log_text)
    detected_base = base_match.group(1) if base_match else ''
    hooks_active = '19 hooks active' in log_text
    return Ps5LogResult(
        connected=True,
        log_exists=log_exists,
        log_text=log_text,
        directory_entries=entries,
        detected_base=detected_base,
        hooks_active=hooks_active,
        error='' if log_exists else '/data/RB4DX exists, but static.log was not found.',
    )


def _dir_size(path):
    path = Path(path)
    if path.is_file():
        return path.stat().st_size
    if not path.is_dir():
        return 0
    total = 0
    for f in path.rglob('*'):
        try:
            if f.is_file():
                total += f.stat().st_size
        except OSError:
            pass
    return total


def scan_workspace_cleanup(root=ROOT):
    """Scan .work/, dist/, .cache/nightlies/, .cache/repack-base/, and .cache/compiled-eboot/. Never includes inputs/."""
    root = Path(root).resolve()
    entries = []
    targets = (
        ('.work', root / '.work', False),
        ('dist', root / 'dist', True),
        ('.cache/nightlies', root / '.cache/nightlies', False),
    )
    for category, folder, warn in targets:
        if not folder.is_dir():
            continue
        for item in sorted(folder.iterdir(), key=lambda p: p.name):
            entries.append(CleanupEntry(
                category=category,
                name=item.name,
                path=item.resolve(),
                size_bytes=_dir_size(item),
                protected_warning=warn,
            ))
    for label, cache_dir in (
        ('.cache/repack-base', root / '.cache/repack-base'),
        ('.cache/compiled-eboot', root / '.cache/compiled-eboot'),
    ):
        if cache_dir.is_dir() and any(cache_dir.iterdir()):
            entries.append(CleanupEntry(
                category=label,
                name='Extracted game staging cache' if 'repack' in label else 'Compiled RB4DX eboot.bin cache',
                path=cache_dir.resolve(),
                size_bytes=_dir_size(cache_dir),
                protected_warning=False,
            ))
    return entries


def delete_workspace_items(paths, root=ROOT):
    """Delete selected cleanup paths while unconditionally protecting inputs/ and repo source."""
    root = Path(root).resolve()
    allowed_roots = (
        (root / '.work').resolve(),
        (root / 'dist').resolve(),
        (root / '.cache/nightlies').resolve(),
    )
    allowed_exact = {
        (root / '.cache/repack-base').resolve(),
        (root / '.cache/compiled-eboot').resolve(),
    }
    inputs_root = (root / 'inputs').resolve()
    freed = 0
    deleted = []
    for raw in paths:
        target = Path(raw).resolve()
        if target == inputs_root or target.is_relative_to(inputs_root):
            raise ValueError(f'Refusing to delete protected inputs path: {target}')
        if target not in allowed_exact and not any(target != ar and target.is_relative_to(ar) for ar in allowed_roots):
            raise ValueError(f'Refusing to delete path outside cleanable workspace folders: {target}')
        if not target.exists():
            continue
        size = _dir_size(target)
        if target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()
        freed += size
        deleted.append(str(target))
    return deleted, freed
