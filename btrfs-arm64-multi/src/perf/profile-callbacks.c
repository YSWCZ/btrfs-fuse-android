// SPDX-License-Identifier: GPL-2.0-only
/* Diagnostic preload for the bundled libfuse 3.17 _fuse_new_31 ABI.
 * Wraps the existing callbacks without rebuilding the tested driver.
 * Requires the driver's single fuse_loop thread; never use with fuse_loop_mt.
 * The mmap uses a sequence counter so readers reject partial snapshots.
 */
#define _GNU_SOURCE
#define FUSE_USE_VERSION 35
#include <fuse3/fuse.h>
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>

enum operation {
    OP_getattr, OP_mkdir, OP_unlink, OP_create, OP_open, OP_read,
    OP_write, OP_release, OP_fsync, OP_opendir, OP_readdir,
    OP_releasedir, OP_fsyncdir, OP_access, OP_getxattr, OP_COUNT
};
static const char *names[] = {
    "getattr", "mkdir", "unlink", "create", "open", "read", "write",
    "release", "fsync", "opendir", "readdir", "releasedir", "fsyncdir",
    "access", "getxattr"
};
struct metric {
    char name[24];
    uint64_t count, errors, wall_ns, cpu_ns, bytes, histogram[32];
};
struct shared {
    uint64_t magic, version, nops, sequence;
    struct metric ops[OP_COUNT];
};
static struct shared *stats;
static struct fuse_operations original;

static uint64_t now(clockid_t clock)
{
    struct timespec t;
    if (clock_gettime(clock, &t)) abort();
    return (uint64_t)t.tv_sec * 1000000000ULL + t.tv_nsec;
}

#define WRAP(name, parameters, arguments, transferred) \
static int profile_##name parameters \
{ \
    __atomic_add_fetch(&stats->sequence, 1, __ATOMIC_SEQ_CST); \
    uint64_t wall = now(CLOCK_MONOTONIC_RAW); \
    uint64_t cpu = now(CLOCK_THREAD_CPUTIME_ID); \
    int ret = original.name arguments; \
    cpu = now(CLOCK_THREAD_CPUTIME_ID) - cpu; \
    wall = now(CLOCK_MONOTONIC_RAW) - wall; \
    struct metric *m = &stats->ops[OP_##name]; \
    m->count++; \
    m->errors += ret < 0; \
    m->wall_ns += wall; \
    m->cpu_ns += cpu; \
    m->bytes += (transferred); \
    unsigned int bin = 0; \
    while (bin < 31 && wall > (1ULL << bin)) bin++; \
    m->histogram[bin]++; \
    __atomic_add_fetch(&stats->sequence, 1, __ATOMIC_SEQ_CST); \
    return ret; \
}

WRAP(getattr, (const char *p, struct stat *s, struct fuse_file_info *f), (p,s,f), 0)
WRAP(mkdir, (const char *p, mode_t mode), (p,mode), 0)
WRAP(unlink, (const char *p), (p), 0)
WRAP(create, (const char *p, mode_t mode, struct fuse_file_info *f), (p,mode,f), 0)
WRAP(open, (const char *p, struct fuse_file_info *f), (p,f), 0)
WRAP(read, (const char *p, char *b, size_t n, off_t o, struct fuse_file_info *f),
     (p,b,n,o,f), ret > 0 ? (uint64_t)ret : 0)
WRAP(write, (const char *p, const char *b, size_t n, off_t o, struct fuse_file_info *f),
     (p,b,n,o,f), ret > 0 ? (uint64_t)ret : 0)
WRAP(release, (const char *p, struct fuse_file_info *f), (p,f), 0)
WRAP(fsync, (const char *p, int d, struct fuse_file_info *f), (p,d,f), 0)
WRAP(opendir, (const char *p, struct fuse_file_info *f), (p,f), 0)
WRAP(readdir, (const char *p, void *b, fuse_fill_dir_t fill, off_t o,
               struct fuse_file_info *f, enum fuse_readdir_flags flags),
     (p,b,fill,o,f,flags), 0)
WRAP(releasedir, (const char *p, struct fuse_file_info *f), (p,f), 0)
WRAP(fsyncdir, (const char *p, int d, struct fuse_file_info *f), (p,d,f), 0)
WRAP(access, (const char *p, int mode), (p,mode), 0)
WRAP(getxattr, (const char *p, const char *n, char *v, size_t s), (p,n,v,s), 0)

struct fuse *_fuse_new_31(struct fuse_args *args, const struct fuse_operations *op,
                         size_t size, struct libfuse_version *version, void *data)
{
    struct fuse *(*next)(struct fuse_args *, const struct fuse_operations *, size_t,
                        struct libfuse_version *, void *) = dlsym(RTLD_NEXT, "_fuse_new_31");
    const char *path = getenv("LKLFUSE_PROFILE_STATS");
    if (!next || !path || size != sizeof(original) || stats) {
        fprintf(stderr, "callback profiler: expected one bundled single-thread FUSE instance\n");
        return NULL;
    }
    int fd = open(path, O_RDWR | O_CREAT | O_EXCL | O_CLOEXEC, 0600);
    if (fd < 0) return NULL;
    if (ftruncate(fd, sizeof(*stats))) { close(fd); return NULL; }
    stats = mmap(NULL, sizeof(*stats), PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    close(fd);
    if (stats == MAP_FAILED) { stats = NULL; return NULL; }
    stats->version = 1;
    stats->nops = OP_COUNT;
    for (int i = 0; i < OP_COUNT; i++)
        snprintf(stats->ops[i].name, sizeof(stats->ops[i].name), "%s", names[i]);
    __atomic_store_n(&stats->magic, 0x46434250524f4631ULL, __ATOMIC_RELEASE);
    original = *op;
    struct fuse_operations wrapped = original;
#define INSTALL(n) if (wrapped.n) wrapped.n = profile_##n
    INSTALL(getattr); INSTALL(mkdir); INSTALL(unlink); INSTALL(create);
    INSTALL(open); INSTALL(read); INSTALL(write); INSTALL(release); INSTALL(fsync);
    INSTALL(opendir); INSTALL(readdir); INSTALL(releasedir); INSTALL(fsyncdir);
    INSTALL(access); INSTALL(getxattr);
    return next(args, &wrapped, size, version, data);
}
