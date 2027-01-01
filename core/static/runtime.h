#pragma once
#include <GoldHEN/Common.h>
#include <fcntl.h>
#include <sys/stat.h>

typedef FILE KFile;

int32_t GameKernelOpen(const char *, int32_t, mode_t);
int32_t GameKernelClose(int32_t);
int64_t GameKernelRead(int32_t, void *, size_t);
int64_t GameKernelLseek(int32_t, int64_t, int32_t);
int32_t GameKernelStat(const char *, OrbisKernelStat *);
int32_t GameKernelMkdir(const char *, mode_t);
int32_t GameKernelUnlink(const char *);
int32_t GameKernelIsNeoMode(void);
int32_t GamePthreadKeyCreate(OrbisPthreadKey *, void (*)(void *));
void *GamePthreadGetspecific(OrbisPthreadKey);
int32_t GamePthreadSetspecific(OrbisPthreadKey, const void *);
KFile *GameFopen(const char *, const char *);
int GameFclose(KFile *);
size_t GameFread(void *, size_t, size_t, KFile *);
size_t GameFwrite(const void *, size_t, size_t, KFile *);
int GameFseek(KFile *, long, int);
long GameFtell(KFile *);
int GameFflush(KFile *);

#define kopen GameKernelOpen
#define kclose GameKernelClose
#define kread GameKernelRead
#define kseek GameKernelLseek
#define kstat GameKernelStat
#define kmkdir GameKernelMkdir
#define kunlink GameKernelUnlink
#define krmdir(path) ((void)(path), -1)
#define kfile_open GameFopen
#define kfile_close GameFclose
#define kfile_read GameFread
#define kfile_write GameFwrite
#define kfile_seek GameFseek
#define kfile_tell GameFtell
#define kfile_flush GameFflush

int dx_vars_init(void);
int dx_fs_init(void);
int dx_resolve(const char *, char *, size_t);
int dx_app0_override(const char *, char *, size_t);
int dx_write_path(const char *, char *, size_t, int);
const char *dx_key(const char *);
int dx_owned(const char *);
int dx_normalize(const char *, char *, size_t);
int dx_copy_raw(const char *, const char *, int);
int dx_parent_dirs(const char *);
