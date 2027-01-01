from pathlib import Path, PurePosixPath
import hashlib
import json
import os
import shutil
import stat
import struct
import zipfile
from .common import ROOT, LOCK, profile, read_json, sha256

SUPPORTED_EDITIONS = {
    'UP8802-CUSA02084_00-ROCKBAND4PS40000': {
        'title_id': 'CUSA02084',
        'content_id': 'UP8802-CUSA02084_00-ROCKBAND4PS40000',
        'region': 'US',
    },
    'EP8802-CUSA02901_00-ROCKBAND4PS40000': {
        'title_id': 'CUSA02901',
        'content_id': 'EP8802-CUSA02901_00-ROCKBAND4PS40000',
        'region': 'EU',
    },
}


def detect_supported_edition(content_id):
    return SUPPORTED_EDITIONS.get(str(content_id or '').strip())


def _parse_sha256_override(value, label):
    if value is None:
        return ''
    normalized_value = str(value).strip().lower()
    if not normalized_value:
        return ''
    if len(normalized_value) != 64 or any(c not in '0123456789abcdef' for c in normalized_value):
        raise ValueError(f'{label} must be a 64-character hexadecimal SHA256.')
    return normalized_value


def _env_flag(name):
    return os.environ.get(name, '').strip().lower() in {'1', 'true', 'yes', 'on'}


def parse_sfo_bytes(data):
    if len(data) < 20 or data[:4] != b'\x00PSF':
        return None
    _, _, keys_off, vals_off, count = struct.unpack_from('<4sIIII', data, 0)
    if 20 + count * 16 > len(data):
        return None
    result = {}
    for i in range(count):
        key_rel, fmt, length, _, val_rel = struct.unpack_from('<HHIII', data, 20 + i * 16)
        key_start = keys_off + key_rel
        val_start = vals_off + val_rel
        if key_start >= len(data) or val_start + length > len(data):
            continue
        name = data[key_start:].split(b'\x00', 1)[0].decode('ascii', errors='replace')
        raw = data[val_start:val_start + length]
        result[name] = raw.rstrip(b'\x00').decode('utf-8', errors='replace') if fmt == 0x204 else raw.hex()
    return result


def read_pkg_sfo(path):
    path = Path(path)
    size = path.stat().st_size
    with path.open('rb') as stream:
        header = stream.read(0x40)
        if len(header) < 0x40 or header[:4] != b'\x7fCNT':
            return None
        entry_count = struct.unpack_from('>I', header, 0x10)[0]
        table_offset = struct.unpack_from('>I', header, 0x18)[0]
        if entry_count == 0 or table_offset + entry_count * 32 > size:
            return None
        stream.seek(table_offset)
        table = stream.read(entry_count * 32)
        for i in range(entry_count):
            eid, _, _, _, data_off, data_sz = struct.unpack_from('>IIIIII', table, i * 32)
            if eid == 0x1000 and data_sz >= 20 and data_off + data_sz <= size:
                stream.seek(data_off)
                return parse_sfo_bytes(stream.read(data_sz))
    return None


def normalized(name):
    name = name.replace('\\', '/')
    parts = PurePosixPath(name).parts
    reserved = {'CON', 'PRN', 'AUX', 'NUL', *(f'COM{i}' for i in range(1, 10)),
                *(f'LPT{i}' for i in range(1, 10))}
    if not parts or name.startswith('/') or any(
        p in {'.', '..'} or ':' in p or p.rstrip(' .') != p or
        p.split('.')[0].upper() in reserved for p in parts
    ):
        raise ValueError('Invalid path in Deluxe bundle: ' + name)
    return '/'.join(parts)


def bundle_files(source):
    """Yield (relative bundle name, opener, size); validate all paths before extraction."""
    source = Path(source)
    if source.is_dir():
        for item in sorted(source.rglob('*')):
            attributes = getattr(item.lstat(), 'st_file_attributes', 0)
            if item.is_symlink() or attributes & 0x400:
                raise ValueError('Deluxe folder contains a symlink: ' + str(item))
            if item.is_file():
                yield normalized(item.relative_to(source).as_posix()), item.open, item.stat().st_size
    else:
        if source.suffix.lower() != '.zip':
            raise ValueError('Deluxe input must be a folder or ZIP containing RB4DX; a standalone PRX is not enough.')
        with zipfile.ZipFile(source) as archive:
            entries = []
            for item in archive.infolist():
                name = normalized(item.filename.rstrip('/'))
                if stat.S_ISLNK(item.external_attr >> 16):
                    raise ValueError('Deluxe ZIP contains a symlink: ' + name)
                if item.flag_bits & 1:
                    raise ValueError('Deluxe ZIP is encrypted.')
                if not item.is_dir():
                    entries.append((name, item))
            if len(entries) > 20000 or sum(item.file_size for _, item in entries) > 4 * 1024**3:
                raise ValueError('Deluxe ZIP exceeds expected file count or size limits for an asset bundle.')
            for name, item in entries:
                yield name, lambda mode='rb', entry=item: archive.open(entry), item.file_size


def asset_prefix(names):
    marker = 'ps4/config/rb_config.dta_dta_ps4'
    candidates = [name[:-len(marker)] for name in names if name.endswith(marker)]
    candidates = [prefix for prefix in candidates if prefix == '' or prefix.rstrip('/').split('/')[-1] == 'RB4DX']
    if len(candidates) != 1:
        raise ValueError('Could not find a single complete RB4DX folder. Select the full Deluxe ZIP or GoldHEN/RB4DX; the hen folder does not contain assets.')
    return candidates[0]


def inspect_bundle(source, allow_plugin_prx_sha256=None):
    entries = []
    seen = set()
    plugin_hashes = []
    for name, opener, size in bundle_files(source):
        if name.casefold() in seen:
            raise ValueError('Duplicate case-colliding paths in Deluxe bundle: ' + name)
        seen.add(name.casefold())
        if name.rsplit('/', 1)[-1].casefold() == 'rb4dx-plugin.prx':
            with opener('rb') as stream:
                plugin_hashes.append(hashlib.file_digest(stream, 'sha256').hexdigest())
        entries.append((name, size))
    prefix = asset_prefix([name for name, _ in entries])
    assets = [(name[len(prefix):], size) for name, size in entries if name.startswith(prefix)]
    if not any(name.startswith('ps4/dx/') for name, _ in assets):
        raise ValueError('The RB4DX folder does not contain Deluxe ps4/dx menu assets.')
    expected_plugin = profile()['plugin_prx_sha256']
    prx_override = (
        _parse_sha256_override(allow_plugin_prx_sha256, '--allow-plugin-prx-sha256')
        if allow_plugin_prx_sha256 is not None
        else _parse_sha256_override(os.environ.get('RB4DX_ALLOW_PLUGIN_PRX_SHA256'), 'RB4DX_ALLOW_PLUGIN_PRX_SHA256')
    )
    mismatched = [value for value in plugin_hashes if value != expected_plugin]
    if mismatched and prx_override and not all(value == prx_override for value in mismatched):
        raise ValueError(
            'Bundled RB4DX-Plugin.prx SHA256 does not match the explicit --allow-plugin-prx-sha256 override '
            f'(received SHA256: {", ".join(mismatched)}; override: {prx_override}).'
        )
    result = {'prefix': prefix, 'asset_count': len(assets), 'asset_bytes': sum(size for _, size in assets),
              'bundled_plugin_sha256': plugin_hashes,
              'reference_plugin_match': not mismatched,
              'plugin_evidence': 'reference PRX matched' if (plugin_hashes and not mismatched) else (
                  'assets only; required plugin revision not established by the bundle' if not plugin_hashes
                  else 'non-reference PRX detected; compiled code still uses pinned plugin commit'
              )}
    if mismatched:
        via = ' via override' if prx_override else ''
        warning = (
            f'WARNING: non-reference RB4DX-Plugin.prx accepted{via} '
            f'(actual SHA256: {", ".join(mismatched)}; profile reference: {expected_plugin}); '
            'compiled code will still use the plugin commit pinned in the profile.'
        )
        print(warning, flush=True)
        result['profile_expected_plugin_prx_sha256'] = expected_plugin
        result['warning'] = warning
        if prx_override:
            result['local_dev_override'] = True
            result['plugin_evidence'] = 'local-dev PRX override matched; compiled code still uses pinned plugin commit'
    return result


def stage_assets(source, destination, allow_plugin_prx_sha256=None):
    if destination.exists() and any(destination.iterdir()):
        raise ValueError('Assets destination must be empty to avoid mixing Deluxe versions.')
    selection = inspect_bundle(source, allow_plugin_prx_sha256=allow_plugin_prx_sha256)
    manifest = {}
    for name, opener, size in bundle_files(source):
        if not name.startswith(selection['prefix']):
            continue
        relative = name[len(selection['prefix']):]
        if not relative:
            continue
        target = destination / Path(*PurePosixPath(relative).parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        with opener('rb') as stream, target.open('wb') as output:
            shutil.copyfileobj(stream, output, 1024 * 1024)
        if target.stat().st_size != size:
            raise ValueError('Asset size changed while copying: ' + relative)
        manifest[relative] = {'size': size, 'sha256': sha256(target)}
    digest = hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    selection['manifest_sha256'] = digest
    selection['reference_assets_match'] = digest == profile()['known_assets_manifest_sha256']
    return manifest, selection


def resolve_inputs(base=None, update=None, deluxe=None, packager=None, standalone_app=False):
    standalone = bool(standalone_app) or _env_flag('RB4DX_STANDALONE_APP')
    packager = packager or os.environ.get('RB4DX_PACKAGER') or ROOT / 'inputs/tools/orbis-pub-cmd.exe'
    values = {
        'base_pkg': Path(base).resolve() if base else (None if standalone else (ROOT / 'inputs/base.pkg').resolve()),
        'update_pkg': Path(update or ROOT / 'inputs/update.pkg').resolve(),
        'deluxe': Path(deluxe or ROOT / 'inputs/RB4DX-PS4.zip').resolve(),
        'packager': Path(packager).resolve(),
    }
    if values['packager'].is_dir():
        values['packager'] /= 'orbis-pub-cmd.exe'
    if not values['deluxe'].exists() and deluxe is None:
        legacy_zip = ROOT / 'inputs/Deluxe.zip'
        asset_folder = ROOT / 'inputs/RB4DX'
        if legacy_zip.is_file():
            values['deluxe'] = legacy_zip.resolve()
        elif asset_folder.is_dir():
            values['deluxe'] = asset_folder.resolve()
    for label, path in values.items():
        if path is None and label == 'base_pkg' and standalone:
            continue
        if not path.exists() or (label != 'deluxe' and not path.is_file()):
            raise ValueError(f'Missing {label}: {path}. See the input files section of the README.')
    if values['base_pkg'] is not None and values['base_pkg'] == values['update_pkg']:
        raise ValueError('Base 01.00 PKG and update 02.21 PKG must be different files.')
    work_root = (ROOT / '.work').resolve()
    dist_root = (ROOT / 'dist').resolve()
    if any(path is not None and (path.is_relative_to(work_root) or path.is_relative_to(dist_root))
           for path in values.values()):
        raise ValueError('Inputs cannot be inside .work or dist; place them in inputs/ or an external folder.')
    return values


def preflight(values, allow_base_sha256=None, allow_update_sha256=None,
              allow_plugin_prx_sha256=None, allow_sfo_mismatch=False, standalone_app=False):
    expected = profile()
    standalone = bool(standalone_app) or _env_flag('RB4DX_STANDALONE_APP')
    evidence = {'package_mode': 'app' if standalone else 'patch'}
    sfo_override = bool(allow_sfo_mismatch) or _env_flag('RB4DX_ALLOW_SFO_MISMATCH')
    overrides = {
        'base_pkg': (
            _parse_sha256_override(allow_base_sha256, '--allow-base-sha256')
            if allow_base_sha256 is not None
            else _parse_sha256_override(os.environ.get('RB4DX_ALLOW_BASE_SHA256'), 'RB4DX_ALLOW_BASE_SHA256')
        ),
        'update_pkg': (
            _parse_sha256_override(allow_update_sha256, '--allow-update-sha256')
            if allow_update_sha256 is not None
            else _parse_sha256_override(os.environ.get('RB4DX_ALLOW_UPDATE_SHA256'), 'RB4DX_ALLOW_UPDATE_SHA256')
        ),
    }
    if standalone:
        pkg_checks = (('update_pkg', '02.21 standalone full-app'),)
    else:
        pkg_checks = (('base_pkg', '01.00'), ('update_pkg', '02.21'))
    detected_edition = None
    for key, version in pkg_checks:
        path = values[key]
        print(f'Checking Rock Band 4 {version}: {path.name}...', flush=True)
        with path.open('rb') as stream:
            header = stream.read(0x438)
        if len(header) < 0x438 or header[:4] != b'\x7fCNT':
            raise ValueError(f'{path.name} is not a valid PS4 PKG (invalid or truncated \\x7fCNT header).')
        hdr_cid = header[0x40:0x64].split(b'\x00', 1)[0].decode(errors='replace')
        edition = detect_supported_edition(hdr_cid)
        if edition is None:
            raise ValueError(
                f'{path.name} has unsupported Content ID {hdr_cid!r}; '
                'expected Rock Band 4 US (CUSA02084) or EU (CUSA02901).'
            )
        if detected_edition is None:
            detected_edition = edition
        elif edition['title_id'] != detected_edition['title_id']:
            raise ValueError(
                f'{path.name} Title ID ({edition["title_id"]}) does not match base/update edition ({detected_edition["title_id"]}).'
            )

        digest = sha256(path)
        expected_digest = expected[key + '_sha256']
        override_digest = overrides[key]
        if override_digest and digest != expected_digest and digest != override_digest:
            raise ValueError(
                f'{key} SHA256 does not match the explicit override '
                f'(received SHA256: {digest}; override: {override_digest}).'
            )
        is_reference_match = (digest == expected_digest and edition['title_id'] == expected['title_id'])
        overridden = bool(override_digest) and not is_reference_match and digest == override_digest
        entry = {
            'size': path.stat().st_size,
            'sha256': digest,
            'title_id': edition['title_id'],
            'content_id': edition['content_id'],
            'reference_sha256_match': is_reference_match,
        }
        if not is_reference_match:
            via = ' via override' if overridden else ' (non-reference dump)'
            warning = (
                f'WARNING: {key} SHA256 differs from the reference profile{via} '
                f'(actual SHA256: {digest}; profile reference: {expected_digest}).'
            )
            print(warning, flush=True)
            entry['profile_expected_sha256'] = expected_digest
            entry['warning'] = warning
            if overridden:
                entry['local_dev_override'] = True

        sfo = read_pkg_sfo(path)
        if sfo is not None:
            summary = {field: sfo.get(field) for field in ('TITLE_ID', 'CATEGORY', 'APP_VER', 'VERSION') if field in sfo}
            entry['sfo'] = summary
            # Title ID in PARAM_SFO must ALWAYS match the supported edition in header (never overridable)
            sfo_tid = summary.get('TITLE_ID')
            if sfo_tid != edition['title_id']:
                raise ValueError(
                    f'{key} PARAM_SFO TITLE_ID={sfo_tid!r} does not match PKG header edition {edition["title_id"]!r}.'
                )
            req = (
                {'CATEGORY': 'gd', 'VERSION': expected['app_version']}
                if standalone else (
                    {'CATEGORY': 'gd', 'APP_VER': expected['base_version']}
                    if key == 'base_pkg' else
                    {'CATEGORY': 'gp', 'APP_VER': expected['app_version']}
                )
            )
            mismatches = [f"{field}={summary.get(field)!r} (expected {req[field]!r})"
                          for field in req if summary.get(field) != req[field]]
            if mismatches:
                detail = f'{key} PARAM_SFO does not match expected profile: ' + ', '.join(mismatches)
                if not sfo_override:
                    is_merged_full_app = (
                        not standalone
                        and key == 'update_pkg'
                        and summary.get('CATEGORY') == 'gd'
                        and (summary.get('VERSION') == expected['app_version']
                             or summary.get('APP_VER') == expected['app_version'])
                    )
                    if is_merged_full_app:
                        msg = (
                            f"{detail}. Your {path.name} is a pre-merged standalone full-app FPKG "
                            f"(CATEGORY='gd', VERSION={summary.get('VERSION')!r}), not a separate patch PKG (CATEGORY='gp').\n"
                            'Re-run with --standalone-app --allow-sfo-mismatch '
                            '(or enable Standalone App mode in the GUI).'
                        )
                        print(msg, flush=True)
                        raise ValueError(msg)
                    mode_hint = (
                        'Standalone app mode (--standalone-app) expects a merged gd/02.21 full-app PKG'
                        if standalone else
                        'Patch mode (pkg_ps4_patch) requires base gd/01.00 and update gp/02.21'
                    )
                    raise ValueError(
                        f'{detail}. {mode_hint} (use --allow-sfo-mismatch for local check/compile-only experiments).'
                    )
                sfo_warning = (
                    f'WARNING (local-dev): accepting PARAM_SFO mismatch via --allow-sfo-mismatch ({detail}). '
                    'img_create and verify_package.py will still enforce mode-specific SFO fields.'
                )
                print(sfo_warning, flush=True)
                entry['sfo_mismatch_override'] = True
                entry['sfo_warning'] = sfo_warning
        evidence[key] = entry
    if detected_edition is not None:
        evidence['title_id'] = detected_edition['title_id']
        evidence['content_id'] = detected_edition['content_id']
        evidence['region'] = detected_edition['region']
        if detected_edition['title_id'] != expected['title_id']:
            ed_warning = (
                f'WARNING: building for {detected_edition["region"]} edition {detected_edition["title_id"]} '
                f'(reference hardware validation was recorded on {expected["title_id"]}); '
                'ELF patch anchors will still be strictly verified.'
            )
            print(ed_warning, flush=True)
            evidence['edition_warning'] = ed_warning
    if not standalone:
        base_sfo = evidence['base_pkg'].get('sfo') or {}
        update_sfo = evidence['update_pkg'].get('sfo') or {}
        base_ver = base_sfo.get('VERSION')
        update_ver = update_sfo.get('VERSION')
        if base_ver and (base_ver != expected['base_version'] or (update_ver and base_ver == update_ver)):
            risk_warning = (
                f'WARNING (local-dev): base_pkg has VERSION={base_ver!r} (not {expected["base_version"]!r}); '
                'orbis-pub-cmd.exe --delete_redundant_file may omit files identical to base_pkg and fail verify_package.py '
                '(use --keep-redundant-files / -KeepRedundantFiles for local patch packaging tests).'
            )
            print(risk_warning, flush=True)
            evidence['redundant_file_risk'] = {
                'detected': True,
                'base_version': base_ver,
                'update_version': update_ver,
                'warning': risk_warning,
            }
    digest = sha256(values['packager'])
    if digest != read_json(LOCK)['packager_sha256']:
        raise ValueError('Packager does not match the validated 3.87 version. See docs/COMPATIBILITY.md.')
    evidence['packager_sha256'] = digest
    evidence['deluxe'] = inspect_bundle(values['deluxe'], allow_plugin_prx_sha256=allow_plugin_prx_sha256)
    if shutil.disk_usage(ROOT).free < 60 * 1024**3:
        raise ValueError('At least 60 GiB of free disk space is required for a new build; 80 GiB is recommended.')
    return evidence
