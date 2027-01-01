#include "runtime.h"

static OrbisPthreadKey text_key;
extern int module_start(size_t,const void *);

unsigned dx_init_state;
#define INIT_WORD (&dx_init_state)

int dx_bootstrap(void) {
    unsigned state=__atomic_load_n(INIT_WORD,__ATOMIC_ACQUIRE);
    if(state==2)return 1;
    if(state==3)return 0;
    if(state==1){
        do{__asm__ volatile("pause");state=__atomic_load_n(INIT_WORD,__ATOMIC_ACQUIRE);}while(state==1);
        return state==2;
    }
    unsigned expected=0;
    if(!__atomic_compare_exchange_n(INIT_WORD,&expected,1,0,__ATOMIC_ACQ_REL,__ATOMIC_ACQUIRE)){
        do{__asm__ volatile("pause");state=__atomic_load_n(INIT_WORD,__ATOMIC_ACQUIRE);}while(state==1);
        return state==2;
    }
    if(dx_vars_init()<0)goto failed;
    if(dx_fs_init()<0)goto failed;
    if(GamePthreadKeyCreate(&text_key,free)<0)goto failed;
    if(module_start(0,NULL)<0)goto failed;
    native_log("RB4DX static initialization complete; 19 hooks active (PIE/GOT, base=0x%lx)\n",(unsigned long)dx_image_base());
    __atomic_store_n(INIT_WORD,2,__ATOMIC_RELEASE);
    return 1;
failed:
    __atomic_store_n(INIT_WORD,3,__ATOMIC_RELEASE);
    return 0;
}

void native_log(const char *format,...) {
    char buf[1024];va_list ap;va_start(ap,format);
    int n=vsnprintf(buf,sizeof(buf),format,ap);va_end(ap);
    if(n<=0)return;if(n>=(int)sizeof(buf))n=sizeof(buf)-1;
    KFile *fp=kfile_open("/data/RB4DX/static.log","ab");
    if(fp){kfile_write(buf,1,(size_t)n,fp);kfile_flush(fp);kfile_close(fp);}
}
void native_sort_patch(void){}

void *calloc(size_t n,size_t size){if(n && size>SIZE_MAX/n)return NULL;void *p=malloc(n*size);if(p)memset(p,0,n*size);return p;}
char *native_return_text(int slot,const char *text) {
    char *buffer=GamePthreadGetspecific(text_key);
    if(!buffer){buffer=calloc(1,8192);if(!buffer)return "";
        if(GamePthreadSetspecific(text_key,buffer)<0){free(buffer);return "";}}
    char *out=buffer+(slot?4096:0);if(out!=text)snprintf(out,4096,"%s",text);return out;
}
int vsprintf(char *out,const char *format,va_list ap){return vsnprintf(out,1024,format,ap);}
int32_t sceKernelSendNotificationRequest(int32_t device,OrbisNotificationRequest *request,size_t size,int32_t blocking){(void)device;(void)request;(void)size;(void)blocking;return 0;}
int32_t sceKernelHasNeoMode(void){return GameKernelIsNeoMode();}

extern void *original_NewFile(const char *,int);
void *dx_game_file(const char *path,int mode) {
    if(!path)return original_NewFile(path,mode);
    const char *key=dx_key(path);int managed=key!=NULL;
    if(!key && dx_owned(path))return NULL;
    char actual[512],gamepath[528];
    if(!key && mode<=2 && dx_app0_override(path,actual,sizeof(actual))==0){
        int gn=snprintf(gamepath,sizeof(gamepath),"data:%s",actual+5);
        if(gn>0 && (size_t)gn<sizeof(gamepath))return original_NewFile(gamepath,mode==2?2:1);
    }
    char prefixed[512];
    if(!key && path[0]!='/' && !strchr(path,':')){
        int n=snprintf(prefixed,sizeof(prefixed),"/data/RB4DX/%s",path);
        if(n>0 && n<(int)sizeof(prefixed))key=dx_key(prefixed);
    }
    if(!key)return original_NewFile(path,mode);
    if(mode<=2){
        if(dx_resolve(key,actual,sizeof(actual))<0)return managed ? NULL : original_NewFile(path,mode);
        const char *drive=!strncmp(actual,"/app0/",6)?"app0:":"data:";
        int gn=snprintf(gamepath,sizeof(gamepath),"%s%s",drive,actual+5);
        if(gn<=0 || (size_t)gn>=sizeof(gamepath))return NULL;
        return original_NewFile(gamepath,mode==2?2:1);
    }
    if(!managed)return original_NewFile(path,mode);
    if(dx_write_path(key,actual,sizeof(actual),mode==4 || mode==5)<0)return NULL;
    int gn=snprintf(gamepath,sizeof(gamepath),"data:%s",actual+5);
    if(gn<=0 || (size_t)gn>=sizeof(gamepath))return NULL;
    return original_NewFile(gamepath,mode);
}
