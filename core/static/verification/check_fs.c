/* Private host verification of the exact fs.c, using a separate temporary filesystem. */
#ifdef RB4DX_FS_DLL
#include "runtime.h"

typedef struct {
    int (*kopen)(const char *, int, int);
    int (*kclose)(int);
    int64_t (*kread)(int, void *, size_t);
    int64_t (*kseek)(int, int64_t, int);
    int (*kstat)(const char *);
    int (*kunlink)(const char *);
    int (*kmkdir)(const char *, int);
    int (*krmdir)(const char *);
    void *(*kfile_open)(const char *, const char *);
    int (*kfile_close)(void *);
    size_t (*kfile_read)(void *, size_t, size_t, void *);
    size_t (*kfile_write)(const void *, size_t, size_t, void *);
    int (*kfile_seek)(void *, long, int);
    long (*kfile_tell)(void *);
    int (*kfile_flush)(void *);
    void (*set_fail_after)(int);
} FsHostOps;

static FsHostOps g_ops;
static unsigned char g_heap[2 * 1024 * 1024];
static size_t g_heap_pos = 0;

void *calloc(size_t nmemb, size_t size) {
    size_t total = nmemb * size;
    size_t aligned = (total + 15U) & ~15U;
    if (aligned > sizeof(g_heap) - g_heap_pos) return NULL;
    void *ptr = &g_heap[g_heap_pos];
    g_heap_pos += aligned;
    memset(ptr, 0, total);
    return ptr;
}
void *memcpy(void *dst, const void *src, size_t n) {
    unsigned char *d = (unsigned char *)dst;
    const unsigned char *s = (const unsigned char *)src;
    while (n--) *d++ = *s++;
    return dst;
}
void *memset(void *dst, int c, size_t n) {
    unsigned char *d = (unsigned char *)dst;
    while (n--) *d++ = (unsigned char)c;
    return dst;
}
void *memchr(const void *s, int c, size_t n) {
    const unsigned char *p = (const unsigned char *)s;
    while (n--) {
        if (*p == (unsigned char)c) return (void *)p;
        p++;
    }
    return NULL;
}
size_t strlen(const char *s) {
    const char *p = s;
    while (*p) p++;
    return (size_t)(p - s);
}
int strcmp(const char *a, const char *b) {
    while (*a && *a == *b) { a++; b++; }
    return (int)(unsigned char)*a - (int)(unsigned char)*b;
}
int strncmp(const char *a, const char *b, size_t n) {
    while (n && *a && *a == *b) { a++; b++; n--; }
    return n ? ((int)(unsigned char)*a - (int)(unsigned char)*b) : 0;
}
char *strcpy(char *dst, const char *src) {
    char *r = dst;
    while ((*dst++ = *src++) != 0) {}
    return r;
}
int snprintf(char *buf, size_t n, const char *fmt, ...) {
    va_list ap;
    va_start(ap, fmt);
    size_t pos = 0;
    for (const char *p = fmt; *p; p++) {
        if (p[0] == '%' && p[1] == 's') {
            const char *s = va_arg(ap, const char *);
            if (!s) s = "(null)";
            while (*s) {
                if (n && pos + 1 < n) buf[pos] = *s;
                pos++;
                s++;
            }
            p++;
        } else {
            if (n && pos + 1 < n) buf[pos] = *p;
            pos++;
        }
    }
    if (n) buf[pos < n ? pos : n - 1] = '\0';
    va_end(ap);
    return (int)pos;
}

int kopen(const char *path, int flags, mode_t mode) { return g_ops.kopen(path, flags, (int)mode); }
int kclose(int fd) { return g_ops.kclose(fd); }
int64_t kread(int fd, void *p, size_t n) { return g_ops.kread(fd, p, n); }
int64_t kseek(int fd, int64_t offset, int whence) { return g_ops.kseek(fd, offset, whence); }
int kstat(const char *path, OrbisKernelStat *unused) { (void)unused; return g_ops.kstat(path); }
int kunlink(const char *path) { return g_ops.kunlink(path); }
int kmkdir(const char *path, mode_t mode) { return g_ops.kmkdir(path, (int)mode); }
int krmdir(const char *path) { return g_ops.krmdir(path); }
KFile *kfile_open(const char *path, const char *mode) { return (KFile *)g_ops.kfile_open(path, mode); }
int kfile_close(KFile *f) { return g_ops.kfile_close(f); }
size_t kfile_read(void *p, size_t sz, size_t n, KFile *f) { return g_ops.kfile_read(p, sz, n, f); }
size_t kfile_write(const void *p, size_t sz, size_t n, KFile *f) { return g_ops.kfile_write(p, sz, n, f); }
int kfile_seek(KFile *f, long off, int whence) { return g_ops.kfile_seek(f, off, whence); }
long kfile_tell(KFile *f) { return g_ops.kfile_tell(f); }
int kfile_flush(KFile *f) { return g_ops.kfile_flush(f); }

#include "fs_under_test.c"

#define CHECK(cond, code) do { if (!(cond)) return (code); } while (0)

static int put_file(const char *path, const char *text) {
    dx_parent_dirs(path);
    KFile *fp = kfile_open(path, "wb");
    if (!fp) return -1;
    size_t len = strlen(text);
    if (kfile_write(text, 1, len, fp) != len) return -2;
    if (kfile_close(fp) != 0) return -3;
    return 0;
}

static int expect_file(const char *path, const char *text) {
    char buffer[128];
    memset(buffer, 0, sizeof(buffer));
    int fd = open(path, 0);
    if (fd < 0) return -1;
    if (fd >= STREAM_FD_BASE) return -2;
    if (write(fd, "Z", 1) != -1) return -3;
    ssize_t n = read(fd, buffer, sizeof(buffer) - 1);
    if (n < 0) return -4;
    if (close(fd) != 0) return -5;
    if (strcmp(buffer, text) != 0) return -6;
    return 0;
}

static int cold_boot(void) {
    if (current_index) memset(current_index, 0, sizeof(*current_index));
    if (scratch_index) memset(scratch_index, 0, sizeof(*scratch_index));
    index_valid = 0;
    index_lock = 0;
    stream_lock = 0;
    return dx_fs_init();
}

__declspec(dllexport) int fs_test_run_all(const FsHostOps *ops) {
    g_ops = *ops;
    g_heap_pos = 0;
    current_index = NULL;
    scratch_index = NULL;
    stream_slots = NULL;
    index_valid = 0;
    index_lock = 0;
    stream_lock = 0;

    CHECK(kmkdir("/data", 0777) == 0, 10);
    CHECK(kmkdir("/data/RB4DX", 0777) == 0, 11);
    CHECK(kmkdir("/app0", 0777) == 0, 12);
    CHECK(kmkdir("/app0/RB4DX", 0777) == 0, 13);
    CHECK(put_file("/app0/RB4DX/ps4/dx/config.bin", "DEFAULT") == 0, 14);
    CHECK(put_file("/app0/RB4DX/ps4/dx/other.bin", "SECOND") == 0, 15);
    CHECK(put_file("/data/RB4DX/ps4/dx/config.bin", "OLD DATA") == 0, 16);
    CHECK(cold_boot() == 0, 17);
    CHECK(expect_file("/data/GoldHEN/RB4DX/ps4/config/../dx/config.bin", "DEFAULT") == 0, 18);

    int fd = open("/data/RB4DX/ps4/dx/config.bin", 2);
    CHECK(fd >= STREAM_FD_BASE, 19);
    CHECK(write(fd, "N", 1) == 1, 20);
    CHECK(close(fd) == 0, 21);
    CHECK(expect_file("/data/RB4DX/ps4/dx/config.bin", "NEFAULT") == 0, 22);
    CHECK(cold_boot() == 0, 23);
    CHECK(expect_file("/data/RB4DX/ps4/dx/config.bin", "NEFAULT") == 0, 24);

    // Fail during the next index payload, then simulate a fresh process.
    g_ops.set_fail_after(12);
    CHECK(open("/data/RB4DX/ps4/dx/other.bin", 2) < 0, 25);
    g_ops.set_fail_after(-1);
    CHECK(cold_boot() == 0, 26);
    CHECK(expect_file("/data/RB4DX/ps4/dx/config.bin", "NEFAULT") == 0, 27);
    CHECK(expect_file("/data/RB4DX/ps4/dx/other.bin", "SECOND") == 0, 28);

    fd = open("/data/RB4DX/ps4/dx/other.bin", 2);
    CHECK(fd >= STREAM_FD_BASE, 29);
    CHECK(write(fd, "X", 1) == 1, 30);
    CHECK(close(fd) == 0, 31);
    CHECK(expect_file("/data/RB4DX/ps4/dx/other.bin", "XECOND") == 0, 32);

    // Damage the latest checksummed slot; the previous committed slot must win.
    const char *slot = (current_index->generation & 1) ? "/data/RB4DX/.index-a" : "/data/RB4DX/.index-b";
    KFile *sfp = kfile_open(slot, "r+b");
    CHECK(sfp != NULL, 33);
    CHECK(kfile_seek(sfp, 20, 0) == 0, 34);
    unsigned char byte = 0;
    CHECK(kfile_read(&byte, 1, 1, sfp) == 1, 35);
    byte ^= 0x80;
    CHECK(kfile_seek(sfp, 20, 0) == 0, 36);
    CHECK(kfile_write(&byte, 1, 1, sfp) == 1, 37);
    CHECK(kfile_close(sfp) == 0, 38);

    CHECK(cold_boot() == 0, 39);
    CHECK(expect_file("/data/RB4DX/ps4/dx/config.bin", "NEFAULT") == 0, 40);
    CHECK(expect_file("/data/RB4DX/ps4/dx/other.bin", "SECOND") == 0, 41);

    CHECK(sceKernelUnlink("/data/RB4DX/ps4/dx/config.bin") == 0, 42);
    CHECK(cold_boot() == 0, 43);
    CHECK(!dx_exists("/data/RB4DX/ps4/dx/config.bin"), 44);
    CHECK(open("/data/RB4DX/ps4/dx/config.bin", 0) < 0, 45);

    // Test rename (copy + tombstone) and non-owned normal file write/read.
    CHECK(sceKernelRename("/data/RB4DX/ps4/dx/other.bin", "/data/RB4DX/ps4/dx/moved.bin") == 0, 46);
    CHECK(cold_boot() == 0, 47);
    CHECK(!dx_exists("/data/RB4DX/ps4/dx/other.bin"), 48);
    CHECK(expect_file("/data/RB4DX/ps4/dx/moved.bin", "SECOND") == 0, 49);

    fd = open("/normal.bin", 0x601, 0666);
    CHECK(fd >= STREAM_FD_BASE, 50);
    CHECK(write(fd, "normal", 6) == 6, 51);
    CHECK(close(fd) == 0, 52);
    CHECK(expect_file("/normal.bin", "normal") == 0, 53);
    CHECK(open("/data/RB4DX/ps4/../../../../normal.bin", 0x601, 0666) < 0, 54);
    CHECK(expect_file("/normal.bin", "normal") == 0, 55);
    CHECK(open("/data/RB4DX/ps4/../.index-a", 0x601, 0666) < 0, 56);

    // Test /data/RB4DX/override/ precedence over /app0/RB4DX/, fallback when absent,
    // and preservation of /data/RB4DX/ user settings and customization files.
    CHECK(put_file("/app0/RB4DX/ps4/dx/asset.dta", "BUNDLED_ASSET") == 0, 57);
    CHECK(put_file("/app0/RB4DX/ps4/dx/fallback.dta", "BUNDLED_FALLBACK") == 0, 58);
    CHECK(put_file("/data/RB4DX/override/ps4/dx/asset.dta", "OVERRIDE_ASSET") == 0, 59);
    CHECK(put_file("/data/RB4DX/override/ps4/dx/new_nightly.dta", "NEW_NIGHTLY") == 0, 60);
    CHECK(put_file("/data/RB4DX/dx_settings.dta", "USER_SETTINGS") == 0, 61);
    CHECK(cold_boot() == 0, 62);
    CHECK(expect_file("/app0/RB4DX/ps4/dx/asset.dta", "OVERRIDE_ASSET") == 0, 63);
    CHECK(expect_file("/data/RB4DX/ps4/dx/asset.dta", "OVERRIDE_ASSET") == 0, 64);
    CHECK(expect_file("/data/GoldHEN/RB4DX/ps4/dx/asset.dta", "OVERRIDE_ASSET") == 0, 65);
    CHECK(expect_file("/app0/RB4DX/ps4/dx/fallback.dta", "BUNDLED_FALLBACK") == 0, 66);
    CHECK(expect_file("/data/RB4DX/ps4/dx/fallback.dta", "BUNDLED_FALLBACK") == 0, 67);
    CHECK(dx_exists("/app0/RB4DX/ps4/dx/new_nightly.dta"), 68);
    CHECK(expect_file("/app0/RB4DX/ps4/dx/new_nightly.dta", "NEW_NIGHTLY") == 0, 69);
    CHECK(expect_file("/data/RB4DX/ps4/dx/new_nightly.dta", "NEW_NIGHTLY") == 0, 70);
    CHECK(expect_file("/data/RB4DX/dx_settings.dta", "USER_SETTINGS") == 0, 71);
    {
        char ov_buf[512];
        CHECK(dx_app0_override("app0:/RB4DX/ps4/dx/asset.dta", ov_buf, sizeof(ov_buf)) == 0, 72);
        CHECK(strcmp(ov_buf, "/data/RB4DX/override/ps4/dx/asset.dta") == 0, 73);
        CHECK(dx_app0_override("/app0/RB4DX/ps4/dx/fallback.dta", ov_buf, sizeof(ov_buf)) < 0, 74);
        CHECK(dx_app0_override("/app0/RB4DX/../../normal.bin", ov_buf, sizeof(ov_buf)) < 0, 75);
        CHECK(dx_app0_override("/app0/RB4DX/ps4/dx/asset.dta", ov_buf, 8) < 0, 76);
    }
    // User COW write to an overridden key commits into /data/RB4DX/ without mutating /data/RB4DX/override/.
    fd = open("/data/RB4DX/dx_settings.dta", 0x601, 0666);
    CHECK(fd >= STREAM_FD_BASE, 77);
    CHECK(write(fd, "USER_SAVED", 10) == 10, 78);
    CHECK(close(fd) == 0, 79);
    CHECK(cold_boot() == 0, 80);
    CHECK(expect_file("/data/RB4DX/dx_settings.dta", "USER_SAVED") == 0, 81);
    CHECK(expect_file("/app0/RB4DX/ps4/dx/asset.dta", "OVERRIDE_ASSET") == 0, 82);
    return 0;
}
#else
#ifndef _WIN32
#define _GNU_SOURCE
#endif
#define _CRT_SECURE_NO_WARNINGS
#include "runtime.h"
#include <assert.h>
#include <errno.h>
#include <fcntl.h>
#include <sys/stat.h>

#ifdef _WIN32
#include <direct.h>
#include <io.h>
#include <windows.h>

struct KFileShim { FILE *fp; int is_index; };
static char root_dir[512];
static int fail_after = -1;

static int resolve_host_path(const char *path, char *out, size_t n) {
    if (!path) return -1;
    const char *rel = path[0] == '/' ? path + 1 : path;
    size_t rlen = strlen(root_dir);
    if (rlen + 1 + strlen(rel) + 1 > n) return -1;
    memcpy(out, root_dir, rlen);
    size_t pos = rlen;
    if (rel[0]) {
        out[pos++] = '\\';
        for (const char *p = rel; *p; p++) {
            out[pos++] = (*p == '/') ? '\\' : *p;
        }
    }
    out[pos] = '\0';
    return 0;
}

int kopen(const char *path, int flags, mode_t mode) {
    (void)mode;
    char full[1024];
    if (resolve_host_path(path, full, sizeof(full)) < 0) return -1;
    int f = _O_BINARY;
    int acc = flags & 3;
    if (acc == 0) f |= _O_RDONLY;
    else if (acc == 1) f |= _O_WRONLY;
    else f |= _O_RDWR;
    if (flags & 0x8) f |= _O_APPEND;
    if (flags & 0x200) f |= _O_CREAT;
    if (flags & 0x400) f |= _O_TRUNC;
    if (flags & 0x800) f |= _O_EXCL;
    return _open(full, f, _S_IREAD | _S_IWRITE);
}
int kclose(int fd) { return _close(fd); }
int64_t kread(int fd, void *p, size_t n) { return (int64_t)_read(fd, p, (unsigned int)n); }
int64_t kseek(int fd, int64_t offset, int whence) { return (int64_t)_lseek(fd, (long)offset, whence); }
int kstat(const char *path, OrbisKernelStat *unused) {
    (void)unused;
    char full[1024];
    if (resolve_host_path(path, full, sizeof(full)) < 0) return -1;
    struct _stat s;
    return _stat(full, &s);
}
int kunlink(const char *path) {
    char full[1024];
    if (resolve_host_path(path, full, sizeof(full)) < 0) return -1;
    return _unlink(full);
}
int krmdir(const char *path) {
    char full[1024];
    if (resolve_host_path(path, full, sizeof(full)) < 0) return -1;
    return _rmdir(full);
}
int kmkdir(const char *path, mode_t mode) {
    (void)mode;
    char full[1024];
    if (resolve_host_path(path, full, sizeof(full)) < 0) return -1;
    return _mkdir(full);
}

KFile *kfile_open(const char *path, const char *mode) {
    char full[1024];
    if (resolve_host_path(path, full, sizeof(full)) < 0) return NULL;
    if (strcmp(mode, "wb") && strcmp(mode, "w+b") && strcmp(mode, "r+b") &&
        strcmp(mode, "a+b") && strcmp(mode, "ab") && strcmp(mode, "rb"))
        return NULL;
    FILE *fp = fopen(full, mode);
    if (!fp) return NULL;
    KFile *shim = (KFile *)calloc(1, sizeof(KFile));
    if (!shim) { fclose(fp); return NULL; }
    shim->fp = fp;
    shim->is_index = strstr(path, ".index-") != NULL;
    return shim;
}
#else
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
#endif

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
int main(int argc, char **argv){
#ifdef _WIN32
    if (argc > 1 && argv[1] && argv[1][0]) {
        snprintf(root_dir, sizeof(root_dir), "%s", argv[1]);
    } else {
        char tmp_base[260];
        DWORD len = GetTempPathA((DWORD)sizeof(tmp_base), tmp_base);
        assert(len > 0 && len < sizeof(tmp_base));
        snprintf(root_dir, sizeof(root_dir), "%srb4dx-fs-%lu", tmp_base, (unsigned long)GetCurrentProcessId());
    }
    CreateDirectoryA(root_dir, NULL);
    const char *root = root_dir;
#else
    (void)argc; (void)argv;
    char root[]="/tmp/rb4dx-fs-XXXXXX";assert(mkdtemp(root));
    rootfd=(int)syscall(SYS_openat,AT_FDCWD,root,O_RDONLY|O_DIRECTORY,0);assert(rootfd>=0);
#endif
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
    put("/app0/RB4DX/ps4/dx/asset.dta","BUNDLED_ASSET");
    put("/app0/RB4DX/ps4/dx/fallback.dta","BUNDLED_FALLBACK");
    put("/data/RB4DX/override/ps4/dx/asset.dta","OVERRIDE_ASSET");
    put("/data/RB4DX/override/ps4/dx/new_nightly.dta","NEW_NIGHTLY");
    put("/data/RB4DX/dx_settings.dta","USER_SETTINGS");
    cold_boot();
    expect("/app0/RB4DX/ps4/dx/asset.dta","OVERRIDE_ASSET");
    expect("/data/RB4DX/ps4/dx/asset.dta","OVERRIDE_ASSET");
    expect("/data/GoldHEN/RB4DX/ps4/dx/asset.dta","OVERRIDE_ASSET");
    expect("/app0/RB4DX/ps4/dx/fallback.dta","BUNDLED_FALLBACK");
    expect("/data/RB4DX/ps4/dx/fallback.dta","BUNDLED_FALLBACK");
    assert(dx_exists("/app0/RB4DX/ps4/dx/new_nightly.dta"));
    expect("/app0/RB4DX/ps4/dx/new_nightly.dta","NEW_NIGHTLY");
    expect("/data/RB4DX/ps4/dx/new_nightly.dta","NEW_NIGHTLY");
    expect("/data/RB4DX/dx_settings.dta","USER_SETTINGS");
    {
        char ov_buf[512];
        assert(dx_app0_override("app0:/RB4DX/ps4/dx/asset.dta",ov_buf,sizeof(ov_buf))==0);
        assert(!strcmp(ov_buf,"/data/RB4DX/override/ps4/dx/asset.dta"));
        assert(dx_app0_override("/app0/RB4DX/ps4/dx/fallback.dta",ov_buf,sizeof(ov_buf))<0);
        assert(dx_app0_override("/app0/RB4DX/../../normal.bin",ov_buf,sizeof(ov_buf))<0);
        assert(dx_app0_override("/app0/RB4DX/ps4/dx/asset.dta",ov_buf,8)<0);
    }
    fd=open("/data/RB4DX/dx_settings.dta",0x601,0666);assert(fd>=STREAM_FD_BASE);
    assert(write(fd,"USER_SAVED",10)==10);assert(!close(fd));
    cold_boot();
    expect("/data/RB4DX/dx_settings.dta","USER_SAVED");
    expect("/app0/RB4DX/ps4/dx/asset.dta","OVERRIDE_ASSET");
    puts("PASS: bundled reads, /data/RB4DX/override/ precedence & fallback, legacy paths, safe normalization, COW, persistence, interrupted index writes, checksum recovery, tombstones, rename, handle separation, normal file behavior.");
    printf("Isolated fixture: %s\n",root);
    return 0;
}
#endif
