from datetime import datetime, timezone
from pathlib import Path
import json
import os
import shutil
import sys
import uuid
from .common import (
    BUNDLE_ROOT, CACHE_DIR, CLANG_EXE, LLD_EXE, LLVM_DIR, LOCK, OO_SDK_WIN_BIN_DIR, PKGTOOL_DIR, PKGTOOL_EXE, PROFILE, ROOT,
    active_llvm_dir, environment, pkgtool_command, profile, read_json, run, sha256, write_json,
)
from .inputs import _env_flag, _parse_sha256_override, stage_assets

NAME = 'UP8802-CUSA02084_00-ROCKBAND4PS40000-A0221-V0100.pkg'

ENCRYPTED_PKG_MARKERS = (
    'fake key valid: false',
    'zero passcode valid: false',
    'invalid pfs superblock',
)


def format_pkgtool_error(error_text, pkg_label=None):
    """Translate raw LibOrbisPkg encrypted-PKG / delta-patch failures into a plain-English error."""
    text = str(error_text or '')
    lower = text.lower()
    if any(marker in lower for marker in ENCRYPTED_PKG_MARKERS):
        target = f' ({pkg_label})' if pkg_label else ''
        return (
            f'Encrypted retail PSN PKG or delta patch (-DP) detected{target}.\n'
            'Encrypted retail PSN PKGs and delta patches (-DP) are not supported because they cannot be '
            'decrypted with the fake-PKG zero passcode. A decrypted FPKG (Fake PKG) is required.\n'
            f'LibOrbisPkg detail: {text.strip()[-600:]}'
        )
    return None


def run_pkgtool(*args, cwd=ROOT, exe=None, pkg_label=None):
    """Run native Windows PkgTool.Local.exe directly (no WSL) with friendly encrypted-PKG error translation."""
    binary = Path(exe) if exe is not None else PKGTOOL_EXE
    if not binary.is_file():
        raise RuntimeError(
            f'Native PkgTool.Local.exe not found at {binary}. Run setup first.'
        )
    try:
        return run(pkgtool_command(*args, exe=binary), cwd=cwd, capture=True)
    except RuntimeError as exc:
        friendly = format_pkgtool_error(exc, pkg_label=pkg_label)
        if friendly:
            raise RuntimeError(friendly) from exc
        raise


def source_inventory():
    paths = [path for folder in ('rb4builder', 'core', 'patches', 'profiles')
             if (BUNDLE_ROOT / folder).is_dir()
             for path in (BUNDLE_ROOT / folder).rglob('*')
             if path.is_file() and '__pycache__' not in path.parts]
    paths += [BUNDLE_ROOT / name for name in ('builder.py', 'build.ps1', 'install.ps1',
                                              'requirements.txt', 'global.json', 'dependencies.lock.json')
              if (BUNDLE_ROOT / name).is_file()]
    return {path.relative_to(BUNDLE_ROOT).as_posix(): sha256(path) for path in paths}


def assemble_workspace(work):
    shutil.copytree(BUNDLE_ROOT / 'core', work)
    for folder in ('stock', 'staging/stock-update', 'dist', 'native/generated',
                   'static/generated', 'static/build1', 'static/build2'):
        (work / folder).mkdir(parents=True, exist_ok=True)
    for source, destination in (
        ('plugin/source', 'upstream/source'),
        ('plugin/include', 'upstream/include'),
        ('openorbis/include', 'tools/OpenOrbis/include'),
        ('oo-sdk/include', 'tools/oo-sdk/include'),
        ('tools/pkgtool-win-x64', 'bin/pkgtool'),
    ):
        shutil.copytree(CACHE_DIR / source, work / destination)
    if OO_SDK_WIN_BIN_DIR.is_dir():
        shutil.copytree(OO_SDK_WIN_BIN_DIR, work / 'tools/oo-sdk/bin/windows')
    shutil.copyfile(PROFILE, work / 'profile.json')


def check_stock_eboot_sha256(actual_sha256, expected_sha256, allow_eboot_sha256=None):
    override = (
        _parse_sha256_override(allow_eboot_sha256, '--allow-eboot-sha256')
        if allow_eboot_sha256 is not None
        else _parse_sha256_override(os.environ.get('RB4DX_ALLOW_EBOOT_SHA256'), 'RB4DX_ALLOW_EBOOT_SHA256')
    )
    if actual_sha256 == expected_sha256:
        return None
    if override and actual_sha256 != override:
        raise RuntimeError(
            f'Stock executable SHA256 does not match explicit --allow-eboot-sha256 override '
            f'(actual: {actual_sha256}; override: {override}).'
        )
    via = ' via override' if override else ' (proceeding with ELF patch-anchor validation)'
    warning = (
        f'WARNING: non-reference stock eboot.bin{via} '
        f'(actual SHA256: {actual_sha256}; profile reference: {expected_sha256}).'
    )
    print(warning, flush=True)
    return {
        'warning': warning,
        'actual_sha256': actual_sha256,
        'profile_expected_sha256': expected_sha256,
        'reference_sha256_match': False,
    }


def check_output_eboot_sha256(actual_sha256, expected_sha256, allow_unverified_output_eboot=False):
    allow_diff = bool(allow_unverified_output_eboot) or _env_flag('RB4DX_ALLOW_UNVERIFIED_OUTPUT_EBOOT')
    if actual_sha256 == expected_sha256:
        return None
    via = ' via --allow-unverified-output-eboot' if allow_diff else ' (two-build reproducibility and static binary audit passed)'
    warning = (
        f'WARNING: compiled executable SHA256 differs from reference{via} '
        f'(actual SHA256: {actual_sha256}; profile reference: {expected_sha256}).'
    )
    print(warning, flush=True)
    return {
        'warning': warning,
        'actual_sha256': actual_sha256,
        'profile_expected_sha256': expected_sha256,
        'reference_sha256_match': False,
    }


def reuse_compiled_work(source_work, dest_work, evidence, *, expected_stock_sha, expected_output_sha,
                        allow_eboot_sha256=None, allow_unverified_output_eboot=False):
    source_work = Path(source_work).resolve()
    dest_work = Path(dest_work).resolve()
    if not source_work.is_dir():
        raise RuntimeError(f'Reused work directory does not exist: {source_work}')
    required_files = (
        'build-state.json', 'stock/eboot.bin', 'stock/assets-manifest.json', 'deluxe-selection.json',
        'static/build1/eboot.bin', 'static/build-report.json', 'static/binary-audit.json',
    )
    for rel in required_files:
        if not (source_work / rel).is_file():
            raise RuntimeError(f'Reused work directory is missing required artifact: {rel}')
    prev_state = read_json(source_work / 'build-state.json')
    prev_update_sha = prev_state.get('inputs', {}).get('update_pkg', {}).get('sha256')
    current_update_sha = evidence.get('update_pkg', {}).get('sha256')
    if prev_update_sha != current_update_sha:
        raise RuntimeError(
            f'Reused work directory update_pkg SHA256 ({prev_update_sha}) does not match current update_pkg ({current_update_sha}).'
        )
    compiled = read_json(source_work / 'static/build-report.json')
    if not compiled.get('two_builds_identical'):
        raise RuntimeError('Reused work directory did not confirm two identical executable builds.')
    actual_stock_sha = sha256(source_work / 'stock/eboot.bin')
    if actual_stock_sha != compiled.get('input_sha256'):
        raise RuntimeError('Reused stock/eboot.bin hash does not match static/build-report.json.')
    eboot_override = check_stock_eboot_sha256(actual_stock_sha, expected_stock_sha, allow_eboot_sha256=allow_eboot_sha256)
    actual_output_sha = sha256(source_work / 'static/build1/eboot.bin')
    if actual_output_sha != compiled.get('output_sha256'):
        raise RuntimeError('Reused static/build1/eboot.bin hash does not match static/build-report.json.')
    output_override = check_output_eboot_sha256(
        actual_output_sha, expected_output_sha, allow_unverified_output_eboot=allow_unverified_output_eboot
    )
    selection = read_json(source_work / 'deluxe-selection.json')
    current_deluxe = evidence.get('deluxe', {})
    for field in ('prefix', 'asset_count', 'asset_bytes', 'bundled_plugin_sha256'):
        if field in current_deluxe and selection.get(field) != current_deluxe.get(field):
            raise RuntimeError(f'Reused Deluxe assets mismatch on {field}; run without --reuse-work to restage.')
    manifest = read_json(source_work / 'stock/assets-manifest.json')
    src_assets = source_work / 'assets'
    if not src_assets.is_dir():
        raise RuntimeError('Reused work directory is missing assets/ folder.')
    for relative, meta in manifest.items():
        asset_file = src_assets / Path(relative)
        if not asset_file.is_file() or asset_file.stat().st_size != meta['size'] or sha256(asset_file) != meta['sha256']:
            raise RuntimeError(f'Reused Deluxe asset failed verification: {relative}')
    shutil.copytree(src_assets, dest_work / 'assets')
    for rel in ('stock/assets-manifest.json', 'deluxe-selection.json', 'stock/eboot.bin',
                'static/build1/eboot.bin', 'static/build-report.json', 'static/binary-audit.json'):
        target = dest_work / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source_work / rel, target)
    return {
        'manifest': manifest,
        'selection': selection,
        'compiled': compiled,
        'eboot_override': eboot_override,
        'output_override': output_override,
        'source_work': str(source_work),
    }


def make_build_report(identity, evidence, selection, tool_versions, source_hashes, compiled, verification,
                      prof=None, lock_sha256=None):
    prof = prof if prof is not None else profile()
    package_mode = evidence.get('package_mode', verification.get('package_mode', 'patch'))
    bundled_prx = (
        (selection.get('bundled_plugin_sha256') if isinstance(selection, dict) else None)
        or (evidence.get('deluxe', {}).get('bundled_plugin_sha256') if isinstance(evidence, dict) else None)
        or []
    )
    plugin_prx_sha = bundled_prx[0] if isinstance(bundled_prx, list) and bundled_prx else prof.get('plugin_prx_sha256', '')
    report = {'builder_version': '0.6.0', 'id': identity, 'package_mode': package_mode, 'inputs': evidence,
              'deluxe': selection, 'compiled_plugin_commit': prof['plugin_commit'],
              'supports_data_override': True,
              'rb4dx_plugin_prx_sha256': plugin_prx_sha,
              'dependency_lock_sha256': lock_sha256 if lock_sha256 is not None else sha256(LOCK),
              'tools': tool_versions,
              'source_file_sha256': source_hashes, 'executable': compiled,
              'package': {key: value for key, value in verification.items() if key != 'path'},
              'console_test': 'not installed or tested for this generated package',
              'reference_hardware_validation': prof['hardware_validation'],
              'previous_hardware_validation': prof.get('previous_hardware_validation')}
    warnings = []
    if package_mode == 'app':
        standalone_warning = (
            'WARNING (local-dev): built in standalone full-app mode (pkg_ps4_app) rather than an update patch (pkg_ps4_patch); '
            'installing replaces the full game package.'
        )
        warnings.append(standalone_warning)
    if evidence.get('edition_warning'):
        warnings.append(evidence['edition_warning'])
    for key in ('base_pkg', 'update_pkg'):
        info = evidence.get(key, {})
        if info.get('local_dev_override') or info.get('reference_sha256_match') is False:
            expected_sha = info.get('profile_expected_sha256', prof.get(key + '_sha256', ''))
            warning = info.get('warning') or (
                f"WARNING: non-reference {key} "
                f"(actual SHA256: {info['sha256']}; profile reference: {expected_sha})."
            )
            warnings.append(warning)
            report[key + '_override'] = {
                'warning': warning,
                'actual_sha256': info['sha256'],
                'profile_expected_sha256': expected_sha,
            }
    deluxe_info = evidence.get('deluxe', {})
    if deluxe_info.get('local_dev_override') or deluxe_info.get('reference_plugin_match') is False:
        hashes = deluxe_info.get('bundled_plugin_sha256') or []
        actual_prx = hashes[0] if len(hashes) == 1 else hashes
        expected_prx = deluxe_info.get('profile_expected_plugin_prx_sha256', prof['plugin_prx_sha256'])
        warning = deluxe_info.get('warning') or (
            f'WARNING: non-reference RB4DX-Plugin.prx '
            f'(actual SHA256: {actual_prx}; profile reference: {expected_prx}).'
        )
        warnings.append(warning)
        report['plugin_prx_override'] = {
            'warning': warning,
            'actual_sha256': actual_prx,
            'profile_expected_sha256': expected_prx,
        }
    sfo_warnings = []
    for key in ('base_pkg', 'update_pkg'):
        info = evidence.get(key, {})
        if info.get('sfo_mismatch_override'):
            sfo_warning = info.get('sfo_warning') or f'WARNING (local-dev): PARAM_SFO mismatch accepted for {key}.'
            warnings.append(sfo_warning)
            sfo_warnings.append({'input': key, 'warning': sfo_warning, 'sfo': info.get('sfo')})
    if sfo_warnings:
        report['sfo_mismatch_override'] = (
            sfo_warnings[0] if len(sfo_warnings) == 1 else {'entries': sfo_warnings, 'warning': '; '.join(x['warning'] for x in sfo_warnings)}
        )
    risk = evidence.get('redundant_file_risk')
    if isinstance(risk, dict) and risk.get('detected'):
        warnings.append(risk['warning'])
        report['redundant_file_risk'] = risk
    for override_key in ('eboot_override', 'output_eboot_override'):
        override_info = evidence.get(override_key)
        if override_info:
            warnings.append(override_info['warning'])
            report[override_key] = override_info
    if evidence.get('keep_redundant_files'):
        keep_warning = 'WARNING (local-dev): --delete_redundant_file disabled via --keep-redundant-files.'
        warnings.append(keep_warning)
        report['keep_redundant_files'] = True
    if evidence.get('reused_work'):
        report['reused_work'] = evidence['reused_work']
    if warnings:
        report['warnings'] = warnings
    return report


def build(values, evidence, compile_only=False, *,
          allow_plugin_prx_sha256=None, allow_eboot_sha256=None,
          allow_unverified_output_eboot=False, keep_redundant_files=False,
          standalone_app=False, reuse_work=None):
    standalone = bool(standalone_app) or _env_flag('RB4DX_STANDALONE_APP') or evidence.get('package_mode') == 'app'
    package_mode = 'app' if standalone else 'patch'
    evidence['package_mode'] = package_mode
    identity = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex[:8]
    work = ROOT / '.work' / identity
    state = {'id': identity, 'status': 'started', 'package_mode': package_mode,
             'scope': 'local build; no console operations',
             'inputs': evidence, 'plugin_commit': profile()['plugin_commit']}
    print('Work folder: ' + str(work), flush=True)
    source_hashes = source_inventory()
    assemble_workspace(work)
    write_json(work / 'source-snapshot.json', source_hashes)
    env = environment()
    resolved_eboot_override = (
        _parse_sha256_override(allow_eboot_sha256, '--allow-eboot-sha256')
        if allow_eboot_sha256 is not None
        else _parse_sha256_override(os.environ.get('RB4DX_ALLOW_EBOOT_SHA256'), 'RB4DX_ALLOW_EBOOT_SHA256')
    )
    resolved_keep_redundant = bool(keep_redundant_files) or _env_flag('RB4DX_KEEP_REDUNDANT_FILES')
    if resolved_eboot_override:
        env['RB4DX_ALLOW_EBOOT_SHA256'] = resolved_eboot_override
    if resolved_keep_redundant:
        env['RB4DX_KEEP_REDUNDANT_FILES'] = '1'
        evidence['keep_redundant_files'] = True

    def step(label, action):
        print('\n' + label, flush=True)
        state['current_step'] = label
        write_json(work / 'build-state.json', state)
        return action()

    def core(script):
        try:
            script_cmd = (
                [sys.executable, '--run-script', str(work / script)]
                if getattr(sys, 'frozen', False) else
                [sys.executable, work / script]
            )
            return run(script_cmd, cwd=work, env=env,
                       log=work / 'logs' / (Path(script).stem + '.log'))
        except RuntimeError as exc:
            friendly = format_pkgtool_error(exc, pkg_label=values['update_pkg'].name)
            if friendly:
                raise RuntimeError(friendly) from exc
            raise

    def pkg(*args):
        return run_pkgtool(*args, cwd=work, pkg_label=values['update_pkg'].name)

    try:
        resolved_llvm = active_llvm_dir(CACHE_DIR)
        config = {name: (str(path) if path is not None else None) for name, path in values.items()}
        config['package_mode'] = package_mode
        config['pkgtool'] = str(PKGTOOL_EXE)
        config['llvm_dir'] = str(resolved_llvm)
        config['clang'] = str(resolved_llvm / 'bin/clang.exe')
        config['lld'] = str(resolved_llvm / 'bin/ld.lld.exe')
        if OO_SDK_WIN_BIN_DIR.is_dir():
            config['oo_sdk_win_bin'] = str(OO_SDK_WIN_BIN_DIR)
        if evidence.get('title_id'):
            config['title_id'] = evidence['title_id']
        if evidence.get('content_id'):
            config['content_id'] = evidence['content_id']
        if resolved_eboot_override:
            config['allow_eboot_sha256'] = resolved_eboot_override
        if resolved_keep_redundant:
            config['keep_redundant_files'] = True
        write_json(work / 'config.json', config)
        if reuse_work:
            reused = step(
                '1-3/8 - Reusing verified compiled executable and staged Deluxe assets...',
                lambda: reuse_compiled_work(
                    reuse_work, work, evidence,
                    expected_stock_sha=profile()['eboot_sha256'],
                    expected_output_sha=profile()['reference_eboot_sha256'],
                    allow_eboot_sha256=resolved_eboot_override or None,
                    allow_unverified_output_eboot=allow_unverified_output_eboot,
                ),
            )
            selection = reused['selection']
            compiled = reused['compiled']
            evidence['reused_work'] = reused['source_work']
            state['reused_work'] = reused['source_work']
            if reused['eboot_override']:
                evidence['eboot_override'] = reused['eboot_override']
                state['eboot_override'] = reused['eboot_override']
            if reused['output_override']:
                evidence['output_eboot_override'] = reused['output_override']
                state['output_eboot_override'] = reused['output_override']
            state['eboot_sha256'] = compiled['output_sha256']
            state['two_builds_identical'] = compiled['two_builds_identical']
        else:
            manifest, selection = step('1/8 - Staging selected Deluxe assets...',
                                       lambda: stage_assets(values['deluxe'], work / 'assets',
                                                            allow_plugin_prx_sha256=allow_plugin_prx_sha256))
            write_json(work / 'stock/assets-manifest.json', manifest)
            write_json(work / 'deluxe-selection.json', selection)
            if not selection['reference_assets_match']:
                print('WARNING: Selected Deluxe assets differ from the tested reference manifest and will be recorded as untested compatibility.', flush=True)
            step('2/8 - Extracting and verifying the stock executable...',
                 lambda: pkg('pkg_extractfile', config['update_pkg'], 'eboot.bin', 'stock/eboot.bin'))
            eboot_override = check_stock_eboot_sha256(
                sha256(work / 'stock/eboot.bin'), profile()['eboot_sha256'],
                allow_eboot_sha256=resolved_eboot_override or None,
            )
            if eboot_override:
                evidence['eboot_override'] = eboot_override
                state['eboot_override'] = eboot_override
            core('inspect_eboot.py')
            if len(read_json(work / 'stock/inspection.json')['hooks']) != 19:
                raise RuntimeError('Hook set does not match the validated profile.')
            core('imports.py')
            step('3/8 - Verifying filesystem logic and compiling two executables...',
                 lambda: [core(script) for script in ('native/prepare_adapter.py', 'static/verify_fs.py',
                                                     'static/build.py', 'static/audit_binary.py')])
            compiled = read_json(work / 'static/build-report.json')
            state['eboot_sha256'] = compiled['output_sha256']
            state['two_builds_identical'] = compiled['two_builds_identical']
            output_override = check_output_eboot_sha256(
                compiled['output_sha256'], profile()['reference_eboot_sha256'],
                allow_unverified_output_eboot=allow_unverified_output_eboot,
            )
            if output_override:
                evidence['output_eboot_override'] = output_override
                state['output_eboot_override'] = output_override
        if compile_only:
            state['status'] = 'compiled and statically audited; package not built'
            write_json(work / 'build-state.json', state)
            print('Compilation and static audit complete; no PKG was built.', flush=True)
            return work
        stage = work / 'staging/stock-update'
        step('4/8 - Extracting original game files and preserving metadata...',
             lambda: core('static/recover_original.py'))
        metadata = stage / 'sce_sys'
        metadata.mkdir(exist_ok=True)
        run([values['packager'], 'img_extract', '--passcode', '0'*32,
             str(values['update_pkg']) + ':Sc0', metadata], cwd=values['packager'].parent,
            log=work / 'logs/extract-metadata.log')
        if package_mode == 'app':
            pkg('pkg_extractfile', config['update_pkg'], 'sce_sys/keystone', 'stock/keystone')
            keystone_bytes = (work / 'stock/keystone').read_bytes()
            if len(keystone_bytes) != 96 or not keystone_bytes.startswith(b'keystone'):
                raise RuntimeError('Extracted sce_sys/keystone is invalid or truncated.')
            shutil.copyfile(work / 'stock/keystone', metadata / 'keystone')
            write_json(work / 'stock/keystone.json', {
                'size': len(keystone_bytes),
                'sha256': sha256(work / 'stock/keystone'),
            })
        required_meta = ['param.sfo', 'nptitle.dat', 'npbind.dat', 'trophy/trophy00.trp']
        if package_mode == 'app':
            required_meta.append('keystone')
        for required in required_meta:
            if not (metadata / required).is_file():
                raise RuntimeError('Missing original game metadata file: ' + required)
        # Keep SDK-generated metadata outside the game staging tree. Do not feed it back as input.
        generated = work / 'stock/generated-metadata'
        generated.mkdir(exist_ok=True)
        generated_names = ['playgo-chunk.dat', 'playgo-chunk.sha', 'playgo-manifest.xml', 'psreserved.dat',
                           'license.dat', 'license.info']
        if package_mode == 'app':
            generated_names.append('changeinfo/changeinfo.xml')
        for name in generated_names:
            src_meta = metadata / name
            if src_meta.exists():
                dst_meta = generated / name
                dst_meta.parent.mkdir(parents=True, exist_ok=True)
                src_meta.replace(dst_meta)
        if package_mode == 'app':
            changeinfo_dir = metadata / 'changeinfo'
            if changeinfo_dir.is_dir() and not any(changeinfo_dir.iterdir()):
                changeinfo_dir.rmdir()
        for name in ('PUBTOOLVER', 'PUBTOOLINFO'):
            pkg('sfo_deleteentry', 'staging/stock-update/sce_sys/param.sfo', name)
        shutil.copyfile(work / 'stock/eboot.bin', stage / 'eboot.bin')
        step_5_label = (
            '5/8 - Staging standalone full-app GP4 project (pkg_ps4_app)...'
            if package_mode == 'app' else
            '5/8 - Staging update GP4 project against base 01.00 (pkg_ps4_patch)...'
        )
        step(step_5_label,
             lambda: [core(script) for script in ('static/stage_package.py', 'static/fix_playgo.py')])
        step('6/8 - Building full PKG; this stage may take several minutes...',
             lambda: core('static/package.py'))
        step('7/8 - Restoring original NP/trophy binding and verifying package...',
             lambda: [core(script) for script in ('static/restore_npbind.py', 'static/verify_package.py')])
        verification = read_json(work / 'static/package-verification.json')
        output_name = verification.get('output_name', NAME)
        tool_versions = read_json(CACHE_DIR / 'setup.json')
        if source_inventory() != source_hashes:
            raise RuntimeError('Builder source files changed during execution. The package stays in .work and is not published to dist.')
        report = make_build_report(identity, evidence, selection, tool_versions, source_hashes, compiled, verification)
        destination = ROOT / 'dist' / identity
        destination.mkdir(parents=True, exist_ok=False)
        step('8/8 - Saving verified PKG and build report...',
             lambda: shutil.move(str(work / 'dist' / output_name), str(destination / output_name)))
        write_json(destination / 'build-report.json', report)
        (destination / 'SHA256SUMS.txt').write_text(verification['sha256'] + '  ' + output_name + '\n', encoding='utf-8')
        install_note = (
            'Standalone full-app PKG (pkg_ps4_app) generated and verified locally; not installed by this program.\n'
            '1. Close RB4 and disable RB4DX PRX autoload entries.\n'
            '2. Back up your save data and /data/RB4DX.\n'
            '3. Install this standalone PKG for CUSA02084 (preserves original keystone for save compatibility; DLC stays installed).\n'
            '4. Check the Deluxe logo and options, and play a full song through the results screen.\n'
            'The integrated code is the commit pinned in build-report.json; the assets are those selected.\n'
            if package_mode == 'app' else
            'PKG generated and verified locally; not installed by this program.\n'
            '1. Close RB4 and disable RB4DX PRX autoload entries.\n'
            '2. Back up your save data and /data/RB4DX, and keep your working update.\n'
            '3. Install this PKG as an update for CUSA02084, keeping the base game and DLC.\n'
            '4. Check the Deluxe logo and options, and play a full song through the results screen.\n'
            'The integrated code is the commit pinned in build-report.json; the assets are those selected.\n'
        )
        (destination / 'INSTALL.txt').write_text(install_note, encoding='utf-8')
        state.update(status='verified package generated', output=str(destination), output_name=output_name)
        write_json(work / 'build-state.json', state)
        write_json(ROOT / '.work/latest.json', {'work': str(work), 'output': str(destination)})
        print('\nDone. PKG and report: ' + str(destination), flush=True)
        return destination
    except Exception as error:
        state.update(status='failed', error=str(error))
        write_json(work / 'build-state.json', state)
        raise


def resume_packaging(work_dir):
    """Resume Steps 6-8 (package, restore npbind, verify, publish to dist/) on an already-staged work folder."""
    work = Path(work_dir).resolve()
    if not work.is_dir():
        raise RuntimeError(f'Work folder does not exist: {work}')
    state = read_json(work / 'build-state.json')
    identity = state['id']
    evidence = state['inputs']
    package_mode = state.get('package_mode', evidence.get('package_mode', 'patch'))
    selection = read_json(work / 'deluxe-selection.json')
    compiled = read_json(work / 'static/build-report.json')
    source_hashes = read_json(work / 'source-snapshot.json')
    env = environment()

    def step(label, action):
        print('\n' + label, flush=True)
        state['current_step'] = label
        write_json(work / 'build-state.json', state)
        return action()

    def core(script):
        script_cmd = (
            [sys.executable, '--run-script', str(work / script)]
            if getattr(sys, 'frozen', False) else
            [sys.executable, work / script]
        )
        return run(script_cmd, cwd=work, env=env,
                   log=work / 'logs' / (Path(script).stem + '.log'))

    try:
        step('6/8 - Building full PKG; this stage may take several minutes...',
             lambda: core('static/package.py'))
        step('7/8 - Restoring original NP/trophy binding and verifying package...',
             lambda: [core(script) for script in ('static/restore_npbind.py', 'static/verify_package.py')])
        verification = read_json(work / 'static/package-verification.json')
        output_name = verification.get('output_name', NAME)
        tool_versions = read_json(CACHE_DIR / 'setup.json')
        report = make_build_report(identity, evidence, selection, tool_versions, source_hashes, compiled, verification)
        destination = ROOT / 'dist' / identity
        if destination.exists():
            destination = ROOT / 'dist' / (identity + '-' + uuid.uuid4().hex[:6])
        destination.mkdir(parents=True, exist_ok=False)
        step('8/8 - Saving verified PKG and build report...',
             lambda: shutil.move(str(work / 'dist' / output_name), str(destination / output_name)))
        write_json(destination / 'build-report.json', report)
        (destination / 'SHA256SUMS.txt').write_text(verification['sha256'] + '  ' + output_name + '\n', encoding='utf-8')
        install_note = (
            'Standalone full-app PKG (pkg_ps4_app) generated and verified locally; not installed by this program.\n'
            '1. Close RB4 and disable RB4DX PRX autoload entries.\n'
            '2. Back up your save data and /data/RB4DX.\n'
            '3. Install this standalone PKG for CUSA02084 (preserves original keystone for save compatibility; DLC stays installed).\n'
            '4. Check the Deluxe logo and options, and play a full song through the results screen.\n'
            'The integrated code is the commit pinned in build-report.json; the assets are those selected.\n'
            if package_mode == 'app' else
            'PKG generated and verified locally; not installed by this program.\n'
            '1. Close RB4 and disable RB4DX PRX autoload entries.\n'
            '2. Back up your save data and /data/RB4DX, and keep your working update.\n'
            '3. Install this PKG as an update for CUSA02084, keeping the base game and DLC.\n'
            '4. Check the Deluxe logo and options, and play a full song through the results screen.\n'
            'The integrated code is the commit pinned in build-report.json; the assets are those selected.\n'
        )
        (destination / 'INSTALL.txt').write_text(install_note, encoding='utf-8')
        state.update(status='verified package generated', output=str(destination), output_name=output_name)
        state.pop('error', None)
        write_json(work / 'build-state.json', state)
        write_json(ROOT / '.work/latest.json', {'work': str(work), 'output': str(destination)})
        print('\nDone. PKG and report: ' + str(destination), flush=True)
        return destination
    except Exception as error:
        state.update(status='failed', error=str(error))
        write_json(work / 'build-state.json', state)
        raise
