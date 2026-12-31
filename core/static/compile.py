"""Native Windows Python port of compile.sh using portable LLVM 18.1.8 (clang.exe + ld.lld.exe)."""
from pathlib import Path
import json
import os
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]

CLANG_COMMON_FLAGS = (
    '--target=x86_64-pc-freebsd12-elf',
    '-ffreestanding',
    '-fno-builtin',
    '-fPIE',
    '-mcmodel=small',
    '-fvisibility=hidden',
    '-fno-jump-tables',
    '-fno-stack-protector',
    '-fno-unwind-tables',
    '-fno-asynchronous-unwind-tables',
    '-mno-red-zone',
    '-O2',
)


def _candidate_llvm_dirs(work_root=ROOT, config=None):
    work_root = Path(work_root)
    candidates = []
    if config and config.get('llvm_dir'):
        candidates.append(Path(config['llvm_dir']))
    env_dir = os.environ.get('RB4DX_LLVM_DIR', '').strip()
    if env_dir:
        candidates.append(Path(env_dir))
    candidates.append(work_root / 'tools/llvm-18.1.8')
    if len(work_root.parents) >= 2:
        candidates.append(work_root.parents[1] / '.cache/tools/llvm-18.1.8')
    candidates.append(work_root / '.cache/tools/llvm-18.1.8')
    return candidates


def resolve_llvm_bin(work_root=ROOT, config=None):
    """Resolve native Windows (clang.exe, ld.lld.exe) paths from config, env, or .cache/tools/llvm-18.1.8."""
    work_root = Path(work_root)
    if config is None:
        cfg_path = work_root / 'config.json'
        if cfg_path.is_file():
            config = json.loads(cfg_path.read_text(encoding='utf-8'))
        else:
            config = {}
    clang_cfg = config.get('clang')
    lld_cfg = config.get('lld')
    if clang_cfg and lld_cfg and Path(clang_cfg).is_file() and Path(lld_cfg).is_file():
        return Path(clang_cfg), Path(lld_cfg)
    for base in _candidate_llvm_dirs(work_root=work_root, config=config):
        clang_exe = base / 'bin/clang.exe'
        lld_exe = base / 'bin/ld.lld.exe'
        if clang_exe.is_file() and lld_exe.is_file():
            return clang_exe, lld_exe
    raise RuntimeError(
        'Portable Windows LLVM 18.1.8 (clang.exe / ld.lld.exe) not found. '
        'Run setup first to populate .cache/tools/llvm-18.1.8/bin/.'
    )


def collect_sources(work_root=ROOT):
    """Return deterministic ordered list of C and assembly sources for the static RB4DX payload."""
    work_root = Path(work_root)
    generated = sorted((work_root / 'static/generated').glob('*.c'), key=lambda p: p.name)
    return generated + [
        work_root / 'static/fs.c',
        work_root / 'static/bootstrap.c',
        work_root / 'static/generated/gates.S',
    ]


def _rel_posix(path, work_root):
    path = Path(path)
    try:
        return path.relative_to(work_root).as_posix()
    except ValueError:
        return path.as_posix()


def build_clang_command(clang_exe, source, obj, work_root=ROOT):
    """Construct the native Windows clang.exe cross-compilation command for one translation unit."""
    work_root = Path(work_root)
    sdk = 'tools/oo-sdk'
    return [
        str(clang_exe),
        *CLANG_COMMON_FLAGS,
        '-isysroot', sdk,
        '-isystem', 'tools/OpenOrbis/include',
        '-isystem', f'{sdk}/include',
        '-I', 'static/include',
        '-I', 'upstream/include',
        '-I', 'static',
        '-c', _rel_posix(source, work_root),
        '-o', _rel_posix(obj, work_root),
    ]


def build_lld_command(lld_exe, objects, build_dir, work_root=ROOT):
    """Construct the native Windows ld.lld.exe link command producing payload.elf and payload.map."""
    work_root = Path(work_root)
    build_rel = _rel_posix(build_dir, work_root)
    return [
        str(lld_exe),
        '-m', 'elf_x86_64',
        '--no-undefined',
        '--emit-relocs',
        '-e', 'dx_bootstrap',
        '-T', 'static/generated/link.ld',
        *[_rel_posix(obj, work_root) for obj in sorted(objects, key=lambda p: Path(p).name)],
        f'-Map={build_rel}/payload.map',
        '-o', f'{build_rel}/payload.elf',
    ]


def compile_payload(label, work_root=ROOT, clang_exe=None, lld_exe=None):
    """Compile and link static/<label>/payload.elf natively on Windows without WSL."""
    work_root = Path(work_root)
    if clang_exe is None or lld_exe is None:
        clang_exe, lld_exe = resolve_llvm_bin(work_root=work_root)
    build_dir = work_root / 'static' / label
    build_dir.mkdir(parents=True, exist_ok=True)
    for stale in build_dir.glob('*.o'):
        stale.unlink()

    creation = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    sources = collect_sources(work_root=work_root)
    if not sources:
        raise RuntimeError(f'No source files found under {work_root / "static"}')

    objects = []
    for source in sources:
        obj = build_dir / (source.stem + '.o')
        cmd = build_clang_command(clang_exe, source, obj, work_root=work_root)
        subprocess.run(cmd, cwd=str(work_root), check=True, creationflags=creation)
        objects.append(obj)

    link_cmd = build_lld_command(lld_exe, objects, build_dir, work_root=work_root)
    subprocess.run(link_cmd, cwd=str(work_root), check=True, creationflags=creation)
    return build_dir / 'payload.elf'


def main(argv=None):
    args = sys.argv[1:] if argv is None else list(argv)
    if len(args) != 1 or not args[0].strip():
        raise SystemExit('Usage: compile.py <build_label>')
    compile_payload(args[0].strip(), work_root=ROOT)


if __name__ == '__main__':
    main()
