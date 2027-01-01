"""Compile and execute the native Windows C host verification harness for static/fs.c (zero WSL, zero MSVC)."""
from pathlib import Path
import ctypes
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'static'))
from compile import resolve_llvm_bin  # noqa: E402


def build_verify_compile_commands(clang_exe, work_root=ROOT):
    """Build freestanding native Windows clang.exe + lld-link.exe commands (zero MSVC/Windows SDK required)."""
    work_root = Path(work_root)
    clang_exe = Path(clang_exe)
    lld_link = clang_exe.parent / 'lld-link.exe'
    obj_rel = 'static/verification/check_fs.obj'
    dll_rel = 'static/verification/check_fs.dll'
    compile_cmd = [
        str(clang_exe),
        '--target=x86_64-pc-windows-msvc',
        '-ffreestanding',
        '-fno-builtin',
        '-fno-stack-protector',
        '-mno-stack-arg-probe',
        '-O2',
        '-std=c11',
        '-DRB4DX_FS_DLL',
        '-c', 'static/verification/check_fs.c',
        '-o', obj_rel,
    ]
    link_cmd = [
        str(lld_link),
        '/DLL',
        '/NOENTRY',
        '/NOLOGO',
        '/EXPORT:fs_test_run_all',
        f'/OUT:{dll_rel}',
        obj_rel,
    ]
    return compile_cmd, link_cmd, work_root / dll_rel


class _FsHostOps(ctypes.Structure):
    _fields_ = [
        ('kopen', ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_int)),
        ('kclose', ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_int)),
        ('kread', ctypes.CFUNCTYPE(ctypes.c_int64, ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t)),
        ('kseek', ctypes.CFUNCTYPE(ctypes.c_int64, ctypes.c_int, ctypes.c_int64, ctypes.c_int)),
        ('kstat', ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p)),
        ('kunlink', ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p)),
        ('kmkdir', ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p, ctypes.c_int)),
        ('krmdir', ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_char_p)),
        ('kfile_open', ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_char_p, ctypes.c_char_p)),
        ('kfile_close', ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p)),
        ('kfile_read', ctypes.CFUNCTYPE(ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_size_t, ctypes.c_void_p)),
        ('kfile_write', ctypes.CFUNCTYPE(ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_size_t, ctypes.c_void_p)),
        ('kfile_seek', ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_long, ctypes.c_int)),
        ('kfile_tell', ctypes.CFUNCTYPE(ctypes.c_long, ctypes.c_void_p)),
        ('kfile_flush', ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p)),
        ('set_fail_after', ctypes.CFUNCTYPE(None, ctypes.c_int)),
    ]


def _execute_fs_dll(dll_path, fixture_dir):
    root_path = Path(fixture_dir).resolve()
    open_fds = {}
    next_fd = [10]
    open_streams = {}
    next_handle = [1]
    fail_after = [-1]

    def _resolve(raw_path):
        rel = raw_path.decode('utf-8', errors='replace').lstrip('/')
        target = (root_path / Path(*[p for p in rel.split('/') if p])).resolve()
        if target != root_path and not target.is_relative_to(root_path):
            return None
        return target

    def _kopen(raw_path, flags, mode):
        target = _resolve(raw_path)
        if target is None:
            return -1
        acc = flags & 3
        os_flags = getattr(os, 'O_BINARY', 0)
        if acc == 0:
            os_flags |= os.O_RDONLY
        elif acc == 1:
            os_flags |= os.O_WRONLY
        else:
            os_flags |= os.O_RDWR
        if flags & 0x8:
            os_flags |= os.O_APPEND
        if flags & 0x200:
            os_flags |= os.O_CREAT
        if flags & 0x400:
            os_flags |= os.O_TRUNC
        if flags & 0x800:
            os_flags |= os.O_EXCL
        try:
            real_fd = os.open(str(target), os_flags, 0o666)
        except OSError:
            return -1
        handle = next_fd[0]
        next_fd[0] += 1
        open_fds[handle] = real_fd
        return handle

    def _kclose(fd):
        real_fd = open_fds.pop(fd, None)
        if real_fd is None:
            return -1
        try:
            os.close(real_fd)
            return 0
        except OSError:
            return -1

    def _kread(fd, buf, count):
        real_fd = open_fds.get(fd)
        if real_fd is None:
            return -1
        try:
            data = os.read(real_fd, count)
        except OSError:
            return -1
        if data:
            ctypes.memmove(buf, data, len(data))
        return len(data)

    def _kseek(fd, offset, whence):
        real_fd = open_fds.get(fd)
        if real_fd is None:
            return -1
        try:
            return os.lseek(real_fd, offset, whence)
        except OSError:
            return -1

    def _kstat(raw_path):
        target = _resolve(raw_path)
        if target is None or not target.exists():
            return -1
        return 0

    def _kunlink(raw_path):
        target = _resolve(raw_path)
        if target is None:
            return -1
        try:
            target.unlink()
            return 0
        except OSError:
            return -1

    def _kmkdir(raw_path, mode):
        target = _resolve(raw_path)
        if target is None:
            return -1
        try:
            target.mkdir()
            return 0
        except OSError:
            return -1

    def _krmdir(raw_path):
        target = _resolve(raw_path)
        if target is None:
            return -1
        try:
            target.rmdir()
            return 0
        except OSError:
            return -1

    def _kfile_open(raw_path, raw_mode):
        target = _resolve(raw_path)
        if target is None:
            return 0
        mode = raw_mode.decode('ascii', errors='replace')
        if mode not in ('wb', 'w+b', 'r+b', 'a+b', 'ab', 'rb'):
            return 0
        try:
            fp = target.open(mode)
        except OSError:
            return 0
        handle = next_handle[0]
        next_handle[0] += 1
        is_index = b'.index-' in raw_path
        open_streams[handle] = (fp, is_index)
        return handle

    def _kfile_close(handle):
        entry = open_streams.pop(handle, None)
        if entry is None:
            return -1
        try:
            entry[0].close()
            return 0
        except OSError:
            return -1

    def _kfile_read(buf, sz, n, handle):
        entry = open_streams.get(handle)
        if entry is None:
            return 0
        total = sz * n
        data = entry[0].read(total)
        if data:
            ctypes.memmove(buf, data, len(data))
        return len(data) // sz if sz else 0

    def _kfile_write(buf, sz, n, handle):
        entry = open_streams.get(handle)
        if entry is None:
            return 0
        fp, is_index = entry
        total = sz * n
        raw = ctypes.string_at(buf, total)
        if is_index and fail_after[0] >= 0:
            if fail_after[0] == 0:
                return 0
            limit = min(total, fail_after[0])
            fail_after[0] -= limit
            return fp.write(raw[:limit])
        written = fp.write(raw)
        return written // sz if sz else 0

    def _kfile_seek(handle, off, whence):
        entry = open_streams.get(handle)
        if entry is None:
            return -1
        try:
            entry[0].seek(off, whence)
            return 0
        except OSError:
            return -1

    def _kfile_tell(handle):
        entry = open_streams.get(handle)
        if entry is None:
            return -1
        return entry[0].tell()

    def _kfile_flush(handle):
        entry = open_streams.get(handle)
        if entry is None:
            return -1
        try:
            entry[0].flush()
            return 0
        except OSError:
            return -1

    def _set_fail_after(val):
        fail_after[0] = val

    ops = _FsHostOps(
        _FsHostOps._fields_[0][1](_kopen),
        _FsHostOps._fields_[1][1](_kclose),
        _FsHostOps._fields_[2][1](_kread),
        _FsHostOps._fields_[3][1](_kseek),
        _FsHostOps._fields_[4][1](_kstat),
        _FsHostOps._fields_[5][1](_kunlink),
        _FsHostOps._fields_[6][1](_kmkdir),
        _FsHostOps._fields_[7][1](_krmdir),
        _FsHostOps._fields_[8][1](_kfile_open),
        _FsHostOps._fields_[9][1](_kfile_close),
        _FsHostOps._fields_[10][1](_kfile_read),
        _FsHostOps._fields_[11][1](_kfile_write),
        _FsHostOps._fields_[12][1](_kfile_seek),
        _FsHostOps._fields_[13][1](_kfile_tell),
        _FsHostOps._fields_[14][1](_kfile_flush),
        _FsHostOps._fields_[15][1](_set_fail_after),
    )

    dll = ctypes.CDLL(str(dll_path))
    dll.fs_test_run_all.argtypes = [ctypes.POINTER(_FsHostOps)]
    dll.fs_test_run_all.restype = ctypes.c_int
    try:
        rc = dll.fs_test_run_all(ctypes.byref(ops))
    finally:
        for real_fd in list(open_fds.values()):
            try:
                os.close(real_fd)
            except OSError:
                pass
        for fp, _ in list(open_streams.values()):
            try:
                fp.close()
            except OSError:
                pass
        # Unload DLL on Windows so the temp work folder can be cleaned up cleanly.
        if os.name == 'nt':
            try:
                ctypes.windll.kernel32.FreeLibrary(ctypes.c_void_p(dll._handle))
            except Exception:
                pass
    if rc != 0:
        raise RuntimeError(f'Native fs.c verification failed at check #{rc}')
    return (
        'PASS: bundled reads, /data/RB4DX/override/ precedence & fallback, legacy paths, '
        'safe normalization, COW, persistence, interrupted index writes, checksum recovery, '
        f'tombstones, rename, handle separation, normal file behavior.\nIsolated fixture: {root_path}\n'
    )


def run_verify_fs(work_root=ROOT, clang_exe=None):
    work_root = Path(work_root)
    source = work_root / 'static/fs.c'
    copy = work_root / 'static/verification/fs_under_test.c'
    shutil.copyfile(source, copy)
    assert copy.read_bytes() == source.read_bytes()

    if clang_exe is None:
        clang_exe, _ = resolve_llvm_bin(work_root=work_root)
    compile_cmd, link_cmd, dll_path = build_verify_compile_commands(clang_exe, work_root=work_root)
    creation = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    subprocess.run(compile_cmd, cwd=str(work_root), check=True, creationflags=creation)
    subprocess.run(link_cmd, cwd=str(work_root), check=True, creationflags=creation)

    with tempfile.TemporaryDirectory(prefix='rb4dx-fs-') as fixture_dir:
        output_text = _execute_fs_dll(dll_path, fixture_dir)
    (work_root / 'static/verification/output.txt').write_text(output_text, encoding='utf-8')
    print(output_text, end='', flush=True)
    report = {
        'source_sha256': hashlib.sha256(source.read_bytes()).hexdigest(),
        'result': 'passed',
        'scope': 'exact C filesystem logic compiled natively with portable LLVM 18.1.8 and isolated Windows host shim with injected short index write; not PS5 API execution',
    }
    (work_root / 'static/fs-verification.json').write_text(json.dumps(report, indent=2))
    return report


def main():
    run_verify_fs(work_root=ROOT)


if __name__ == '__main__':
    main()
