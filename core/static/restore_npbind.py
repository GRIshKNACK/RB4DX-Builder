"""Keep the matching game's original NP title/trophy binding in SDK-built updates."""
from pathlib import Path
import hashlib,json,os,subprocess
ROOT=Path(__file__).resolve().parents[1]
NAME='UP8802-CUSA02084_00-ROCKBAND4PS40000-A0221-V0100.pkg'

def _resolve_pkgtool(config=None):
    configured=(config or {}).get('pkgtool')
    if configured and Path(configured).is_file():
        return Path(configured)
    local_exe=ROOT/'bin/pkgtool/PkgTool.Local.exe'
    if local_exe.is_file():
        return local_exe
    raise RuntimeError(f'Native PkgTool.Local.exe not found (checked {configured!r} and {local_exe}).')

def run_pkgtool(pkgtool,*args):
    creation=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0
    return subprocess.check_output([str(pkgtool),*(str(a) for a in args)],cwd=str(ROOT),
                                   stderr=subprocess.STDOUT,creationflags=creation)

def validate_npbind_bytes(binding, source_label=''):
    """Validate an extracted 532-byte Rock Band 4 NPBIND_DAT and raise a clear diagnostic on mismatch."""
    src = f' from {source_label}' if source_label else ''
    magic = binding[:4].hex() if len(binding) >= 4 else binding.hex()
    if len(binding) != 532 or binding[:4] != bytes.fromhex('d294a018'):
        if binding and not any(binding):
            raise RuntimeError(
                f'Original NPBIND_DAT{src} is empty/all-zero ({len(binding)} bytes, magic 0x{magic}, expected 0xd294a018). '
                'This typically happens when an intermediate merged/repacked PKG did not restore its original npbind.dat before repacking.'
            )
        raise RuntimeError(
            f'Invalid original NPBIND_DAT{src}: expected 532 bytes starting with magic 0xd294a018 '
            f'(got {len(binding)} bytes, magic 0x{magic}).'
        )
    if hashlib.sha1(binding[:-20]).digest() != binding[-20:]:
        raise RuntimeError(f'Original NPBIND_DAT{src} failed SHA-1 footer verification.')
    if b'NPWR09056_00' not in binding:
        raise RuntimeError(f'Original NPBIND_DAT{src} does not contain expected trophy communication ID NPWR09056_00.')
    return binding


def _extract_np_entries(pkgtool, pkg_path):
    entries = run_pkgtool(pkgtool, 'pkg_listentries', pkg_path).decode(errors='replace')
    indexes = {line.split()[-1]: line.split()[3] for line in entries.splitlines() if line.startswith('0x')}
    for label, filename in [('NPBIND_DAT', 'npbind.dat'), ('NPTITLE_DAT', 'nptitle.dat')]:
        if label not in indexes:
            raise RuntimeError(f'Required PKG metadata entry {label} was not found in {pkg_path}.')
        run_pkgtool(pkgtool, 'pkg_extractentry', '--passcode', '0'*32, pkg_path, indexes[label], 'stock/' + filename)
    return (ROOT / 'stock/npbind.dat').read_bytes()


def main():
    config=json.loads((ROOT/'config.json').read_text(encoding='utf-8'))
    pkgtool=_resolve_pkgtool(config)
    status_path=ROOT/'static/package-status.json'
    output_name=json.loads(status_path.read_text()).get('output_name',NAME) if status_path.is_file() else NAME
    original=config['update_pkg']
    binding=_extract_np_entries(pkgtool, original)
    try:
        validate_npbind_bytes(binding, source_label=original)
    except RuntimeError as first_err:
        base_pkg = config.get('base_pkg')
        if base_pkg and Path(base_pkg).is_file():
            fallback_binding = _extract_np_entries(pkgtool, base_pkg)
            validate_npbind_bytes(fallback_binding, source_label=base_pkg)
            binding = fallback_binding
        else:
            raise first_err
    current_entries=run_pkgtool(pkgtool,'pkg_listentries','dist/'+output_name).decode(errors='replace')
    current_index=next(line.split()[3] for line in current_entries.splitlines() if line.rstrip().endswith('NPBIND_DAT'))
    run_pkgtool(pkgtool,'pkg_extractentry','--passcode','0'*32,'dist/'+output_name,current_index,'staging/current-npbind.dat')
    current=(ROOT/'staging/current-npbind.dat').read_bytes()
    if current==binding:
        print('Original NP binding already present and SHA1 footer verified')
        return
    if any(current):
        raise RuntimeError(
            f'Refusing to replace an unrecognized nonempty NPBIND_DAT in dist/{output_name} '
            f'(len={len(current)}, magic=0x{current[:4].hex()}).'
        )
    result=run_pkgtool(pkgtool,'pkg_restorenpbind','dist/'+output_name,'stock/npbind.dat')
    report=json.loads(result)
    (ROOT/'static/npbind-build-repair.json').write_text(json.dumps(report,indent=2))
    print('Restored original NP binding and outer metadata digests; package validation follows',flush=True)

if __name__=='__main__':main()
