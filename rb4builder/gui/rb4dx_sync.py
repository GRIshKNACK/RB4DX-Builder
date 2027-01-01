"""On-demand RB4DX FTP delta console sync backend (Standalone Override & GoldHEN/nexHEN Plugin modes).

Zero external dependencies (Python stdlib only). Never runs automatically on import or startup.
"""
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
import ftplib
import hashlib
import io
import json
import posixpath
import time
import zipfile

from ..common import ROOT
from ..inputs import asset_prefix, bundle_files
from .rb4dx_nightly import (
    NightlyDownloadAsset,
    download_nightly_rb4dx_to_inputs,
    fetch_latest_ps4_nightly_asset,
)

SYNC_MANIFEST_NAME = '.rb4dx_sync.json'
STANDALONE_OVERRIDE_DIR = '/data/RB4DX/override'
STANDALONE_DATA_DIR = '/data/RB4DX'
HEN_ASSET_DIR = '/data/GoldHEN/RB4DX'
NEXHEN_ROOT_DIR = '/data/nexHEN'
NEXHEN_PLUGIN_DIR = '/data/nexHEN/plugins'
GOLDHEN_ROOT_DIR = '/data/GoldHEN'
GOLDHEN_PLUGIN_DIR = '/data/GoldHEN/plugins'
PLUGIN_PRX_NAME = 'RB4DX-Plugin.prx'

SYNC_CHUNK_SIZE = 256 * 1024  # 256 KiB

# User config / save / customization files that must NEVER be overwritten or deleted by sync.
PROTECTED_USER_CONFIG_NAMES = frozenset({
    'dx_settings.dta',
    'dx_modifiers.dta',
    'dx_values.dta',
    'dx_high_scores.dta',
    'static.log',
    SYNC_MANIFEST_NAME,
})


def is_protected_user_config(rel_path: str) -> bool:
    """Return True if rel_path refers to user settings/save/customization/index files."""
    norm = str(rel_path or '').replace('\\', '/').strip('/')
    if not norm:
        return True
    parts = [p for p in norm.split('/') if p]
    if any(p in ('.', '..') for p in parts):
        return True
    leaf = parts[-1].lower()
    if leaf in PROTECTED_USER_CONFIG_NAMES:
        return True
    if leaf.startswith('.index-'):
        return True
    if leaf.startswith('customs') or any(p.lower().startswith('customs') for p in parts):
        return True
    return False


def _normalize_rel_path(rel_path: str) -> str:
    norm = str(rel_path or '').replace('\\', '/').strip('/')
    parts = [p for p in PurePosixPath(norm).parts if p not in ('', '.')]
    if not parts or any(p == '..' or ':' in p for p in parts):
        raise ValueError(f'Invalid sync relative path: {rel_path!r}')
    return '/'.join(parts)


@dataclass
class LocalBundleIndex:
    source_path: Path
    prefix: str
    files: dict[str, tuple[str, int]]  # rel_path -> (sha256, size)
    source_entries: dict[str, str]  # rel_path -> original bundle entry name
    plugin_prx_entry: str | None = None
    plugin_prx_sha256: str = ''
    plugin_prx_size: int = 0

    @property
    def file_hashes(self) -> dict[str, str]:
        return {k: v[0] for k, v in self.files.items()}


@dataclass
class SyncDiff:
    added: list[str] = field(default_factory=list)
    modified: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)

    @property
    def to_upload(self) -> list[str]:
        return self.added + self.modified


@dataclass
class SyncProgress:
    file_index: int
    file_total: int
    bytes_sent: int
    total_bytes: int
    speed_mb_s: float
    eta_seconds: float | None
    current_file: str

    @property
    def percent(self) -> int:
        if self.total_bytes > 0:
            return max(0, min(100, int(round(self.bytes_sent * 100 / self.total_bytes))))
        if self.file_total > 0:
            return max(0, min(100, int(round(self.file_index * 100 / self.file_total))))
        return 100


@dataclass
class ConsoleSyncResult:
    mode: str
    asset_dir: str
    plugin_dir: str | None
    uploaded_count: int
    removed_count: int
    unchanged_count: int
    bytes_sent: int
    elapsed_seconds: float
    release_tag: str
    published_at: str
    plugin_prx_sha256: str
    plugin_binary_changed: bool
    plugin_uploaded: bool
    manifest_written: bool
    advisory_message: str = ''


@dataclass
class NightlySyncStatus:
    update_available: bool
    asset: NightlyDownloadAsset
    latest_tag: str
    latest_published_at: str
    last_synced_tag: str
    last_synced_published_at: str
    summary: str


def index_deluxe_bundle(source_path) -> LocalBundleIndex:
    """Build a SHA-256 index of all Deluxe asset files matching /app0/RB4DX/ relative paths."""
    src = Path(source_path)
    if not src.exists():
        raise FileNotFoundError(f'RB4DX bundle not found: {src}')

    raw_entries = []
    plugin_entry = None
    plugin_sha = ''
    plugin_size = 0

    for name, opener, size in bundle_files(src):
        leaf = name.rsplit('/', 1)[-1].casefold()
        if leaf == PLUGIN_PRX_NAME.casefold():
            with opener('rb') as stream:
                digest = hashlib.file_digest(stream, 'sha256').hexdigest()
            if plugin_entry is None:
                plugin_entry = name
                plugin_sha = digest
                plugin_size = int(size)
            continue
        raw_entries.append((name, int(size)))

    prefix = asset_prefix([name for name, _ in raw_entries])

    files: dict[str, tuple[str, int]] = {}
    source_entries: dict[str, str] = {}
    for name, opener, size in bundle_files(src):
        leaf = name.rsplit('/', 1)[-1].casefold()
        if leaf == PLUGIN_PRX_NAME.casefold():
            continue
        if not name.startswith(prefix):
            continue
        rel = name[len(prefix):]
        if not rel:
            continue
        rel = _normalize_rel_path(rel)
        if is_protected_user_config(rel):
            continue
        with opener('rb') as stream:
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        files[rel] = (digest, int(size))
        source_entries[rel] = name

    return LocalBundleIndex(
        source_path=src.resolve(),
        prefix=prefix,
        files=files,
        source_entries=source_entries,
        plugin_prx_entry=plugin_entry,
        plugin_prx_sha256=plugin_sha,
        plugin_prx_size=plugin_size,
    )


def compute_sync_diff(
    local_files: dict[str, str] | dict[str, tuple[str, int]],
    remote_manifest: dict | None,
    *,
    force_full: bool = False,
) -> SyncDiff:
    """Compute exact added, modified, removed, and unchanged asset lists while protecting user configs."""
    local_hashes: dict[str, str] = {}
    for rel, val in (local_files or {}).items():
        norm = _normalize_rel_path(rel)
        if is_protected_user_config(norm):
            continue
        local_hashes[norm] = val[0] if isinstance(val, tuple) else str(val)

    remote_raw = (remote_manifest or {}).get('files') if isinstance(remote_manifest, dict) else {}
    remote_hashes: dict[str, str] = {}
    if isinstance(remote_raw, dict):
        for rel, sha in remote_raw.items():
            try:
                norm = _normalize_rel_path(rel)
            except ValueError:
                continue
            if is_protected_user_config(norm):
                continue
            remote_hashes[norm] = str(sha)

    added: list[str] = []
    modified: list[str] = []
    unchanged: list[str] = []
    removed: list[str] = []

    for rel in sorted(local_hashes):
        if rel not in remote_hashes:
            added.append(rel)
        elif force_full or remote_hashes[rel] != local_hashes[rel]:
            modified.append(rel)
        else:
            unchanged.append(rel)

    for rel in sorted(remote_hashes):
        if rel not in local_hashes and not is_protected_user_config(rel):
            removed.append(rel)

    return SyncDiff(added=added, modified=modified, removed=removed, unchanged=unchanged)


def find_latest_build_report_metadata(app_root=None) -> dict | None:
    """Read supports_data_override & rb4dx_plugin_prx_sha256 from the newest dist/*/build-report.json."""
    dist_dir = (Path(app_root) if app_root is not None else ROOT) / 'dist'
    if not dist_dir.is_dir():
        return None
    candidates = []
    try:
        for item in dist_dir.iterdir():
            if item.is_dir():
                rf = item / 'build-report.json'
                if rf.is_file():
                    candidates.append((rf.stat().st_mtime, rf))
    except OSError:
        return None
    if not candidates:
        return None
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    for _, rf in candidates:
        try:
            data = json.loads(rf.read_text(encoding='utf-8'))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        prx_sha = str(data.get('rb4dx_plugin_prx_sha256') or '').strip()
        if not prx_sha:
            for block in (data.get('deluxe'), (data.get('inputs') or {}).get('deluxe')):
                if isinstance(block, dict):
                    hashes = block.get('bundled_plugin_sha256')
                    if isinstance(hashes, list) and hashes:
                        prx_sha = str(hashes[0]).strip()
                        break
        return {
            'report_path': str(rf),
            'supports_data_override': bool(data.get('supports_data_override', False)),
            'rb4dx_plugin_prx_sha256': prx_sha,
        }
    return None


def check_nightly_update_status(
    last_synced_tag: str = '',
    last_synced_published_at: str = '',
    *,
    fetcher=None,
) -> NightlySyncStatus:
    """Check GitHub Releases on demand to see whether a newer RB4DX Nightly is available."""
    asset = fetch_latest_ps4_nightly_asset(fetcher=fetcher)
    latest_tag = str(asset.release_tag or '').strip()
    latest_pub = str(asset.updated_at or '').strip()
    prev_tag = str(last_synced_tag or '').strip()
    prev_pub = str(last_synced_published_at or '').strip()

    if not prev_pub and not prev_tag:
        update_available = True
    elif latest_pub and prev_pub:
        update_available = latest_pub != prev_pub
    else:
        update_available = bool(latest_tag and latest_tag != prev_tag)

    date_part = latest_pub[:10] if len(latest_pub) >= 10 else (latest_tag or 'latest')
    if update_available:
        summary = f'New RB4DX Nightly available ({date_part})'
    else:
        summary = f'Console is up to date ({date_part})'
    return NightlySyncStatus(
        update_available=update_available,
        asset=asset,
        latest_tag=latest_tag,
        latest_published_at=latest_pub,
        last_synced_tag=prev_tag,
        last_synced_published_at=prev_pub,
        summary=summary,
    )


def _ftp_dir_exists(ftp, remote_dir: str) -> bool:
    try:
        ftp.cwd(remote_dir)
        try:
            ftp.cwd('/')
        except Exception:
            pass
        return True
    except Exception:
        return False


def _ensure_remote_dir(ftp, remote_dir: str, created_cache: set[str]) -> None:
    clean = '/' + remote_dir.strip('/')
    if clean == '/' or clean in created_cache:
        return
    parts = [p for p in clean.split('/') if p]
    cur = ''
    for part in parts:
        cur = f'{cur}/{part}'
        if cur in created_cache:
            continue
        try:
            ftp.mkd(cur)
        except ftplib.error_perm:
            pass
        created_cache.add(cur)


def _download_remote_manifest(ftp, asset_dir: str) -> dict | None:
    remote_path = posixpath.join(asset_dir, SYNC_MANIFEST_NAME)
    buf = io.BytesIO()
    try:
        ftp.retrbinary(f'RETR {remote_path}', buf.write)
    except Exception:
        return None
    try:
        data = json.loads(buf.getvalue().decode('utf-8'))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _upload_bytes_to_ftp(ftp, remote_path: str, data: bytes) -> None:
    ftp.storbinary(f'STOR {remote_path}', io.BytesIO(data), blocksize=min(SYNC_CHUNK_SIZE, max(1024, len(data))))


def detect_console_sync_layout(ftp, requested_mode: str = 'auto') -> tuple[str, str, str | None]:
    """Resolve (mode, asset_dir, plugin_dir) for standalone_override, hen_plugin, or auto."""
    mode = str(requested_mode or 'auto').strip().lower()
    if mode == 'standalone_override':
        return ('standalone_override', STANDALONE_OVERRIDE_DIR, None)
    if mode == 'hen_plugin':
        plugin_dir = NEXHEN_PLUGIN_DIR if _ftp_dir_exists(ftp, NEXHEN_ROOT_DIR) else GOLDHEN_PLUGIN_DIR
        return ('hen_plugin', HEN_ASSET_DIR, plugin_dir)

    # Auto detection:
    # 1. Existing sync manifest wins immediately.
    if _download_remote_manifest(ftp, STANDALONE_OVERRIDE_DIR) is not None:
        return ('standalone_override', STANDALONE_OVERRIDE_DIR, None)
    if _download_remote_manifest(ftp, HEN_ASSET_DIR) is not None:
        plugin_dir = NEXHEN_PLUGIN_DIR if _ftp_dir_exists(ftp, NEXHEN_ROOT_DIR) else GOLDHEN_PLUGIN_DIR
        return ('hen_plugin', HEN_ASSET_DIR, plugin_dir)
    # 2. Standalone /data/RB4DX directory -> standalone_override.
    if _ftp_dir_exists(ftp, STANDALONE_DATA_DIR):
        return ('standalone_override', STANDALONE_OVERRIDE_DIR, None)
    # 3. Existing GoldHEN/RB4DX asset folder -> hen_plugin.
    if _ftp_dir_exists(ftp, HEN_ASSET_DIR):
        plugin_dir = NEXHEN_PLUGIN_DIR if _ftp_dir_exists(ftp, NEXHEN_ROOT_DIR) else GOLDHEN_PLUGIN_DIR
        return ('hen_plugin', HEN_ASSET_DIR, plugin_dir)
    # 4. Default for fresh PS5 / plugin-free PS4 standalone installs.
    return ('standalone_override', STANDALONE_OVERRIDE_DIR, None)


class _ProgressStream:
    """File-like wrapper for ftplib.storbinary that enforces cancellation and tracks bytes sent."""

    def __init__(self, raw_stream, *, on_chunk=None, cancel_check=None):
        self._raw = raw_stream
        self._on_chunk = on_chunk
        self._cancel_check = cancel_check

    def read(self, size=-1):
        if self._cancel_check and self._cancel_check():
            raise RuntimeError('Console sync cancelled.')
        chunk = self._raw.read(size)
        if chunk and self._on_chunk:
            self._on_chunk(len(chunk))
        return chunk


def _open_bundle_member(source_path: Path, archive: zipfile.ZipFile | None, member_name: str):
    if archive is not None:
        return archive.open(member_name, 'r')
    return (source_path / Path(*PurePosixPath(member_name).parts)).open('rb')


def sync_deluxe_bundle_to_console(
    bundle_path,
    console_ip: str,
    *,
    ftp_port: int = 2121,
    username: str = '',
    password: str = '',
    sync_mode: str = 'auto',
    force_full: bool = False,
    remove_obsolete: bool = False,
    release_tag: str = '',
    published_at: str = '',
    baseline_plugin_prx_sha256: str = '',
    app_root=None,
    timeout: float = 15.0,
    chunk_size: int = SYNC_CHUNK_SIZE,
    ftp_factory=None,
    log_cb=None,
    progress_cb=None,
    cancel_check=None,
) -> ConsoleSyncResult:
    """FTP-sync only changed RB4DX assets from bundle_path to console_ip, updating .rb4dx_sync.json atomically."""
    ip = str(console_ip or '').strip()
    if not ip:
        raise ValueError('Console IP is required for FTP delta sync.')
    if cancel_check and cancel_check():
        raise RuntimeError('Console sync cancelled.')

    if log_cb:
        log_cb(f'Indexing local RB4DX bundle: {Path(bundle_path).name}...')
    local_index = index_deluxe_bundle(bundle_path)
    if cancel_check and cancel_check():
        raise RuntimeError('Console sync cancelled.')

    # Baseline PRX hash fallback from latest dist/*/build-report.json if caller did not pass one.
    report_meta = find_latest_build_report_metadata(app_root=app_root) if not baseline_plugin_prx_sha256 else None
    fallback_prx_sha = str(
        baseline_plugin_prx_sha256
        or (report_meta.get('rb4dx_plugin_prx_sha256') if report_meta else '')
        or ''
    ).strip()

    factory = ftp_factory or ftplib.FTP
    ftp = factory()
    started = time.monotonic()
    bytes_sent = 0
    uploaded_count = 0
    removed_count = 0
    plugin_uploaded = False
    manifest_written = False
    archive = zipfile.ZipFile(local_index.source_path, 'r') if local_index.source_path.is_file() else None

    try:
        if log_cb:
            log_cb(f'Connecting to console FTP at {ip}:{int(ftp_port)}...')
        ftp.connect(ip, int(ftp_port), timeout=timeout)
        ftp.login(username or 'anonymous', password or 'anonymous@')
        ftp.set_pasv(True)

        resolved_mode, asset_dir, plugin_dir = detect_console_sync_layout(ftp, sync_mode)
        if log_cb:
            extra = f' (plugins -> {plugin_dir})' if plugin_dir else ''
            log_cb(f'Resolved sync layout: {resolved_mode} -> {asset_dir}{extra}')

        remote_manifest = _download_remote_manifest(ftp, asset_dir)
        diff = compute_sync_diff(local_index.files, remote_manifest, force_full=force_full)

        # Detect RB4DX-Plugin.prx binary change against console manifest or latest build-report.json.
        remote_prx_sha = str((remote_manifest or {}).get('plugin_prx_sha256') or '').strip()
        compare_prx_sha = remote_prx_sha or fallback_prx_sha
        plugin_binary_changed = bool(
            local_index.plugin_prx_sha256
            and compare_prx_sha
            and local_index.plugin_prx_sha256.lower() != compare_prx_sha.lower()
        )

        # Build upload queue: [(label, archive_entry, remote_path, size, is_plugin)]
        upload_queue: list[tuple[str, str, str, int, bool]] = []
        for rel in diff.to_upload:
            _, fsize = local_index.files[rel]
            entry_name = local_index.source_entries[rel]
            remote_path = posixpath.join(asset_dir, rel)
            upload_queue.append((rel, entry_name, remote_path, fsize, False))

        if (
            resolved_mode == 'hen_plugin'
            and plugin_dir
            and local_index.plugin_prx_entry
            and (force_full or plugin_binary_changed or not remote_prx_sha)
        ):
            upload_queue.append((
                PLUGIN_PRX_NAME,
                local_index.plugin_prx_entry,
                posixpath.join(plugin_dir, PLUGIN_PRX_NAME),
                local_index.plugin_prx_size,
                True,
            ))

        total_files = len(upload_queue)
        total_bytes = sum(item[3] for item in upload_queue)
        if log_cb:
            log_cb(
                f'Delta diff: {len(diff.added)} added, {len(diff.modified)} modified, '
                f'{len(diff.unchanged)} unchanged, {len(diff.removed)} obsolete '
                f'({total_files} file(s) to upload, {total_bytes / (1024 * 1024):.2f} MiB).'
            )

        created_dirs: set[str] = set()
        _ensure_remote_dir(ftp, asset_dir, created_dirs)
        if plugin_dir:
            _ensure_remote_dir(ftp, plugin_dir, created_dirs)

        last_emit = 0.0
        for idx, (rel_label, entry_name, remote_path, _fsize, is_plugin) in enumerate(upload_queue, start=1):
            if cancel_check and cancel_check():
                raise RuntimeError('Console sync cancelled.')

            parent_dir = posixpath.dirname(remote_path)
            _ensure_remote_dir(ftp, parent_dir, created_dirs)

            def _on_chunk(n_bytes: int, _idx=idx, _label=rel_label):
                nonlocal bytes_sent, last_emit
                bytes_sent += n_bytes
                now = time.monotonic()
                if progress_cb and (now - last_emit >= 0.1 or bytes_sent >= total_bytes):
                    last_emit = now
                    elapsed = max(0.001, now - started)
                    speed = (bytes_sent / (1024 * 1024)) / elapsed
                    rem = max(0, total_bytes - bytes_sent)
                    eta = (rem / (bytes_sent / elapsed)) if bytes_sent > 0 and total_bytes > 0 else None
                    progress_cb(SyncProgress(
                        file_index=_idx,
                        file_total=total_files,
                        bytes_sent=bytes_sent,
                        total_bytes=total_bytes,
                        speed_mb_s=speed,
                        eta_seconds=eta,
                        current_file=_label,
                    ))

            with _open_bundle_member(local_index.source_path, archive, entry_name) as raw_stream:
                wrapped = _ProgressStream(raw_stream, on_chunk=_on_chunk, cancel_check=cancel_check)
                ftp.storbinary(f'STOR {remote_path}', wrapped, blocksize=max(8192, int(chunk_size)))

            if is_plugin:
                plugin_uploaded = True
            else:
                uploaded_count += 1

            if progress_cb:
                elapsed = max(0.001, time.monotonic() - started)
                speed = (bytes_sent / (1024 * 1024)) / elapsed
                rem = max(0, total_bytes - bytes_sent)
                eta = (rem / (bytes_sent / elapsed)) if bytes_sent > 0 and total_bytes > 0 else 0.0
                progress_cb(SyncProgress(
                    file_index=idx,
                    file_total=total_files,
                    bytes_sent=bytes_sent,
                    total_bytes=total_bytes,
                    speed_mb_s=speed,
                    eta_seconds=eta,
                    current_file=rel_label,
                ))

        # Optionally remove obsolete manifest-managed files only (never user config/unmanaged files).
        if remove_obsolete and diff.removed:
            for rel in diff.removed:
                if cancel_check and cancel_check():
                    raise RuntimeError('Console sync cancelled.')
                if is_protected_user_config(rel):
                    continue
                remote_path = posixpath.join(asset_dir, rel)
                try:
                    ftp.delete(remote_path)
                    removed_count += 1
                except Exception as exc:
                    if log_cb:
                        log_cb(f'Note: could not delete obsolete {remote_path}: {exc}')

        # Write updated .rb4dx_sync.json ONLY after every transfer succeeded.
        if cancel_check and cancel_check():
            raise RuntimeError('Console sync cancelled.')

        new_manifest = {
            'schema_version': 1,
            'mode': resolved_mode,
            'release_tag': str(release_tag or '').strip(),
            'published_at': str(published_at or '').strip(),
            'plugin_prx_sha256': local_index.plugin_prx_sha256 or remote_prx_sha or fallback_prx_sha,
            'files': local_index.file_hashes,
        }
        manifest_bytes = (json.dumps(new_manifest, indent=2, sort_keys=True) + '\n').encode('utf-8')
        manifest_remote = posixpath.join(asset_dir, SYNC_MANIFEST_NAME)
        _upload_bytes_to_ftp(ftp, manifest_remote, manifest_bytes)
        manifest_written = True

        advisory = ''
        if plugin_binary_changed and resolved_mode == 'standalone_override':
            advisory = (
                'RB4DX-Plugin.prx changed in this Nightly. Deluxe assets were synced to /data/RB4DX/override/, '
                'but a one-time standalone PKG rebuild is recommended to pick up new C++ plugin hooks.'
            )
            if log_cb:
                log_cb('ADVISORY: ' + advisory)

        elapsed = max(0.0, time.monotonic() - started)
        if log_cb:
            log_cb(
                f'Console sync complete ({resolved_mode}): {uploaded_count} uploaded, '
                f'{len(diff.unchanged)} unchanged, {removed_count} removed in {elapsed:.1f}s.'
            )
        return ConsoleSyncResult(
            mode=resolved_mode,
            asset_dir=asset_dir,
            plugin_dir=plugin_dir,
            uploaded_count=uploaded_count,
            removed_count=removed_count,
            unchanged_count=len(diff.unchanged),
            bytes_sent=bytes_sent,
            elapsed_seconds=elapsed,
            release_tag=str(release_tag or '').strip(),
            published_at=str(published_at or '').strip(),
            plugin_prx_sha256=local_index.plugin_prx_sha256,
            plugin_binary_changed=plugin_binary_changed,
            plugin_uploaded=plugin_uploaded,
            manifest_written=manifest_written,
            advisory_message=advisory,
        )
    finally:
        if archive is not None:
            try:
                archive.close()
            except Exception:
                pass
        try:
            ftp.quit()
        except Exception:
            try:
                ftp.close()
            except Exception:
                pass


def check_download_and_sync_to_console(
    console_ip: str,
    *,
    local_bundle_path=None,
    last_synced_tag: str = '',
    last_synced_published_at: str = '',
    ftp_port: int = 2121,
    username: str = '',
    password: str = '',
    sync_mode: str = 'auto',
    force_full: bool = False,
    remove_obsolete: bool = False,
    app_root=None,
    fetcher=None,
    opener=None,
    ftp_factory=None,
    log_cb=None,
    progress_cb=None,
    cancel_check=None,
) -> tuple[ConsoleSyncResult, Path, str]:
    """Check GitHub for a newer Nightly (downloading RB4DX-PS4.zip if needed), then FTP delta-sync to console.

    Returns (ConsoleSyncResult, synced_bundle_path, nightly_badge_text).
    """
    bundle = Path(local_bundle_path) if local_bundle_path else None
    release_tag = str(last_synced_tag or '').strip()
    published_at = str(last_synced_published_at or '').strip()
    badge_text = ''

    try:
        status = check_nightly_update_status(
            last_synced_tag=last_synced_tag,
            last_synced_published_at=last_synced_published_at,
            fetcher=fetcher,
        )
        release_tag = status.latest_tag
        published_at = status.latest_published_at
        need_download = (bundle is None or not bundle.exists()) or status.update_available
        if need_download:
            if log_cb:
                log_cb(f'{status.summary} — downloading latest RB4DX-PS4.zip...')
            dl = download_nightly_rb4dx_to_inputs(
                app_root=app_root,
                fetcher=fetcher,
                opener=opener,
                log_cb=log_cb,
                cancel_check=cancel_check,
            )
            bundle = dl.path
            release_tag = dl.release_tag or release_tag
            published_at = dl.updated_at or published_at
            badge_text = dl.badge_text
        elif log_cb:
            log_cb(f'{status.summary} — using local {bundle.name}.')
    except Exception as exc:
        if (cancel_check and cancel_check()) or 'cancel' in str(exc).lower():
            raise
        if bundle is not None and bundle.exists():
            if log_cb:
                log_cb(f'GitHub check skipped ({exc}) — syncing local {bundle.name}.')
        else:
            raise

    result = sync_deluxe_bundle_to_console(
        bundle,
        console_ip,
        ftp_port=ftp_port,
        username=username,
        password=password,
        sync_mode=sync_mode,
        force_full=force_full,
        remove_obsolete=remove_obsolete,
        release_tag=release_tag,
        published_at=published_at,
        app_root=app_root,
        ftp_factory=ftp_factory,
        log_cb=log_cb,
        progress_cb=progress_cb,
        cancel_check=cancel_check,
    )
    return result, Path(bundle).resolve(), badge_text
