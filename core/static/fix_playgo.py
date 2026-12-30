"""Match GP4 logical PlayGo chunks to base_pkg (0x1003 manifest or 0x1001 plgo), falling back to 1 chunk."""
from pathlib import Path
import json
import struct
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
MANAGED_FILES = {
    'sce_sys/about/right.sprx', 'sce_sys/app/playgo-chunk.dat', 'sce_sys/origin-deltainfo.dat',
    'sce_sys/icon0.dds', 'sce_sys/pic0.dds', 'sce_sys/pic1.dds', 'sce_sys/pronunciation.sig',
    'sce_sys/npbind.dat', 'sce_sys/license.dat', 'sce_sys/license.info',
    'sce_sys/playgo-chunk.dat', 'sce_sys/playgo-chunk.sha', 'sce_sys/playgo-manifest.xml',
    'sce_sys/psreserved.dat', 'sce_discmap.plt', 'sce_discmap_patch.plt',
}


def _read_pkg_entries(base_pkg_path, wanted_ids):
    path = Path(base_pkg_path)
    found = {}
    if not path.is_file():
        return found
    size = path.stat().st_size
    with path.open('rb') as stream:
        header = stream.read(0x40)
        if len(header) < 0x40 or header[:4] != b'\x7fCNT':
            return found
        entry_count = struct.unpack_from('>I', header, 0x10)[0]
        table_offset = struct.unpack_from('>I', header, 0x18)[0]
        if entry_count == 0 or table_offset + entry_count * 32 > size:
            return found
        stream.seek(table_offset)
        table = stream.read(entry_count * 32)
        for i in range(entry_count):
            eid, _, _, _, data_off, data_sz = struct.unpack_from('>IIIIII', table, i * 32)
            if eid in wanted_ids and data_sz > 0 and data_off + data_sz <= size:
                stream.seek(data_off)
                found[eid] = stream.read(data_sz)
    return found


def _parse_playgo_manifest(xml_bytes):
    try:
        text = xml_bytes.decode('utf-8-sig', errors='strict')
        root = ET.fromstring(text)
    except (UnicodeDecodeError, ET.ParseError):
        return None
    info = root.find('volume/chunk_info')
    if info is None:
        return None
    try:
        chunk_count = int(info.attrib.get('chunk_count', '0'))
    except ValueError:
        return None
    if chunk_count < 1:
        return None
    scenario = info.find('scenarios/scenario')
    initial_chunk_count = chunk_count
    if scenario is not None and scenario.attrib.get('initial_chunk_count'):
        try:
            parsed_initial = int(scenario.attrib['initial_chunk_count'])
            if 1 <= parsed_initial <= chunk_count:
                initial_chunk_count = parsed_initial
        except ValueError:
            pass
    return {'chunk_count': chunk_count, 'initial_chunk_count': initial_chunk_count, 'source': 'playgo-manifest.xml'}


def _parse_playgo_chunk_dat(data):
    if len(data) < 0x10 or data[:4] != b'plgo':
        return None
    _, _, _, _, chunk_count, _, scenario_count = struct.unpack_from('<4sHHHHHH', data, 0)
    if chunk_count < 1:
        return None
    initial_chunk_count = chunk_count
    if scenario_count >= 1 and len(data) >= 0xe8:
        scen_off, scen_sz = struct.unpack_from('<II', data, 0xe0)
        if scen_sz >= 0x18 and scen_off + 0x18 <= len(data):
            parsed_initial = struct.unpack_from('<H', data, scen_off + 0x14)[0]
            if 1 <= parsed_initial <= chunk_count:
                initial_chunk_count = parsed_initial
    return {'chunk_count': chunk_count, 'initial_chunk_count': initial_chunk_count, 'source': 'playgo-chunk.dat'}


def read_base_playgo(base_pkg_path):
    entries = _read_pkg_entries(base_pkg_path, {0x1001, 0x1003})
    if 0x1003 in entries:
        parsed = _parse_playgo_manifest(entries[0x1003])
        if parsed is not None:
            return parsed
    if 0x1001 in entries:
        parsed = _parse_playgo_chunk_dat(entries[0x1001])
        if parsed is not None:
            return parsed
    return {'chunk_count': 1, 'initial_chunk_count': 1, 'source': 'fallback-single-chunk'}


def patch_gp4(gp4_path, playgo, package_mode='patch'):
    chunk_count = max(1, int(playgo['chunk_count']))
    initial_chunk_count = min(chunk_count, max(1, int(playgo['initial_chunk_count'])))
    chunk_range = '0' if chunk_count == 1 else f'0-{chunk_count - 1}'
    tree = ET.parse(gp4_path)
    root = tree.getroot()
    info = root.find('volume/chunk_info')
    info.set('chunk_count', str(chunk_count))
    chunks = info.find('chunks')
    chunks.clear()
    for i in range(chunk_count):
        ET.SubElement(chunks, 'chunk', {'id': str(i), 'layer_no': '0', 'label': f'Chunk #{i}'})
    scenario = info.find('scenarios/scenario')
    scenario.text = chunk_range
    scenario.set('initial_chunk_count', str(initial_chunk_count))
    for file in root.findall('files/file'):
        file.set('chunks', chunk_range)
    managed = set(MANAGED_FILES)
    removed_sys_dirs = {'about', 'app'}
    if package_mode == 'app':
        # Full pkg_ps4_app packages require pronunciation.sig alongside pronunciation.xml
        # and forbid patch-only changeinfo/.
        managed.discard('sce_sys/pronunciation.sig')
        managed.add('sce_sys/changeinfo/changeinfo.xml')
        removed_sys_dirs.add('changeinfo')
    files = root.find('files')
    for file in list(files):
        targ = file.attrib.get('targ_path')
        if targ in managed:
            files.remove(file)
        elif targ == 'sce_sys/keystone' and 'pfs_compression' in file.attrib:
            del file.attrib['pfs_compression']
    sysdir = next((d for d in root.findall('rootdir/dir') if d.attrib.get('targ_name') == 'sce_sys'), None)
    if sysdir is not None:
        for directory in list(sysdir):
            if directory.attrib.get('targ_name') in removed_sys_dirs:
                sysdir.remove(directory)
    ET.indent(tree, space='  ')
    tree.write(gp4_path, encoding='utf-8', xml_declaration=True)
    return {'chunk_count': chunk_count, 'initial_chunk_count': initial_chunk_count, 'chunk_range': chunk_range}


def select_playgo_source(config):
    if config.get('package_mode') == 'app':
        return config['update_pkg']
    return config['base_pkg']


def main():
    config = json.loads((ROOT / 'config.json').read_text(encoding='utf-8'))
    package_mode = config.get('package_mode', 'patch')
    playgo = read_base_playgo(select_playgo_source(config))
    applied = patch_gp4(ROOT / 'staging/RB4DX-static.gp4', playgo, package_mode=package_mode)
    print(
        f"GP4 preserves {applied['chunk_count']} logical chunk(s) "
        f"(range {applied['chunk_range']}, initial {applied['initial_chunk_count']}, source {playgo['source']})."
    )


if __name__ == '__main__':
    main()
