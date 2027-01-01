"""GitHub Nightly & Plugin Commit Update Checker + Explicit User Download Manager.

Verified against https://rb4dx.milohax.org/downloads.html:
The website's "PlayStation 4/ShadPS4 (Rivals/2.21)" button links directly to the exact same
canonical GitHub rolling release asset:
  https://github.com/hmxmilohax/Rock-Band-4-Deluxe/releases/download/nightly/RB4DX-PS4.zip
and its "last updated" badge tracks hmxmilohax/Rock-Band-4-Deluxe main commits.
Always inspect each asset's `updated_at` (not the release's stale `published_at`).
"""
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
import hashlib
import json
import re
import urllib.error
import urllib.request
from ..common import ROOT

APP_LATEST_RELEASE_URL = 'https://api.github.com/repos/GRIshKNACK/RB4DX-Builder/releases/latest'
APP_RELEASES_PAGE_URL = 'https://github.com/GRIshKNACK/RB4DX-Builder/releases'
DELUXE_LATEST_RELEASE_URL = 'https://api.github.com/repos/hmxmilohax/Rock-Band-4-Deluxe/releases/latest'
DELUXE_RELEASES_URL = 'https://api.github.com/repos/hmxmilohax/Rock-Band-4-Deluxe/releases'
DELUXE_MAIN_COMMIT_URL = 'https://api.github.com/repos/hmxmilohax/Rock-Band-4-Deluxe/commits/main'
PLUGIN_MAIN_COMMIT_URL = 'https://api.github.com/repos/LlysiX/RB4DX-Plugin/commits/main'
CANONICAL_PS4_URL = 'https://github.com/hmxmilohax/Rock-Band-4-Deluxe/releases/download/nightly/RB4DX-PS4.zip'
NIGHTLIES_DIR = ROOT / '.cache/nightlies'
NIGHTLIES_META = NIGHTLIES_DIR / 'metadata.json'
USER_AGENT = 'RB4DX-Builder-GUI/1.0'


@dataclass
class NightlyAsset:
    name: str
    size: int
    updated_at: str
    download_url: str
    is_ps4: bool = True
    matches_local: bool = False


@dataclass
class NightlyStatus:
    release_name: str
    release_tag: str
    release_published_at: str
    asset_updated_at: str
    main_commit_sha: str
    main_commit_short: str
    main_commit_message: str
    main_commit_date: str
    assets: list[NightlyAsset] = field(default_factory=list)
    primary_ps4_asset: NightlyAsset | None = None
    local_cached_name: str = ''
    local_cached_updated_at: str = ''
    local_cached_sha256: str = ''
    update_available: bool = False


@dataclass
class PluginCommitStatus:
    pinned_sha: str
    latest_sha: str
    latest_short: str
    latest_message: str
    latest_date: str
    changed: bool
    warning: str = ''


def load_nightly_cache_meta(meta_path=NIGHTLIES_META):
    meta_path = Path(meta_path)
    if meta_path.is_file():
        try:
            data = json.loads(meta_path.read_text(encoding='utf-8'))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {'downloads': {}}


def save_nightly_cache_meta(data, meta_path=NIGHTLIES_META):
    meta_path = Path(meta_path)
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = meta_path.with_name(meta_path.name + '.tmp')
    tmp.write_text(json.dumps(data, indent=2) + '\n', encoding='utf-8')
    tmp.replace(meta_path)


def parse_nightly_release(release_or_list, main_commit_json=None, local_meta=None):
    """Parse GitHub releases/latest dict (or releases list) using each asset's updated_at."""
    target = None
    if isinstance(release_or_list, dict):
        target = release_or_list
    elif isinstance(release_or_list, list) and release_or_list:
        for rel in release_or_list:
            name = (rel.get('name') or '').lower()
            tag = (rel.get('tag_name') or '').lower()
            if 'nightly' in name or 'nightly' in tag:
                target = rel
                break
        if target is None:
            target = release_or_list[0]
    else:
        raise ValueError('No releases found in GitHub response.')

    local_meta = local_meta or {}
    cached_name = local_meta.get('name', '')
    cached_updated = local_meta.get('updated_at', '')
    cached_sha = local_meta.get('sha256', '')
    cached_size = int(local_meta.get('size') or 0)

    assets = []
    for raw in target.get('assets') or []:
        aname = raw.get('name') or ''
        if not aname.lower().endswith('.zip'):
            continue
        is_ps4 = 'ps4' in aname.lower()
        updated = raw.get('updated_at') or ''
        size = int(raw.get('size') or 0)
        matches = bool(
            (cached_name and cached_updated and aname == cached_name and updated == cached_updated)
            or (cached_name and not cached_updated and cached_size and aname == cached_name and size == cached_size)
        )
        assets.append(NightlyAsset(
            name=aname,
            size=size,
            updated_at=updated,
            download_url=raw.get('browser_download_url') or '',
            is_ps4=is_ps4,
            matches_local=matches,
        ))
    # PS4 assets first, newest updated_at first
    assets.sort(key=lambda a: (0 if a.is_ps4 else 1, a.name))

    primary_ps4 = next((a for a in assets if a.is_ps4), assets[0] if assets else None)
    asset_updated_at = primary_ps4.updated_at if primary_ps4 else ''

    commit_sha = ''
    commit_msg = ''
    commit_date = ''
    if isinstance(main_commit_json, dict):
        commit_sha = main_commit_json.get('sha') or ''
        cobj = main_commit_json.get('commit') or {}
        commit_msg = (cobj.get('message') or '').splitlines()[0] if cobj.get('message') else ''
        commit_date = ((cobj.get('committer') or {}).get('date')
                       or (cobj.get('author') or {}).get('date') or '')

    update_available = False
    if primary_ps4:
        if primary_ps4.matches_local:
            update_available = False
        elif not cached_updated:
            update_available = True
        else:
            update_available = bool(primary_ps4.updated_at and primary_ps4.updated_at > cached_updated)

    return NightlyStatus(
        release_name=target.get('name') or target.get('tag_name') or 'Nightly Release',
        release_tag=target.get('tag_name') or '',
        release_published_at=target.get('published_at') or '',
        asset_updated_at=asset_updated_at,
        main_commit_sha=commit_sha,
        main_commit_short=commit_sha[:7] if commit_sha else '',
        main_commit_message=commit_msg,
        main_commit_date=commit_date,
        assets=assets,
        primary_ps4_asset=primary_ps4,
        local_cached_name=cached_name,
        local_cached_updated_at=cached_updated,
        local_cached_sha256=cached_sha,
        update_available=update_available,
    )


def parse_plugin_commit(commit_json, pinned_commit):
    """Compare upstream LlysiX/RB4DX-Plugin main HEAD against the builder's pinned commit."""
    if not isinstance(commit_json, dict) or not commit_json.get('sha'):
        raise ValueError('Invalid GitHub commit response for RB4DX-Plugin.')
    latest_sha = commit_json['sha'].strip().lower()
    pinned = pinned_commit.strip().lower()
    cobj = commit_json.get('commit') or {}
    msg = (cobj.get('message') or '').splitlines()[0] if cobj.get('message') else ''
    date = ((cobj.get('committer') or {}).get('date')
            or (cobj.get('author') or {}).get('date') or '')
    changed = not (latest_sha == pinned or latest_sha.startswith(pinned) or pinned.startswith(latest_sha))
    warning = ''
    if changed:
        warning = (
            f'Upstream RB4DX-Plugin main ({latest_sha[:7]}) differs from builder pinned commit ({pinned[:7]}). '
            'The static builder will still compile the pinned PIE/GOT commit.'
        )
    return PluginCommitStatus(
        pinned_sha=pinned,
        latest_sha=latest_sha,
        latest_short=latest_sha[:7],
        latest_message=msg,
        latest_date=date,
        changed=changed,
        warning=warning,
    )


def _fetch_json(url, timeout=15):
    req = urllib.request.Request(
        url,
        headers={'User-Agent': USER_AGENT, 'Accept': 'application/vnd.github+json'},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode('utf-8'))


def check_github_updates(pinned_commit, local_meta=None, fetcher=None):
    """Query GitHub releases/latest + main commits for RB4DX nightly assets and RB4DX-Plugin."""
    fetch = fetcher or _fetch_json
    try:
        release = fetch(DELUXE_LATEST_RELEASE_URL)
    except Exception:
        release = fetch(DELUXE_RELEASES_URL)
    main_commit = fetch(DELUXE_MAIN_COMMIT_URL)
    plugin_commit = fetch(PLUGIN_MAIN_COMMIT_URL)
    nightly = parse_nightly_release(release, main_commit, local_meta=local_meta)
    plugin = parse_plugin_commit(plugin_commit, pinned_commit)
    return nightly, plugin


def download_nightly_asset(asset, dest_dir=NIGHTLIES_DIR, progress_cb=None, cancel_check=None):
    """Download a user-selected nightly ZIP into .cache/nightlies/ and record its SHA-256."""
    if not asset.download_url:
        raise ValueError(f'Asset {asset.name} has no download URL.')
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    safe_name = Path(asset.name).name
    target = dest_dir / safe_name
    part = dest_dir / (safe_name + '.part')

    req = urllib.request.Request(asset.download_url, headers={'User-Agent': USER_AGENT})
    hasher = hashlib.sha256()
    downloaded = 0
    total = asset.size
    try:
        with urllib.request.urlopen(req, timeout=60) as resp, part.open('wb') as out:
            if not total:
                total = int(resp.headers.get('Content-Length') or 0)
            while True:
                if cancel_check and cancel_check():
                    raise RuntimeError('Download cancelled by user.')
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                hasher.update(chunk)
                downloaded += len(chunk)
                if progress_cb:
                    progress_cb(downloaded, total)
        part.replace(target)
    except Exception:
        part.unlink(missing_ok=True)
        raise

    digest = hasher.hexdigest()
    meta = load_nightly_cache_meta(dest_dir / 'metadata.json')
    entry = {
        'name': safe_name,
        'path': str(target.resolve()),
        'size': downloaded,
        'sha256': digest,
        'updated_at': asset.updated_at,
        'download_url': asset.download_url,
        'downloaded_at': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
    }
    meta.setdefault('downloads', {})[safe_name] = entry
    meta['latest'] = entry
    save_nightly_cache_meta(meta, dest_dir / 'metadata.json')
    return entry


@dataclass
class AppUpdateStatus:
    current_version: str
    latest_version: str = ''
    release_url: str = APP_RELEASES_PAGE_URL
    release_name: str = ''
    published_at: str = ''
    update_available: bool = False
    error: str = ''


def parse_semver_tuple(version_str: str) -> tuple[int, ...]:
    """Parse a version tag like 'v0.2.1' or '0.2.10' into a comparable integer tuple."""
    cleaned = str(version_str or '').strip().lstrip('vV')
    core = cleaned.split('-', 1)[0].split('+', 1)[0]
    nums = [int(part) for part in re.findall(r'\d+', core)]
    return tuple(nums) if nums else (0,)


def compare_app_versions(current_version: str, latest_version: str) -> int:
    """Compare two app versions: -1 if current < latest, 0 if equal, +1 if current > latest."""
    cur = list(parse_semver_tuple(current_version))
    lat = list(parse_semver_tuple(latest_version))
    max_len = max(len(cur), len(lat))
    cur.extend([0] * (max_len - len(cur)))
    lat.extend([0] * (max_len - len(lat)))
    if cur < lat:
        return -1
    if cur > lat:
        return 1
    return 0


def check_app_update(current_version: str, *, fetcher=None) -> AppUpdateStatus:
    """On-demand check against GRIshKNACK/RB4DX-Builder latest GitHub release."""
    fetch = fetcher or _fetch_json
    cur_clean = str(current_version or '').strip().lstrip('vV')
    try:
        payload = fetch(APP_LATEST_RELEASE_URL)
        if not isinstance(payload, dict):
            return AppUpdateStatus(
                current_version=cur_clean,
                error='Unexpected response from GitHub Releases API.',
            )
        tag = str(payload.get('tag_name') or '').strip()
        latest_clean = tag.lstrip('vV')
        if not latest_clean:
            return AppUpdateStatus(
                current_version=cur_clean,
                error='Latest release tag was missing in GitHub response.',
            )
        rel_url = str(payload.get('html_url') or '').strip() or APP_RELEASES_PAGE_URL
        if not rel_url.startswith('https://github.com/'):
            rel_url = APP_RELEASES_PAGE_URL
        update_available = compare_app_versions(cur_clean, latest_clean) < 0
        return AppUpdateStatus(
            current_version=cur_clean,
            latest_version=latest_clean,
            release_url=rel_url,
            release_name=str(payload.get('name') or tag),
            published_at=str(payload.get('published_at') or ''),
            update_available=update_available,
            error='',
        )
    except urllib.error.HTTPError as exc:
        if exc.code == 403:
            msg = 'GitHub API rate limit exceeded. Try again later.'
        elif exc.code == 404:
            msg = 'No published release found on GitHub yet.'
        else:
            msg = f'GitHub returned HTTP {exc.code}.'
        return AppUpdateStatus(current_version=cur_clean, error=msg)
    except (urllib.error.URLError, TimeoutError, OSError):
        return AppUpdateStatus(
            current_version=cur_clean,
            error='Could not reach GitHub (offline or network error).',
        )
    except Exception as exc:
        return AppUpdateStatus(current_version=cur_clean, error=f'Update check failed: {exc}')
