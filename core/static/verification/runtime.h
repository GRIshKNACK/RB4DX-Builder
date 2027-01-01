#pragma once
#ifdef RB4DX_FS_DLL
#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>
#include <stdarg.h>
typedef int mode_t;
typedef long long ssize_t;
typedef long long off_t;
void *calloc(size_t nmemb, size_t size);
void *memcpy(void *dst, const void *src, size_t n);
void *memset(void *dst, int c, size_t n);
void *memchr(const void *s, int c, size_t n);
size_t strlen(const char *s);
int strcmp(const char *a, const char *b);
int strncmp(const char *a, const char *b, size_t n);
char *strcpy(char *dst, const char *src);
int snprintf(char *buf, size_t n, const char *fmt, ...);
#else
#include <stdio.h>
#include <stdlib.h>
#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>
#include <stdarg.h>
#include <string.h>
#include <sys/types.h>
#ifdef _WIN32
typedef int mode_t;
typedef long long ssize_t;
#endif
#endif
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
int dx_app0_override(const char *,char *,size_t);
int dx_parent_dirs(const char *);
int dx_copy_raw(const char *,const char *,int);
