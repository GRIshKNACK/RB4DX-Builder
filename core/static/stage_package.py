"""Stage the verified executable and bundled assets in an update GP4 project."""
from pathlib import Path
import hashlib
import json
import os
import shutil
import subprocess

ROOT=Path(__file__).resolve().parents[1]
DISALLOWED_SCE_SYS_FILES=(
    'license.dat','license.info','playgo-chunk.dat','playgo-chunk.sha','playgo-manifest.xml','psreserved.dat',
)
STANDALONE_DISALLOWED_SCE_SYS_FILES=(
    'changeinfo/changeinfo.xml',
)


def prune_disallowed_sce_sys(stage_dir,archive_dir,package_mode='patch'):
    sce_sys=Path(stage_dir)/'sce_sys'
    archive_dir=Path(archive_dir)
    moved=[]
    if not sce_sys.is_dir():
        return moved
    disallowed=list(DISALLOWED_SCE_SYS_FILES)
    if package_mode=='app':
        disallowed.extend(STANDALONE_DISALLOWED_SCE_SYS_FILES)
    for rel in disallowed:
        source=sce_sys/rel
        if source.is_file():
            target=archive_dir/rel
            target.parent.mkdir(parents=True,exist_ok=True)
            source.replace(target)
            moved.append(rel)
    if package_mode=='app':
        changeinfo_dir=sce_sys/'changeinfo'
        if changeinfo_dir.is_dir() and not any(changeinfo_dir.iterdir()):
            changeinfo_dir.rmdir()
    return moved


def build_gp4_create_command(tool,project,base_pkg=None,package_mode='patch',content_id='UP8802-CUSA02084_00-ROCKBAND4PS40000'):
    if package_mode=='app':
        return [str(tool),'gp4_proj_create','--volume_type','pkg_ps4_app',
                '--volume_ts','2021-11-27 06:00:00','--content_id',content_id,
                '--passcode','0'*32,'--storage_type','digital50',
                '--c_date','2021-11-27',str(project)]
    assert base_pkg,'pkg_ps4_patch requires base_pkg'
    return [str(tool),'gp4_proj_create','--volume_type','pkg_ps4_patch',
            '--volume_ts','2021-11-27 06:00:00','--content_id',content_id,
            '--passcode','0'*32,'--storage_type','digital25','--app_path',str(base_pkg),
            '--c_date','2021-11-27',str(project)]


def main():
    report=json.loads((ROOT/'static/build-report.json').read_text())
    assert report['two_builds_identical']
    assert (ROOT/'static/binary-audit.json').is_file()
    stage=ROOT/'staging/stock-update'
    assert not any(stage.glob('*.recovered')), 'An original game recovery is still in progress'
    originals=json.loads((ROOT/'static/original-game-recovery.json').read_text())['files']
    for name,metadata in originals.items():
        if name in {'sce_discmap.plt','sce_discmap_patch.plt'}:continue
        source=stage/name
        assert source.stat().st_size==metadata['size'],name
        with source.open('rb') as file:
            assert hashlib.file_digest(file,'sha256').hexdigest()==metadata['sha256'],name
    binary=ROOT/'static/build1/eboot.bin'
    assert hashlib.sha256(binary.read_bytes()).hexdigest()==report['output_sha256']
    prior=(stage/'eboot.bin').read_bytes()
    accepted={report['input_sha256'],report['output_sha256']}
    previous=ROOT/'static/package-status.json'
    if previous.exists():accepted.add(json.loads(previous.read_text()).get('static_eboot_sha256'))
    staged_status=ROOT/'staging/eboot-status.json'
    if staged_status.exists():accepted.add(json.loads(staged_status.read_text()).get('sha256'))
    assert hashlib.sha256(prior).hexdigest() in accepted
    shutil.copyfile(binary,stage/'eboot.bin')
    staged_status.write_text(json.dumps({'sha256':report['output_sha256']},indent=2))
    assets=ROOT/'assets'
    manifest=json.loads((ROOT/'stock/assets-manifest.json').read_text())
    for relative,metadata in manifest.items():
        source=assets/relative
        with source.open('rb') as f:assert hashlib.file_digest(f,'sha256').hexdigest()==metadata['sha256']
        destination=stage/'RB4DX'/relative
        destination.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(source,destination)
    # The extracted control project and SDK-generated sce_sys files are not GP4 inputs.
    extracted=stage/'Project.gp4'
    if extracted.exists():
        destination=ROOT/'staging/extracted-project.gp4'
        assert destination.resolve().is_relative_to(ROOT.resolve())
        extracted.replace(destination)
    config=json.loads((ROOT/'config.json').read_text())
    package_mode=config.get('package_mode','patch')
    prune_disallowed_sce_sys(stage,ROOT/'stock/generated-metadata',package_mode=package_mode)
    tool=Path(config['packager'])
    project=ROOT/'staging/RB4DX-static.gp4'
    creation=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0
    if not project.exists():
        base=Path(config['base_pkg']) if config.get('base_pkg') else None
        content_id=config.get('content_id','UP8802-CUSA02084_00-ROCKBAND4PS40000')
        subprocess.run(build_gp4_create_command(tool,project,base_pkg=base,package_mode=package_mode,content_id=content_id),
                       cwd=tool.parent,check=True,creationflags=creation)
    log=bytearray()
    for entry in sorted(stage.iterdir()):
        p=subprocess.run([str(tool),'gp4_file_add','--force','--pfs_compression','enable',str(entry),entry.name,str(project)],cwd=tool.parent,
                         stdout=subprocess.PIPE,stderr=subprocess.STDOUT,creationflags=creation)
        log.extend(p.stdout)
        (ROOT/'staging/gp4-file-add.log').write_bytes(log)
        if p.returncode:
            print(p.stdout.decode(errors='replace')[-6000:])
            p.check_returncode()
    print(f'Staged {len(manifest)} assets and static eboot; GP4: {project}')

if __name__=='__main__':main()
