"""On-demand Nightly RB4DX-PS4.zip downloader (GitHub Releases -> <app_root>/inputs/RB4DX-PS4.zip).

Strictly on-demand only — performs zero network requests on import or app startup.
"""
from dataclasses import dataclass
from pathlib import Path
import hashlib
import json
import urllib.error
import urllib.request
import zipfile
from ..common import ROOT

RB4DX_LATEST_RELEASE_URL = 'https://api.github.com/repos/hmxmilohax/Rock-Band-4-Deluxe/releases/latest'
RB4DX_RELEASES_URL = 'https://api.github.com/repos/hmxmilohax/Rock-Band-4-Deluxe/releases'
RB4DX_RELEASES_PAGE_URL = 'https://github.com/hmxmilohax/Rock-Band-4-Deluxe/releases'
USER_AGENT = 'RB4DX-PKGDX/0.3'
DOWNLOAD_CHUNK_SIZE = 256 * 1024  # 256 KiB


@dataclass
class NightlyDownloadAsset:
    name: str
    size: int
    updated_at: str
    download_url: str
    release_tag: str = ''
    release_name: str = ''


@dataclass
class NightlyDownloadResult:
    path: Path
    asset_name: str
    size: int
    sha256: str
    updated_at: str
    release_tag: str
    download_url: str

    @property
    def badge_text(self) -> str:
        date_part = self.updated_at[:10] if self.updated_at and len(self.updated_at) >= 10 else ''
        if date_part:
            return f'{self.path.name} · Nightly updated ({date_part})'
        return f'{self.path.name} · Nightly updated'


def _is_matching_ps4_zip(name: str) -> bool:
    low = str(name or '').strip().lower()
    if not low.endswith('.zip'):
        return False
    if 'shadps4' in low:
        return False
    return 'ps4' in low


def _select_from_release(release: dict) -> NightlyDownloadAsset | None:
    if not isinstance(release, dict):
        return None
    raw_assets = release.get('assets') or []
    exact = None
    fallback = None
    for raw in raw_assets:
        name = str(raw.get('name') or '').strip()
        url = str(raw.get('browser_download_url') or '').strip()
        if not name or not url or not _is_matching_ps4_zip(name):
            continue
        asset = NightlyDownloadAsset(
            name=name,
            size=int(raw.get('size') or 0),
            updated_at=str(raw.get('updated_at') or ''),
            download_url=url,
            release_tag=str(release.get('tag_name') or ''),
            release_name=str(release.get('name') or ''),
        )
        if name.lower() == 'rb4dx-ps4.zip':
            exact = asset
            break
        if fallback is None:
            fallback = asset
    return exact or fallback


def select_ps4_nightly_asset(release_or_list) -> NightlyDownloadAsset:
    """Select the PS4 nightly ZIP asset from GitHub releases JSON (preferring exact RB4DX-PS4.zip, excluding shadps4)."""
    if isinstance(release_or_list, dict):
        chosen = _select_from_release(release_or_list)
        if chosen is not None:
            return chosen
    elif isinstance(release_or_list, list):
        # Prefer releases tagged/named 'nightly', then any other release containing a PS4 ZIP
        nightly_first = sorted(
            [r for r in release_or_list if isinstance(r, dict)],
            key=lambda r: (
                0 if ('nightly' in str(r.get('tag_name') or '').lower()
                      or 'nightly' in str(r.get('name') or '').lower()) else 1,
            ),
        )
        for rel in nightly_first:
            chosen = _select_from_release(rel)
            if chosen is not None:
                return chosen

    raise RuntimeError(
        'No PS4 nightly ZIP asset (RB4DX-PS4.zip) was found on GitHub Releases. '
        f'Download it manually from {RB4DX_RELEASES_PAGE_URL}'
    )


def _fetch_github_json(url: str, timeout: int = 15):
    req = urllib.request.Request(
        url,
        headers={
            'User-Agent': USER_AGENT,
            'Accept': 'application/vnd.github+json',
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode('utf-8'))


def _format_network_error(exc: Exception) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code in (403, 429):
            return (
                f'GitHub API rate limit exceeded (HTTP {exc.code}). '
                f'Wait a few minutes or download RB4DX-PS4.zip manually from {RB4DX_RELEASES_PAGE_URL}'
            )
        return (
            f'GitHub returned HTTP {exc.code} while fetching RB4DX Nightly. '
            f'Download RB4DX-PS4.zip manually from {RB4DX_RELEASES_PAGE_URL}'
        )
    if isinstance(exc, (urllib.error.URLError, TimeoutError, OSError)):
        return (
            'Could not reach GitHub (offline or network error). '
            f'Check your connection or download RB4DX-PS4.zip manually from {RB4DX_RELEASES_PAGE_URL}'
        )
    return f'{exc} (manual download: {RB4DX_RELEASES_PAGE_URL})'


def fetch_latest_ps4_nightly_asset(*, fetcher=None) -> NightlyDownloadAsset:
    """Query /releases/latest with prerelease fallback to /releases to find RB4DX-PS4.zip."""
    fetch = fetcher or _fetch_github_json
    try:
        latest = fetch(RB4DX_LATEST_RELEASE_URL)
        try:
            return select_ps4_nightly_asset(latest)
        except RuntimeError:
            pass
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 429):
            raise RuntimeError(_format_network_error(exc)) from exc
        if exc.code != 404:
            # Non-404 errors still attempt /releases fallback only on 404; re-raise others cleanly
            raise RuntimeError(_format_network_error(exc)) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(_format_network_error(exc)) from exc

    # Fallback to /releases when the nightly release is marked prerelease or /latest lacked the PS4 asset
    try:
        releases = fetch(RB4DX_RELEASES_URL)
    except Exception as exc:
        raise RuntimeError(_format_network_error(exc)) from exc
    return select_ps4_nightly_asset(releases)


def _open_download_stream(url: str, timeout: int = 60):
    req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
    return urllib.request.urlopen(req, timeout=timeout)


def download_nightly_rb4dx_to_inputs(
    *,
    app_root=None,
    fetcher=None,
    opener=None,
    log_cb=None,
    progress_cb=None,
    cancel_check=None,
) -> NightlyDownloadResult:
    """Stream-download the latest RB4DX-PS4.zip into <app_root>/inputs/RB4DX-PS4.zip atomically."""
    if cancel_check and cancel_check():
        raise RuntimeError('Nightly download cancelled.')

    if log_cb:
        log_cb('Querying GitHub Releases for latest RB4DX PS4 Nightly...')
    if progress_cb:
        progress_cb(0, 0, 'Checking GitHub for latest RB4DX-PS4.zip...')

    asset = fetch_latest_ps4_nightly_asset(fetcher=fetcher)
    if cancel_check and cancel_check():
        raise RuntimeError('Nightly download cancelled.')

    base = Path(app_root) if app_root is not None else ROOT
    inputs_dir = base / 'inputs'
    inputs_dir.mkdir(parents=True, exist_ok=True)
    target = inputs_dir / 'RB4DX-PS4.zip'
    part = inputs_dir / 'RB4DX-PS4.zip.part'

    if log_cb:
        size_mb = asset.size / (1024 * 1024) if asset.size else 0
        size_txt = f' ({size_mb:.1f} MiB)' if size_mb else ''
        log_cb(f'Downloading {asset.name}{size_txt} into {target}...')

    open_fn = opener or _open_download_stream
    hasher = hashlib.sha256()
    downloaded = 0
    total = int(asset.size or 0)
    last_pct = -1

    try:
        with open_fn(asset.download_url) as resp, part.open('wb') as out:
            if not total:
                hdrs = getattr(resp, 'headers', None)
                if hdrs is not None:
                    try:
                        total = int(hdrs.get('Content-Length') or 0)
                    except (TypeError, ValueError):
                        total = 0
            if progress_cb:
                progress_cb(0, total, f'Downloading {asset.name}...')
            while True:
                if cancel_check and cancel_check():
                    raise RuntimeError('Nightly download cancelled.')
                chunk = resp.read(DOWNLOAD_CHUNK_SIZE)
                if not chunk:
                    break
                out.write(chunk)
                hasher.update(chunk)
                downloaded += len(chunk)
                if progress_cb:
                    if total > 0:
                        pct = min(100, int((downloaded * 100) // total))
                        if pct != last_pct:
                            last_pct = pct
                            progress_cb(
                                downloaded, total,
                                f'Downloading {asset.name} ({pct}% · {downloaded / (1024**2):.1f} / {total / (1024**2):.1f} MiB)...',
                            )
                    else:
                        progress_cb(0, 0, f'Downloading {asset.name} ({downloaded / (1024**2):.1f} MiB)...')

        if progress_cb:
            progress_cb(1, 1, 'Verifying downloaded ZIP archive...')
        if not zipfile.is_zipfile(part):
            raise RuntimeError(
                'Downloaded file is not a valid ZIP archive. '
                f'Please retry or download manually from {RB4DX_RELEASES_PAGE_URL}'
            )
        # Ensure central directory is readable before atomic replace
        with zipfile.ZipFile(part, 'r') as zf:
            if not zf.namelist():
                raise RuntimeError(
                    'Downloaded ZIP archive is empty. '
                    f'Please retry or download manually from {RB4DX_RELEASES_PAGE_URL}'
                )

        part.replace(target)
    except Exception as exc:
        part.unlink(missing_ok=True)
        if isinstance(exc, RuntimeError):
            raise
        raise RuntimeError(_format_network_error(exc)) from exc

    digest = hasher.hexdigest()
    result = NightlyDownloadResult(
        path=target.resolve(),
        asset_name=asset.name,
        size=downloaded,
        sha256=digest,
        updated_at=asset.updated_at,
        release_tag=asset.release_tag,
        download_url=asset.download_url,
    )
    if log_cb:
        log_cb(f'Downloaded {target.name} ({downloaded / (1024**2):.1f} MiB, SHA-256: {digest})')
    if progress_cb:
        progress_cb(1, 1, result.badge_text)
    return result
