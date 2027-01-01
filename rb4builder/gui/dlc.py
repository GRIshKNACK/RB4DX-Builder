"""Optional Rock Band 4 / PS4 DLC Merger (pkg_ps4_ac_data) backend."""
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
import csv
import json
import os
import re
import shutil
import struct
import subprocess
import uuid
import xml.etree.ElementTree as ET
from ..common import PKGTOOL_EXE, ROOT, pkgtool_command, run, sha256, write_json
from ..inputs import read_pkg_sfo
from ..pipeline import format_pkgtool_error

SONG_EXTENSIONS = {
    '.mogg', '.rbsong', '.mid', '.songdta_ps4', '.milo_ps4', '.png_ps4',
    '.lipsync_ps4', '.moggsong', '.bik', '.dta_dta_ps4', '.ark', '.hdr',
}
ENTITLEMENT_SIZE_THRESHOLD = 5 * 1024 * 1024  # 5 MiB


@dataclass
class DlcPkgItem:
    path: Path
    size: int
    title_id: str = ''
    content_id: str = ''
    title: str = ''
    artist: str = ''
    category: str = ''
    file_paths: list[str] = field(default_factory=list)
    song_shortnames: list[str] = field(default_factory=list)
    is_entitlement: bool = False
    entitlement_reason: str = ''
    duplicate_songs: list[str] = field(default_factory=list)
    duplicate_of: str = ''
    keep: bool = True
    error: str = ''


def detect_song_shortnames(file_paths):
    """Extract Rock Band 4 song folder shortnames from internal PKG paths."""
    shortnames = set()
    has_song_payload = False
    for raw in file_paths or []:
        norm = raw.replace('\\', '/').lstrip('/')
        lower = norm.lower()
        if lower.startswith('sce_sys/') or not norm:
            continue
        ext = Path(lower).suffix
        if ext in SONG_EXTENSIONS:
            has_song_payload = True
        parts = [p for p in norm.split('/') if p]
        for idx, part in enumerate(parts):
            if part.lower() in ('songs', 'songs_updates', 'dlc') and idx + 1 < len(parts):
                candidate = parts[idx + 1]
                if '.' not in candidate and candidate.lower() not in ('ps4', 'gen', 'meta'):
                    shortnames.add(candidate)
                    has_song_payload = True
                    break
        # Fallback: basename of .songdta_ps4 / .rbsong / .mogg when not under songs/<short>/
        if not shortnames and ext in ('.songdta_ps4', '.rbsong', '.mogg'):
            stem = Path(norm).stem
            if stem:
                shortnames.add(stem)
    return sorted(shortnames), has_song_payload


def is_rivals_expansion_cid(content_id):
    return 'RBEXPANSIONPACK1' in str(content_id or '').upper()


def read_pkg_container_info(pkg_path):
    """Read PS4 PKG header fields to detect pkg_ps4_ac_nodata (pfs_size == 0 or content_type == 0x1c)."""
    try:
        with Path(pkg_path).open('rb') as stream:
            header = stream.read(0x440)
        if len(header) < 0x420 or header[:4] != b'\x7fCNT':
            return {'valid': False, 'content_type': None, 'pfs_size': None, 'is_nodata': False}
        content_type = struct.unpack_from('>I', header, 0x74)[0]
        pfs_size = struct.unpack_from('>Q', header, 0x418)[0]
        # PS4 PKG content_type: 0x1b = ac_data (with extra data), 0x1c = ac_nodata (without extra data)
        is_nodata = (content_type == 0x1c) or (pfs_size == 0)
        return {
            'valid': True,
            'content_type': content_type,
            'pfs_size': pfs_size,
            'has_pfs_data': pfs_size > 0 and content_type != 0x1c,
            'is_nodata': is_nodata,
        }
    except OSError:
        return {'valid': False, 'content_type': None, 'pfs_size': None, 'is_nodata': False}


def parse_img_file_list_output(output):
    """Parse `orbis-pub-cmd.exe img_file_list` output (e.g. `Image0/songs/foo/bar.rbsong`)."""
    files = []
    for raw_line in (output or '').splitlines():
        line = raw_line.strip()
        if not line or line.startswith('[') or line in ('Image0', 'Sc0'):
            continue
        # Standard orbis-pub-cmd format: Image0/<path> or Sc0/<path>
        m_img = re.match(r'^(?:Image\d+|Sc\d+)/(.+)$', line)
        if m_img:
            rel = m_img.group(1).lstrip('/')
            if rel:
                files.append(rel)
            continue
        # Fallback for verbose listing format
        m_verb = re.search(r'(?:file|dir)\s+.*?([A-Za-z0-9_.\-/]+)\s*$', line)
        if m_verb:
            candidate = m_verb.group(1).lstrip('/')
            if '/' in candidate or '.' in candidate:
                files.append(candidate)
    return files


def classify_dlc_entries(sfo, file_paths, pkg_size, path=None, *,
                         has_pfs_data=None, is_nodata=False, passcode_error=False):
    """Classify a DLC PKG as mergeable song/data DLC, Rivals key, passcode-locked, or true unlocker."""
    path = Path(path) if path else Path('unknown.pkg')
    sfo = sfo or {}
    category = (sfo.get('CATEGORY') or '').strip().lower()
    title_id = (sfo.get('TITLE_ID') or '').strip()
    content_id = (sfo.get('CONTENT_ID') or '').strip()
    title = (sfo.get('TITLE') or '').strip()

    if category and category != 'ac':
        return DlcPkgItem(
            path=path, size=pkg_size, title_id=title_id, content_id=content_id,
            title=title, category=category, file_paths=list(file_paths or []),
            keep=False, error=f'Not a DLC PKG (CATEGORY={category!r}, expected "ac").',
        )

    shortnames, has_song_payload = detect_song_shortnames(file_paths)
    non_sys_files = [
        p for p in (file_paths or [])
        if p.replace('\\', '/').lstrip('/') and not p.replace('\\', '/').lstrip('/').lower().startswith('sce_sys/')
    ]

    # 1. Rivals Expansion entitlement key must always be installed separately on console
    if is_rivals_expansion_cid(content_id):
        return DlcPkgItem(
            path=path, size=pkg_size, title_id=title_id, content_id=content_id,
            title=title, category=category or 'ac', file_paths=list(file_paths or []),
            song_shortnames=shortnames, is_entitlement=True,
            entitlement_reason='Rivals Expansion key (RBEXPANSIONPACK1) — install separately on console; do not merge into song packs',
            keep=False,
        )

    # 2. Non-zero passcode on a real data PKG: report clearly instead of labeling as unlocker
    if passcode_error and (pkg_size > ENTITLEMENT_SIZE_THRESHOLD or has_pfs_data is True):
        return DlcPkgItem(
            path=path, size=pkg_size, title_id=title_id, content_id=content_id,
            title=title, category=category or 'ac', file_paths=list(file_paths or []),
            song_shortnames=shortnames, is_entitlement=False,
            keep=False, error='Passcode required / non-zero passcode',
        )

    # 3. True unlockers: pkg_ps4_ac_nodata / Additional Content without Extra Data, OR tiny <= 5 MiB with no song payload
    is_entitlement = False
    reason = ''
    if is_nodata or has_pfs_data is False:
        is_entitlement = True
        reason = 'Additional Content without Extra Data (pkg_ps4_ac_nodata)'
    elif pkg_size <= ENTITLEMENT_SIZE_THRESHOLD:
        if not non_sys_files:
            is_entitlement = True
            reason = f'Entitlement/unlocker PKG (no content files, {pkg_size // 1024} KiB)'
        elif not has_song_payload and not shortnames:
            is_entitlement = True
            reason = f'Entitlement/unlocker PKG (no song payload, {pkg_size // 1024} KiB)'
    # Large (> 5 MiB) ac PKGs with extra data are NEVER flagged as unlockers (including *PASS* mega-packs).

    return DlcPkgItem(
        path=path,
        size=pkg_size,
        title_id=title_id,
        content_id=content_id,
        title=title,
        category=category or 'ac',
        file_paths=list(file_paths or []),
        song_shortnames=shortnames,
        is_entitlement=is_entitlement,
        entitlement_reason=reason,
        keep=not is_entitlement,
    )


def resolve_dlc_duplicates(items):
    """Detect duplicate song shortnames across DLC PKGs and default duplicates to skip."""
    seen_song_owner = {}
    for item in items:
        item.duplicate_songs = []
        item.duplicate_of = ''
        if item.error or item.is_entitlement:
            item.keep = False
            continue
        dupes = []
        owners = []
        for song in item.song_shortnames:
            key = song.casefold()
            if key in seen_song_owner:
                dupes.append(song)
                owner = seen_song_owner[key]
                if owner not in owners:
                    owners.append(owner)
            else:
                seen_song_owner[key] = item.path.name
        if dupes:
            item.duplicate_songs = dupes
            item.duplicate_of = ', '.join(owners)
            # If every song in this PKG is already covered by an earlier PKG, default keep=False
            if len(dupes) == len(item.song_shortnames):
                item.keep = False
    return items


DEFAULT_DLC_CONTENT_ID = 'UP8802-CUSA02084_00-RB4DXDLCMEGA0001'


def next_content_id(base_cid, step=1):
    """Compute the next sequential 36-char PS4 Content ID preserving prefix and zero-padding.

    Handles trailing numeric rollover without exceeding the 36-character PS4 Content ID length.
    """
    cid = str(base_cid or '').strip()
    if not cid:
        cid = DEFAULT_DLC_CONTENT_ID
    step = int(step)
    if step <= 0:
        return cid

    target_len = len(cid)
    match = re.search(r'(\d+)$', cid)
    if match:
        digits = match.group(1)
        width = len(digits)
        prefix = cid[:match.start()]
        num = int(digits) + step
        formatted = f'{num:0{width}d}'
        if len(prefix) + len(formatted) <= target_len:
            return prefix + formatted
        # Rollover overflow: keep total length == target_len by trimming the 3rd-segment label prefix
        overflow = (len(prefix) + len(formatted)) - target_len
        last_dash = prefix.rfind('-')
        label_start = last_dash + 1 if last_dash >= 0 else 0
        available_label = len(prefix) - label_start
        if overflow <= available_label:
            return prefix[:len(prefix) - overflow] + formatted
        # Entire label segment is digits and overflowed: wrap within the segment width
        seg_width = target_len - label_start
        wrapped = num % (10 ** seg_width)
        if wrapped == 0:
            wrapped = 1
        return prefix[:label_start] + f'{wrapped:0{seg_width}d}'

    # No trailing digits: append/replace final 2 chars with zero-padded counter
    suffix = f'{step + 1:02d}'
    if target_len >= len(suffix):
        return cid[:-len(suffix)] + suffix
    return cid + suffix


def increment_content_id(base_cid, batch_index):
    """Generate sequential 36-char PS4 Content IDs for split DLC packs (batch_index is 0-based)."""
    cid = str(base_cid or '').strip()
    if batch_index == 0:
        return cid
    return next_content_id(cid, step=batch_index)


def resolve_initial_dlc_content_id(settings):
    """Return the pre-filled Content ID for DLC Merger, advancing past the last built ID."""
    cfg = settings or {}
    last_built = str(cfg.get('dlc_last_built_content_id') or '').strip()
    saved_cid = str(cfg.get('dlc_content_id') or '').strip()
    if last_built and len(last_built) == 36:
        if not saved_cid or saved_cid == last_built:
            return next_content_id(last_built, step=1)
    return saved_cid or DEFAULT_DLC_CONTENT_ID


def split_song_title_and_artist(title, artist=''):
    """Extract (title, artist) cleanly from param.sfo TITLE strings like '\"Everlong\" - Foo Fighters'."""
    t = str(title or '').strip()
    a = str(artist or '').strip()
    if a:
        return t, a
    if ' - ' in t:
        left, right = t.split(' - ', 1)
        left_clean = left.strip().strip('"').strip("'")
        right_clean = right.strip()
        if left_clean and right_clean:
            return left_clean, right_clean
    return t, ''


def dlc_item_matches_filter(item, query):
    """Case-insensitive filter across title, artist, shortnames, source filename, and Content ID."""
    q = str(query or '').strip().casefold()
    if not q:
        return True
    parsed_title, parsed_artist = split_song_title_and_artist(item.title, getattr(item, 'artist', ''))
    haystacks = [
        item.title,
        parsed_title,
        getattr(item, 'artist', ''),
        parsed_artist,
        item.path.name if item.path else '',
        item.content_id,
        item.title_id,
        *(item.song_shortnames or []),
    ]
    return any(q in str(h or '').casefold() for h in haystacks)


def collect_song_export_rows(items):
    """Collect sorted song/pack metadata rows for TXT and CSV export."""
    rows = []
    for it in (items or []):
        parsed_title, parsed_artist = split_song_title_and_artist(it.title, getattr(it, 'artist', ''))
        if it.error:
            status = f'Error: {it.error}'
        elif it.is_entitlement:
            status = 'Unlocker (Excluded)'
        elif it.duplicate_songs and not it.keep:
            status = f'Duplicate of {it.duplicate_of}'
        elif it.keep:
            status = 'Selected'
        else:
            status = 'Skipped'
        shortnames = list(it.song_shortnames or [])
        if shortnames:
            for short in shortnames:
                rows.append({
                    'title': parsed_title or short,
                    'artist': parsed_artist,
                    'shortname': short,
                    'source_pkg': it.path.name if it.path else '',
                    'content_id': it.content_id or '',
                    'status': status,
                })
        else:
            rows.append({
                'title': parsed_title or (it.path.stem if it.path else ''),
                'artist': parsed_artist,
                'shortname': '',
                'source_pkg': it.path.name if it.path else '',
                'content_id': it.content_id or '',
                'status': status,
            })
    rows.sort(key=lambda r: (
        (r['title'] or r['shortname']).casefold(),
        r['artist'].casefold(),
        r['shortname'].casefold(),
        r['source_pkg'].casefold(),
    ))
    return rows


def export_song_list(items, dest_path):
    """Export loaded DLC songs/entries to UTF-8 .csv or human-readable .txt. Returns row count."""
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    rows = collect_song_export_rows(items)
    if dest.suffix.lower() == '.csv':
        with dest.open('w', encoding='utf-8', newline='') as fh:
            writer = csv.writer(fh)
            writer.writerow(['Title', 'Artist', 'Shortname', 'Source PKG', 'Content ID', 'Status'])
            for r in rows:
                writer.writerow([
                    r['title'], r['artist'], r['shortname'],
                    r['source_pkg'], r['content_id'], r['status'],
                ])
    else:
        lines = [
            f'RB4DX PKGDX — DLC Song List ({len(rows)} entries from {len(items or [])} PKG(s))',
            '=' * 72,
        ]
        for r in rows:
            label = f"{r['title']} — {r['artist']}" if r['artist'] else r['title']
            short_part = f" [{r['shortname']}]" if r['shortname'] else ''
            meta_parts = [p for p in (r['source_pkg'], r['content_id'], r['status']) if p]
            meta = f" ({' | '.join(meta_parts)})" if meta_parts else ''
            lines.append(f'{label}{short_part}{meta}')
        dest.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return len(rows)


def plan_dlc_batches(items, max_split_bytes=0):
    """Group kept DLC items into batches respecting optional max_split_bytes."""
    selected = [it for it in items if it.keep and not it.error and not is_rivals_expansion_cid(it.content_id)]
    if not selected:
        return []
    if not max_split_bytes or max_split_bytes <= 0:
        return [selected]
    batches = []
    current = []
    current_bytes = 0
    for item in selected:
        if current and current_bytes + item.size > max_split_bytes:
            batches.append(current)
            current = [item]
            current_bytes = item.size
        else:
            current.append(item)
            current_bytes += item.size
    if current:
        batches.append(current)
    return batches


def build_ac_sfo_bytes(content_id, title_id, title, version='01.00'):
    """Construct a valid PS4 param.sfo binary for pkg_ps4_ac_data."""
    entries = [
        ('ATTRIBUTE', 0x0404, struct.pack('<I', 0)),
        ('CATEGORY', 0x0204, b'ac\x00\x00'),
        ('CONTENT_ID', 0x0204, content_id.encode('ascii')[:47] + b'\x00'),
        ('FORMAT', 0x0204, b'obs\x00'),
        ('TITLE', 0x0204, title.encode('utf-8')[:127] + b'\x00'),
        ('TITLE_ID', 0x0204, title_id.encode('ascii')[:11] + b'\x00'),
        ('VERSION', 0x0204, version.encode('ascii')[:7] + b'\x00'),
    ]
    entries.sort(key=lambda item: item[0])
    key_table = bytearray()
    val_table = bytearray()
    index_table = bytearray()
    for name, fmt, raw in entries:
        key_off = len(key_table)
        key_table.extend(name.encode('ascii') + b'\x00')
        while len(val_table) % 4:
            val_table.append(0)
        val_off = len(val_table)
        max_len = ((len(raw) + 3) // 4) * 4
        if name == 'CONTENT_ID':
            max_len = max(max_len, 48)
        elif name == 'TITLE':
            max_len = max(max_len, 128)
        elif name == 'TITLE_ID':
            max_len = max(max_len, 12)
        elif name == 'VERSION':
            max_len = max(max_len, 8)
        val_table.extend(raw.ljust(max_len, b'\x00'))
        index_table.extend(struct.pack('<HHIII', key_off, fmt, len(raw), max_len, val_off))
    keys_off = 20 + len(index_table)
    while (keys_off + len(key_table)) % 4:
        key_table.append(0)
    vals_off = keys_off + len(key_table)
    header = struct.pack('<4sIIII', b'\x00PSF', 0x00000101, keys_off, vals_off, len(entries))
    return bytes(header + index_table + key_table + val_table)


def _list_pkg_files(pkg_path, packager=None):
    """List internal PFS file paths of a PS4 PKG via orbis-pub-cmd.exe; reports passcode / nodata flags."""
    pkg_path = Path(pkg_path).resolve()
    packager_path = Path(packager).resolve() if packager else (ROOT / 'inputs/tools/orbis-pub-cmd.exe')
    creation = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    passcode_error = False
    is_nodata = False

    if packager_path.is_file():
        res = subprocess.run(
            [str(packager_path), 'img_file_list', '--passcode', '0' * 32, str(pkg_path)],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors='replace',
            creationflags=creation,
        )
        out_lower = (res.stdout or '').lower()
        if res.returncode == 0:
            files = parse_img_file_list_output(res.stdout)
            return files, False, False
        if any(tok in out_lower for tok in ('passcode', 'mismatch', 'wrong key', 'decrypt')):
            passcode_error = True
        if any(tok in out_lower for tok in ('without extra data', 'ac_nodata', 'no pfs', 'no image')):
            is_nodata = True

    return [], passcode_error, is_nodata


def inspect_dlc_pkg(pkg_path, packager=None):
    """Inspect a PS4 addcont PKG's header, param.sfo, and internal song files."""
    pkg_path = Path(pkg_path).resolve()
    if not pkg_path.is_file():
        return DlcPkgItem(path=pkg_path, size=0, keep=False, error='File not found')
    size = pkg_path.stat().st_size
    sfo = read_pkg_sfo(pkg_path)
    if sfo is None:
        return DlcPkgItem(path=pkg_path, size=size, keep=False, error='Not a valid PS4 PKG or unreadable param.sfo')
    container = read_pkg_container_info(pkg_path)
    files, passcode_error, list_nodata = _list_pkg_files(pkg_path, packager=packager)
    return classify_dlc_entries(
        sfo, files, size, path=pkg_path,
        has_pfs_data=container.get('has_pfs_data'),
        is_nodata=bool(container.get('is_nodata') or list_nodata),
        passcode_error=passcode_error,
    )


def _write_ac_gp4(gp4_path, content_id, stage_dir):
    """Build a clean pkg_ps4_ac_data GP4 XML project from a staged directory."""
    stage_dir = Path(stage_dir).resolve()
    files = sorted(p for p in stage_dir.rglob('*') if p.is_file())
    dirs = sorted({
        p.parent.relative_to(stage_dir).as_posix()
        for p in files
        if p.parent != stage_dir
    })
    root = ET.Element('psproject', fmt='gp4', version='1000')
    vol = ET.SubElement(root, 'volume')
    ET.SubElement(vol, 'volume_type').text = 'pkg_ps4_ac_data'
    ET.SubElement(vol, 'volume_id').text = 'PS4VOLUME'
    ET.SubElement(vol, 'volume_ts').text = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    ET.SubElement(vol, 'package', content_id=content_id, passcode='0' * 32)
    files_el = ET.SubElement(root, 'files', img_no='0')
    for f in files:
        rel = f.relative_to(stage_dir).as_posix()
        ET.SubElement(files_el, 'file', targ_path=rel, orig_path=str(f))

    rootdir = ET.SubElement(root, 'rootdir')
    node_map = {'': rootdir}
    for d in dirs:
        parts = d.split('/')
        acc = ''
        for part in parts:
            parent_key = acc
            acc = f'{acc}/{part}' if acc else part
            if acc not in node_map:
                node_map[acc] = ET.SubElement(node_map[parent_key], 'dir', targ_name=part)

    tree = ET.ElementTree(root)
    ET.indent(tree, space='  ')
    tree.write(gp4_path, encoding='utf-8', xml_declaration=True)


def build_dlc_merged_pkgs(items, *, content_id_base, pack_title, max_split_gib=20,
                          packager=None, output_root=None,
                          log_cb=None, progress_cb=None, cancel_check=None):
    """Extract kept song DLC PKGs and package them into verified pkg_ps4_ac_data PKG(s)."""
    def log(msg):
        if log_cb:
            log_cb(msg)

    packager_path = Path(packager or (ROOT / 'inputs/tools/orbis-pub-cmd.exe')).resolve()
    if not packager_path.is_file():
        raise RuntimeError(f'orbis-pub-cmd.exe not found at: {packager_path}')
    pkgtool = PKGTOOL_EXE
    if not pkgtool.is_file():
        raise RuntimeError(f'PkgTool.Local.exe is not installed at {pkgtool}. Run setup first.')

    max_bytes = int(max_split_gib * (1024 ** 3)) if max_split_gib and max_split_gib > 0 else 0
    batches = plan_dlc_batches(items, max_split_bytes=max_bytes)
    if not batches:
        raise RuntimeError('No eligible song DLC PKGs are selected.')

    title_id = next((it.title_id for it in batches[0] if it.title_id), 'CUSA02084')
    identity = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex[:6]
    work = ROOT / '.work' / ('dlc-' + identity)
    dest = Path(output_root) if output_root else (ROOT / 'dist' / ('dlc-' + identity))
    work.mkdir(parents=True, exist_ok=True)
    dest.mkdir(parents=True, exist_ok=True)

    creation = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    outputs = []
    total_steps = sum(len(b) for b in batches) + len(batches) * 2
    done_steps = 0

    for idx, batch in enumerate(batches):
        if cancel_check and cancel_check():
            raise RuntimeError('DLC merge cancelled by user.')
        cid = increment_content_id(content_id_base, idx)
        title = pack_title if len(batches) == 1 else f'{pack_title} (Part {idx + 1}/{len(batches)})'
        stage = work / f'batch-{idx + 1}' / 'stage'
        tmp_dir = work / f'batch-{idx + 1}' / 'pkg-tmp'
        out_dir = work / f'batch-{idx + 1}' / 'out'
        for d in (stage / 'sce_sys', tmp_dir, out_dir):
            d.mkdir(parents=True, exist_ok=True)

        log(f'Batch {idx + 1}/{len(batches)}: {cid} ({len(batch)} DLC PKGs)')
        for item in batch:
            if cancel_check and cancel_check():
                raise RuntimeError('DLC merge cancelled by user.')
            log(f'  Extracting {item.path.name} ({", ".join(item.song_shortnames) or "payload"})...')
            sub = work / f'batch-{idx + 1}' / ('extract-' + uuid.uuid4().hex[:6])
            sub.mkdir(parents=True, exist_ok=True)
            try:
                run(pkgtool_command('pkg_extract', '--passcode', '0' * 32, str(item.path), str(sub), exe=pkgtool), capture=True)
            except RuntimeError as exc:
                friendly = format_pkgtool_error(exc, pkg_label=item.path.name)
                if friendly:
                    raise RuntimeError(friendly) from exc
                raise
            extract_root = (sub / 'uroot') if (sub / 'uroot').is_dir() else sub
            # Overlay non-sce_sys payload files into combined staging
            for f in extract_root.rglob('*'):
                if not f.is_file():
                    continue
                rel = f.relative_to(extract_root)
                if rel.parts and rel.parts[0].lower() == 'sce_sys':
                    continue
                target = stage / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(f), str(target))
            shutil.rmtree(sub, ignore_errors=True)
            done_steps += 1
            if progress_cb:
                progress_cb(done_steps, total_steps, f'Extracted {item.path.name}')

        (stage / 'sce_sys/param.sfo').write_bytes(build_ac_sfo_bytes(cid, title_id, title))
        gp4 = work / f'batch-{idx + 1}' / f'{cid}.gp4'
        _write_ac_gp4(gp4, cid, stage)

        log(f'  Building pkg_ps4_ac_data PKG for {cid}...')
        res = subprocess.run(
            [str(packager_path), 'img_create', '--no_progress_bar', '--tmp_path', str(tmp_dir),
             '--oformat', 'pkg', str(gp4), str(out_dir)],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors='replace',
            creationflags=creation,
        )
        if res.stdout:
            for line in res.stdout.splitlines():
                log('    ' + line)
        if res.returncode != 0:
            raise RuntimeError(f'orbis-pub-cmd img_create failed for {cid} (exit {res.returncode}).')
        done_steps += 1
        if progress_cb:
            progress_cb(done_steps, total_steps, f'Built {cid}')

        built_pkgs = list(out_dir.glob('*.pkg'))
        if len(built_pkgs) != 1:
            raise RuntimeError(f'Expected 1 output PKG for {cid}, found {len(built_pkgs)}.')
        pkg_file = built_pkgs[0]

        log(f'  Verifying {pkg_file.name}...')
        vres = subprocess.run(
            [str(packager_path), 'img_verify', '--passcode', '0' * 32,
             '--format_check', 'off', '--integrity_check', 'on', str(pkg_file)],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors='replace',
            creationflags=creation,
        )
        if vres.returncode != 0:
            raise RuntimeError(f'img_verify failed for {pkg_file.name}:\n{vres.stdout[-2000:]}')

        final_pkg = dest / pkg_file.name
        shutil.move(str(pkg_file), str(final_pkg))
        digest = sha256(final_pkg)
        outputs.append({
            'content_id': cid,
            'title': title,
            'filename': final_pkg.name,
            'path': str(final_pkg),
            'size': final_pkg.stat().st_size,
            'sha256': digest,
            'source_pkgs': [it.path.name for it in batch],
            'songs': sorted({s for it in batch for s in it.song_shortnames}),
        })
        done_steps += 1
        if progress_cb:
            progress_cb(done_steps, total_steps, f'Verified {final_pkg.name}')

    sums = ''.join(f"{o['sha256']}  {o['filename']}\n" for o in outputs)
    (dest / 'SHA256SUMS.txt').write_text(sums, encoding='utf-8')
    write_json(dest / 'dlc-merge-report.json', {
        'id': identity,
        'title_id': title_id,
        'packages': outputs,
    })
    shutil.rmtree(work, ignore_errors=True)
    log(f'Done. Published {len(outputs)} merged DLC PKG(s) to {dest}')
    return dest, outputs
