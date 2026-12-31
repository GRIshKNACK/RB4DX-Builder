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
            common.ROOT / '.cache/tools/llvm-18.1.8/bin/clang.exe',
        )
        self.assertEqual(
            common.llvm_tool_path('ld.lld.exe'),
            common.ROOT / '.cache/tools/llvm-18.1.8/bin/ld.lld.exe',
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


if __name__ == '__main__':
    unittest.main()
