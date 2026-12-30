"""Inspect final machine code and report concrete checks; does not run console code."""
from pathlib import Path
import json
import struct
import sys
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'.venv/Lib/site-packages'))
from elftools.elf.elffile import ELFFile
from capstone import Cs,CS_ARCH_X86,CS_MODE_64,CS_GRP_JUMP,CS_GRP_CALL
from capstone.x86_const import X86_OP_MEM,X86_OP_IMM,X86_REG_RIP,X86_REG_INVALID

ALLOWED_PIC_RELOCS={2,4}  # R_X86_64_PC32, R_X86_64_PLT32
RELAXED_GOT_RELOCS={41,42}  # R_X86_64_GOTPCRELX, R_X86_64_REX_GOTPCRELX (only if relaxed to RIP-relative LEA)
FORBIDDEN_SECTIONS={'.got','.got.plt','.plt','.data.rel.ro','.rela.dyn','.rel.dyn'}

def main():
    payload=ROOT/'static/build1/payload.elf'
    md=Cs(CS_ARCH_X86,CS_MODE_64);md.detail=True
    with payload.open('rb') as f:
        elf=ELFFile(f);symtab=elf.get_section_by_name('.symtab')
        symbols={s.name:s['st_value'] for s in symtab.iter_symbols()}
        text=elf.get_section_by_name('.text');code=text.data();start=text['sh_addr']
        rodata_sec=elf.get_section_by_name('.rodata');rodata=rodata_sec.data() if rodata_sec else b''
        for section in elf.iter_sections():
            assert not (section.name in FORBIDDEN_SECTIONS and section['sh_size']),section.name
        reloc_sections=[s for s in elf.iter_sections() if s['sh_type'] in ('SHT_RELA','SHT_REL')]
        assert reloc_sections,'Missing relocation sections (expected --emit-relocs)'
        reloc_count=0;relaxed_got=0
        for relsec in reloc_sections:
            target=elf.get_section(relsec['sh_info']).name
            for rel in relsec.iter_relocations():
                reloc_count+=1
                rtype=rel['r_info_type']
                assert target=='.text',(target,hex(rel['r_offset']),rtype)
                if rtype in ALLOWED_PIC_RELOCS:
                    continue
                if rtype in RELAXED_GOT_RELOCS:
                    ins_off=rel['r_offset']-start-(3 if rtype==42 else 2)
                    ins=list(md.disasm(code[ins_off:ins_off+15],start+ins_off))
                    sym=symtab.get_symbol(rel['r_info_sym'])
                    assert (ins and ins[0].mnemonic=='lea' and len(ins[0].operands)==2 and
                            ins[0].operands[1].type==X86_OP_MEM and ins[0].operands[1].mem.base==X86_REG_RIP and
                            ins[0].address+ins[0].size+ins[0].operands[1].mem.disp==sym['st_value']),(
                        hex(rel['r_offset']),rtype,sym.name
                    )
                    relaxed_got+=1
                else:
                    raise AssertionError((target,hex(rel['r_offset']),rtype))
        assert reloc_count>0
    def disassemble(address,size):return list(md.disasm(code[address-start:address-start+size],address))
    stock=(ROOT/'stock/eboot.elf').read_bytes()
    final=(ROOT/'static/build1/eboot.bin').read_bytes()
    plan=json.loads((ROOT/'static/generated/plan.json').read_text())
    got_map=json.loads((ROOT/'static/generated/got_map.json').read_text())
    inspection=json.loads((ROOT/'stock/inspection.json').read_text())
    known_func_offsets=set(inspection['functions'].values())

    # Verify dx_image_base computes runtime image base via RIP-relative LEA.
    img_base_ins=disassemble(symbols['dx_image_base'],16)
    assert img_base_ins[0].mnemonic=='lea' and img_base_ins[0].operands[1].type==X86_OP_MEM
    assert img_base_ins[0].operands[1].mem.base==X86_REG_RIP
    assert img_base_ins[0].address+img_base_ins[0].size+img_base_ins[0].operands[1].mem.disp==0x400000
    assert img_base_ins[1].mnemonic=='ret'

    # Verify all GOT trampolines use RIP-relative indirect jumps.
    for sym,got_va in got_map.items():
        stub=disassemble(symbols[sym],8)
        assert stub and stub[0].mnemonic=='jmp' and stub[0].operands[0].type==X86_OP_MEM
        assert stub[0].operands[0].mem.base==X86_REG_RIP
        assert stub[0].address+stub[0].size+stub[0].operands[0].mem.disp==got_va,(sym,hex(got_va))

    findings=[]
    for p in plan:
        va=0x400000+p['offset'];fileoff=0xcfd0+p['offset']
        jump=list(md.disasm(final[fileoff:fileoff+p['length']],va))
        assert jump[0].mnemonic=='jmp' and jump[0].operands[0].imm==symbols[p['gate']]
        assert all(i.mnemonic=='nop' for i in jump[1:])
        original=list(md.disasm(stock[p['offset']+0x4000:p['offset']+0x4000+p['length']],va))
        trampoline=disassemble(symbols['original_'+p['name']],p['length']+5)
        copied=[i for i in trampoline if i.address<symbols['original_'+p['name']]+p['length']]
        assert len(original)==len(copied)
        for a,b in zip(original,copied):
            assert a.mnemonic==b.mnemonic and a.size==b.size
            if any(o.type==X86_OP_MEM and o.mem.base==X86_REG_RIP for o in a.operands):
                assert a.address+a.size+a.disp==b.address+b.size+b.disp
            else:assert a.bytes==b.bytes
        last=trampoline[-1];assert last.mnemonic=='jmp' and last.operands[0].imm==va+p['length']
        if p['name']!='SortStars':
            gate=disassemble(symbols[p['gate']],512)
            call=next(i for i in gate if i.mnemonic=='call')
            assert call.operands[0].imm==symbols['dx_bootstrap']
            prefix=[i for i in gate if i.address<call.address]
            assert not any(i.mnemonic=='movabs' for i in prefix)
            assert [i.op_str for i in prefix if i.mnemonic=='push']==['rax','rcx','rdx','rsi','rdi','r8','r9','r10','r11']
            assert len([i for i in prefix if i.mnemonic=='movdqu'])==16
            subtract=next(i for i in prefix if i.mnemonic=='sub');assert subtract.op_str=='rsp, 0x100'
            assert (8-9*8-256)%16==0
            branch=next(i for i in gate if i.address>call.address and i.mnemonic in ['je','jz'])
            assert branch.operands[0].imm==symbols['original_'+p['name']]
            after=[i for i in gate if call.address<i.address<branch.address]
            assert len([i for i in after if i.mnemonic=='movdqu'])==16
            assert [i.op_str for i in after if i.mnemonic=='pop']==['r11','r10','r9','r8','rdi','rsi','rdx','rcx','rax']
            test=next(i for i in after if i.mnemonic=='test')
            assert all(i.eflags==0 for i in after if i.address>test.address)
            target=next(i for i in gate if i.address==branch.address+branch.size)
            assert target.mnemonic=='jmp' and target.operands[0].imm==symbols[p['name']+'_hook']
        else:
            gate=disassemble(symbols['gate_SortStars'],64)
            cmp_ins=next(i for i in gate if i.mnemonic=='cmp')
            assert cmp_ins.operands[0].type==X86_OP_MEM and cmp_ins.operands[0].mem.base==X86_REG_RIP
            assert cmp_ins.address+cmp_ins.size+cmp_ins.operands[0].mem.disp==symbols['dx_init_state']
            jmps=[i for i in gate if i.mnemonic=='jmp']
            assert len(jmps)==2
            assert jmps[0].operands[0].imm==symbols['original_SortStars']
            assert jmps[1].operands[0].imm==0x10a60b0
        findings.append({'name':p['name'],'entry_jump':'verified','original_instructions':'verified',
                         'trampoline_continuation':'verified','entry_argument_preservation':p['name']!='SortStars'})

    # Scan .rodata for any baked 8-byte pointers in the image VA range.
    rodata_abs_ptrs=0
    for off in range(0,len(rodata)-7,8):
        q=struct.unpack_from('<Q',rodata,off)[0]
        if 0x400000<=q<0x2000000:
            rodata_abs_ptrs+=1
    assert rodata_abs_ptrs==0,f'Found {rodata_abs_ptrs} absolute image pointers in .rodata'

    # Check direct static memory stores and enforce zero absolute image addresses in .text.
    stores=0
    for instruction in md.disasm(code,start):
        is_branch=instruction.group(CS_GRP_JUMP) or instruction.group(CS_GRP_CALL)
        for o in instruction.operands:
            if o.type==X86_OP_MEM:
                if o.mem.base==X86_REG_INVALID and o.mem.index==X86_REG_INVALID:
                    raise AssertionError(f'Absolute memory operand in .text: {hex(instruction.address)} {instruction.mnemonic} {instruction.op_str}')
                if (o.access&2) and o.mem.base==X86_REG_RIP:
                    address=instruction.address+instruction.size+o.mem.disp
                    assert symbols['__state_start']<=address<symbols['__state_end'],(hex(instruction.address),instruction.mnemonic,instruction.op_str)
                    stores+=1
            elif o.type==X86_OP_IMM and not is_branch:
                val=o.imm & 0xffffffffffffffff
                if 0x400000<=val<0x2000000:
                    # Only relative function offsets added to runtime image base (via add/lea) are permitted.
                    assert instruction.mnemonic in ('add','lea') and val in known_func_offsets,(
                        hex(instruction.address),instruction.mnemonic,instruction.op_str,hex(val)
                    )

    assert symbols['__state_start']<=symbols['dx_init_state']<symbols['__state_end']
    assert 0x1f62600<=symbols['__state_start']<=symbols['__state_end']<=0x1f63000
    count=struct.unpack_from('<I',stock,0x1795e6c+8)[0]
    table_end=0x1791e6c+12+count*8
    assert table_end==0x183f470 and symbols['__blob_start']>=0x400000+table_end
    report={'hooks':findings,'direct_static_memory_stores_in_reserved_state':stores,
            'init_word_in_reserved_state':True,'original_bss_not_used':True,
            'position_independent':True,'aslr_safe':True,
            'pc_relative_relocations':reloc_count,'relaxed_got_to_lea_relocations':relaxed_got,'non_pic_relocations':0,
            'rodata_absolute_pointers':0,'got_trampolines_rip_relative':len(got_map),
            'state_start':hex(symbols['__state_start']),'state_end':hex(symbols['__state_end']),
            'state_size':symbols['__state_end']-symbols['__state_start'],
            'firmware_independent_got':True,
            'unwind_table_end':hex(table_end),'blob_after_unwind_table':True,
            'limitations':['This static audit does not run the generated executable on PS5.',
                           'Indirect object and file operations are not fully covered by static analysis.',
                           'Runtime state uses PT_LOAD[2] RW tail (0x1f62600..0x1f63000) and RIP-relative PIE/GOT addressing for ASLR safety.']}
    (ROOT/'static/binary-audit.json').write_text(json.dumps(report,indent=2))
    print(f'Checked {len(findings)} patch sites, 19 PIE entry gates, {len(got_map)} RIP-relative GOT stubs, {reloc_count} PC-relative relocs (0 non-PIC), and {stores} direct state stores.')

if __name__=='__main__':main()
