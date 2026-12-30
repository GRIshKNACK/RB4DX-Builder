/* Private host verification of the exact fs.c, using a separate temporary filesystem. */
#define _GNU_SOURCE
#include "runtime.h"
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <unistd.h>

struct KFileShim { FILE *fp; int is_index; };
static int rootfd=-1,fail_after=-1;
static const char *relative(const char *path){return path[0]=='/'?path+1:path;}
int kopen(const char *path,int flags,mode_t mode) {
    int f=flags&3;
    if(flags&0x8)f|=O_APPEND;if(flags&0x200)f|=O_CREAT;
    if(flags&0x400)f|=O_TRUNC;if(flags&0x800)f|=O_EXCL;
    return (int)syscall(SYS_openat,rootfd,relative(path),f,mode);
}
int kclose(int fd){return (int)syscall(SYS_close,fd);}
int64_t kread(int fd,void *p,size_t n){return syscall(SYS_read,fd,p,n);}
int64_t kseek(int fd,int64_t offset,int whence){return syscall(SYS_lseek,fd,offset,whence);}
int kstat(const char *path,OrbisKernelStat *unused){(void)unused;struct stat s;return (int)syscall(SYS_newfstatat,rootfd,relative(path),&s,0);}
int kunlink(const char *path){return (int)syscall(SYS_unlinkat,rootfd,relative(path),0);}
int krmdir(const char *path){return (int)syscall(SYS_unlinkat,rootfd,relative(path),AT_REMOVEDIR);}
int kmkdir(const char *path,mode_t mode){return (int)syscall(SYS_mkdirat,rootfd,relative(path),mode);}

KFile *kfile_open(const char *path,const char *mode) {
    int flags=0;
    if(!strcmp(mode,"wb"))flags=O_WRONLY|O_CREAT|O_TRUNC;
    else if(!strcmp(mode,"w+b"))flags=O_RDWR|O_CREAT|O_TRUNC;
    else if(!strcmp(mode,"r+b"))flags=O_RDWR;
    else if(!strcmp(mode,"a+b"))flags=O_RDWR|O_CREAT|O_APPEND;
    else if(!strcmp(mode,"ab"))flags=O_WRONLY|O_CREAT|O_APPEND;
    else if(!strcmp(mode,"rb"))flags=O_RDONLY;
    else return NULL;
    int fd=(int)syscall(SYS_openat,rootfd,relative(path),flags,0666);
    if(fd<0)return NULL;
    FILE *fp=fdopen(fd,mode);
    if(!fp){close(fd);return NULL;}
    KFile *shim=(KFile *)calloc(1,sizeof(KFile));
    if(!shim){fclose(fp);return NULL;}
    shim->fp=fp;shim->is_index=strstr(path,".index-")!=NULL;
    return shim;
}
int kfile_close(KFile *f){if(!f)return -1;int r=fclose(f->fp);free(f);return r;}
size_t kfile_read(void *p,size_t sz,size_t n,KFile *f){return fread(p,sz,n,f->fp);}
size_t kfile_write(const void *p,size_t sz,size_t n,KFile *f){
    size_t total=sz*n;
    if(f->is_index && fail_after>=0){
        if(!fail_after){errno=EIO;return 0;}
        if(total>(size_t)fail_after)total=(size_t)fail_after;
        fail_after-=(int)total;
        return fwrite(p,1,total,f->fp);
    }
    return fwrite(p,sz,n,f->fp);
}
int kfile_seek(KFile *f,long off,int whence){return fseek(f->fp,off,whence);}
long kfile_tell(KFile *f){return ftell(f->fp);}
int kfile_flush(KFile *f){return fflush(f->fp);}

#include "fs_under_test.c"

static void put(const char *path,const char *text){
    dx_parent_dirs(path);KFile *fp=kfile_open(path,"wb");assert(fp);
    assert(kfile_write(text,1,strlen(text),fp)==strlen(text));assert(!kfile_close(fp));
}
static void expect(const char *path,const char *text){
    char buffer[128]={0};int fd=open(path,0);assert(fd>=0);
    assert(fd<STREAM_FD_BASE);
    assert(write(fd,"Z",1)==-1);
    ssize_t n=read(fd,buffer,sizeof(buffer)-1);assert(n>=0);assert(!close(fd));
    assert(!strcmp(buffer,text));
}
static void cold_boot(void){
    if(current_index)memset(current_index,0,sizeof(*current_index));
    if(scratch_index)memset(scratch_index,0,sizeof(*scratch_index));
    index_valid=0;index_lock=0;stream_lock=0;assert(dx_fs_init()==0);
}
int main(void){
    char root[]="/tmp/rb4dx-fs-XXXXXX";assert(mkdtemp(root));
    rootfd=(int)syscall(SYS_openat,AT_FDCWD,root,O_RDONLY|O_DIRECTORY,0);assert(rootfd>=0);
    assert(!kmkdir("/data",0777));assert(!kmkdir("/data/RB4DX",0777));
    assert(!kmkdir("/app0",0777));assert(!kmkdir("/app0/RB4DX",0777));
    put("/app0/RB4DX/ps4/dx/config.bin","DEFAULT");
    put("/app0/RB4DX/ps4/dx/other.bin","SECOND");
    put("/data/RB4DX/ps4/dx/config.bin","OLD DATA");
    cold_boot();
    expect("/data/GoldHEN/RB4DX/ps4/config/../dx/config.bin","DEFAULT");
    int fd=open("/data/RB4DX/ps4/dx/config.bin",2);assert(fd>=STREAM_FD_BASE);
    assert(write(fd,"N",1)==1);assert(!close(fd));
    expect("/data/RB4DX/ps4/dx/config.bin","NEFAULT");
    cold_boot();expect("/data/RB4DX/ps4/dx/config.bin","NEFAULT");
    // Fail during the next index payload, then simulate a fresh process.
    fail_after=12;assert(open("/data/RB4DX/ps4/dx/other.bin",2)<0);fail_after=-1;
    cold_boot();expect("/data/RB4DX/ps4/dx/config.bin","NEFAULT");
    expect("/data/RB4DX/ps4/dx/other.bin","SECOND");
    fd=open("/data/RB4DX/ps4/dx/other.bin",2);assert(fd>=STREAM_FD_BASE);assert(write(fd,"X",1)==1);assert(!close(fd));
    expect("/data/RB4DX/ps4/dx/other.bin","XECOND");
    // Damage the latest checksummed slot; the previous committed slot must win.
    const char *slot=(current_index->generation&1)?"/data/RB4DX/.index-a":"/data/RB4DX/.index-b";
    KFile *sfp=kfile_open(slot,"r+b");assert(sfp);assert(kfile_seek(sfp,20,0)==0);
    unsigned char byte;assert(kfile_read(&byte,1,1,sfp)==1);byte^=0x80;
    assert(kfile_seek(sfp,20,0)==0);assert(kfile_write(&byte,1,1,sfp)==1);assert(!kfile_close(sfp));
    cold_boot();expect("/data/RB4DX/ps4/dx/config.bin","NEFAULT");
    expect("/data/RB4DX/ps4/dx/other.bin","SECOND");
    assert(sceKernelUnlink("/data/RB4DX/ps4/dx/config.bin")==0);
    cold_boot();assert(!dx_exists("/data/RB4DX/ps4/dx/config.bin"));
    assert(open("/data/RB4DX/ps4/dx/config.bin",0)<0);
    // Test rename (copy + tombstone) and non-owned normal file write/read.
    assert(sceKernelRename("/data/RB4DX/ps4/dx/other.bin","/data/RB4DX/ps4/dx/moved.bin")==0);
    cold_boot();assert(!dx_exists("/data/RB4DX/ps4/dx/other.bin"));
    expect("/data/RB4DX/ps4/dx/moved.bin","SECOND");
    fd=open("/normal.bin",0x601,0666);assert(fd>=STREAM_FD_BASE);assert(write(fd,"normal",6)==6);assert(!close(fd));
    expect("/normal.bin","normal");
    assert(open("/data/RB4DX/ps4/../../../../normal.bin",0x601,0666)<0);
    expect("/normal.bin","normal");
    assert(open("/data/RB4DX/ps4/../.index-a",0x601,0666)<0);
    puts("PASS: bundled reads, legacy paths, safe normalization, COW, persistence, interrupted index writes, checksum recovery, tombstones, rename, handle separation, normal file behavior.");
    printf("Isolated fixture: %s\n",root);
    return 0;
}
