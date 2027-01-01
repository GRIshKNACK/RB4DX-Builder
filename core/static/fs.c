#include "runtime.h"

#define INDEX_MAX 512
#define KEY_MAX 240
#define STREAM_FD_BASE 0x40000000
#define STREAM_FD_MAX 32

typedef struct { uint32_t deleted; char key[KEY_MAX]; } IndexEntry;
typedef struct {
    uint64_t magic, generation;
    uint32_t count, crc;
    IndexEntry entries[INDEX_MAX];
} Index;

static Index *current_index, *scratch_index;
static KFile **stream_slots;
static unsigned index_lock, stream_lock;
static int index_valid;

static void lock(void) {
    while (__atomic_exchange_n(&index_lock, 1, __ATOMIC_ACQUIRE))
        __asm__ volatile("pause");
}
static void unlock(void) { __atomic_store_n(&index_lock, 0, __ATOMIC_RELEASE); }

static void lock_streams(void) {
    while (__atomic_exchange_n(&stream_lock, 1, __ATOMIC_ACQUIRE))
        __asm__ volatile("pause");
}
static void unlock_streams(void) { __atomic_store_n(&stream_lock, 0, __ATOMIC_RELEASE); }

static int is_stream_fd(int fd) {
    return fd >= STREAM_FD_BASE && fd < STREAM_FD_BASE + STREAM_FD_MAX;
}

static KFile *stream_lookup(int fd) {
    if (!is_stream_fd(fd) || !stream_slots) return NULL;
    lock_streams();
    KFile *fp = stream_slots[fd - STREAM_FD_BASE];
    unlock_streams();
    return fp;
}

static int raw_exists(const char *path) {
    union { OrbisKernelStat stat; unsigned char storage[512]; } s;
    return kstat(path, &s.stat) == 0;
}

static uint32_t crc32(const void *data, size_t n) {
    const unsigned char *p = data;
    uint32_t c = ~0U;
    while (n--) {
        c ^= *p++;
        for (unsigned i = 0; i < 8; i++)
            c = (c >> 1) ^ ((0U - (c & 1)) & 0xedb88320U);
    }
    return ~c;
}

static size_t index_size(const Index *i) {
    return offsetof(Index, entries) + (size_t)i->count * sizeof(IndexEntry);
}

static uint32_t index_crc(Index *i) {
    i->crc = 0;
    return crc32(i, index_size(i));
}

int dx_normalize(const char *raw, char *out, size_t limit) {
    size_t used = 0;
    for (const char *p = raw; *p;) {
        while (*p == '/') p++;
        const char *begin = p;
        while (*p && *p != '/') {
            if (*p == '\\' || *p == ':') return -1;
            p++;
        }
        size_t n = (size_t)(p - begin);
        if (!n) break;
        if (n == 1 && begin[0] == '.') continue;
        if (n == 2 && begin[0] == '.' && begin[1] == '.') {
            if (!used) return -1;
            while (used && out[used - 1] != '/') used--;
            if (used) used--;
            continue;
        }
        if (used + n + (used ? 1 : 0) >= limit) return -1;
        if (used) out[used++] = '/';
        memcpy(out + used, begin, n);
        used += n;
    }
    if (!used) return -1;
    out[used] = 0;
    if (!strncmp(out, ".index-", 7)) return -1;
    return 0;
}

static const char dx_prefixes[4][24] = {
    "/data/GoldHEN/RB4DX/",
    "/data/RB4DX/",
    "data:/GoldHEN/RB4DX/",
    "data:/RB4DX/"
};

const char *dx_key(const char *path) {
    if (!path) return NULL;
    for (unsigned i = 0; i < 4; i++) {
        size_t n = strlen(dx_prefixes[i]);
        if (!strncmp(path, dx_prefixes[i], n)) {
            const char *key = path + n;
            char normalized[KEY_MAX];
            if (!*key || key[0] == '/' || dx_normalize(key, normalized, sizeof(normalized)) < 0) return NULL;
            return key;
        }
    }
    return NULL;
}

int dx_owned(const char *path) {
    if (!path) return 0;
    for (unsigned i = 0; i < 4; i++)
        if (!strncmp(path, dx_prefixes[i], strlen(dx_prefixes[i]))) return 1;
    return 0;
}

static int read_index(const char *path, Index *out) {
    int fd = kopen(path, 0, 0);
    if (fd < 0) return 0;
    size_t got = 0;
    while (got < sizeof(*out)) {
        int64_t n = kread(fd, (char *)out + got, sizeof(*out) - got);
        if (n < 0) { kclose(fd); return 0; }
        if (!n) break;
        got += (size_t)n;
    }
    if (got == sizeof(*out)) {
        char extra;
        int64_t n = kread(fd, &extra, 1);
        if (n != 0) { kclose(fd); return 0; }
    }
    kclose(fd);
    if (got < offsetof(Index, entries) || out->magic != 0x3158443442525844ULL ||
        out->count > INDEX_MAX || got != index_size(out))
        return 0;
    uint32_t expected = out->crc, actual = index_crc(out);
    out->crc = expected;
    if (expected != actual) return 0;
    for (unsigned i = 0; i < out->count; i++) {
        if (out->entries[i].deleted > 1 || !memchr(out->entries[i].key, 0, KEY_MAX)) return 0;
        char pathbuf[512];
        snprintf(pathbuf, sizeof(pathbuf), "/data/RB4DX/%s", out->entries[i].key);
        char canonical[KEY_MAX];
        if (!dx_key(pathbuf) || dx_normalize(out->entries[i].key, canonical, sizeof(canonical)) < 0 ||
            strcmp(canonical, out->entries[i].key))
            return 0;
        for (unsigned j = 0; j < i; j++)
            if (!strcmp(out->entries[i].key, out->entries[j].key)) return 0;
    }
    return 1;
}

static int stream_write_all(KFile *fp, const void *data, size_t n) {
    const char *p = data;
    while (n) {
        size_t w = kfile_write(p, 1, n, fp);
        if (!w) return -1;
        p += w;
        n -= w;
    }
    return 0;
}

static int commit(void) {
    uint64_t old_gen = current_index->generation;
    current_index->generation = old_gen + 1;
    current_index->magic = 0x3158443442525844ULL;
    size_t sz = index_size(current_index);
    current_index->crc = index_crc(current_index);
    // Alternate between .index-a and .index-b so the previously committed slot stays intact.
    const char *target = (current_index->generation & 1) ? "/data/RB4DX/.index-a" : "/data/RB4DX/.index-b";
    KFile *fp = kfile_open(target, "wb");
    if (!fp) {
        current_index->generation = old_gen;
        return -1;
    }
    int result = stream_write_all(fp, current_index, sz);
    if (!result && kfile_flush(fp) != 0) result = -1;
    if (kfile_close(fp) != 0) result = -1;
    if (result < 0) {
        kunlink(target);
        current_index->generation = old_gen;
        return -1;
    }
    return 0;
}

static int find(const char *key) {
    for (unsigned i = 0; i < current_index->count; i++)
        if (!strcmp(current_index->entries[i].key, key)) return (int)i;
    return -1;
}

static int mark(const char *key, int deleted) {
    if (!index_valid || !current_index) return -1;
    int i = find(key);
    unsigned old_count = current_index->count;
    IndexEntry old = {0};
    if (i < 0) {
        if (current_index->count >= INDEX_MAX) return -1;
        i = (int)current_index->count++;
    } else {
        old = current_index->entries[i];
    }
    memset(&current_index->entries[i], 0, sizeof(IndexEntry));
    snprintf(current_index->entries[i].key, KEY_MAX, "%s", key);
    current_index->entries[i].deleted = deleted != 0;
    if (commit() < 0) {
        current_index->entries[i] = old;
        current_index->count = old_count;
        return -1;
    }
    return 0;
}

int dx_fs_init(void) {
    if (!current_index) {
        current_index = (Index *)calloc(1, sizeof(Index));
        if (!current_index) return -1;
    }
    if (!scratch_index) {
        scratch_index = (Index *)calloc(1, sizeof(Index));
        if (!scratch_index) return -1;
    }
    if (!stream_slots) {
        stream_slots = (KFile **)calloc(STREAM_FD_MAX, sizeof(KFile *));
        if (!stream_slots) return -1;
    }
    kmkdir("/data/RB4DX", 0777);
    int a = read_index("/data/RB4DX/.index-a", current_index);
    int b = read_index("/data/RB4DX/.index-b", scratch_index);
    if (b && (!a || scratch_index->generation > current_index->generation))
        memcpy(current_index, scratch_index, sizeof(Index));
    if (!a && !b) {
        // Keep damaged slots for examination; do not overwrite both recovery copies.
        if (raw_exists("/data/RB4DX/.index-a") || raw_exists("/data/RB4DX/.index-b")) return -1;
        memset(current_index, 0, sizeof(Index));
    }
    index_valid = 1;
    return 0;
}

static int format_bounded(char *dst, size_t dst_size, const char *prefix, const char *suffix) {
    if (!dst || !dst_size || !prefix || !suffix) return -1;
    int written = snprintf(dst, dst_size, "%s%s", prefix, suffix);
    if (written < 0 || (size_t)written >= dst_size) return -1;
    return 0;
}

int dx_app0_override(const char *path, char *out, size_t n) {
    if (!path || !out || !n) return -1;
    const char *rel = NULL;
    if (!strncmp(path, "/app0/RB4DX/", 12)) rel = path + 12;
    else if (!strncmp(path, "app0:/RB4DX/", 12)) rel = path + 12;
    else return -1;
    if (!*rel || rel[0] == '/') return -1;
    char canonical[KEY_MAX];
    if (dx_normalize(rel, canonical, sizeof(canonical)) < 0) return -1;
    char candidate[512];
    if (format_bounded(candidate, sizeof(candidate), "/data/RB4DX/override/", canonical) < 0) return -1;
    if (!raw_exists(candidate)) return -1;
    return format_bounded(out, n, "", candidate);
}

static int resolve_locked(const char *key, char *out, size_t n) {
    if (!index_valid || !current_index) return -1;
    int i = find(key);
    if (i >= 0 && current_index->entries[i].deleted) return -1;
    char bundled[512], override_path[512], overlay[512];
    if (format_bounded(bundled, sizeof(bundled), "/app0/RB4DX/", key) < 0) return -1;
    if (format_bounded(override_path, sizeof(override_path), "/data/RB4DX/override/", key) < 0) return -1;
    if (format_bounded(overlay, sizeof(overlay), "/data/RB4DX/", key) < 0) return -1;
    int bundled_exists = raw_exists(bundled);
    int override_exists = raw_exists(override_path);
    const char *chosen = NULL;
    if (i >= 0 && raw_exists(overlay))
        chosen = overlay;
    else if (override_exists)
        chosen = override_path;
    else if (!bundled_exists && raw_exists(overlay))
        chosen = overlay;
    else if (bundled_exists)
        chosen = bundled;
    else
        return -1;
    return format_bounded(out, n, "", chosen);
}

int dx_resolve(const char *key, char *out, size_t n) {
    char canonical[KEY_MAX];
    if (dx_normalize(key, canonical, sizeof(canonical)) < 0) return -1;
    lock();
    int result = resolve_locked(canonical, out, n);
    unlock();
    return result;
}

int dx_parent_dirs(const char *path) {
    char p[512];
    if (strlen(path) >= sizeof(p)) return -1;
    strcpy(p, path);
    for (char *s = p + 1; *s; s++) {
        if (*s == '/') {
            *s = 0;
            kmkdir(p, 0777);
            *s = '/';
        }
    }
    return 0;
}

int dx_copy_raw(const char *from, const char *to, int truncate) {
    if (!truncate && raw_exists(to)) return -1;
    int in = kopen(from, 0, 0);
    if (in < 0) return -1;
    dx_parent_dirs(to);
    KFile *out = kfile_open(to, "wb");
    if (!out) { kclose(in); return -1; }
    char buffer[8192];
    int result = 0;
    for (;;) {
        int64_t n = kread(in, buffer, sizeof(buffer));
        if (n < 0) { result = -1; break; }
        if (!n) break;
        if (stream_write_all(out, buffer, (size_t)n) < 0) { result = -1; break; }
    }
    if (!result && kfile_flush(out) != 0) result = -1;
    if (kfile_close(out) != 0) result = -1;
    kclose(in);
    return result;
}

static int write_path_locked(const char *key, char *out, size_t n, int truncate) {
    if (!index_valid || !current_index) return -1;
    char source[512];
    int i = find(key);
    if (i < 0 && current_index->count >= INDEX_MAX) return -1;
    int exists = resolve_locked(key, source, sizeof(source)) == 0;
    snprintf(out, n, "/data/RB4DX/%s", key);
    dx_parent_dirs(out);
    if (!truncate && exists && strcmp(source, out)) {
        if (dx_copy_raw(source, out, 1) < 0) return -1;
    } else if (truncate || !exists) {
        KFile *fp = kfile_open(out, "wb");
        if (!fp) return -1;
        int f = kfile_flush(fp);
        if (kfile_close(fp) != 0 || f != 0) return -1;
    }
    if (i < 0 || current_index->entries[i].deleted) return mark(key, 0);
    return 0;
}

int dx_write_path(const char *key, char *out, size_t n, int truncate) {
    char canonical[KEY_MAX];
    if (dx_normalize(key, canonical, sizeof(canonical)) < 0) return -1;
    lock();
    int result = write_path_locked(canonical, out, n, truncate);
    unlock();
    return result;
}

static int open_stream_fd(const char *path, int flags) {
    if (!stream_slots) return -1;
    const char *mode;
    if (flags & 0x400) mode = ((flags & 3) == 2) ? "w+b" : "wb";
    else if (flags & 0x8) mode = ((flags & 3) == 2) ? "a+b" : "ab";
    else if ((flags & 0x200) && !raw_exists(path)) mode = ((flags & 3) == 2) ? "w+b" : "wb";
    else mode = "r+b";
    KFile *fp = kfile_open(path, mode);
    if (!fp) return -1;
    lock_streams();
    int slot = -1;
    for (int i = 0; i < STREAM_FD_MAX; i++) {
        if (!stream_slots[i]) {
            stream_slots[i] = fp;
            slot = i;
            break;
        }
    }
    unlock_streams();
    if (slot < 0) {
        kfile_close(fp);
        return -1;
    }
    return STREAM_FD_BASE + slot;
}

int dx_exists(const char *path) {
    const char *key = dx_key(path);
    char actual[512];
    if (!key) {
        if (dx_owned(path)) return 0;
        if (dx_app0_override(path, actual, sizeof(actual)) == 0) return 1;
        return raw_exists(path);
    }
    return dx_resolve(key, actual, sizeof(actual)) == 0;
}

int open(const char *path, int flags, ...) {
    const char *key = dx_key(path);
    mode_t mode = 0666;
    if (flags & 0x200) {
        va_list ap;
        va_start(ap, flags);
        mode = (mode_t)va_arg(ap, int);
        va_end(ap);
    }
    int writing = (flags & 3) != 0 || (flags & 0x600) != 0;
    if (!key) {
        if (dx_owned(path)) return -1;
        if (!writing) {
            char override_actual[512];
            if (dx_app0_override(path, override_actual, sizeof(override_actual)) == 0)
                return kopen(override_actual, flags, mode);
            return kopen(path, flags, mode);
        }
        if ((flags & 0x800) && raw_exists(path)) return -1;
        if (!(flags & 0x200) && !raw_exists(path)) return -1;
        return open_stream_fd(path, flags);
    }
    char actual[512];
    if (writing) {
        if ((flags & 0x800) && dx_exists(path)) return -1;
        if (!(flags & 0x200) && !dx_exists(path)) return -1;
        if (dx_write_path(key, actual, sizeof(actual), (flags & 0x400) != 0) < 0) return -1;
        flags &= ~0x800; // The checked COW transaction already created the new inode.
        return open_stream_fd(actual, flags);
    }
    if (dx_resolve(key, actual, sizeof(actual)) < 0) return -1;
    return kopen(actual, flags, mode);
}

int close(int fd) {
    if (is_stream_fd(fd)) {
        if (!stream_slots) return -1;
        lock_streams();
        KFile *fp = stream_slots[fd - STREAM_FD_BASE];
        stream_slots[fd - STREAM_FD_BASE] = NULL;
        unlock_streams();
        if (!fp) return -1;
        int f = kfile_flush(fp);
        int c = kfile_close(fp);
        return (f != 0 || c != 0) ? -1 : 0;
    }
    return kclose(fd);
}

ssize_t read(int fd, void *p, size_t n) {
    if (is_stream_fd(fd)) {
        KFile *fp = stream_lookup(fd);
        if (!fp) return -1;
        if (!n) return 0;
        return (ssize_t)kfile_read(p, 1, n, fp);
    }
    return kread(fd, p, n);
}

ssize_t write(int fd, const void *p, size_t n) {
    // Kernel integer fds are strictly read-only; writable handles are always KFile* stream slots.
    if (!is_stream_fd(fd)) return -1;
    KFile *fp = stream_lookup(fd);
    if (!fp) return -1;
    if (!n) return 0;
    size_t w = kfile_write(p, 1, n, fp);
    return w ? (ssize_t)w : -1;
}

off_t lseek(int fd, off_t offset, int whence) {
    if (is_stream_fd(fd)) {
        KFile *fp = stream_lookup(fd);
        if (!fp) return -1;
        if (kfile_seek(fp, (long)offset, whence) != 0) return -1;
        return (off_t)kfile_tell(fp);
    }
    return kseek(fd, offset, whence);
}

int32_t sceKernelUnlink(const char *path) {
    const char *key = dx_key(path);
    if (!key) return dx_owned(path) ? -1 : kunlink(path);
    char canonical[KEY_MAX];
    if (dx_normalize(key, canonical, sizeof(canonical)) < 0) return -1;
    lock();
    int result = mark(canonical, 1);
    unlock();
    return result;
}

int32_t sceKernelMkdir(const char *path, OrbisKernelMode mode) {
    const char *key = dx_key(path);
    if (!key) return dx_owned(path) ? -1 : kmkdir(path, mode);
    char actual[512], canonical[KEY_MAX];
    if (dx_normalize(key, canonical, sizeof(canonical)) < 0) return -1;
    snprintf(actual, sizeof(actual), "/data/RB4DX/%s", canonical);
    dx_parent_dirs(actual);
    return kmkdir(actual, mode);
}

int32_t sceKernelRmdir(const char *path) {
    const char *key = dx_key(path);
    if (!key) return dx_owned(path) ? -1 : krmdir(path);
    char actual[512], canonical[KEY_MAX];
    if (dx_normalize(key, canonical, sizeof(canonical)) < 0) return -1;
    snprintf(actual, sizeof(actual), "/data/RB4DX/%s", canonical);
    return krmdir(actual);
}

int32_t sceKernelRename(const char *from, const char *to) {
    const char *a = dx_key(from), *b = dx_key(to);
    if (!a && !b) {
        if (dx_owned(from) || dx_owned(to)) return -1;
        if (dx_copy_raw(from, to, 1) < 0) return -1;
        return kunlink(from);
    }
    if (!a || !b) return -1;
    char canonical_a[KEY_MAX], canonical_b[KEY_MAX];
    if (dx_normalize(a, canonical_a, sizeof(canonical_a)) < 0 ||
        dx_normalize(b, canonical_b, sizeof(canonical_b)) < 0)
        return -1;
    a = canonical_a;
    b = canonical_b;
    lock();
    if (!index_valid || !current_index || !scratch_index) { unlock(); return -1; }
    char source[512], target[512];
    unsigned needed = (unsigned)(find(a) < 0) + (unsigned)(find(b) < 0 && strcmp(a, b) != 0);
    if (current_index->count + needed > INDEX_MAX) { unlock(); return -1; }
    if (resolve_locked(a, source, sizeof(source)) < 0) { unlock(); return -1; }
    snprintf(target, sizeof(target), "/data/RB4DX/%s", b);
    dx_parent_dirs(target);
    if (strcmp(source, target) && dx_copy_raw(source, target, 1) < 0) { unlock(); return -1; }
    // Publish both logical changes in one checksummed generation.
    memcpy(scratch_index, current_index, sizeof(Index));
    int ia = find(a), ib = find(b);
    if (ia < 0) {
        if (current_index->count >= INDEX_MAX) { unlock(); return -1; }
        ia = (int)current_index->count++;
        memset(&current_index->entries[ia], 0, sizeof(IndexEntry));
        strcpy(current_index->entries[ia].key, a);
    }
    if (ib < 0) {
        if (current_index->count >= INDEX_MAX) {
            memcpy(current_index, scratch_index, sizeof(Index));
            unlock();
            return -1;
        }
        ib = (int)current_index->count++;
        memset(&current_index->entries[ib], 0, sizeof(IndexEntry));
        strcpy(current_index->entries[ib].key, b);
    }
    current_index->entries[ia].deleted = 1;
    current_index->entries[ib].deleted = 0;
    int result = commit();
    if (result < 0) memcpy(current_index, scratch_index, sizeof(Index));
    unlock();
    return result;
}
