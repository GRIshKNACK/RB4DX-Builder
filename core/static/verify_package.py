from pathlib import Path
import hashlib
import json
import os
import re
import struct
import subprocess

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

def run_pkgtool(*args,pkgtool=None):
    binary=Path(pkgtool) if pkgtool is not None else _resolve_pkgtool(
        json.loads((ROOT/'config.json').read_text(encoding='utf-8')) if (ROOT/'config.json').is_file() else None
    )
    creation=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0
    result=subprocess.run([str(binary),*(str(a) for a in args)],cwd=str(ROOT),
                          stdout=subprocess.PIPE,stderr=subprocess.STDOUT,creationflags=creation)
    if result.returncode:
        (ROOT/'staging/verification-tool-failure.log').write_bytes(result.stdout)
        print(result.stdout.decode(errors='replace')[-6000:],flush=True)
        result.check_returncode()
    return result

def sfo_values(data):
    magic,version,keys,values,count=struct.unpack_from('<4sIIII',data)
    assert magic==b'\0PSF'
    result={}
    for i in range(count):
        key,fmt,length,maxlength,value=struct.unpack_from('<HHIII',data,20+i*16)
        name=data[keys+key:].split(b'\0')[0].decode()
        raw=data[values+value:values+value+length]
        result[name]=raw.rstrip(b'\0').decode(errors='replace') if fmt==0x204 else raw.hex()
    return result

SUPPORTED_CONTENT_IDS={
    'UP8802-CUSA02084_00-ROCKBAND4PS40000',
    'EP8802-CUSA02901_00-ROCKBAND4PS40000',
}
SUPPORTED_TITLE_IDS={'CUSA02084','CUSA02901'}


def validate_pkg_header(header,pkg_size,package_mode='patch'):
    assert header[:4]==b'\x7fCNT'
    assert int.from_bytes(header[0x430:0x438],'big')==pkg_size
    assert header[0x40:0x64].decode() in SUPPORTED_CONTENT_IDS
    content_type=int.from_bytes(header[0x74:0x78],'big');flags=int.from_bytes(header[0x78:0x7c],'big')
    if package_mode=='app':
        assert content_type==0x1a and not (flags&(0x00100000|0x40000000))
    else:
        assert content_type==0x1e or (content_type==0x1a and flags&(0x00100000|0x40000000))


def validate_packaged_sfo(values,package_mode='patch'):
    assert values['TITLE_ID'] in SUPPORTED_TITLE_IDS
    if package_mode=='app':
        assert values['CATEGORY']=='gd' and values['VERSION']=='02.21'
    else:
        assert values['CATEGORY']=='gp' and values['APP_VER']=='02.21'


def main():
    status=json.loads((ROOT/'static/package-status.json').read_text());assert status['exit_code']==0
    package_mode=status.get('package_mode','patch')
    output_name=status.get('output_name',NAME)
    pkg=ROOT/'dist'/output_name
    with pkg.open('rb') as file:header=file.read(0x438)
    validate_pkg_header(header,pkg.stat().st_size,package_mode=package_mode)
    tool=Path(json.loads((ROOT/'config.json').read_text())['packager'])
    temp=ROOT/'staging/verify-tmp';temp.mkdir(exist_ok=True)
    with (ROOT/'staging/img-verify.log').open('wb') as log:
        p=subprocess.run([str(tool),'img_verify','--passcode','0'*32,'--integrity_check','on',
                          '--no_progress_bar','--tmp_path',str(temp),str(pkg)],cwd=tool.parent,
                         stdout=log,stderr=subprocess.STDOUT,creationflags=0x08000000 if os.name=='nt' else 0)
    format_note=None
    if p.returncode:
        detail=(ROOT/'staging/img-verify.log').read_text(errors='replace')
        known='Format of the TRP file is not valid. (trophy00.trp, TROPCONF.SFM: Access error)'
        assert known in detail and re.search(r'Number of Error\(s\)\s*:\s*1\b',detail),detail[-6000:]
        baseline=Path(json.loads((ROOT/'config.json').read_text())['update_pkg'])
        with (ROOT/'staging/original-format-verify.log').open('wb') as log:
            subprocess.run([str(tool),'img_verify','--passcode','0'*32,'--integrity_check','off',
                            '--no_progress_bar','--tmp_path',str(temp),str(baseline)],cwd=tool.parent,
                           stdout=log,stderr=subprocess.STDOUT,creationflags=0x08000000 if os.name=='nt' else 0)
        original_detail=(ROOT/'staging/original-format-verify.log').read_text(errors='replace')
        assert known in original_detail,'The trophy access error was not reproduced in the stock input'
        format_note='The unchanged stock trophy has an encrypted TROPCONF.SFM access error in the full format checker; reproduced in the stock package.'
        with (ROOT/'staging/container-integrity-verify.log').open('wb') as log:
            p=subprocess.run([str(tool),'img_verify','--passcode','0'*32,'--format_check','off',
                              '--integrity_check','on','--no_progress_bar','--tmp_path',str(temp),str(pkg)],
                             cwd=tool.parent,stdout=log,stderr=subprocess.STDOUT,
                             creationflags=0x08000000 if os.name=='nt' else 0)
    print('Package container integrity verifier exit:',p.returncode,flush=True);p.check_returncode()
    assets=json.loads((ROOT/'stock/assets-manifest.json').read_text())
    files={'RB4DX/'+name:metadata for name,metadata in assets.items()}
    recovered=json.loads((ROOT/'static/original-game-recovery.json').read_text())
    # These map files are regenerated by the packager; runtime game files must
    # match the original input, independently of the earlier extraction.
    generated={'sce_discmap.plt','sce_discmap_patch.plt'}
    original_files={name:metadata for name,metadata in recovered['files'].items() if name not in generated}
    assert 'main_ps4.hdr' in original_files and 'main_ps4_0.ark' in original_files
    files.update(original_files)
    binary=ROOT/'static/build1/eboot.bin'
    files['eboot.bin']={'size':binary.stat().st_size,'sha256':hashlib.sha256(binary.read_bytes()).hexdigest()}
    keystone_sha=None
    if package_mode=='app':
        keystone_info=json.loads((ROOT/'stock/keystone.json').read_text())
        assert keystone_info['size']==96
        keystone_sha=keystone_info['sha256']
        files['sce_sys/keystone']={'size':keystone_info['size'],'sha256':keystone_sha}
    manifest=ROOT/'static/package-file-manifest.json';manifest.write_text(json.dumps({'files':files},indent=2))
    pkgtool=_resolve_pkgtool(json.loads((ROOT/'config.json').read_text(encoding='utf-8')))
    result=run_pkgtool('pkg_verifyfiles','dist/'+output_name,'static/package-file-manifest.json',pkgtool=pkgtool)
    (ROOT/'staging/packaged-files-verify.log').write_bytes(result.stdout);print(result.stdout.decode(errors='replace'),flush=True)
    entries=run_pkgtool('pkg_listentries','dist/'+output_name,pkgtool=pkgtool).stdout.decode(errors='replace')
    line=next(line for line in entries.splitlines() if line.rstrip().endswith('PARAM_SFO'))
    index=re.search(r'\s(\d+)\s+PARAM_SFO\s*$',line).group(1)
    run_pkgtool('pkg_extractentry','dist/'+output_name,index,'staging/packaged-param.sfo',pkgtool=pkgtool)
    values=sfo_values((ROOT/'staging/packaged-param.sfo').read_bytes())
    validate_packaged_sfo(values,package_mode=package_mode)
    for label,filename in [('NPBIND_DAT','npbind.dat'),('NPTITLE_DAT','nptitle.dat')]:
        row=next(line for line in entries.splitlines() if line.rstrip().endswith(label))
        index=row.split()[3]
        run_pkgtool('pkg_extractentry','--passcode','0'*32,
            'dist/'+output_name,index,'staging/verified-'+filename,pkgtool=pkgtool)
        assert (ROOT/('staging/verified-'+filename)).read_bytes()==(ROOT/'stock'/filename).read_bytes(),label
    binding=(ROOT/'staging/verified-npbind.dat').read_bytes()
    assert binding[:4]==bytes.fromhex('d294a018') and len(binding)==532
    assert hashlib.sha1(binding[:-20]).digest()==binding[-20:]
    assert b'NPWR09056_00' in binding
    trophy_line=next(line for line in entries.splitlines() if line.rstrip().endswith('TROPHY__TROPHY00_TRP'))
    trophy_index=re.search(r'\s(\d+)\s+TROPHY__TROPHY00_TRP\s*$',trophy_line).group(1)
    run_pkgtool('pkg_extractentry','dist/'+output_name,trophy_index,'staging/packaged-trophy.trp',pkgtool=pkgtool)
    original_trophy=ROOT/'staging/stock-update/sce_sys/trophy/trophy00.trp'
    assert hashlib.sha256((ROOT/'staging/packaged-trophy.trp').read_bytes()).digest()==hashlib.sha256(original_trophy.read_bytes()).digest()
    with pkg.open('rb') as file:sha=hashlib.file_digest(file,'sha256').hexdigest()
    report={'path':str(pkg),'output_name':output_name,'package_mode':package_mode,
            'size':pkg.stat().st_size,'sha256':sha,'integrity_verifier':'passed',
            'packaged_file_hashes_verified':len(files),'eboot_sha256':files['eboot.bin']['sha256'],
            'original_game_files_hashes_verified':len(original_files),
            'npbind_original_sha1_footer_verified':True,'np_communication_id':'NPWR09056_00',
            'npbind_sha256':hashlib.sha256(binding).hexdigest(),
            'original_trophy_hash_verified':True,'format_checker_note':format_note,
            'sfo':{key:values[key] for key in ['TITLE_ID','CATEGORY','APP_VER','VERSION','CONTENT_ID']},
            'console_test':'not installed or tested'}
    if package_mode=='app':
        report['keystone_verified']=True
        report['keystone_sha256']=keystone_sha
    (ROOT/'static/package-verification.json').write_text(json.dumps(report,indent=2))
    status['status']='built; container integrity and packaged payload hashes verified; stock trophy format exception documented'
    (ROOT/'static/package-status.json').write_text(json.dumps(status,indent=2))
    print(json.dumps(report,indent=2))

if __name__=='__main__':main()
