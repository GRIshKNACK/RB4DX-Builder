from pathlib import Path
import ast
import hashlib
import json
import os
import subprocess
import sys


def resolve_roots():
    """Return (app_root, bundle_root) for both source checkouts and PyInstaller frozen onedir builds."""
    if getattr(sys, 'frozen', False):
        app_root = Path(sys.executable).resolve().parent
        meipass = getattr(sys, '_MEIPASS', None)
        bundle_root = Path(meipass).resolve() if meipass else app_root
        return app_root, bundle_root
    repo_root = Path(__file__).resolve().parents[1]
    return repo_root, repo_root


def is_portable_mode(app_root=None, *, env=None):
    """Return True when portable mode is enabled via RB4DX_PORTABLE_CACHE or a .portable marker file."""
    base = Path(app_root) if app_root is not None else ROOT
    environ = env if env is not None else os.environ
    portable_env = str(environ.get('RB4DX_PORTABLE_CACHE', '')).strip().lower()
    return portable_env in {'1', 'true', 'yes', 'on'} or (base / '.portable').exists()


def resolve_cache_dir(app_root=None, *, env=None, platform_name=None):
    """Resolve the persistent native toolchain cache directory.

    Precedence:
      1. Portable mode: RB4DX_PORTABLE_CACHE=1 (or true/yes/on) or a `.portable` marker next to app_root -> <app_root>/.cache
      2. Existing populated local cache: <app_root>/.cache/tools already has content -> <app_root>/.cache
      3. Shared Windows per-user persistent cache: %LocalAppData%/RB4DX-PKGDX/cache
      4. Fallback: <app_root>/.cache
    """
    base = Path(app_root) if app_root is not None else ROOT
    environ = env if env is not None else os.environ
    plat = platform_name if platform_name is not None else os.name

    if is_portable_mode(base, env=environ):
        return base / '.cache'

    local_tools = base / '.cache/tools'
    if local_tools.is_dir():
        try:
            if any(local_tools.iterdir()):
                return base / '.cache'
        except OSError:
            pass

    if plat == 'nt':
        local_app_data = str(environ.get('LOCALAPPDATA', '')).strip()
        if local_app_data:
            return Path(local_app_data) / 'RB4DX-PKGDX/cache'

    return base / '.cache'


ROOT, BUNDLE_ROOT = resolve_roots()
CACHE_DIR = resolve_cache_dir(ROOT)
PROFILE = BUNDLE_ROOT / 'profiles/us-02.21-ps5-13.60.json'
LOCK = BUNDLE_ROOT / 'dependencies.lock.json'
PKGTOOL_DIR = CACHE_DIR / 'tools/pkgtool-win-x64'
PKGTOOL_EXE = PKGTOOL_DIR / 'PkgTool.Local.exe'
LLVM_VERSION = '18.1.8'
LLVM_DIR = CACHE_DIR / 'tools/llvm-18.1.8'
LLVM_BIN_DIR = LLVM_DIR / 'bin'
CLANG_EXE = LLVM_BIN_DIR / 'clang.exe'
LLD_EXE = LLVM_BIN_DIR / 'ld.lld.exe'
OO_SDK_DIR = CACHE_DIR / 'oo-sdk'
OO_SDK_WIN_BIN_DIR = OO_SDK_DIR / 'bin/windows'


def active_llvm_dir(cache_dir=None, *, app_root=None, env=None):
    """Return the active LLVM root (supporting reused system LLVM 18.x recorded in setup.json when non-portable)."""
    cdir = Path(cache_dir) if cache_dir is not None else CACHE_DIR
    portable = is_portable_mode(app_root, env=env)
    setup_json = cdir / 'setup.json'
    if setup_json.is_file():
        try:
            recorded = read_json(setup_json).get('llvm_dir')
            if recorded:
                candidate = Path(recorded)
                if portable:
                    try:
                        candidate.resolve().relative_to(cdir.resolve())
                    except ValueError:
                        candidate = None
                if candidate is not None and (candidate / 'bin/clang.exe').is_file() and (candidate / 'bin/ld.lld.exe').is_file():
                    return candidate
        except Exception:
            pass
    return cdir / f'tools/llvm-{LLVM_VERSION}'


def llvm_tool_path(tool_name, llvm_dir=None):
    """Return path to a portable Windows LLVM tool executable (e.g., clang.exe, ld.lld.exe)."""
    base = Path(llvm_dir) if llvm_dir is not None else LLVM_DIR
    return base / 'bin' / tool_name


def pkgtool_exe(work_dir=None):
    """Return the native Windows PkgTool.Local.exe path."""
    if work_dir is not None:
        candidate = Path(work_dir) / 'bin/pkgtool/PkgTool.Local.exe'
        if candidate.is_file():
            return candidate
    return PKGTOOL_EXE


def pkgtool_command(*args, exe=None):
    """Build a direct native Windows argv list for PkgTool.Local.exe (no WSL)."""
    binary = Path(exe) if exe is not None else PKGTOOL_EXE
    return [str(binary), *(str(arg) for arg in args)]


def read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    temporary.write_text(json.dumps(value, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    temporary.replace(path)


def sha256(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def run(args, *, cwd=ROOT, capture=False, log=None, env=None, interactive=False):
    args = [str(arg) for arg in args]
    options = {'cwd': str(cwd), 'env': env}
    if os.name == 'nt' and not interactive:
        options['creationflags'] = subprocess.CREATE_NO_WINDOW
    if log:
        Path(log).parent.mkdir(parents=True, exist_ok=True)
        with Path(log).open('wb') as output:
            result = subprocess.run(args, stdout=output, stderr=subprocess.STDOUT, **options)
        if result.returncode:
            tail = Path(log).read_text(encoding='utf-8', errors='replace')[-5000:]
            raise RuntimeError(f'{args[0]} failed (exit code {result.returncode}).\n{tail}\nLog: {log}')
        return result
    result = subprocess.run(args, stdout=subprocess.PIPE if capture else None,
                            stderr=subprocess.STDOUT if capture else None, **options)
    if result.returncode:
        detail = result.stdout.decode('utf-8', errors='replace')[-5000:] if capture else ''
        raise RuntimeError(f'{args[0]} failed (exit code {result.returncode}). {detail}')
    return result.stdout.decode('utf-8', errors='replace').strip() if capture else result


def collect_core_script_imports(core_dir=None) -> list[str]:
    """AST-scan all .py scripts under core/ and return all non-local imported module names."""
    base = Path(core_dir) if core_dir is not None else (BUNDLE_ROOT / 'core')
    if not base.is_dir():
        return []
    py_files = sorted(p for p in base.rglob('*.py') if '__pycache__' not in p.parts)
    local_stems = {p.stem for p in py_files}
    modules = set()
    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding='utf-8'), filename=str(py_file))
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names if alias.name]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module]
            for mod_name in names:
                parts = mod_name.split('.')
                if parts[0] in local_stems:
                    continue
                for i in range(1, len(parts) + 1):
                    modules.add('.'.join(parts[:i]))
    return sorted(modules)


def profile():
    return read_json(PROFILE)


def environment():
    result = os.environ.copy()
    result['PYTHONUTF8'] = '1'
    result['PYTHONIOENCODING'] = 'utf-8'
    result['RB4DX_LLVM_DIR'] = str(active_llvm_dir())
    return result
