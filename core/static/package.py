"""Build the staged update against the user's base, keeping the build log."""
from pathlib import Path
import hashlib
import json
import os
import struct
import subprocess
import xml.etree.ElementTree as ET
from datetime import datetime,timezone

ROOT=Path(__file__).resolve().parents[1]


def read_sfo(path):
    data=Path(path).read_bytes()
    magic,_,keys,values,count=struct.unpack_from('<4sIIII',data,0)
    assert magic==b'\0PSF'
    result={}
    for i in range(count):
        key,fmt,length,_,value=struct.unpack_from('<HHIII',data,20+i*16)
        name=data[keys+key:].split(b'\0',1)[0].decode('ascii',errors='replace')
        raw=data[values+value:values+value+length]
        result[name]=raw.rstrip(b'\0').decode('utf-8',errors='replace') if fmt==0x204 else raw.hex()
    return result


SUPPORTED_TITLE_IDS={'CUSA02084','CUSA02901'}


def validate_staged_sfo(sfo_path,package_mode='patch'):
    values=read_sfo(sfo_path)
    if package_mode=='app':
        if values.get('CATEGORY')!='gd' or values.get('VERSION')!='02.21' or values.get('TITLE_ID') not in SUPPORTED_TITLE_IDS:
            raise RuntimeError(
                f"Staged param.sfo has TITLE_ID={values.get('TITLE_ID')!r}, CATEGORY={values.get('CATEGORY')!r}, "
                f"APP_VER={values.get('APP_VER')!r}, VERSION={values.get('VERSION')!r}; "
                "standalone img_create (pkg_ps4_app) and verify_package.py require CUSA02084/CUSA02901 CATEGORY='gd' and VERSION='02.21'."
            )
        return values
    if values.get('CATEGORY')!='gp' or values.get('APP_VER')!='02.21' or values.get('TITLE_ID') not in SUPPORTED_TITLE_IDS:
        raise RuntimeError(
            f"Staged param.sfo has TITLE_ID={values.get('TITLE_ID')!r}, CATEGORY={values.get('CATEGORY')!r}, "
            f"APP_VER={values.get('APP_VER')!r}; img_create (pkg_ps4_patch) and verify_package.py "
            "strictly require a CUSA02084/CUSA02901 update PKG with CATEGORY='gp' and APP_VER='02.21'."
        )
    return values


def validate_staged_patch_sfo(sfo_path):
    return validate_staged_sfo(sfo_path,package_mode='patch')


def output_pkg_name(sfo_values):
    content_id=sfo_values.get('CONTENT_ID','UP8802-CUSA02084_00-ROCKBAND4PS40000')
    app_ver=sfo_values.get('APP_VER','02.21').replace('.','')
    version=sfo_values.get('VERSION','01.00').replace('.','')
    return f'{content_id}-A{app_ver}-V{version}.pkg'


DISALLOWED_GP4_TARGETS={
    'sce_sys/license.dat','sce_sys/license.info',
    'sce_sys/playgo-chunk.dat','sce_sys/playgo-chunk.sha',
    'sce_sys/playgo-manifest.xml','sce_sys/psreserved.dat',
}


def validate_gp4_targets(targets,expected_asset_count,package_mode='patch'):
    assert 'eboot.bin' in targets and sum(x.startswith('RB4DX/') for x in targets)==expected_asset_count
    assert not any(x.endswith('.gp4') for x in targets)
    forbidden=[x for x in targets if x in DISALLOWED_GP4_TARGETS]
    assert not forbidden,f'Disallowed auto-generated sce_sys entries in GP4: {forbidden}'
    if package_mode=='app':
        assert 'sce_sys/keystone' in targets,'Standalone pkg_ps4_app GP4 must include sce_sys/keystone'
        assert not any(x=='sce_sys/changeinfo/changeinfo.xml' or x.startswith('sce_sys/changeinfo/') for x in targets), (
            'Standalone pkg_ps4_app GP4 must not include sce_sys/changeinfo/'
        )
        if 'sce_sys/pronunciation.xml' in targets:
            assert 'sce_sys/pronunciation.sig' in targets, (
                'Standalone pkg_ps4_app GP4 must include sce_sys/pronunciation.sig alongside pronunciation.xml'
            )
    else:
        assert not any(x.endswith('keystone') for x in targets)


def build_img_create_command(tool,tmp,project,dist,keep_redundant_files=False,package_mode='patch'):
    command=[str(tool),'img_create','--no_progress_bar','--tmp_path',str(tmp),'--oformat','pkg']
    if package_mode!='app' and not keep_redundant_files:
        command.append('--delete_redundant_file')
    command.extend([str(project),str(dist)])
    return command


def main():
    report=json.loads((ROOT/'static/build-report.json').read_text())
    assert report['two_builds_identical'] and (ROOT/'static/binary-audit.json').is_file()
    config=json.loads((ROOT/'config.json').read_text())
    package_mode=config.get('package_mode','patch')
    stage=ROOT/'staging/stock-update';project=ROOT/'staging/RB4DX-static.gp4'
    sfo_values=validate_staged_sfo(stage/'sce_sys/param.sfo',package_mode=package_mode)
    assert hashlib.sha256((stage/'eboot.bin').read_bytes()).hexdigest()==report['output_sha256']
    xml=ET.parse(project).getroot()
    expected_volume='pkg_ps4_app' if package_mode=='app' else 'pkg_ps4_patch'
    assert xml.findtext('volume/volume_type')==expected_volume
    package=xml.find('volume/package')
    base=None
    if package_mode!='app':
        base=(project.parent/package.attrib['app_path'].replace('\\','/')).resolve()
        expected_base=Path(config['base_pkg'])
        assert base==expected_base.resolve() and base.is_file()
    targets=[x.attrib['targ_path'] for x in xml.findall('files/file')]
    asset_count=len(json.loads((ROOT/'stock/assets-manifest.json').read_text()))
    validate_gp4_targets(targets,asset_count,package_mode=package_mode)
    tool=Path(config['packager'])
    dist=ROOT/'dist';dist.mkdir(exist_ok=True)
    tmp=ROOT/'staging/pkg-tmp';tmp.mkdir(exist_ok=True)
    keep_redundant=package_mode=='app' or bool(config.get('keep_redundant_files')) or os.environ.get('RB4DX_KEEP_REDUNDANT_FILES','').strip().lower() in {'1','true','yes','on'}
    command=build_img_create_command(tool,tmp,project,dist,keep_redundant_files=keep_redundant,package_mode=package_mode)
    out_name=output_pkg_name(sfo_values)
    metadata={'command':command,'package_mode':package_mode,'output_name':out_name,
              'tool_sha256':hashlib.sha256(tool.read_bytes()).hexdigest(),
              'input_base':str(base) if base is not None else None,'static_eboot_sha256':report['output_sha256'],
              'delete_redundant_file':package_mode!='app' and not keep_redundant,
              'asset_count':asset_count,'status':'build started'}
    target=dist/out_name
    if target.exists():
        archived=target.with_suffix('.pkg.previous-'+datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ'))
        assert target.resolve().parent==dist.resolve() and not archived.exists()
        target.rename(archived)
        metadata['previous_output_renamed_to']=str(archived)
    (ROOT/'static/package-status.json').write_text(json.dumps(metadata,indent=2))
    with (ROOT/'staging/img-create.log').open('wb') as log:
        p=subprocess.run(command,cwd=tool.parent,stdout=log,stderr=subprocess.STDOUT,
                         creationflags=0x08000000 if os.name=='nt' else 0)
    if p.returncode==0 and not target.is_file():
        cid=sfo_values.get('CONTENT_ID','UP8802-CUSA02084_00-ROCKBAND4PS40000')
        pkgs=sorted(dist.glob(f'{cid}-*.pkg'))
        if len(pkgs)==1:
            metadata['output_name']=pkgs[0].name
    metadata['exit_code']=p.returncode
    metadata['status']='built; validation pending' if p.returncode==0 else 'build failed; see log'
    (ROOT/'static/package-status.json').write_text(json.dumps(metadata,indent=2))
    print(metadata['status'],flush=True)
    print((ROOT/'staging/img-create.log').read_text(errors='replace')[-10000:])
    p.check_returncode()

if __name__=='__main__':main()
