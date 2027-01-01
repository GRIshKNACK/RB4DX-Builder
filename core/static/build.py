"""Build a local static derivative of the user's exact executable, with bounded patches."""
from pathlib import Path
import hashlib
import json
import os
import struct
import subprocess
import sys
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'.venv/Lib/site-packages'))
sys.path.insert(0,str(ROOT));sys.path.insert(0,str(ROOT/'native'))
from imports import imports,nid
from prepare_adapter import replace_function
from capstone import Cs,CS_ARCH_X86,CS_MODE_64,CS_GRP_JUMP,CS_GRP_CALL
from capstone.x86_const import X86_OP_MEM,X86_REG_RIP
from elftools.elf.elffile import ELFFile

BASE=0x400000
CAVE_START=BASE+0x183f480
CAVE_END=BASE+0x18db408
STATE_START=BASE+0x1b62600
STATE_END=BASE+0x1b63000
EXPECTED='5aa24d05aff60f87dbf6f4275bfab6ed97ce9de050c684dc1b09d5bc7336672f'
ALLOWED_PIC_RELOCS={2,4}  # R_X86_64_PC32, R_X86_64_PLT32
RELAXED_GOT_RELOCS={41,42}  # R_X86_64_GOTPCRELX, R_X86_64_REX_GOTPCRELX (only if relaxed to RIP-relative LEA)
FORBIDDEN_SECTIONS={'.got','.got.plt','.plt','.data.rel.ro','.rela.dyn','.rel.dyn'}

def run_compile(label):
    creation=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0
    cmd=([sys.executable,'--run-script',str(ROOT/'static/compile.py'),label]
         if getattr(sys,'frozen',False) else
         [sys.executable,str(ROOT/'static/compile.py'),label])
    subprocess.run(cmd,cwd=str(ROOT),check=True,creationflags=creation)

def replace_exact(text,old,new):
    assert text.count(old)==1,(old,text.count(old))
    return text.replace(old,new,1)

def prepare():
    gen=ROOT/'static/generated';gen.mkdir(exist_ok=True)
    for file in (ROOT/'native/generated').glob('*.c'):
        text=file.read_text()
        if file.name=='main.c':
            text=replace_function(text,'NewFile_hook','void *NewFile_hook(const char *path, FileMode mode) { return dx_game_file(path, mode); }')
            text=replace_exact(text,'#define attr_public __attribute__((visibility("default")))',
                               '#define attr_public __attribute__((visibility("hidden")))')
            for old,new in [
                ('attr_public const char *g_pluginName = PLUGIN_NAME;','static const char g_pluginName[] = PLUGIN_NAME;'),
                ('attr_public const char *g_pluginDesc = "Plugin for loading Rock Band 4 Deluxe files, among other enhancements.";',
                 'static const char g_pluginDesc[] = "Plugin for loading Rock Band 4 Deluxe files, among other enhancements.";'),
                ('attr_public const char *g_pluginAuth = "LysiX";','static const char g_pluginAuth[] = "LysiX";'),
                ('const char* RawfilesFolder = "/data/GoldHEN/RB4DX/";','static const char RawfilesFolder[] = "/data/GoldHEN/RB4DX/";'),
                ('const char* GameRawfilesFolder = "data:/GoldHEN/RB4DX/";','static const char GameRawfilesFolder[] = "data:/GoldHEN/RB4DX/";'),
                ('const char* autoplaytitle = " (AUTOPLAY)";','static const char autoplaytitle[] = " (AUTOPLAY)";'),
                ('const char* drunkmodetitle = " (DRUNK MODE)";','static const char drunkmodetitle[] = " (DRUNK MODE)";'),
                ('const char* famousby = "As Made Famous By ";','static const char famousby[] = "As Made Famous By ";'),
            ]:
                text=replace_exact(text,old,new)
        if file.name=='plugin_common.c':
            text=replace_function(text,'get_base_address','uint64_t get_base_address(void) { return dx_image_base(); }')
            text=replace_function(text,'file_exists','bool file_exists(const char *path) { return dx_exists(path); }')
            assert 'variable variables[100];' in text and 'symvariable symvariables[100];' in text
            text=text.replace('variable variables[100];','static variable *dx_variables;',1)
            text=text.replace('symvariable symvariables[100];','static symvariable *dx_symvariables;',1)
            text+='''
static unsigned plugin_vars_lock;
static void vars_lock(void){while(__atomic_exchange_n(&plugin_vars_lock,1,__ATOMIC_ACQUIRE))__asm__ volatile("pause");}
static void vars_unlock(void){__atomic_store_n(&plugin_vars_lock,0,__ATOMIC_RELEASE);}
int dx_vars_init(void){
    if(!dx_variables){dx_variables=(variable *)calloc(100,sizeof(variable));if(!dx_variables)return -1;}
    if(!dx_symvariables){dx_symvariables=(symvariable *)calloc(100,sizeof(symvariable));if(!dx_symvariables)return -1;}
    return 0;
}
'''
            text='static void vars_lock(void);\nstatic void vars_unlock(void);\n'+text
            text=replace_function(text,'set_plugin_var','''void set_plugin_var(const char *name,int value) {
    if(!dx_variables || !name || strlen(name)>=sizeof(dx_variables[0].name))return;
    vars_lock();
    for(int i=0;i<num_vars && i<100;i++)if(!strcmp(dx_variables[i].name,name)){dx_variables[i].value=value;vars_unlock();return;}
    if(num_vars<100){strcpy(dx_variables[num_vars].name,name);dx_variables[num_vars].value=value;num_vars++;}
    vars_unlock();
}''')
            text=replace_function(text,'get_plugin_var','''int get_plugin_var(const char *name) {
    int value=0;if(!dx_variables || !name)return 0;vars_lock();for(int i=0;i<num_vars && i<100;i++)if(!strcmp(dx_variables[i].name,name)){value=dx_variables[i].value;break;}vars_unlock();return value;
}''')
            text=replace_function(text,'set_plugin_symvar','''void set_plugin_symvar(const char *name,Symbol value) {
    if(!dx_symvariables || !name || strlen(name)>=sizeof(dx_symvariables[0].name))return;
    vars_lock();
    for(int i=0;i<num_symvars && i<100;i++)if(!strcmp(dx_symvariables[i].name,name)){dx_symvariables[i].value=value;vars_unlock();return;}
    if(num_symvars<100){strcpy(dx_symvariables[num_symvars].name,name);dx_symvariables[num_symvars].value=value;num_symvars++;}
    vars_unlock();
}''')
            text=replace_function(text,'get_plugin_symvar','''Symbol get_plugin_symvar(const char *name) {
    Symbol value={.sym=""};if(!dx_symvariables || !name)return value;vars_lock();for(int i=0;i<num_symvars && i<100;i++)if(!strcmp(dx_symvariables[i].name,name)){value=dx_symvariables[i].value;break;}vars_unlock();return value;
}''')
        if file.name=='DTAFuncs.c':
            for old,new in [
                ('const char* DXFolder = "/data/GoldHEN/RB4DX/";','static const char DXFolder[] = "/data/GoldHEN/RB4DX/";'),
                ('const char* score_file_path = "/data/GoldHEN/RB4DX/ps4/ui/game/hud.scene_ps4";',
                 'static const char score_file_path[] = "/data/GoldHEN/RB4DX/ps4/ui/game/hud.scene_ps4";'),
                ('const char* countdown_file_path = "/data/GoldHEN/RB4DX/ps4/ui/game/break_countdown.entity_ps4";',
                 'static const char countdown_file_path[] = "/data/GoldHEN/RB4DX/ps4/ui/game/break_countdown.entity_ps4";'),
                ('const char* solo_file_path = "/data/GoldHEN/RB4DX/ps4/ui/game/solo_percentage.entity_ps4";',
                 'static const char solo_file_path[] = "/data/GoldHEN/RB4DX/ps4/ui/game/solo_percentage.entity_ps4";'),
                ('const char* mtv_file_path = "/data/GoldHEN/RB4DX/ps4/ui/game/song_artist_overlay.entity_ps4";',
                 'static const char mtv_file_path[] = "/data/GoldHEN/RB4DX/ps4/ui/game/song_artist_overlay.entity_ps4";'),
            ]:
                text=replace_exact(text,old,new)
            text=replace_function(text,'cp', '''int cp(const char *to,const char *from) {
    int in=open(from,O_RDONLY);if(in<0)return -1;
    int out=open(to,O_WRONLY|O_CREAT|O_EXCL,0666);
    if(out<0){close(in);return -1;}
    char buffer[8192];int result=0;
    for(;;){ssize_t n=read(in,buffer,sizeof(buffer));if(n<0){result=-1;break;}if(!n)break;
        char *p=buffer;while(n){ssize_t w=write(out,p,n);if(w<=0){result=-1;break;}p+=w;n-=w;}if(result<0)break;}
    if(close(out)<0)result=-1;close(in);return result;
}''')
            text=replace_function(text,'DataWriteBinaryFile', '''DataNode *DataWriteBinaryFile(DataNode *ret,DataArray *args) {
    DataNode a=args->mNodes->n[1],b=args->mNodes->n[2];
    Symbol name=DataNodeForceSym(&a,args),hex=DataNodeForceSym(&b,args);
    int fd=open(name.sym,O_WRONLY|O_CREAT|O_TRUNC,0666),ok=fd>=0;
    if(fd>=0){const char *p=hex.sym;while(*p){unsigned value;int n=0;
        if(sscanf(p,"%2x%n",&value,&n)!=1 || n<=0)break;
        unsigned char byte=value;if(write(fd,&byte,1)!=1){ok=0;break;}p+=n;}
        if(close(fd)<0)ok=0;}
    ret->mType=kDataInt;ret->mValue.value=ok;return ret;
}''')
        (gen/file.name).write_text(text)
    im=imports()
    provides=[f'PROVIDE(__image_base = {hex(BASE)});']
    asm=['.text',
         '.globl dx_image_base','.type dx_image_base,@function',
         'dx_image_base:','lea __image_base(%rip),%rax','ret']
    libcs=['memcpy','memset','memmove','strlen','strcmp','strncmp','strcpy','strcat','snprintf',
           'sprintf','vsnprintf','sscanf','atof','malloc','free','strchr','memchr']
    aliases={n:n for n in libcs}
    aliases.update({
        'GameKernelOpen':'sceKernelOpen',
        'GameKernelClose':'sceKernelClose',
        'GameKernelRead':'sceKernelRead',
        'GameKernelLseek':'sceKernelLseek',
        'GameKernelStat':'sceKernelStat',
        'GameKernelMkdir':'sceKernelMkdir',
        'GameKernelUnlink':'sceKernelUnlink',
        'GameKernelIsNeoMode':'sceKernelIsNeoMode',
        'GamePthreadKeyCreate':'scePthreadKeyCreate',
        'GamePthreadGetspecific':'scePthreadGetspecific',
        'GamePthreadSetspecific':'scePthreadSetspecific',
        'GameFopen':'fopen',
        'GameFclose':'fclose',
        'GameFread':'fread',
        'GameFwrite':'fwrite',
        'GameFseek':'fseek',
        'GameFtell':'ftell',
        'GameFflush':'fflush',
    })
    got_map={}
    for symbol,target in aliases.items():
        assert nid(target) in im,target
        got_va=BASE+im[nid(target)]
        got_sym=f'__got_{symbol}'
        got_map[symbol]=got_va
        provides.append(f'PROVIDE({got_sym} = {hex(got_va)});')
        asm += [f'.globl {symbol}',f'.type {symbol},@function',f'{symbol}:',f'jmp *{got_sym}(%rip)']
    md=Cs(CS_ARCH_X86,CS_MODE_64);md.detail=True
    elf=(ROOT/'stock/eboot.elf').read_bytes()
    info=json.loads((ROOT/'stock/inspection.json').read_text())
    plans=[]
    def trampoline(name,address):
        ins=[];length=0
        for i in md.disasm(elf[address+0x4000:address+0x4000+32],BASE+address):
            ins.append(i);length+=i.size
            if length>=5:break
        assert 5<=length<=32
        asm.extend([f'.globl original_{name}',f'.type original_{name},@function',f'original_{name}:'])
        for idx,i in enumerate(ins):
            assert not i.group(CS_GRP_JUMP) and not i.group(CS_GRP_CALL),(name,i.mnemonic)
            rip=any(o.type==X86_OP_MEM and o.mem.base==X86_REG_RIP for o in i.operands)
            if rip:
                assert i.disp_size==4
                before=i.bytes[:i.disp_offset];after=i.bytes[i.disp_offset+4:]
                if before:asm.append('.byte '+','.join(str(x) for x in before))
                rip_sym=f'__rip_target_{name}_{idx}'
                provides.append(f'PROVIDE({rip_sym} = {hex(i.address+i.size+i.disp)});')
                asm.append(f'.long {rip_sym} - . - {i.size-i.disp_offset}')
                if after:asm.append('.byte '+','.join(str(x) for x in after))
            else:asm.append('.byte '+','.join(str(x) for x in i.bytes))
        ret_sym=f'__tramp_ret_{name}'
        provides.append(f'PROVIDE({ret_sym} = {hex(BASE+address+length)});')
        asm.append(f'jmp {ret_sym}')
        return length
    for name,address in info['hooks'].items():
        length=trampoline(name,address)
        gate='gate_'+name
        asm.extend([f'.globl {gate}',f'.type {gate},@function',f'{gate}:'])
        regs=['rax','rcx','rdx','rsi','rdi','r8','r9','r10','r11']
        asm.extend('push %'+reg for reg in regs)
        asm.append('sub $256,%rsp')
        asm.extend(f'movdqu %xmm{i},{i*16}(%rsp)' for i in range(16))
        asm.extend(['call dx_bootstrap','test %eax,%eax'])
        asm.extend(f'movdqu {i*16}(%rsp),%xmm{i}' for i in range(16))
        asm.append('lea 256(%rsp),%rsp')
        asm.extend('pop %'+reg for reg in reversed(regs))
        asm.extend([f'jz original_{name}',f'jmp {name}_hook'])
        plans.append({'name':name,'offset':address,'length':length,'gate':gate,
                      'expected':elf[address+0x4000:address+0x4000+length].hex()})
    stars_len=trampoline('SortStars',0xca5f8c)
    provides.append('PROVIDE(original_SortByStars = 0x10a5f80);')
    provides.append('PROVIDE(__target_SortByStars_alt = 0x10a60b0);')
    asm += ['.globl gate_SortStars','.type gate_SortStars,@function','gate_SortStars:','pushfq',
            'cmpl $2,dx_init_state(%rip)','je 1f','popfq','jmp original_SortStars','1:','popfq','jmp __target_SortByStars_alt']
    plans.append({'name':'SortStars','offset':0xca5f8c,'length':stars_len,'gate':'gate_SortStars',
                  'expected':elf[0xca5f8c+0x4000:0xca5f8c+0x4000+stars_len].hex()})
    asm.append('.section .note.GNU-stack,"",@progbits')
    (gen/'gates.S').write_text('\n'.join(asm)+'\n')
    (gen/'plan.json').write_text(json.dumps(plans,indent=2))
    (gen/'got_map.json').write_text(json.dumps(got_map,indent=2))
    provide_block='\n'.join(provides)
    script=f'''{provide_block}
SECTIONS {{
      . = {hex(CAVE_START)};
      __blob_start = .;
      .text : {{ *(.text .text.*) }}
      .rodata : {{ *(.rodata .rodata.* .data .data.*) }}
      __blob_end = .;
      . = {hex(STATE_START)};
      __state_start = .;
      .state (NOLOAD) : {{ *(.bss .bss.*) *(COMMON) }}
      __state_end = .;
      /DISCARD/ : {{ *(.eh_frame*) *(.comment) *(.note*) }}
      ASSERT(__blob_end <= {hex(CAVE_END)}, "RB4DX payload exceeds the verified text cave")
      ASSERT(__state_end <= {hex(STATE_END)}, "RB4DX static state exceeds PT_LOAD[2] RW tail")
    }}
'''
    (gen/'link.ld').write_text(script)

def check_pie_relocations(elf):
    for section in elf.iter_sections():
        if section.name in FORBIDDEN_SECTIONS and section['sh_size']:
            raise AssertionError(f'Forbidden non-PIE section in payload: {section.name} ({section["sh_size"]} bytes)')
    reloc_sections=[s for s in elf.iter_sections() if s['sh_type'] in ('SHT_RELA','SHT_REL')]
    assert reloc_sections,'Missing relocation sections (expected --emit-relocs)'
    text=elf.get_section_by_name('.text');code=text.data();start=text['sh_addr']
    symtab=elf.get_section_by_name('.symtab')
    md=Cs(CS_ARCH_X86,CS_MODE_64);md.detail=True
    total=0;relaxed=0
    bad=[]
    for relsec in reloc_sections:
        target=elf.get_section(relsec['sh_info']).name
        for rel in relsec.iter_relocations():
            total+=1
            rtype=rel['r_info_type']
            if target!='.text':
                bad.append((target,hex(rel['r_offset']),rtype))
            elif rtype in ALLOWED_PIC_RELOCS:
                continue
            elif rtype in RELAXED_GOT_RELOCS:
                ins_off=rel['r_offset']-start-(3 if rtype==42 else 2)
                ins=list(md.disasm(code[ins_off:ins_off+15],start+ins_off))
                sym=symtab.get_symbol(rel['r_info_sym'])
                if (ins and ins[0].mnemonic=='lea' and len(ins[0].operands)==2 and
                    ins[0].operands[1].type==X86_OP_MEM and ins[0].operands[1].mem.base==X86_REG_RIP and
                    ins[0].address+ins[0].size+ins[0].operands[1].mem.disp==sym['st_value']):
                    relaxed+=1
                else:
                    bad.append((target,hex(rel['r_offset']),rtype,sym.name))
            else:
                bad.append((target,hex(rel['r_offset']),rtype))
    assert not bad,f'Non-PC-relative relocations found in payload: {bad[:10]}'
    assert total>0,'Expected PC-relative relocations from --emit-relocs'
    return total,relaxed

def resolve_expected_eboot_sha256():
    override = os.environ.get('RB4DX_ALLOW_EBOOT_SHA256', '').strip().lower()
    if not override:
        cfg = ROOT / 'config.json'
        if cfg.is_file():
            override = (json.loads(cfg.read_text()).get('allow_eboot_sha256') or '').strip().lower()
    if override and (len(override) != 64 or any(c not in '0123456789abcdef' for c in override)):
        raise ValueError('RB4DX_ALLOW_EBOOT_SHA256 must be a 64-character hexadecimal SHA256.')
    return override

def verify_stock_eboot_sha256(stock_bytes, allow_eboot_sha256=None):
    actual = hashlib.sha256(stock_bytes).hexdigest()
    override = (allow_eboot_sha256 if allow_eboot_sha256 is not None else resolve_expected_eboot_sha256()).strip().lower()
    if override and (len(override) != 64 or any(c not in '0123456789abcdef' for c in override)):
        raise ValueError('RB4DX_ALLOW_EBOOT_SHA256 must be a 64-character hexadecimal SHA256.')
    if actual == EXPECTED:
        return actual, False
    if override and actual != override:
        raise AssertionError(f'Stock eboot.bin SHA256 does not match explicit override: {actual} != {override}')
    via = ' via override' if override else ' (ELF patch anchors validated)'
    print(f'WARNING: accepting non-reference stock eboot.bin{via} ({actual} != {EXPECTED}).', flush=True)
    return actual, True

def build_one(label,stock,stock_sha=EXPECTED,stock_overridden=False):
    build=ROOT/'static'/label;build.mkdir(exist_ok=True)
    run_compile(label)
    with (build/'payload.elf').open('rb') as stream:
        elf=ELFFile(stream)
        syms={s.name:s['st_value'] for s in elf.get_section_by_name('.symtab').iter_symbols()}
        undefined=[s.name for s in elf.get_section_by_name('.symtab').iter_symbols() if s['st_shndx']=='SHN_UNDEF' and s.name]
        assert not undefined,undefined
        reloc_count,relaxed_got=check_pie_relocations(elf)
        start,end=syms['__blob_start'],syms['__blob_end']
        state_start,state_end=syms['__state_start'],syms['__state_end']
        assert start==CAVE_START and end<=CAVE_END
        assert state_start==STATE_START and state_end<=STATE_END
        blob=bytearray(end-start)
        for section in elf.iter_sections():
            if section['sh_flags']&2 and section['sh_size']:
                address=section['sh_addr']
                if section['sh_type']=='SHT_NOBITS':
                    assert state_start<=address and address+section['sh_size']<=state_end
                else:
                    assert start<=address and address+section['sh_size']<=end
                    blob[address-start:address-start+section['sh_size']]=section.data()
    # Map executable VAs into the unchanged SELF text segment.
    self_text_offset=0xcfd0
    def file_offset(va):return self_text_offset+va-BASE
    result=bytearray(stock)
    at=file_offset(start);assert not any(result[at:at+len(blob)])
    result[at:at+len(blob)]=blob
    plans=json.loads((ROOT/'static/generated/plan.json').read_text())
    changed=[(at,at+len(blob))]
    for plan in plans:
        pos=file_offset(BASE+plan['offset']);length=plan['length']
        assert stock[pos:pos+length].hex()==plan['expected']
        displacement=syms[plan['gate']]-(BASE+plan['offset']+5)
        assert -(1<<31)<=displacement<(1<<31)
        result[pos:pos+length]=b'\xe9'+struct.pack('<i',displacement)+b'\x90'*(length-5)
        changed.append((pos,pos+length))
    # The SELF digest entries in this specific fake SELF are all zero and remain so.
    assert not any(stock[0x8f0:0x8f0+0xc6e0])
    assert len(result)==len(stock) and result[:0x8f0]==stock[:0x8f0]
    for i,(a,b) in enumerate(sorted(changed)):
        if i:assert sorted(changed)[i-1][1]<=a
    cursor=0
    for a,b in sorted(changed):assert result[cursor:a]==stock[cursor:a];cursor=b
    assert result[cursor:]==stock[cursor:]
    (build/'eboot.bin').write_bytes(result)
    report={'input_sha256':stock_sha,'output_sha256':hashlib.sha256(result).hexdigest(),
            'blob_start':hex(start),'blob_end':hex(end),'blob_size':end-start,
            'writable_start':hex(state_start),'writable_end':hex(state_end),'writable_size':state_end-state_start,
            'firmware_independent_got':True,'position_independent':True,
            'pc_relative_relocations':reloc_count,'relaxed_got_to_lea_relocations':relaxed_got,'non_pic_relocations':0,
            'hook_sites':19,'additional_sort_gate':True,'headers_unchanged':True,
            'console_status':'not installed or tested','changed_file_ranges':sorted(changed)}
    if stock_overridden:
        report['input_eboot_override']=True
        report['profile_expected_input_sha256']=EXPECTED
    (build/'report.json').write_text(json.dumps(report,indent=2))
    return bytes(result),report

def main():
    stock=(ROOT/'stock/eboot.bin').read_bytes()
    stock_sha,stock_overridden=verify_stock_eboot_sha256(stock)
    prepare()
    first,report=build_one('build1',stock,stock_sha=stock_sha,stock_overridden=stock_overridden)
    second,_=build_one('build2',stock,stock_sha=stock_sha,stock_overridden=stock_overridden)
    assert first==second,'Non-reproducible executable'
    report['two_builds_identical']=True
    (ROOT/'static/build-report.json').write_text(json.dumps(report,indent=2))
    print(json.dumps(report,indent=2))

if __name__=='__main__':main()
