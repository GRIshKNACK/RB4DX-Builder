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

def main():
    config=json.loads((ROOT/'config.json').read_text(encoding='utf-8'))
    pkgtool=_resolve_pkgtool(config)
    status_path=ROOT/'static/package-status.json'
    output_name=json.loads(status_path.read_text()).get('output_name',NAME) if status_path.is_file() else NAME
    original=config['update_pkg']
    entries=run_pkgtool(pkgtool,'pkg_listentries',original).decode(errors='replace')
    indexes={line.split()[-1]:line.split()[3] for line in entries.splitlines() if line.startswith('0x')}
    for label,filename in [('NPBIND_DAT','npbind.dat'),('NPTITLE_DAT','nptitle.dat')]:
        run_pkgtool(pkgtool,'pkg_extractentry','--passcode','0'*32,original,indexes[label],'stock/'+filename)
    binding=(ROOT/'stock/npbind.dat').read_bytes()
    assert len(binding)==532 and binding[:4]==bytes.fromhex('d294a018')
    assert hashlib.sha1(binding[:-20]).digest()==binding[-20:]
    assert b'NPWR09056_00' in binding
    current_entries=run_pkgtool(pkgtool,'pkg_listentries','dist/'+output_name).decode(errors='replace')
    current_index=next(line.split()[3] for line in current_entries.splitlines() if line.rstrip().endswith('NPBIND_DAT'))
    run_pkgtool(pkgtool,'pkg_extractentry','--passcode','0'*32,'dist/'+output_name,current_index,'staging/current-npbind.dat')
    current=(ROOT/'staging/current-npbind.dat').read_bytes()
    if current==binding:
        print('Original NP binding already present and SHA1 footer verified')
        return
    assert not any(current),'Refusing to replace an unrecognized nonempty NP binding'
    result=run_pkgtool(pkgtool,'pkg_restorenpbind','dist/'+output_name,'stock/npbind.dat')
    report=json.loads(result)
    (ROOT/'static/npbind-build-repair.json').write_text(json.dumps(report,indent=2))
    print('Restored original NP binding and outer metadata digests; package validation follows',flush=True)

if __name__=='__main__':main()
