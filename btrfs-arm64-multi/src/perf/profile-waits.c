// SPDX-License-Identifier: GPL-2.0-only
/* ARM64 diagnostic preload: record slow sem_wait calls and executable PCs.
 * Walks frame pointers only inside the current pthread's stack bounds.
 * It neither changes LKL code nor accesses LKL private data structures.
 * Decode records as <28Q: start/end raw ns, tid, frame count, 24 PIE offsets.
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <link.h>
#include <pthread.h>
#include <semaphore.h>
#include <stdint.h>
#include <stdlib.h>
#include <sys/syscall.h>
#include <time.h>
#include <unistd.h>

#ifndef __aarch64__
#error "The diagnostic frame-pointer walker requires ARM64"
#endif

static int (*next_wait)(sem_t *);
static int output = -1;
static uintptr_t executable_base, executable_end;
static unsigned int records;
static __thread int tracing;

static int find_executable(struct dl_phdr_info *info, size_t size, void *data)
{
    (void)size; (void)data;
    if (info->dlpi_name[0]) return 0;
    executable_base = info->dlpi_addr;
    for (int i = 0; i < info->dlpi_phnum; i++) {
        const ElfW(Phdr) *p = &info->dlpi_phdr[i];
        uintptr_t end = info->dlpi_addr + p->p_vaddr + p->p_memsz;
        if (p->p_type == PT_LOAD && end > executable_end) executable_end = end;
    }
    return 1;
}

__attribute__((constructor)) static void initialize(void)
{
    next_wait = dlsym(RTLD_NEXT, "sem_wait");
    const char *path = getenv("LKLFUSE_WAIT_TRACE");
    if (path) output = open(path, O_WRONLY | O_CREAT | O_EXCL | O_APPEND | O_CLOEXEC, 0600);
    dl_iterate_phdr(find_executable, NULL);
}

static uint64_t raw_time(void)
{
    struct timespec t;
    if (clock_gettime(CLOCK_MONOTONIC_RAW, &t)) abort();
    return (uint64_t)t.tv_sec * 1000000000ULL + t.tv_nsec;
}

int sem_wait(sem_t *sem)
{
    if (!next_wait) next_wait = dlsym(RTLD_NEXT, "sem_wait");
    if (!next_wait) abort();
    if (output < 0 || tracing) return next_wait(sem);
    uint64_t started = raw_time();
    int ret = next_wait(sem);
    int saved_errno = errno;
    uint64_t ended = raw_time();
    if (ended - started >= 5000000ULL && __atomic_fetch_add(&records, 1, __ATOMIC_RELAXED) < 4096) {
        tracing = 1;
        pthread_attr_t attr;
        void *stack;
        size_t size;
        uint64_t record[28] = {started, ended, (uint64_t)syscall(SYS_gettid), 0};
        if (!pthread_getattr_np(pthread_self(), &attr)) {
            if (!pthread_attr_getstack(&attr, &stack, &size)) {
                uintptr_t lower = (uintptr_t)stack, upper = lower + size;
                uintptr_t frame = (uintptr_t)__builtin_frame_address(0);
                for (int depth = 0; depth < 64; depth++) {
                    if (frame < lower || frame > upper - 16 || (frame & 15)) break;
                    const uintptr_t *saved = (const uintptr_t *)frame;
                    uintptr_t pc = saved[1] & 0x0000ffffffffffffULL;
                    if (pc >= executable_base && pc < executable_end && record[3] < 24)
                        record[4 + record[3]++] = pc - executable_base;
                    uintptr_t parent = saved[0];
                    if (parent <= frame) break;
                    frame = parent;
                }
            }
            pthread_attr_destroy(&attr);
        }
        /* One append write preserves record boundaries between LKL threads. */
        if (syscall(SYS_write, output, record, sizeof(record)) != sizeof(record)) abort();
        tracing = 0;
    }
    errno = saved_errno;
    return ret;
}
