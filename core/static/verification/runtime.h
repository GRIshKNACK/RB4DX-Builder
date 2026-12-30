#pragma once
#include <stdio.h>
#include <stdlib.h>
#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>
#include <stdarg.h>
#include <string.h>
#include <sys/types.h>
typedef uint16_t OrbisKernelMode;
typedef struct { unsigned char unused[256]; } OrbisKernelStat;
typedef struct KFileShim KFile;
int kopen(const char *,int,mode_t);
int kclose(int);
int64_t kread(int,void *,size_t);
int64_t kseek(int,int64_t,int);
int kstat(const char *,OrbisKernelStat *);
int kunlink(const char *);
int kmkdir(const char *,mode_t);
int krmdir(const char *);
KFile *kfile_open(const char *,const char *);
int kfile_close(KFile *);
size_t kfile_read(void *,size_t,size_t,KFile *);
size_t kfile_write(const void *,size_t,size_t,KFile *);
int kfile_seek(KFile *,long,int);
long kfile_tell(KFile *);
int kfile_flush(KFile *);
int dx_fs_init(void);
const char *dx_key(const char *);
int dx_owned(const char *);
int dx_normalize(const char *,char *,size_t);
int dx_resolve(const char *,char *,size_t);
int dx_parent_dirs(const char *);
int dx_copy_raw(const char *,const char *,int);
