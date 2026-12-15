// SPDX-License-Identifier: GPL-2.0-only
/* Test executable only. Override the count at the fsyncdir decision,
 * trace guest calls and let a single selected syscall return EIO. */
#include <lkl.h>
#include <errno.h>
#include <stdio.h>
#include <stdatomic.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

size_t __real_inode_live_count(void);
long __real_lkl_syscall(long number, long *params);

size_t __wrap_inode_live_count(void)
{
    const char *count = getenv("DIR_TEST_NODES");
    return count ? strtoull(count, NULL, 10) : __real_inode_live_count();
}

long __wrap_lkl_syscall(long number, long *params)
{
    static atomic_int injected;
    const char *op;
    if (number == __lkl__NR_ioctl && params[1] == 0x9408) op = "btrfs_sync";
    else switch (number) {
    case __lkl__NR_syncfs: op = "syncfs"; break;
    case __lkl__NR_fsync: op = "fsync"; break;
    case __lkl__NR_fdatasync: op = "fdatasync"; break;
    default: return __real_lkl_syscall(number, params);
    }
    const char *fault = getenv("DIR_TEST_FAIL");
    int fail = fault && !strcmp(op, fault) && !atomic_exchange(&injected, 1);
    long ret = fail ? -EIO : __real_lkl_syscall(number, params);
    fprintf(stderr, "DIR_TEST %s %ld %ld\n", op, params[0], ret);
    /* Delay only the first successful management sync reply, after the
     * guest commit. Foreground additions can complete in this window. */
    static atomic_int gated;
    const char *gate = getenv("SYNC_TEST_GATE");
    if (!ret && !strcmp(op, "btrfs_sync") && gate && !atomic_exchange(&gated, 1)) {
        fprintf(stderr, "SYNC_TEST committed\n");
        for (int i = 0; i < 10000 && !access(gate, F_OK); i++) usleep(1000);
    }
    return ret;
}
