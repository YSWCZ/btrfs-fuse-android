// SPDX-License-Identifier: GPL-2.0-only
/* Test-only synthetic mount table. Never changes host mount state. */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <mntent.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

FILE *setmntent(const char *path, const char *mode)
{
    static FILE *(*next)(const char *, const char *);
    if (!next) next = dlsym(RTLD_NEXT, "setmntent");
    const char *table = getenv("LKLFUSE_TEST_MOUNT_TABLE");
    if (table && !strcmp(path, "/proc/self/mounts")) {
        fprintf(stderr, "TEST_MOUNT_TABLE scan\n");
        return next(table, mode);
    }
    return next(path, mode);
}
