"""Unified GUI build runners: RB4DX CLI delegation, Fast Nightly Repack, and Universal Base+Update Merger."""
from datetime import datetime, timezone
from pathlib import Path
import hashlib
import importlib.util
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import uuid
import xml.etree.ElementTree as ET
from ..common import BUNDLE_ROOT, PKGTOOL_EXE, ROOT, environment, pkgtool_command, profile, read_json, sha256, write_json
from ..inputs import inspect_bundle, read_pkg_sfo, stage_assets
from ..pipeline import format_pkgtool_error
from .inspector import can_safely_replace_in_place, classify_game_pkgs

REPACK_CACHE_ROOT = ROOT / '.cache/repack-base'
COMPILED_EBOOT_CACHE = ROOT / '.cache/compiled-eboot'
MERGED_HANDOFF_ROOT = ROOT / '.cache/merged-staging'


def _stage_merged_pkg_for_builder(merged_pkg, *, staging_root=None):
    """Ensure a merger-produced PKG is outside .work/ and dist/ before handing off to builder.py."""
    pkg_path = Path(merged_pkg).resolve()
    work_root = (ROOT / '.work').resolve()
    dist_root = (ROOT / 'dist').resolve()
    if not (pkg_path.is_relative_to(work_root) or pkg_path.is_relative_to(dist_root)):
        return pkg_path, None
    base_dir = (Path(staging_root) if staging_root is not None else (ROOT / '.cache/merged-staging')).resolve()
    handoff_dir = base_dir / f'handoff-{uuid.uuid4().hex[:8]}'
    handoff_dir.mkdir(parents=True, exist_ok=True)
    staged_pkg = (handoff_dir / pkg_path.name).resolve()
    shutil.move(str(pkg_path), str(staged_pkg))
    return staged_pkg, handoff_dir


def get_compiled_eboot_cache(plugin_commit=None, cache_root=COMPILED_EBOOT_CACHE):
    """Return cached compiled PIE eboot.bin metadata if valid for the pinned plugin commit."""
    plugin_commit = plugin_commit or profile()['plugin_commit']
    meta_path = Path(cache_root) / 'cache-meta.json'
    eboot_path = Path(cache_root) / 'eboot.bin'
    if not meta_path.is_file() or not eboot_path.is_file():
        return None
    try:
        meta = read_json(meta_path)
    except Exception:
        return None
    if meta.get('plugin_commit') != plugin_commit:
        return None
    if sha256(eboot_path) != meta.get('output_sha256'):
        return None
    meta['eboot_path'] = str(eboot_path)
    return meta


def save_compiled_eboot_cache(work_dir, plugin_commit=None, cache_root=COMPILED_EBOOT_CACHE):
    """Always cache the compiled PIE eboot.bin (~30 MB) + audit reports when plugin commit matches."""
    work_dir = Path(work_dir)
    eboot = work_dir / 'static/build1/eboot.bin'
    report = work_dir / 'static/build-report.json'
    audit = work_dir / 'static/binary-audit.json'
    if not (eboot.is_file() and report.is_file() and audit.is_file()):
        return None
    rep_data = read_json(report)
    if not rep_data.get('two_builds_identical'):
        return None
    cache_root = Path(cache_root)
    cache_root.mkdir(parents=True, exist_ok=True)
    shutil.copy2(eboot, cache_root / 'eboot.bin')
    shutil.copy2(report, cache_root / 'build-report.json')
    shutil.copy2(audit, cache_root / 'binary-audit.json')
    meta = {
        'plugin_commit': plugin_commit or profile()['plugin_commit'],
        'input_sha256': rep_data.get('input_sha256'),
        'output_sha256': sha256(cache_root / 'eboot.bin'),
        'cached_at': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
    }
    write_json(cache_root / 'cache-meta.json', meta)
    return meta


def atomic_replace_pkg_after_verify(verified_pkg, target_pkg, pkg_info):
    """Atomically replace an already-patched RB4DX PKG only after verification; blocks stock PKGs."""
    ok, reason = can_safely_replace_in_place(pkg_info)
    if not ok:
        raise RuntimeError(f'Refusing in-place replace: {reason}')
    verified_pkg = Path(verified_pkg).resolve()
    target_pkg = Path(target_pkg).resolve()
    if not verified_pkg.is_file():
        raise RuntimeError(f'Verified PKG missing: {verified_pkg}')
    staging_tmp = target_pkg.with_name(target_pkg.name + '.rb4dx-new.tmp')
    try:
        shutil.copy2(verified_pkg, staging_tmp)
        staging_tmp.replace(target_pkg)
    except Exception:
        staging_tmp.unlink(missing_ok=True)
        raise
    return target_pkg


def _load_core_module(name, rel_path):
    path = BUNDLE_ROOT / rel_path
    if not path.is_file():
        path = ROOT / rel_path
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _stream_subprocess(args, *, cwd=ROOT, env=None, log_cb=None, step_cb=None, cancel_check=None):
    """Run a child process streaming stdout/stderr live as UTF-8 and supporting cancellation."""
    creation = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    child_env = dict(env) if env is not None else os.environ.copy()
    child_env['PYTHONUTF8'] = '1'
    child_env['PYTHONIOENCODING'] = 'utf-8'
    proc = subprocess.Popen(
        [str(a) for a in args],
        cwd=str(cwd),
        env=child_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding='utf-8',
        errors='replace',
        bufsize=1,
        creationflags=creation,
    )
    step_re = re.compile(r'^(\d+)/(\d+)\s*[·\-:|]\s*(.+)$')
    captured = []
    try:
        for line in proc.stdout:
            text = line.rstrip('\r\n')
            captured.append(text)
            if log_cb:
                log_cb(text)
            m = step_re.match(text.strip())
            if m and step_cb:
                step_cb(int(m.group(1)), int(m.group(2)), m.group(3))
            if cancel_check and cancel_check():
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                raise RuntimeError('Build cancelled by user.')
        rc = proc.wait()
    finally:
        if proc.stdout:
            proc.stdout.close()
    if rc != 0:
        tail = '\n'.join(captured[-40:])
        friendly = format_pkgtool_error(tail)
        if friendly:
            raise RuntimeError(friendly)
        raise RuntimeError(f'Command failed with exit code {rc}.\n{tail}')
    return '\n'.join(captured)


def build_cli_command(*, mode, pair, deluxe_path, packager_path,
                      allow_unverified_output=True,
                      standalone_app=None, allow_sfo_mismatch=False,
                      keep_redundant_files=False):
    """Construct the exact builder.py CLI invocation for verified RB4DX modes."""
    if getattr(sys, 'frozen', False):
        cmd = [str(ROOT / 'rb4dx-cli.exe'), 'build']
    else:
        cmd = [sys.executable, str(ROOT / 'builder.py'), 'build']
    cmd.extend([
        '--deluxe', str(deluxe_path),
        '--packager', str(packager_path),
    ])
    if allow_unverified_output:
        cmd.append('--allow-unverified-output-eboot')

    prof = profile()
    # Non-reference PRX hashes proceed with warnings; keep explicit flag if user chose a newer nightly ZIP
    try:
        bundle_info = inspect_bundle(deluxe_path)
        if bundle_info.get('reference_plugin_match') is False and bundle_info.get('bundled_plugin_sha256'):
            cmd.extend(['--allow-plugin-prx-sha256', bundle_info['bundled_plugin_sha256'][0]])
    except ValueError as err:
        m = re.search(r'received SHA256:\s*([0-9a-f]{64})', str(err), re.I)
        if m:
            cmd.extend(['--allow-plugin-prx-sha256', m.group(1).lower()])

    def _append_extra_flags(args_list):
        if allow_sfo_mismatch and '--allow-sfo-mismatch' not in args_list:
            args_list.append('--allow-sfo-mismatch')
        if keep_redundant_files and '--keep-redundant-files' not in args_list:
            args_list.append('--keep-redundant-files')
        if standalone_app is True and '--standalone-app' not in args_list:
            args_list.append('--standalone-app')
        return args_list

    if mode == 'rb4dx_standalone' and pair.kind == 'standalone_single':
        pkg = pair.standalone_pkg
        if standalone_app is not False:
            cmd.append('--standalone-app')
        cmd.extend(['--update', str(pkg.path)])
        digest = sha256(pkg.path)
        if digest != prof['update_pkg_sha256']:
            cmd.extend(['--allow-update-sha256', digest])
        return _append_extra_flags(cmd)

    if mode == 'rb4dx_standalone' and pair.kind == 'base_and_remaster':
        b, u = pair.base_pkg, pair.update_pkg
        if standalone_app is not False:
            cmd.append('--standalone-app')
        cmd.extend(['--base', str(b.path), '--update', str(u.path)])
        u_sha = sha256(u.path)
        if u_sha != prof['update_pkg_sha256']:
            cmd.extend(['--allow-update-sha256', u_sha])
        return _append_extra_flags(cmd)

    if mode == 'rb4dx_patch' and pair.kind in ('base_and_update', 'base_and_remaster'):
        b, u = pair.base_pkg, pair.update_pkg
        cmd.extend(['--base', str(b.path), '--update', str(u.path)])
        b_sha = sha256(b.path)
        u_sha = sha256(u.path)
        if b_sha != prof['base_pkg_sha256']:
            cmd.extend(['--allow-base-sha256', b_sha])
        if u_sha != prof['update_pkg_sha256']:
            cmd.extend(['--allow-update-sha256', u_sha])
        if b.role == 'standalone_merged':
            cmd.append('--keep-redundant-files')
        if pair.kind == 'base_and_remaster':
            cmd.append('--allow-sfo-mismatch')
        return _append_extra_flags(cmd)

    raise ValueError('CLI direct delegation applies to standalone single PKG, Base+Remaster, or Base+Update patch mode.')


def _patch_sfo_for_merged_app(sfo_bytes, *, new_version):
    """Rewrite a PS4 param.sfo binary in-place to CATEGORY=gd, APP_VER=01.00, VERSION=new_version."""
    if len(sfo_bytes) < 20 or sfo_bytes[:4] != b'\x00PSF':
        raise ValueError('Invalid param.sfo header.')
    buf = bytearray(sfo_bytes)
    _, _, keys_off, vals_off, count = struct.unpack_from('<4sIIII', buf, 0)
    replacements = {
        'CATEGORY': b'gd\x00',
        'APP_VER': b'01.00\x00',
        'VERSION': (new_version.encode('ascii') + b'\x00'),
    }
    for i in range(count):
        key_rel, fmt, length, max_len, val_rel = struct.unpack_from('<HHIII', buf, 20 + i * 16)
        key_start = keys_off + key_rel
        name = bytes(buf[key_start:]).split(b'\x00', 1)[0].decode('ascii', errors='replace')
        if name in replacements and fmt == 0x204:
            raw = replacements[name]
            if len(raw) <= max_len:
                val_start = vals_off + val_rel
                buf[val_start:val_start + max_len] = raw.ljust(max_len, b'\x00')
                struct.pack_into('<I', buf, 20 + i * 16 + 4, len(raw))
    return bytes(buf)


def _find_fast_repack_cache(pkg_sha, plugin_commit):
    meta_path = REPACK_CACHE_ROOT / 'cache-meta.json'
    if not meta_path.is_file():
        return None
    try:
        meta = read_json(meta_path)
    except Exception:
        return None
    if (meta.get('update_pkg_sha256') == pkg_sha
            and meta.get('plugin_commit') == plugin_commit
            and (REPACK_CACHE_ROOT / 'work/static/build1/eboot.bin').is_file()
            and (REPACK_CACHE_ROOT / 'work/staging/stock-update/eboot.bin').is_file()):
        return meta
    return None


def run_fast_nightly_repack(*, pkg_info, deluxe_path, packager_path,
                            log_cb=None, step_cb=None, cancel_check=None):
    """Swap only RB4DX/ps4/ assets on a cached compiled+extracted work tree, then repack & verify."""
    def log(msg):
        if log_cb:
            log_cb(msg)

    pkg_sha = sha256(pkg_info.path)
    pinned = profile()['plugin_commit']
    meta = _find_fast_repack_cache(pkg_sha, pinned)
    if not meta:
        return None  # Caller falls back to full build and populates cache afterward

    log('Fast Nightly Repack cache hit! Skipping 16 GiB base extraction and C compilation...')
    if step_cb:
        step_cb(1, 5, 'Staging updated Deluxe nightly assets...')
    work = REPACK_CACHE_ROOT / 'work'
    assets_dir = work / 'assets'
    if assets_dir.exists():
        shutil.rmtree(assets_dir)
    assets_dir.mkdir(parents=True, exist_ok=True)

    prx_override = None
    try:
        inspect_bundle(deluxe_path)
    except ValueError as err:
        m = re.search(r'received SHA256:\s*([0-9a-f]{64})', str(err), re.I)
        if m:
            prx_override = m.group(1).lower()

    manifest, selection = stage_assets(deluxe_path, assets_dir, allow_plugin_prx_sha256=prx_override)
    write_json(work / 'stock/assets-manifest.json', manifest)
    write_json(work / 'deluxe-selection.json', selection)

    if cancel_check and cancel_check():
        raise RuntimeError('Build cancelled by user.')

    if step_cb:
        step_cb(2, 5, 'Swapping RB4DX/ assets in cached staging tree...')
    staged_rb4dx = work / 'staging/stock-update/RB4DX'
    if staged_rb4dx.exists():
        shutil.rmtree(staged_rb4dx)
    shutil.copytree(assets_dir, staged_rb4dx)

    # Regenerate GP4 cleanly for the updated asset list
    if step_cb:
        step_cb(3, 5, 'Updating GP4 project & PlayGo layout...')
    fix_playgo = _load_core_module('gui_fix_playgo', 'core/static/fix_playgo.py')
    gp4 = work / 'staging/RB4DX-static.gp4'
    env = environment()
    packager_path = Path(packager_path).resolve()
    _stream_subprocess(
        build_app_gp4_create_command(packager_path, gp4, profile()['content_id']),
        cwd=packager_path.parent, env=env, log_cb=log_cb, cancel_check=cancel_check,
    )
    stage_root = work / 'staging/stock-update'
    for entry in sorted(stage_root.iterdir()):
        _stream_subprocess(
            build_gp4_file_add_command(packager_path, entry, entry.name, gp4),
            cwd=packager_path.parent, env=env, cancel_check=cancel_check,
        )
    playgo = fix_playgo.read_base_playgo(pkg_info.path)
    fix_playgo.patch_gp4(gp4, playgo, package_mode='app')

    if step_cb:
        step_cb(4, 5, 'Building, restoring npbind, and verifying PKG...')
    from ..pipeline import resume_packaging
    # Update state inputs with latest deluxe selection
    state = read_json(work / 'build-state.json')
    state['inputs']['deluxe'] = selection
    write_json(work / 'build-state.json', state)
    dest = resume_packaging(work)
    if step_cb:
        step_cb(5, 5, 'Fast Nightly Repack complete.')
    log(f'Fast Nightly Repack published: {dest}')
    return dest


def _require_native_pkgtool(exe=None):
    binary = Path(exe) if exe is not None else PKGTOOL_EXE
    if not binary.is_file():
        raise RuntimeError(f'PkgTool.Local.exe missing at {binary}. Run setup first.')
    return binary


def _is_valid_rb4_npbind(data):
    """Return True if data is a valid 532-byte Rock Band 4 NPBIND_DAT with intact SHA-1 footer."""
    if not data or len(data) != 532 or data[:4] != bytes.fromhex('d294a018'):
        return False
    return hashlib.sha1(data[:-20]).digest() == data[-20:] and b'NPWR09056_00' in data


def _restore_npbind_if_applicable(pkgtool, pkg_file, npbind_bytes, content_id, work_dir, *,
                                  env=None, log_cb=None, cancel_check=None):
    """Restore original RB4 npbind.dat after img_create so downstream RB4DX builds & trophies stay valid."""
    if content_id != 'UP8802-CUSA02084_00-ROCKBAND4PS40000' or not _is_valid_rb4_npbind(npbind_bytes):
        return False
    npbind_file = Path(work_dir) / 'original-npbind.dat'
    npbind_file.write_bytes(npbind_bytes)
    if log_cb:
        log_cb('Restoring original NP/trophy binding (npbind.dat)...')
    _stream_subprocess(
        pkgtool_command('pkg_restorenpbind', str(pkg_file), str(npbind_file), exe=pkgtool),
        cwd=work_dir, env=env, log_cb=log_cb, cancel_check=cancel_check,
    )
    return True


def build_app_gp4_create_command(packager_path, gp4_path, content_id, *, storage_type='digital50'):
    """Construct an orbis-pub-cmd.exe gp4_proj_create command for pkg_ps4_app (digital25 is invalid for app)."""
    resolved_storage = 'digital50' if storage_type in (None, '', 'digital25') else str(storage_type)
    return [
        str(packager_path), 'gp4_proj_create',
        '--volume_type', 'pkg_ps4_app',
        '--content_id', str(content_id),
        '--passcode', '0' * 32,
        '--storage_type', resolved_storage,
        str(gp4_path),
    ]


def build_gp4_file_add_command(packager_path, src_path, dst_path, gp4_path):
    """Construct a positional orbis-pub-cmd.exe gp4_file_add command matching Fake PKG Tools 3.87."""
    return [
        str(packager_path), 'gp4_file_add',
        '--force', '--pfs_compression', 'enable',
        str(src_path), str(dst_path), str(gp4_path),
    ]


def _flatten_uroot(target_dir):
    """If LibOrbisPkg pkg_extract placed files under <target_dir>/uroot/, move them up to <target_dir>/."""
    target_dir = Path(target_dir)
    uroot = target_dir / 'uroot'
    if not uroot.is_dir():
        return
    for item in list(uroot.iterdir()):
        dst = target_dir / item.name
        if dst.exists():
            if dst.is_dir():
                shutil.rmtree(dst)
            else:
                dst.unlink()
        shutil.move(str(item), str(dst))
    shutil.rmtree(uroot, ignore_errors=True)


def run_universal_merge(*, base_pkg, update_pkg, packager_path,
                        output_root=None,
                        log_cb=None, step_cb=None, cancel_check=None):
    """Merge ANY valid PS4 Base (gd) + Update (gp) fPKG pair into a standalone pkg_ps4_app."""
    def log(msg):
        if log_cb:
            log_cb(msg)

    packager_path = Path(packager_path).resolve()
    if not packager_path.is_file():
        raise RuntimeError(f'orbis-pub-cmd.exe not found: {packager_path}')
    pkgtool = _require_native_pkgtool()

    stage_mod = _load_core_module('gui_stage_pkg', 'core/static/stage_package.py')
    fix_playgo = _load_core_module('gui_fix_playgo_u', 'core/static/fix_playgo.py')

    identity = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex[:6]
    tid = base_pkg.title_id or update_pkg.title_id or 'CUSA00000'
    cid = base_pkg.content_id or update_pkg.content_id
    target_ver = update_pkg.app_ver or update_pkg.version or '01.00'

    work = ROOT / '.work' / f'merge-{tid}-{identity}'
    stage = work / 'stage'
    upd_tmp = work / 'update-extract'
    archive_meta = work / 'excluded-meta'
    pkg_tmp = work / 'pkg-tmp'
    out_dir = work / 'out'
    for d in (stage, upd_tmp, archive_meta, pkg_tmp, out_dir):
        d.mkdir(parents=True, exist_ok=True)

    env = environment()

    if step_cb:
        step_cb(1, 6, f'Extracting Base PKG ({base_pkg.path.name})...')
    log(f'1/6 - Extracting Base ({base_pkg.path.name})...')
    _stream_subprocess(
        pkgtool_command('pkg_extract', '--passcode', '0' * 32, str(base_pkg.path), str(stage), exe=pkgtool),
        cwd=work, env=env, log_cb=log_cb, cancel_check=cancel_check,
    )
    _flatten_uroot(stage)

    keystone_backup = None
    ks_path = stage / 'sce_sys/keystone'
    if ks_path.is_file():
        keystone_backup = ks_path.read_bytes()

    if step_cb:
        step_cb(2, 6, f'Extracting & overlaying Update PKG ({update_pkg.path.name})...')
    log(f'2/6 - Extracting Update ({update_pkg.path.name}) and overlaying files...')
    _stream_subprocess(
        pkgtool_command('pkg_extract', '--passcode', '0' * 32, str(update_pkg.path), str(upd_tmp), exe=pkgtool),
        cwd=work, env=env, log_cb=log_cb, cancel_check=cancel_check,
    )
    _flatten_uroot(upd_tmp)
    for src_file in upd_tmp.rglob('*'):
        if not src_file.is_file():
            continue
        rel = src_file.relative_to(upd_tmp)
        dst_file = stage / rel
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src_file), str(dst_file))
    shutil.rmtree(upd_tmp, ignore_errors=True)

    # Extract Sc0 metadata (param.sfo, icon0.png, trophy, etc.) from Update PKG when not present in inner PFS
    metadata_dir = stage / 'sce_sys'
    metadata_dir.mkdir(parents=True, exist_ok=True)
    if not (metadata_dir / 'param.sfo').is_file():
        _stream_subprocess(
            [packager_path, 'img_extract', '--passcode', '0' * 32,
             str(update_pkg.path) + ':Sc0', str(metadata_dir)],
            cwd=packager_path.parent, env=env, log_cb=log_cb, cancel_check=cancel_check,
        )

    # Restore Base keystone if Update omitted or altered it
    if keystone_backup is not None and not ks_path.is_file():
        ks_path.parent.mkdir(parents=True, exist_ok=True)
        ks_path.write_bytes(keystone_backup)

    # Rewrite param.sfo to CATEGORY=gd, APP_VER=01.00, VERSION=<update>
    sfo_path = stage / 'sce_sys/param.sfo'
    if sfo_path.is_file():
        sfo_path.write_bytes(_patch_sfo_for_merged_app(sfo_path.read_bytes(), new_version=target_ver))

    if step_cb:
        step_cb(3, 6, 'Pruning disallowed sce_sys entries and building GP4...')
    log('3/6 - Pruning disallowed sce_sys entries and generating pkg_ps4_app GP4...')
    stage_mod.prune_disallowed_sce_sys(stage, archive_meta, package_mode='app')
    npbind_backup = None
    for extra in ('npbind.dat', 'about/right.sprx'):
        p = stage / 'sce_sys' / extra
        if p.is_file():
            if extra == 'npbind.dat':
                npbind_backup = p.read_bytes()
            p.unlink()

    gp4 = work / f'{tid}-merged.gp4'
    _stream_subprocess(
        build_app_gp4_create_command(packager_path, gp4, cid),
        cwd=packager_path.parent, env=env, log_cb=log_cb, cancel_check=cancel_check,
    )
    for entry in sorted(stage.iterdir()):
        _stream_subprocess(
            build_gp4_file_add_command(packager_path, entry, entry.name, gp4),
            cwd=packager_path.parent, env=env, cancel_check=cancel_check,
        )
    playgo = fix_playgo.read_base_playgo(update_pkg.path)
    if playgo.get('chunk_count', 1) <= 1:
        playgo = fix_playgo.read_base_playgo(base_pkg.path)
    fix_playgo.patch_gp4(gp4, playgo, package_mode='app')

    if step_cb:
        step_cb(4, 6, 'Building merged standalone PKG (img_create)...')
    log('4/6 - Running orbis-pub-cmd img_create (this may take several minutes)...')
    _stream_subprocess(
        [packager_path, 'img_create', '--no_progress_bar', '--tmp_path', str(pkg_tmp),
         '--oformat', 'pkg', str(gp4), str(out_dir)],
        cwd=packager_path.parent, env=env, log_cb=log_cb, cancel_check=cancel_check,
    )
    built = list(out_dir.glob('*.pkg'))
    if len(built) != 1:
        raise RuntimeError(f'Expected 1 merged PKG, found {len(built)}.')
    pkg_file = built[0]
    npbind_restored = _restore_npbind_if_applicable(
        pkgtool, pkg_file, npbind_backup, cid, work,
        env=env, log_cb=log_cb, cancel_check=cancel_check,
    )

    if step_cb:
        step_cb(5, 6, 'Verifying PKG integrity...')
    log(f'5/6 - Verifying {pkg_file.name}...')
    _stream_subprocess(
        [packager_path, 'img_verify', '--passcode', '0' * 32,
         '--format_check', 'off', '--integrity_check', 'on', str(pkg_file)],
        cwd=packager_path.parent, env=env, log_cb=log_cb, cancel_check=cancel_check,
    )

    if step_cb:
        step_cb(6, 6, 'Publishing verified merged PKG...')
    out_base = Path(output_root) if output_root is not None else (ROOT / 'dist')
    dest = out_base / f'merged-{tid}-{identity}'
    dest.mkdir(parents=True, exist_ok=True)
    final_pkg = dest / pkg_file.name
    shutil.move(str(pkg_file), str(final_pkg))
    digest = sha256(final_pkg)
    (dest / 'SHA256SUMS.txt').write_text(f'{digest}  {final_pkg.name}\n', encoding='utf-8')
    write_json(dest / 'merge-report.json', {
        'id': identity,
        'mode': 'universal_merge',
        'title_id': tid,
        'content_id': cid,
        'version': target_ver,
        'base_pkg': base_pkg.path.name,
        'update_pkg': update_pkg.path.name,
        'output_pkg': final_pkg.name,
        'size': final_pkg.stat().st_size,
        'sha256': digest,
        'keystone_preserved': keystone_backup is not None,
        'npbind_preserved': npbind_restored,
    })
    shutil.rmtree(work, ignore_errors=True)
    log(f'6/6 - Done! Merged standalone PKG published to: {dest}')
    return dest


def run_builder_task(*, mode, pkgs, deluxe_path, packager_path,
                     fast_nightly_repack=False,
                     standalone_app=None, allow_sfo_mismatch=False,
                     keep_redundant_files=False,
                     log_cb=None, step_cb=None, cancel_check=None):
    """Unified entry point called from Tab 1 / Tab 2 background WorkerThread."""
    pair = classify_game_pkgs(pkgs)
    if pair.kind in ('empty', 'invalid'):
        raise RuntimeError(pair.error or 'No valid game PKG selected.')

    if mode == 'universal_merge':
        if pair.kind != 'base_and_update':
            raise RuntimeError('Universal Merger requires a Base (gd) + Update (gp) PKG pair.')
        return run_universal_merge(
            base_pkg=pair.base_pkg,
            update_pkg=pair.update_pkg,
            packager_path=packager_path,
            log_cb=log_cb,
            step_cb=step_cb,
            cancel_check=cancel_check,
        )

    if not deluxe_path or not Path(deluxe_path).exists():
        raise RuntimeError('Select or download a RB4DX Deluxe ZIP / folder first.')

    # Fast Nightly Repack path for RB4DX Standalone (single merged PKG or Base + gd remaster in Update slot)
    if mode == 'rb4dx_standalone' and pair.kind in ('standalone_single', 'base_and_remaster') and fast_nightly_repack:
        source_pkg = pair.standalone_pkg if pair.kind == 'standalone_single' else pair.update_pkg
        repacked = run_fast_nightly_repack(
            pkg_info=source_pkg,
            deluxe_path=deluxe_path,
            packager_path=packager_path,
            log_cb=log_cb,
            step_cb=step_cb,
            cancel_check=cancel_check,
        )
        if repacked is not None:
            return repacked

    # If user dropped Base (gd) + Update (gp) in RB4DX Standalone mode, merge them first into a temp standalone PKG
    # outside dist/.work (under .cache/merged-staging/) and feed it into the verified RB4DX standalone CLI pipeline!
    temp_merged_dir = None
    staged_handoff_dir = None
    try:
        if mode == 'rb4dx_standalone' and pair.kind == 'base_and_update':
            if log_cb:
                log_cb('Merging Base (gd) + Update (gp) pair before RB4DX static patching...')
            temp_merged_dir = run_universal_merge(
                base_pkg=pair.base_pkg,
                update_pkg=pair.update_pkg,
                packager_path=packager_path,
                output_root=ROOT / '.cache/merged-staging',
                log_cb=log_cb,
                step_cb=step_cb,
                cancel_check=cancel_check,
            )
            merged_pkg = next(temp_merged_dir.glob('*.pkg'))
            merged_pkg, staged_handoff_dir = _stage_merged_pkg_for_builder(merged_pkg)
            from .inspector import inspect_pkg_file
            pair = classify_game_pkgs([inspect_pkg_file(merged_pkg)])

        cmd = build_cli_command(
            mode=mode,
            pair=pair,
            deluxe_path=deluxe_path,
            packager_path=packager_path,
            allow_unverified_output=True,
            standalone_app=standalone_app,
            allow_sfo_mismatch=allow_sfo_mismatch,
            keep_redundant_files=keep_redundant_files,
        )
        if log_cb:
            log_cb('Running CLI: ' + ' '.join(cmd))
        out = _stream_subprocess(
            cmd, cwd=ROOT, env=environment(),
            log_cb=log_cb, step_cb=step_cb, cancel_check=cancel_check,
        )
        # Extract published destination from CLI output or .work/latest.json
        dest = None
        for line in reversed(out.splitlines()):
            if 'Done. PKG and report:' in line:
                dest = Path(line.split('Done. PKG and report:', 1)[1].strip())
                break
        latest_json = ROOT / '.work/latest.json'
        if dest is None and latest_json.is_file():
            dest = Path(read_json(latest_json)['output'])

        # Always cache compiled PIE eboot.bin (~30 MB) when built
        if mode == 'rb4dx_standalone' and latest_json.is_file():
            work_src = Path(read_json(latest_json)['work'])
            if work_src.is_dir():
                save_compiled_eboot_cache(work_src)

        # Populate Fast Nightly Repack cache if requested
        if fast_nightly_repack and mode == 'rb4dx_standalone' and latest_json.is_file():
            work_src = Path(read_json(latest_json)['work'])
            cached_pkg = pair.standalone_pkg if pair.kind == 'standalone_single' else pair.update_pkg
            if work_src.is_dir() and cached_pkg is not None:
                if log_cb:
                    log_cb('Caching extracted base + compiled PIE eboot.bin for Fast Nightly Repack...')
                cache_work = REPACK_CACHE_ROOT / 'work'
                if cache_work.exists():
                    shutil.rmtree(cache_work)
                REPACK_CACHE_ROOT.mkdir(parents=True, exist_ok=True)
                shutil.copytree(work_src, cache_work)
                write_json(REPACK_CACHE_ROOT / 'cache-meta.json', {
                    'update_pkg_sha256': sha256(cached_pkg.path),
                    'plugin_commit': profile()['plugin_commit'],
                    'cached_at': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
                })
        return dest or (ROOT / 'dist')
    finally:
        if staged_handoff_dir and staged_handoff_dir.is_dir():
            shutil.rmtree(staged_handoff_dir, ignore_errors=True)
        if temp_merged_dir and temp_merged_dir.is_dir():
            shutil.rmtree(temp_merged_dir, ignore_errors=True)


def run_patched_pkg_asset_repack(*, pkg_info, deluxe_path, packager_path,
                                 keep_staging_cache=False, replace_in_place=False,
                                 log_cb=None, step_cb=None, cancel_check=None):
    """Asset-only Nightly repack on an already-built RB4DX standalone PKG (skips eboot.bin recompile)."""
    def log(msg):
        if log_cb:
            log_cb(msg)

    if replace_in_place:
        ok, reason = can_safely_replace_in_place(pkg_info)
        if not ok:
            raise RuntimeError(reason)

    packager_path = Path(packager_path).resolve()
    if not packager_path.is_file():
        raise RuntimeError(f'orbis-pub-cmd.exe not found: {packager_path}')
    pkgtool = _require_native_pkgtool()

    stage_mod = _load_core_module('gui_stage_repack', 'core/static/stage_package.py')
    fix_playgo = _load_core_module('gui_fix_playgo_repack', 'core/static/fix_playgo.py')
    identity = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex[:6]
    work = ROOT / '.work' / f'rb4dx-asset-repack-{identity}'
    stage = work / 'stage'
    assets_dir = work / 'assets'
    archive_meta = work / 'excluded-meta'
    pkg_tmp = work / 'pkg-tmp'
    out_dir = work / 'out'
    for d in (stage, assets_dir, archive_meta, pkg_tmp, out_dir):
        d.mkdir(parents=True, exist_ok=True)
    env = environment()

    try:
        if step_cb:
            step_cb(1, 6, 'Staging new RB4DX Nightly assets...')
        prx_override = None
        try:
            inspect_bundle(deluxe_path)
        except ValueError as err:
            m = re.search(r'received SHA256:\s*([0-9a-f]{64})', str(err), re.I)
            if m:
                prx_override = m.group(1).lower()
        manifest, selection = stage_assets(deluxe_path, assets_dir, allow_plugin_prx_sha256=prx_override)
        log(f'1/6 - Staged {selection["asset_count"]} Nightly assets.')

        if step_cb:
            step_cb(2, 6, 'Extracting existing RB4DX PKG (keeping patched eboot.bin)...')
        log(f'2/6 - Extracting {pkg_info.path.name} (skipping eboot.bin recompile)...')
        _stream_subprocess(
            pkgtool_command('pkg_extract', '--passcode', '0' * 32, str(pkg_info.path), str(stage), exe=pkgtool),
            cwd=work, env=env, log_cb=log_cb, cancel_check=cancel_check,
        )
        _flatten_uroot(stage)

        if step_cb:
            step_cb(3, 6, 'Replacing old RB4DX/ assets and preparing GP4...')
        old_rb4dx = stage / 'RB4DX'
        if old_rb4dx.exists():
            shutil.rmtree(old_rb4dx)
        shutil.copytree(assets_dir, old_rb4dx)

        metadata_dir = stage / 'sce_sys'
        metadata_dir.mkdir(parents=True, exist_ok=True)
        if not (metadata_dir / 'param.sfo').is_file():
            _stream_subprocess(
                [packager_path, 'img_extract', '--passcode', '0' * 32,
                 str(pkg_info.path) + ':Sc0', str(metadata_dir)],
                cwd=packager_path.parent, env=env, log_cb=log_cb, cancel_check=cancel_check,
            )

        stage_mod.prune_disallowed_sce_sys(stage, archive_meta, package_mode='app')
        npbind_backup = None
        for extra in ('npbind.dat', 'about/right.sprx'):
            p = stage / 'sce_sys' / extra
            if p.is_file():
                if extra == 'npbind.dat':
                    npbind_backup = p.read_bytes()
                p.unlink()

        gp4 = work / 'RB4DX-repack.gp4'
        cid = pkg_info.content_id or profile()['content_id']
        _stream_subprocess(
            build_app_gp4_create_command(packager_path, gp4, cid),
            cwd=packager_path.parent, env=env, log_cb=log_cb, cancel_check=cancel_check,
        )
        for entry in sorted(stage.iterdir()):
            _stream_subprocess(
                build_gp4_file_add_command(packager_path, entry, entry.name, gp4),
                cwd=packager_path.parent, env=env, cancel_check=cancel_check,
            )
        playgo = fix_playgo.read_base_playgo(pkg_info.path)
        fix_playgo.patch_gp4(gp4, playgo, package_mode='app')

        if step_cb:
            step_cb(4, 6, 'Building updated RB4DX PKG (img_create)...')
        log('4/6 - Running orbis-pub-cmd img_create...')
        _stream_subprocess(
            [packager_path, 'img_create', '--no_progress_bar', '--tmp_path', str(pkg_tmp),
             '--oformat', 'pkg', str(gp4), str(out_dir)],
            cwd=packager_path.parent, env=env, log_cb=log_cb, cancel_check=cancel_check,
        )
        built = list(out_dir.glob('*.pkg'))
        if len(built) != 1:
            raise RuntimeError(f'Expected 1 output PKG, found {len(built)}.')
        pkg_file = built[0]
        _restore_npbind_if_applicable(
            pkgtool, pkg_file, npbind_backup, cid, work,
            env=env, log_cb=log_cb, cancel_check=cancel_check,
        )

        if step_cb:
            step_cb(5, 6, 'Verifying updated RB4DX PKG integrity...')
        log(f'5/6 - Verifying {pkg_file.name}...')
        _stream_subprocess(
            [packager_path, 'img_verify', '--passcode', '0' * 32,
             '--format_check', 'off', '--integrity_check', 'on', str(pkg_file)],
            cwd=packager_path.parent, env=env, log_cb=log_cb, cancel_check=cancel_check,
        )

        if step_cb:
            step_cb(6, 6, 'Publishing verified RB4DX PKG...')
        digest = sha256(pkg_file)
        if replace_in_place:
            replaced = atomic_replace_pkg_after_verify(pkg_file, pkg_info.path, pkg_info)
            dest = replaced.parent
            (dest / 'SHA256SUMS.txt').write_text(f'{digest}  {replaced.name}\n', encoding='utf-8')
            log(f'6/6 - Verified and atomically replaced {replaced}')
        else:
            dest = ROOT / 'dist' / f'rb4dx-nightly-{identity}'
            dest.mkdir(parents=True, exist_ok=True)
            final_pkg = dest / pkg_file.name
            shutil.move(str(pkg_file), str(final_pkg))
            (dest / 'SHA256SUMS.txt').write_text(f'{digest}  {final_pkg.name}\n', encoding='utf-8')
            write_json(dest / 'repack-report.json', {
                'id': identity,
                'mode': 'rb4dx_asset_repack',
                'source_pkg': pkg_info.path.name,
                'output_pkg': final_pkg.name,
                'sha256': digest,
                'asset_count': selection['asset_count'],
                'manifest_sha256': selection['manifest_sha256'],
                'eboot_sha256': sha256(stage / 'eboot.bin') if (stage / 'eboot.bin').is_file() else '',
            })
            log(f'6/6 - Published updated RB4DX PKG to {dest}')
        return dest
    finally:
        shutil.rmtree(work, ignore_errors=True)


def run_rb4dx_updater_task(*, pkg_info, deluxe_path, packager_path,
                           keep_staging_cache=False,
                           replace_in_place=False, standalone_app=True,
                           allow_sfo_mismatch=False, keep_redundant_files=False,
                           log_cb=None, step_cb=None, cancel_check=None):
    """Tab 1 single-PKG RB4DX Updater entry point (handles both Stock Merged and RB4DX Patched PKGs)."""
    if pkg_info is None or pkg_info.error:
        raise RuntimeError('Select a valid merged RB4 v02.21 PKG first.')
    if not deluxe_path or not Path(deluxe_path).exists():
        raise RuntimeError('Select or download a RB4DX Nightly ZIP / folder first.')

    if pkg_info.rb4dx_kind == 'rb4dx_patched':
        return run_patched_pkg_asset_repack(
            pkg_info=pkg_info,
            deluxe_path=deluxe_path,
            packager_path=packager_path,
            keep_staging_cache=keep_staging_cache,
            replace_in_place=replace_in_place,
            log_cb=log_cb,
            step_cb=step_cb,
            cancel_check=cancel_check,
        )

    if replace_in_place:
        raise RuntimeError('Refusing in-place replace on a stock unpatched PKG to protect your clean stock backup.')

    return run_builder_task(
        mode='rb4dx_standalone' if standalone_app else 'rb4dx_patch',
        pkgs=[pkg_info],
        deluxe_path=deluxe_path,
        packager_path=packager_path,
        fast_nightly_repack=keep_staging_cache,
        standalone_app=standalone_app,
        allow_sfo_mismatch=allow_sfo_mismatch,
        keep_redundant_files=keep_redundant_files,
        log_cb=log_cb,
        step_cb=step_cb,
        cancel_check=cancel_check,
    )
