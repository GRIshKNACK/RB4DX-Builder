"""Read-only inspection of the user's stock SELF; writes analysis artifacts only."""
import hashlib
import json
from pathlib import Path
import re
import struct
import sys

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / '.venv/Lib/site-packages'))
from capstone import Cs, CS_ARCH_X86, CS_MODE_64, CS_GRP_JUMP, CS_GRP_CALL

CAVE_START = 0x183f480
CAVE_END = 0x18db408
STATE_START = 0x1b62600
STATE_END = 0x1b63000
SORT_STARS_OFFSET = 0xca5f8c
REQUIRED_HOOK_COUNT = 19


def extract_self_to_elf(data):
    """Extract embedded ELF segments from a PS4 fake SELF, failing hard on malformed headers."""
    if not data or b'\x7fELF' not in data:
        raise ValueError('Stock eboot.bin does not contain an embedded ELF header (\\x7fELF).')
    elf_at = data.index(b'\x7fELF')
    if elf_at + 64 > len(data):
        raise ValueError('Embedded ELF header in eboot.bin is truncated.')
    phoff = struct.unpack_from('<Q', data, elf_at + 32)[0]
    phnum = struct.unpack_from('<H', data, elf_at + 56)[0]
    if phnum == 0 or elf_at + phoff + 56 * phnum > len(data):
        raise ValueError('Invalid ELF program header table in eboot.bin.')
    ph = [struct.unpack_from('<IIQQQQQQ', data, elf_at + phoff + 56 * i) for i in range(phnum)]
    seg_count = struct.unpack_from('<H', data, 24)[0]
    if 32 + 32 * seg_count > len(data):
        raise ValueError('Invalid SELF segment table in eboot.bin.')
    entries = [struct.unpack_from('<QQQQ', data, 32 + 32 * i) for i in range(seg_count)]
    mapped = {}
    for flags, offset, size, unpacked in entries:
        if flags & 0x800:
            if size != unpacked:
                raise ValueError('Compressed SELF segment is not supported.')
            index = flags >> 20
            if index >= len(ph) or ph[index][5] != unpacked or offset + size > len(data):
                raise ValueError(f'SELF segment {index} bounds mismatch.')
            mapped[index] = (offset, size)
    if not mapped:
        raise ValueError('No mapped ELF segments found in eboot.bin.')
    elf = bytearray(max(p[2] + p[5] for p in ph))
    elf[:64 + 56 * phnum] = data[elf_at:elf_at + 64 + 56 * phnum]
    for index, (offset, size) in mapped.items():
        elf[ph[index][2]:ph[index][2] + size] = data[offset:offset + size]
    return bytes(elf), ph, entries


def validate_eboot_anchors(elf, ph, hooks, *, cave_start=CAVE_START, cave_end=CAVE_END,
                           state_start=STATE_START, state_end=STATE_END,
                           sort_stars_offset=SORT_STARS_OFFSET):
    """Strictly verify structural ELF segments, zeroed text cave, RW tail, and all hook patch anchors."""
    if len(elf) < 64 or elf[:4] != b'\x7fELF':
        raise ValueError('Invalid ELF image: missing \\x7fELF magic.')
    exec_seg = next((p for p in ph if p[0] == 1 and (p[1] & 1)), None)
    if exec_seg is None:
        raise ValueError('ELF is missing an executable PT_LOAD segment.')
    text_file_off, text_vaddr, text_filesz = exec_seg[2], exec_seg[3], exec_seg[5]
    if cave_start < text_vaddr or cave_end > text_vaddr + text_filesz:
        raise ValueError(
            f'Required text cave {hex(cave_start)}..{hex(cave_end)} falls outside executable segment '
            f'{hex(text_vaddr)}..{hex(text_vaddr + text_filesz)}.'
        )
    cave_off = text_file_off + cave_start - text_vaddr
    cave_bytes = elf[cave_off:cave_off + (cave_end - cave_start)]
    if len(cave_bytes) != (cave_end - cave_start) or any(cave_bytes):
        raise ValueError(f'Required text cave {hex(cave_start)}..{hex(cave_end)} is not empty/zeroed.')

    rw_seg = next((p for p in ph if p[0] == 1 and (p[1] & 2)), None)
    if rw_seg is None:
        raise ValueError('ELF is missing a writable PT_LOAD segment for runtime state.')
    rw_end_mem = rw_seg[3] + rw_seg[6]
    rw_page_end = (rw_end_mem + 0xfff) & ~0xfff
    if state_start < rw_end_mem or state_end > rw_page_end:
        raise ValueError(
            f'Required RW tail {hex(state_start)}..{hex(state_end)} does not fit inside '
            f'PT_LOAD RW tail {hex(rw_end_mem)}..{hex(rw_page_end)}.'
        )

    if len(hooks) != REQUIRED_HOOK_COUNT:
        raise ValueError(f'Expected {REQUIRED_HOOK_COUNT} hook anchors, found {len(hooks)}.')

    md = Cs(CS_ARCH_X86, CS_MODE_64)
    md.detail = True
    anchor_sites = dict(hooks)
    anchor_sites['SortStars'] = sort_stars_offset
    verified = {}
    for name, va in anchor_sites.items():
        if va < text_vaddr or va + 32 > text_vaddr + text_filesz:
            raise ValueError(f'Patch anchor {name} ({hex(va)}) is outside executable segment.')
        off = text_file_off + va - text_vaddr
        chunk = elf[off:off + 32]
        if not any(chunk):
            raise ValueError(f'Patch anchor {name} ({hex(va)}) is empty/zeroed (missing code).')
        length = 0
        ins_list = []
        for ins in md.disasm(chunk, va):
            if ins.group(CS_GRP_JUMP) or ins.group(CS_GRP_CALL):
                raise ValueError(
                    f'Patch anchor {name} ({hex(va)}) contains branch/call instruction '
                    f'"{ins.mnemonic} {ins.op_str}" in prologue.'
                )
            ins_list.append(ins)
            length += ins.size
            if length >= 5:
                break
        if length < 5 or length > 32:
            raise ValueError(f'Patch anchor {name} ({hex(va)}) could not decode >= 5 prologue bytes.')
        verified[name] = {'offset': va, 'prologue_length': length}
    return verified


def inspect():
    data = (ROOT / 'stock/eboot.bin').read_bytes()
    elf, ph, entries = extract_self_to_elf(data)
    (ROOT / 'stock/eboot.elf').write_bytes(elf)
    md = Cs(CS_ARCH_X86, CS_MODE_64)
    md.detail = True

    def read_va(va, size):
        for p in ph:
            if p[0] == 1 and p[3] <= va < p[3] + p[5]:
                return bytes(elf[p[2] + va - p[3]:p[2] + va - p[3] + size])
        raise ValueError(hex(va))

    def disasm(va, size=160):
        return '\n'.join(
            f'{i.address:08x}  {i.bytes.hex():24} {i.mnemonic} {i.op_str}'
            for i in md.disasm(read_va(va, size), va)
        )

    hooks = {}
    functions = {}
    for source in (ROOT / 'upstream/source').glob('*.c'):
        text = re.sub(r'/\*.*?\*/|//[^\n]*', '', source.read_text(), flags=re.S)
        addresses = {n: int(a, 16) for n, a in re.findall(r'(\w+)\s*=\s*\(void\*\)\(base_address\s*\+\s*(0x[0-9a-f]+)\)', text)}
        functions.update(addresses)
        for name in re.findall(r'(?<!\w)HOOK\((\w+)\)', text):
            if name in addresses:
                hooks[name] = addresses[name]

    anchors = validate_eboot_anchors(elf, ph, hooks)

    report = []
    for name, address in functions.items():
        report += [f'\n{name} @ {address:#x}' + (' [HOOK]' if name in hooks else ''), disasm(address)]
    code = read_va(0, ph[0][5])
    caves = [(m.start(), m.end() - m.start()) for m in re.finditer(b'\x00{256,}', code)]
    report += ['\nZERO RUNS IN EXECUTABLE SEGMENT', str(sorted(caves, key=lambda x: -x[1])[:30])]
    for name in ['SetGameOver', 'GameRestart', 'ApplyCameraShake', 'RBMetaStateGoto']:
        address = functions[name]
        sites = []
        for match in re.finditer(b'\xe8', code):
            pos = match.start()
            if pos + 5 <= len(code) and pos + 5 + struct.unpack_from('<i', code, pos + 1)[0] == address:
                sites.append(pos)
        report += [f'\n{name} possible call sites: ' + str([hex(s) for s in sites])]
        for site in sites[:8]:
            report += [disasm(max(0, site - 48), 90)]
    (ROOT / 'stock/disassembly.txt').write_text('\n'.join(report))
    result = {
        'self_sha256': hashlib.sha256(data).hexdigest(),
        'hooks': hooks,
        'anchors_verified': len(anchors),
        'functions': functions,
        'program_headers': ph,
        'self_segments': entries,
        'zero_runs': sorted(caves, key=lambda x: -x[1])[:30],
    }
    (ROOT / 'stock/inspection.json').write_text(json.dumps(result, indent=2))
    print(json.dumps({
        'self_sha256': result['self_sha256'],
        'hooks': len(hooks),
        'anchors_verified': len(anchors),
        'zero_runs': result['zero_runs'][:6],
    }, indent=2))


if __name__ == '__main__':
    inspect()
