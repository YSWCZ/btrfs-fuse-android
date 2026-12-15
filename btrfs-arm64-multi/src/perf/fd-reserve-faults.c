// SPDX-License-Identifier: GPL-2.0-only
/* Test-only syscall wrapper. Link with --wrap=lkl_syscall; never ship it as
 * the production driver. Only the startup fd reservation is faulted. */
#define _GNU_SOURCE
#include <lkl.h>
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

long __real_lkl_syscall(long number, long *params);
static unsigned int attempts;
static int duplicate = -1;
static const char *mode;

long __wrap_lkl_syscall(long number, long *params)
{
    if (!mode) {
        mode = getenv("LKLFUSE_TEST_FD_RESERVE_FAULT");
        if (!mode) mode = "none";
    }
    if (number == __lkl__NR_sysinfo && !strcmp(mode, "sysinfo")) {
        fprintf(stderr, "FD_FAULT sysinfo injected=%d\n", EIO);
        return -EIO;
    }
    if (number == __lkl__NR_fcntl && params[1] == LKL_F_DUPFD && params[2] >= 1023) {
        attempts++;
        long result;
        if ((!strcmp(mode, "once") && attempts == 1) ||
            (!strcmp(mode, "twice") && attempts <= 2) || !strcmp(mode, "all"))
            result = -ENOMEM;
        else if (!strcmp(mode, "fatal"))
            result = -EIO;
        else
            result = __real_lkl_syscall(number, params);
        if (result >= 0) duplicate = (int)result;
        fprintf(stderr, "FD_FAULT reserve minimum=%ld result=%ld\n", params[2], result);
        return result;
    }
    long result = __real_lkl_syscall(number, params);
    if (number == __lkl__NR_close && params[0] == duplicate && duplicate >= 0) {
        fprintf(stderr, "FD_FAULT close duplicate=%d result=%ld\n", duplicate, result);
        if (!result) duplicate = -1;
    }
    return result;
}

__attribute__((destructor)) static void report(void)
{
    fprintf(stderr, "FD_FAULT exit attempts=%u live_duplicate=%d\n", attempts, duplicate);
}
