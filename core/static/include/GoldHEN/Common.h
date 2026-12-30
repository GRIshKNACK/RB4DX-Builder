#pragma once
#include <stdbool.h>
#include <stdint.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdarg.h>
#include <orbis/libkernel.h>
struct proc_info { int unused; };
void native_log(const char *, ...);
void native_sort_patch(void);
char *native_return_text(int,const char *);
int dx_exists(const char *);
void *dx_game_file(const char *,int);
uint64_t dx_image_base(void);
#define klog native_log
#define HOOK_INIT(name) extern void original_##name(void)
#define HOOK_EXTERN(name) extern void original_##name(void)
#define HOOK(name) ((void)0)
#define HOOK_CONTINUE(name,type,...) ((type)original_##name)(__VA_ARGS__)
#define UNHOOK(name) ((void)0)
