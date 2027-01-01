import importlib.util
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rb4builder import common, pipeline, setup as setup_mod
from rb4builder.gui import dlc as dlc_mod
from rb4builder.gui import universal as universal_mod


def _load_module(name, rel_path):
    spec = importlib.util.spec_from_file_location(name, common.ROOT / rel_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class NativeWindowsPkgToolTests(unittest.TestCase):
    def test_global_json_allows_dotnet_8_plus_rollforward(self):
        data = json.loads((common.ROOT / 'global.json').read_text(encoding='utf-8'))
        self.assertEqual(data['sdk']['version'], '8.0.100')
        self.assertEqual(data['sdk']['rollForward'], 'latestMajor')

    def test_detect_windows_dotnet_sdk_accepts_8_plus_and_errors_with_winget_hint(self):
        for ver in ('8.0.100', '8.0.404', '9.0.101', '10.0.100', '11.0.100'):
            fake_proc = subprocess.CompletedProcess(['dotnet', '--version'], 0, stdout=(ver + '\r\n').encode('utf-8'))
            with patch('rb4builder.setup.subprocess.run', return_value=fake_proc):
                self.assertEqual(setup_mod.detect_windows_dotnet_sdk(), ver)

        # Older SDK (< 8) -> clear winget install hint
        old_proc = subprocess.CompletedProcess(['dotnet', '--version'], 0, stdout=b'7.0.410\r\n')
        with patch('rb4builder.setup.subprocess.run', return_value=old_proc):
            with self.assertRaisesRegex(RuntimeError, r'winget install Microsoft\.DotNet\.SDK\.8'):
                setup_mod.detect_windows_dotnet_sdk()

        # Non-zero exit -> clear winget install hint
        err_proc = subprocess.CompletedProcess(['dotnet', '--version'], 1, stdout=b'No SDKs were found')
        with patch('rb4builder.setup.subprocess.run', return_value=err_proc):
            with self.assertRaisesRegex(RuntimeError, r'winget install Microsoft\.DotNet\.SDK\.8'):
                setup_mod.detect_windows_dotnet_sdk()

        # Missing dotnet binary -> clear winget install hint
        with patch('rb4builder.setup.subprocess.run', side_effect=FileNotFoundError('dotnet')):
            with self.assertRaisesRegex(RuntimeError, r'winget install Microsoft\.DotNet\.SDK\.8'):
                setup_mod.detect_windows_dotnet_sdk()

    def test_build_pkgtool_native_publishes_win_x64_and_verifies_without_wsl(self):
        help_output = (
            'Usage: PkgTool.Local <verb> [options ...]\n'
            'Verbs:\n'
            '  pkg_extractfile\n'
            '  pkg_recovergame\n'
            '  pkg_restorenpbind\n'
            '  pkg_verifyfiles\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            lib_dir = tmp_path / 'liborbispkg'
            out_dir = tmp_path / 'tools/pkgtool-win-x64'
            lib_dir.mkdir(parents=True)
            recorded = []

            def fake_run(args, **kwargs):
                recorded.append((list(args), kwargs))
                if args[0] == 'dotnet':
                    out_dir.mkdir(parents=True, exist_ok=True)
                    (out_dir / 'PkgTool.Local.exe').write_bytes(b'MZ-stub')
                    return subprocess.CompletedProcess(args, 0)
                return help_output

            self.assertFalse(hasattr(setup_mod, 'wsl'))
            with patch('rb4builder.setup.run', side_effect=fake_run):
                exe = setup_mod.build_pkgtool_native(
                    library=lib_dir,
                    output=out_dir,
                    log=tmp_path / 'setup-dotnet.log',
                    dotnet_version='8.0.404',
                )

            self.assertEqual(exe, out_dir / 'PkgTool.Local.exe')
            self.assertEqual(len(recorded), 2)
            publish_cmd, publish_kw = recorded[0]
            self.assertEqual(publish_cmd[0], 'dotnet')
            self.assertEqual(publish_cmd[1], 'publish')
            self.assertIn('-c', publish_cmd)
            self.assertIn('Release', publish_cmd)
            self.assertIn('-r', publish_cmd)
            self.assertIn('win-x64', publish_cmd)
            self.assertIn('--self-contained', publish_cmd)
            self.assertIn('true', publish_cmd)
            self.assertIn('/p:PublishSingleFile=true', publish_cmd)
            self.assertEqual(publish_kw['cwd'], lib_dir)

            verify_cmd, verify_kw = recorded[1]
            self.assertEqual(verify_cmd, [str(out_dir / 'PkgTool.Local.exe'), '--help'])
            self.assertTrue(verify_kw.get('capture'))

    def test_build_pkgtool_native_falls_back_when_single_file_fails(self):
        help_output = (
            'Usage: PkgTool.Local <verb>\n'
            '  pkg_extractfile\n  pkg_recovergame\n  pkg_restorenpbind\n  pkg_verifyfiles\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            lib_dir = tmp_path / 'liborbispkg'
            out_dir = tmp_path / 'pkgtool-win-x64'
            lib_dir.mkdir(parents=True)
            publish_calls = []

            def fake_run(args, **kwargs):
                if args[0] == 'dotnet':
                    publish_calls.append(list(args))
                    if '/p:PublishSingleFile=true' in args:
                        raise RuntimeError('PublishSingleFile conflict')
                    out_dir.mkdir(parents=True, exist_ok=True)
                    (out_dir / 'PkgTool.Local.exe').write_bytes(b'MZ-stub')
                    return subprocess.CompletedProcess(args, 0)
                return help_output

            with patch('rb4builder.setup.run', side_effect=fake_run):
                exe = setup_mod.build_pkgtool_native(
                    library=lib_dir,
                    output=out_dir,
                    log=tmp_path / 'setup-dotnet.log',
                    dotnet_version='11.0.100',
                )
            self.assertTrue(exe.is_file())
            self.assertGreaterEqual(len(publish_calls), 3)
            self.assertNotIn('/p:PublishSingleFile=true', publish_calls[-1])

    def test_pkgtool_command_and_run_pkgtool_use_native_windows_paths_without_wsl(self):
        win_pkg = Path(r'D:\My Games\Rock Band 4 [US]\UP8802 (v02.21).pkg')
        win_out = Path(r'D:\Projects\RB4DX-Builder\.work\run 1\stock\eboot.bin')
        cmd = common.pkgtool_command('pkg_extractfile', win_pkg, 'eboot.bin', win_out)
        self.assertEqual(cmd[0], str(common.ROOT / '.cache/tools/pkgtool-win-x64/PkgTool.Local.exe'))
        self.assertEqual(cmd[1:], ['pkg_extractfile', str(win_pkg), 'eboot.bin', str(win_out)])
        self.assertFalse(any(tok.lower().startswith('wsl') for tok in cmd))
        self.assertNotIn('dotnet', cmd)

        with tempfile.TemporaryDirectory() as tmp:
            fake_exe = Path(tmp) / 'PkgTool.Local.exe'
            fake_exe.write_bytes(b'MZ')
            with patch('rb4builder.pipeline.run', return_value='Extracted eboot.bin') as mock_run:
                out = pipeline.run_pkgtool(
                    'pkg_extractfile', str(win_pkg), 'eboot.bin', str(win_out),
                    cwd=Path(tmp), exe=fake_exe, pkg_label=win_pkg.name,
                )
            self.assertEqual(out, 'Extracted eboot.bin')
            mock_run.assert_called_once_with(
                [str(fake_exe), 'pkg_extractfile', str(win_pkg), 'eboot.bin', str(win_out)],
                cwd=Path(tmp),
                capture=True,
            )

    def test_run_pkgtool_translates_encrypted_retail_pkg_errors_without_wsl(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_exe = Path(tmp) / 'PkgTool.Local.exe'
            fake_exe.write_bytes(b'MZ')
            raw_err = RuntimeError(
                'PkgTool.Local.exe failed (exit code 1). '
                'fake key valid: False; zero passcode valid: False\n'
                'LibOrbisPkg.PFS.InvalidPfsException: Invalid PFS superblock'
            )
            with patch('rb4builder.pipeline.run', side_effect=raw_err):
                with self.assertRaises(RuntimeError) as ctx:
                    pipeline.run_pkgtool(
                        'pkg_extractfile', r'D:\retail-DP.pkg', 'eboot.bin', 'stock/eboot.bin',
                        cwd=Path(tmp), exe=fake_exe, pkg_label='retail-DP.pkg',
                    )
            msg = str(ctx.exception)
            self.assertIn('Encrypted retail PSN PKG or delta patch (-DP) detected (retail-DP.pkg)', msg)
            self.assertIn('decrypted FPKG', msg)

        with self.assertRaisesRegex(RuntimeError, r'Native PkgTool\.Local\.exe not found'):
            pipeline.run_pkgtool('pkg_listentries', 'foo.pkg', exe=Path(r'D:\nonexistent\PkgTool.Local.exe'))

    def test_core_scripts_and_gui_callers_invoke_native_pkgtool_not_wsl(self):
        # core/static/recover_original.py
        recover_mod = _load_module('test_recover_original_native', 'core/static/recover_original.py')
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            (work / 'staging/stock-update').mkdir(parents=True)
            fake_exe = work / 'PkgTool.Local.exe'
            fake_exe.write_bytes(b'MZ')
            win_pkg = r'D:\Games\Rock Band 4 [US]\update.pkg'
            (work / 'config.json').write_text(json.dumps({
                'pkgtool': str(fake_exe),
                'update_pkg': win_pkg,
            }), encoding='utf-8')
            recover_mod.ROOT = work
            with patch.object(recover_mod.subprocess, 'run') as mock_sub:
                recover_mod.main()
            called_cmd = mock_sub.call_args.args[0]
            self.assertEqual(called_cmd, [
                str(fake_exe), 'pkg_recovergame', win_pkg,
                'staging/stock-update', 'static/original-game-recovery.json',
            ])
            self.assertNotIn('wsl', called_cmd)

        # Verify source invariants: PkgTool callers are decoupled from WSL while compile.sh stays in WSL
        for rel in (
            'core/static/recover_original.py',
            'core/static/restore_npbind.py',
            'core/static/verify_package.py',
            'rb4builder/gui/universal.py',
            'rb4builder/gui/dlc.py',
        ):
            src = (common.ROOT / rel).read_text(encoding='utf-8')
            self.assertNotIn('PkgTool.Local.dll', src, f'{rel} still references PkgTool.Local.dll')
            self.assertNotIn('update_linux', src, f'{rel} still references update_linux')
            self.assertNotIn('linux_path', src, f'{rel} still references linux_path')

        pipeline_src = (common.ROOT / 'rb4builder/pipeline.py').read_text(encoding='utf-8')
        self.assertNotIn('PkgTool.Local.dll', pipeline_src)
        self.assertNotIn('linux_path', pipeline_src)
        self.assertIn('.cache/tools/pkgtool-win-x64', pipeline_src)

        # Phase 2: build.py invokes native compile.py directly (zero WSL)
        build_src = (common.ROOT / 'core/static/build.py').read_text(encoding='utf-8')
        self.assertIn("static/compile.py", build_src)
        self.assertNotIn("wsl('bash'", build_src)

    def test_universal_merge_streams_native_pkgtool_without_wsl(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            packager = tmp_path / 'orbis-pub-cmd.exe'
            packager.write_bytes(b'MZ')
            fake_exe = tmp_path / 'PkgTool.Local.exe'
            fake_exe.write_bytes(b'MZ')
            base_path = tmp_path / 'Base [01.00].pkg'
            upd_path = tmp_path / 'Update [02.21].pkg'
            base_path.write_bytes(b'\x7fCNT')
            upd_path.write_bytes(b'\x7fCNT')

            class _FakePkg:
                def __init__(self, p, tid, cid, ver):
                    self.path = p
                    self.title_id = tid
                    self.content_id = cid
                    self.app_ver = ver
                    self.version = ver

            base_pkg = _FakePkg(base_path, 'CUSA02084', 'UP8802-CUSA02084_00-ROCKBAND4PS40000', '01.00')
            upd_pkg = _FakePkg(upd_path, 'CUSA02084', 'UP8802-CUSA02084_00-ROCKBAND4PS40000', '02.21')

            seen_cmds = []

            def fake_stream(args, **kwargs):
                seen_cmds.append(list(args))
                if len(seen_cmds) >= 2:
                    raise RuntimeError('stop-after-extract')
                return ''

            self.assertFalse(hasattr(universal_mod, 'resolve_wsl_distro'))
            with patch.object(universal_mod, 'PKGTOOL_EXE', fake_exe), \
                 patch.object(universal_mod, 'ROOT', tmp_path), \
                 patch.object(universal_mod, '_load_core_module', return_value=object()), \
                 patch.object(universal_mod, '_stream_subprocess', side_effect=fake_stream):
                with self.assertRaisesRegex(RuntimeError, 'stop-after-extract'):
                    universal_mod.run_universal_merge(
                        base_pkg=base_pkg,
                        update_pkg=upd_pkg,
                        packager_path=packager,
                    )

            self.assertEqual(len(seen_cmds), 2)
            self.assertEqual(
                seen_cmds[0][:5],
                [str(fake_exe), 'pkg_extract', '--passcode', '0' * 32, str(base_path)],
            )
            self.assertEqual(
                seen_cmds[1][:5],
                [str(fake_exe), 'pkg_extract', '--passcode', '0' * 32, str(upd_path)],
            )
            for cmd in seen_cmds:
                self.assertFalse(any(tok.lower().startswith('wsl') for tok in cmd))

    def test_flatten_uroot_and_liborbispkg_ekpfs_zero_passcode_fallback_patch(self):
        with tempfile.TemporaryDirectory() as tmp:
            stage = Path(tmp) / 'stage'
            (stage / 'uroot/sce_sys').mkdir(parents=True)
            (stage / 'uroot/eboot.bin').write_bytes(b'EBOOT')
            (stage / 'uroot/sce_sys/param.sfo').write_bytes(b'SFO')
            universal_mod._flatten_uroot(stage)
            self.assertFalse((stage / 'uroot').exists())
            self.assertEqual((stage / 'eboot.bin').read_bytes(), b'EBOOT')
            self.assertEqual((stage / 'sce_sys/param.sfo').read_bytes(), b'SFO')

        patch_text = (common.ROOT / 'patches/liborbispkg.patch').read_text(encoding='utf-8')
        self.assertIn('EkPfsFromPasscode', patch_text)
        self.assertIn('pkg.CheckEkpfs(explicitKey)', patch_text)
        self.assertIn('pkg.CheckPasscode(new string(\'0\', 32))', patch_text)

    def test_dlc_merger_uses_native_pkgtool_and_formats_encrypted_pkg_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            packager = tmp_path / 'orbis-pub-cmd.exe'
            packager.write_bytes(b'MZ')
            fake_exe = tmp_path / 'PkgTool.Local.exe'
            fake_exe.write_bytes(b'MZ')
            dlc_path = tmp_path / 'Song Pack (DLC).pkg'
            dlc_path.write_bytes(b'\x7fCNT')
            item = dlc_mod.DlcPkgItem(
                path=dlc_path,
                size=1024,
                title_id='CUSA02084',
                content_id='UP8802-CUSA02084_00-SONG000000000001',
                song_shortnames=['mysong'],
                keep=True,
            )

            recorded = []

            def fake_run(args, **kwargs):
                recorded.append(list(args))
                raise RuntimeError('fake key valid: False, zero passcode valid: False')

            with patch.object(dlc_mod, 'PKGTOOL_EXE', fake_exe), \
                 patch.object(dlc_mod, 'ROOT', tmp_path), \
                 patch.object(dlc_mod, 'run', side_effect=fake_run):
                with self.assertRaisesRegex(RuntimeError, r'Encrypted retail PSN PKG.*Song Pack \(DLC\)\.pkg'):
                    dlc_mod.build_dlc_merged_pkgs(
                        [item],
                        content_id_base='UP8802-CUSA02084_00-RB4DXDLC00000001',
                        pack_title='Test DLC Pack',
                        packager=packager,
                        output_root=tmp_path / 'out',
                    )

            self.assertEqual(len(recorded), 1)
            self.assertEqual(
                recorded[0][:5],
                [str(fake_exe), 'pkg_extract', '--passcode', '0' * 32, str(dlc_path)],
            )
            self.assertNotIn('wsl', recorded[0])


if __name__ == '__main__':
    unittest.main()
