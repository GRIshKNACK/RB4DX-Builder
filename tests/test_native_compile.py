import hashlib
import importlib.util
import io
import json
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rb4builder import common, setup as setup_mod


def _load_module(name, rel_path):
    spec = importlib.util.spec_from_file_location(name, common.ROOT / rel_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class NativeWindowsCompileAndVerifyFsTests(unittest.TestCase):
    def test_llvm_path_resolution_and_setup_helpers(self):
        self.assertEqual(
            common.llvm_tool_path('clang.exe'),
            common.CACHE_DIR / 'tools/llvm-18.1.8/bin/clang.exe',
        )
        self.assertEqual(
            common.llvm_tool_path('ld.lld.exe'),
            common.CACHE_DIR / 'tools/llvm-18.1.8/bin/ld.lld.exe',
        )
        self.assertTrue(setup_mod._should_extract_llvm_member('bin/clang.exe'))
        self.assertTrue(setup_mod._should_extract_llvm_member('bin/clang++.exe'))
        self.assertTrue(setup_mod._should_extract_llvm_member('bin/ld.lld.exe'))
        self.assertTrue(setup_mod._should_extract_llvm_member('bin/lld-link.exe'))
        self.assertTrue(setup_mod._should_extract_llvm_member('bin/llvm-objcopy.exe'))
        self.assertTrue(setup_mod._should_extract_llvm_member('bin/llvm-readelf.exe'))
        self.assertTrue(setup_mod._should_extract_llvm_member('bin/vcruntime140.dll'))
        self.assertTrue(setup_mod._should_extract_llvm_member('lib/clang/18/include/stdarg.h'))
        self.assertFalse(setup_mod._should_extract_llvm_member('bin/lldb.exe'))
        self.assertFalse(setup_mod._should_extract_llvm_member('lib/LLVMCore.lib'))

    def test_setup_llvm_extracts_tar_xz_verifies_versions_and_uses_no_wsl(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cache_dir = tmp_path / 'cache'
            dest_dir = tmp_path / 'tools/llvm-18.1.8'
            cache_dir.mkdir(parents=True)
            archive = cache_dir / 'clang+llvm-18.1.8-x86_64-pc-windows-msvc.tar.xz'

            with tarfile.open(archive, 'w:xz') as tf:
                prefix = 'clang+llvm-18.1.8-x86_64-pc-windows-msvc/'
                for rel, payload in (
                    ('bin/clang.exe', b'MZ-clang'),
                    ('bin/clang++.exe', b'MZ-clang++'),
                    ('bin/ld.lld.exe', b'MZ-lld'),
                    ('bin/lld-link.exe', b'MZ-lld-link'),
                    ('bin/llvm-objcopy.exe', b'MZ-objcopy'),
                    ('bin/llvm-readelf.exe', b'MZ-readelf'),
                    ('bin/vcruntime140.dll', b'MZ-vcrt'),
                    ('bin/lldb.exe', b'SHOULD-NOT-EXTRACT'),
                    ('lib/clang/18/include/stdarg.h', b'/* stdarg */'),
                ):
                    info = tarfile.TarInfo(name=prefix + rel)
                    info.size = len(payload)
                    tf.addfile(info, io.BytesIO(payload))

            digest = common.sha256(archive)
            spec = {'version': '18.1.8', 'url': 'https://example.invalid/llvm.tar.xz', 'sha256': digest}

            def fake_run(args, **kwargs):
                exe = Path(args[0]).name.lower()
                if exe == 'clang.exe':
                    return 'clang version 18.1.8\nTarget: x86_64-pc-windows-msvc'
                if exe == 'ld.lld.exe':
                    return 'LLD 18.1.8 (compatible with GNU linkers)'
                raise AssertionError(f'Unexpected command: {args}')

            self.assertFalse(hasattr(setup_mod, 'wsl'))
            with patch('rb4builder.setup.run', side_effect=fake_run):
                versions = setup_mod.setup_llvm(spec, cache_dir=cache_dir, destination=dest_dir)

            self.assertIn('18.1.8', versions['clang'])
            self.assertIn('18.1.8', versions['lld'])
            self.assertTrue((dest_dir / 'bin/clang.exe').is_file())
            self.assertTrue((dest_dir / 'bin/ld.lld.exe').is_file())
            self.assertTrue((dest_dir / 'bin/vcruntime140.dll').is_file())
            self.assertTrue((dest_dir / 'lib/clang/18/include/stdarg.h').is_file())
            self.assertFalse((dest_dir / 'bin/lldb.exe').exists())
            self.assertEqual((dest_dir / '.source-sha256').read_text(encoding='utf-8').strip(), digest)

    def test_compile_py_resolves_portable_llvm_and_builds_native_commands_without_wsl(self):
        compile_mod = _load_module('test_core_static_compile', 'core/static/compile.py')
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / 'work'
            llvm_bin = Path(tmp) / 'llvm-18.1.8/bin'
            llvm_bin.mkdir(parents=True)
            clang_exe = llvm_bin / 'clang.exe'
            lld_exe = llvm_bin / 'ld.lld.exe'
            clang_exe.write_bytes(b'MZ')
            lld_exe.write_bytes(b'MZ')

            (work / 'static/generated').mkdir(parents=True)
            (work / 'static/generated/main.c').write_text('int x;\n', encoding='utf-8')
            (work / 'static/generated/DTAFuncs.c').write_text('int y;\n', encoding='utf-8')
            (work / 'static/generated/gates.S').write_text('.text\n', encoding='utf-8')
            (work / 'static/fs.c').write_text('int z;\n', encoding='utf-8')
            (work / 'static/bootstrap.c').write_text('int w;\n', encoding='utf-8')
            (work / 'config.json').write_text(json.dumps({
                'llvm_dir': str(llvm_bin.parent),
                'clang': str(clang_exe),
                'lld': str(lld_exe),
            }), encoding='utf-8')

            resolved_clang, resolved_lld = compile_mod.resolve_llvm_bin(work_root=work)
            self.assertEqual(resolved_clang, clang_exe)
            self.assertEqual(resolved_lld, lld_exe)

            recorded = []

            def fake_subproc(cmd, **kwargs):
                recorded.append((list(cmd), kwargs))
                return subprocess.CompletedProcess(cmd, 0)

            with patch.object(compile_mod.subprocess, 'run', side_effect=fake_subproc):
                out_elf = compile_mod.compile_payload('build1', work_root=work)

            self.assertEqual(out_elf, work / 'static/build1/payload.elf')
            # 5 compile units (DTAFuncs.c, main.c, fs.c, bootstrap.c, gates.S) + 1 ld.lld link step
            self.assertEqual(len(recorded), 6)
            for cmd, kw in recorded[:-1]:
                self.assertEqual(cmd[0], str(clang_exe))
                self.assertIn('--target=x86_64-pc-freebsd12-elf', cmd)
                self.assertIn('-fPIE', cmd)
                self.assertIn('-mcmodel=small', cmd)
                self.assertIn('-fvisibility=hidden', cmd)
                self.assertIn('-fno-jump-tables', cmd)
                self.assertEqual(kw['cwd'], str(work))
                self.assertFalse(any(tok.lower().startswith('wsl') or tok == 'bash' for tok in cmd))

            link_cmd, link_kw = recorded[-1]
            self.assertEqual(link_cmd[0], str(lld_exe))
            self.assertIn('-m', link_cmd)
            self.assertIn('elf_x86_64', link_cmd)
            self.assertIn('--emit-relocs', link_cmd)
            self.assertIn('-T', link_cmd)
            self.assertIn('static/generated/link.ld', link_cmd)
            self.assertIn('-Map=static/build1/payload.map', link_cmd)
            self.assertIn('static/build1/payload.elf', link_cmd)
            self.assertEqual(link_kw['cwd'], str(work))
            self.assertFalse(any(tok.lower().startswith('wsl') or tok == 'bash' for tok in link_cmd))

    def test_verify_fs_py_compiles_and_executes_natively_without_wsl(self):
        verify_mod = _load_module('test_core_static_verify_fs', 'core/static/verify_fs.py')
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / 'work'
            (work / 'static/verification').mkdir(parents=True)
            (work / 'static/fs.c').write_bytes(b'/* fs */\n')
            llvm_bin = Path(tmp) / 'llvm-18.1.8/bin'
            llvm_bin.mkdir(parents=True)
            clang_exe = llvm_bin / 'clang.exe'
            lld_link = llvm_bin / 'lld-link.exe'
            clang_exe.write_bytes(b'MZ')
            lld_link.write_bytes(b'MZ')

            calls = []

            def fake_subproc(cmd, **kwargs):
                calls.append((list(cmd), kwargs))
                return subprocess.CompletedProcess(cmd, 0)

            with patch.object(verify_mod.subprocess, 'run', side_effect=fake_subproc), \
                 patch.object(verify_mod, '_execute_fs_dll', return_value='PASS: native fs check\n') as mock_exec:
                report = verify_mod.run_verify_fs(work_root=work, clang_exe=clang_exe)

            self.assertEqual(report['result'], 'passed')
            self.assertEqual(
                report['source_sha256'],
                hashlib.sha256(b'/* fs */\n').hexdigest(),
            )
            self.assertEqual(len(calls), 2)
            compile_cmd, compile_kw = calls[0]
            self.assertEqual(compile_cmd[0], str(clang_exe))
            self.assertIn('-ffreestanding', compile_cmd)
            self.assertIn('-DRB4DX_FS_DLL', compile_cmd)
            self.assertIn('static/verification/check_fs.c', compile_cmd)
            self.assertFalse(any(tok.lower().startswith('wsl') for tok in compile_cmd))
            self.assertEqual(compile_kw['cwd'], str(work))

            link_cmd, link_kw = calls[1]
            self.assertEqual(link_cmd[0], str(lld_link))
            self.assertIn('/DLL', link_cmd)
            self.assertIn('/NOENTRY', link_cmd)
            self.assertFalse(any(tok.lower().startswith('wsl') for tok in link_cmd))
            self.assertEqual(link_kw['cwd'], str(work))
            mock_exec.assert_called_once()

    def test_zero_wsl_or_distro_references_across_runtime_code_and_scripts(self):
        self.assertFalse((common.ROOT / 'core/static/compile.sh').exists())
        self.assertFalse(hasattr(common, 'wsl'))
        self.assertFalse(hasattr(common, 'linux_path'))
        self.assertFalse(hasattr(setup_mod, 'detect_wsl_distro'))
        self.assertFalse(hasattr(setup_mod, 'resolve_wsl_distro'))

        runtime_files = [
            *sorted((common.ROOT / 'rb4builder').rglob('*.py')),
            *sorted((common.ROOT / 'core').rglob('*.py')),
            common.ROOT / 'builder.py',
            common.ROOT / 'gui.py',
            common.ROOT / 'install.ps1',
            common.ROOT / 'build.ps1',
            common.ROOT / 'launch-gui.ps1',
        ]
        forbidden_tokens = (
            'wsl.exe',
            'wslpath',
            'linux_path',
            'RB4DX_WSL_DISTRO',
            '--distro',
            '-Distro',
            '--skip-system-packages',
            'SkipSystemPackages',
            'wsl_distro',
            'compile.sh',
            'Get-Command wsl',
        )
        for path in runtime_files:
            if '__pycache__' in path.parts:
                continue
            src = path.read_text(encoding='utf-8')
            for token in forbidden_tokens:
                self.assertNotIn(token, src, f'{path.relative_to(common.ROOT)} still contains {token!r}')

        workflow = common.ROOT / '.github/workflows/release-windows.yml'
        self.assertTrue(workflow.is_file())
        wf_text = workflow.read_text(encoding='utf-8')
        self.assertIn('windows-latest', wf_text)
        self.assertIn('pyinstaller', wf_text.lower())
        self.assertIn("tags:\n      - 'v*'", wf_text)
        self.assertIn('workflow_dispatch', wf_text)

    def test_shared_cache_vs_portable_and_system_llvm_detection_and_3_tier_fallback(self):
        import zipfile

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            app_root = tmp_path / 'installed-app'
            app_root.mkdir()
            fake_localappdata = tmp_path / 'LocalAppData'
            fake_localappdata.mkdir()

            # 1. Shared %LocalAppData%\RB4DX-PKGDX\cache default on fresh Windows install
            c_shared = common.resolve_cache_dir(
                app_root,
                env={'LOCALAPPDATA': str(fake_localappdata)},
                platform_name='nt',
            )
            self.assertEqual(c_shared, fake_localappdata / 'RB4DX-PKGDX/cache')

            # 2. RB4DX_PORTABLE_CACHE=1 overrides to <app_root>/.cache
            c_env_port = common.resolve_cache_dir(
                app_root,
                env={'LOCALAPPDATA': str(fake_localappdata), 'RB4DX_PORTABLE_CACHE': '1'},
                platform_name='nt',
            )
            self.assertEqual(c_env_port, app_root / '.cache')

            # 3. `.portable` marker file next to app overrides to <app_root>/.cache
            marker_file = app_root / '.portable'
            marker_file.write_text('', encoding='utf-8')
            c_marker = common.resolve_cache_dir(
                app_root,
                env={'LOCALAPPDATA': str(fake_localappdata)},
                platform_name='nt',
            )
            self.assertEqual(c_marker, app_root / '.cache')
            marker_file.unlink()

            # 4. Existing populated <app_root>/.cache/tools is preserved for existing users
            (app_root / '.cache/tools/pkgtool-win-x64').mkdir(parents=True)
            c_existing = common.resolve_cache_dir(
                app_root,
                env={'LOCALAPPDATA': str(fake_localappdata)},
                platform_name='nt',
            )
            self.assertEqual(c_existing, app_root / '.cache')

            # 5. System LLVM 18.x detection accepts 18.x and rejects 19.x / incomplete dirs
            sys_llvm_18 = tmp_path / 'SystemLLVM18/bin'
            sys_llvm_18.mkdir(parents=True)
            for exe_name in ('clang.exe', 'ld.lld.exe', 'lld-link.exe'):
                (sys_llvm_18 / exe_name).write_bytes(b'MZ')

            sys_llvm_19 = tmp_path / 'SystemLLVM19/bin'
            sys_llvm_19.mkdir(parents=True)
            for exe_name in ('clang.exe', 'ld.lld.exe', 'lld-link.exe'):
                (sys_llvm_19 / exe_name).write_bytes(b'MZ')

            def fake_verify_sys(llvm_dir):
                if 'SystemLLVM18' in str(llvm_dir):
                    return {'clang': 'clang version 18.1.4', 'lld': 'LLD 18.1.4'}
                raise RuntimeError('clang.exe must be LLVM 18')

            with patch.object(setup_mod, 'SYSTEM_LLVM_BIN_DIRS', ()):
                found = setup_mod.detect_system_llvm_18(
                    extra_bin_dirs=[sys_llvm_19, sys_llvm_18],
                    which_fn=lambda _n: None,
                    verify_fn=fake_verify_sys,
                )
            self.assertIsNotNone(found)
            self.assertEqual(found[0], sys_llvm_18.parent)
            self.assertIn('18.1.4', found[1]['clang'])

            # Tier 1 reuse inside setup_llvm skips downloading completely
            tier1_cache = tmp_path / 'tier1-cache'
            res_sys = setup_mod.setup_llvm(
                cache_dir=tier1_cache,
                destination=tier1_cache / 'tools/llvm-18.1.8',
                allow_system_llvm=True,
                system_detector=lambda: (sys_llvm_18.parent, {'clang': 'clang version 18.1.4', 'lld': 'LLD 18.1.4'}),
                opener=lambda _u: (_ for _ in ()).throw(AssertionError('Should not download when system LLVM 18 exists')),
            )
            self.assertEqual(res_sys['source'], 'system')
            self.assertEqual(res_sys['llvm_dir'], str(sys_llvm_18.parent))

            # 6. Tier 2 minimal ZIP fast path + Tier 3 fallback on minimal failure + atomic staging cleanup
            zip_buf = io.BytesIO()
            with zipfile.ZipFile(zip_buf, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
                for rel in (
                    'bin/clang.exe', 'bin/ld.lld.exe', 'bin/lld-link.exe',
                    'bin/llvm-objcopy.exe', 'bin/llvm-readelf.exe',
                    'bin/vcruntime140.dll', 'lib/clang/18/include/stdarg.h', 'LICENSE.TXT',
                ):
                    zf.writestr(rel, b'MZ-' + rel.encode('ascii'))
            min_zip_bytes = zip_buf.getvalue()
            min_zip_sha = hashlib.sha256(min_zip_bytes).hexdigest()

            class _FakeStream(io.BytesIO):
                def __init__(self, data):
                    super().__init__(data)
                    self.headers = {'Content-Length': str(len(data))}
                def __enter__(self):
                    return self
                def __exit__(self, *a):
                    self.close()

            def fake_run_ok(args, **kwargs):
                exe = Path(args[0]).name.lower()
                if exe == 'clang.exe':
                    return 'clang version 18.1.8'
                if exe == 'ld.lld.exe':
                    return 'LLD 18.1.8'
                raise AssertionError(f'Unexpected command: {args}')

            tier2_cache = tmp_path / 'tier2-cache'
            tier2_dest = tier2_cache / 'tools/llvm-18.1.8'
            with patch('rb4builder.setup.run', side_effect=fake_run_ok):
                res_min = setup_mod.setup_llvm(
                    minimal_spec={'version': '18.1.8', 'url': 'https://example.invalid/min.zip', 'sha256': min_zip_sha},
                    cache_dir=tier2_cache,
                    destination=tier2_dest,
                    allow_system_llvm=False,
                    opener=lambda _u: _FakeStream(min_zip_bytes),
                )
            self.assertEqual(res_min['source'], 'minimal-zip')
            self.assertTrue((tier2_dest / 'bin/clang.exe').is_file())
            self.assertTrue((tier2_dest / 'LICENSE.TXT').is_file())
            self.assertFalse(any(tier2_dest.parent.glob('llvm-18.1.8.staging-*')))

            # Tier 2 failure (bad SHA-256) cleans up staging and falls back to Tier 3 upstream .tar.xz
            tier3_cache = tmp_path / 'tier3-cache'
            tier3_cache.mkdir()
            tier3_dest = tier3_cache / 'tools/llvm-18.1.8'
            upstream_tar = tier3_cache / 'clang+llvm-18.1.8-x86_64-pc-windows-msvc.tar.xz'
            with tarfile.open(upstream_tar, 'w:xz') as tf:
                prefix = 'clang+llvm-18.1.8-x86_64-pc-windows-msvc/'
                for rel in (
                    'bin/clang.exe', 'bin/ld.lld.exe', 'bin/lld-link.exe',
                    'bin/llvm-objcopy.exe', 'bin/llvm-readelf.exe',
                    'bin/vcruntime140.dll', 'lib/clang/18/include/stdarg.h',
                ):
                    payload = b'MZ-' + rel.encode('ascii')
                    info = tarfile.TarInfo(name=prefix + rel)
                    info.size = len(payload)
                    tf.addfile(info, io.BytesIO(payload))
            upstream_sha = common.sha256(upstream_tar)

            with patch('rb4builder.setup.run', side_effect=fake_run_ok):
                res_fb = setup_mod.setup_llvm(
                    spec={'version': '18.1.8', 'url': 'https://example.invalid/up.tar.xz', 'sha256': upstream_sha},
                    minimal_spec={'version': '18.1.8', 'url': 'https://example.invalid/min.zip', 'sha256': '0' * 64},
                    cache_dir=tier3_cache,
                    destination=tier3_dest,
                    allow_system_llvm=False,
                    opener=lambda _u: _FakeStream(b'CORRUPT'),
                    use_native_tar=False,
                )
            self.assertEqual(res_fb['source'], 'upstream-tar-xz')
            self.assertTrue((tier3_dest / 'bin/clang.exe').is_file())
            self.assertFalse(any(tier3_dest.parent.glob('llvm-18.1.8.staging-*')))
            self.assertFalse((tier3_cache / 'llvm-18.1.8-win64-minimal.zip.part').exists())

            # Atomic staging cleanup on verification failure leaves zero staging leftovers
            fail_cache = tmp_path / 'fail-cache'
            fail_cache.mkdir()
            fail_dest = fail_cache / 'tools/llvm-18.1.8'
            fail_tar = fail_cache / 'clang+llvm-18.1.8-x86_64-pc-windows-msvc.tar.xz'
            fail_tar.write_bytes(upstream_tar.read_bytes())
            with patch('rb4builder.setup.verify_llvm_native', side_effect=RuntimeError('broken binary')):
                with self.assertRaisesRegex(RuntimeError, 'broken binary'):
                    setup_mod.setup_llvm(
                        spec={'version': '18.1.8', 'url': 'https://example.invalid/up.tar.xz', 'sha256': upstream_sha},
                        cache_dir=fail_cache,
                        destination=fail_dest,
                        allow_system_llvm=False,
                        use_native_tar=False,
                    )
            self.assertFalse(fail_dest.exists())
            self.assertFalse(any((fail_cache / 'tools').glob('llvm-18.1.8.staging-*')) if (fail_cache / 'tools').exists() else False)

        # Verify build-llvm-minimal.yml workflow invariants
        min_wf = common.ROOT / '.github/workflows/build-llvm-minimal.yml'
        self.assertTrue(min_wf.is_file())
        min_wf_text = min_wf.read_text(encoding='utf-8')
        self.assertIn('workflow_dispatch', min_wf_text)
        self.assertIn('windows-latest', min_wf_text)
        self.assertIn('--target=x86_64-scei-ps4', min_wf_text)
        self.assertIn('--latest=false', min_wf_text)
        self.assertIn('llvm-18.1.8-win64-minimal.zip', min_wf_text)


if __name__ == '__main__':
    unittest.main()
