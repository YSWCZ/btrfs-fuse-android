// SPDX-License-Identifier: GPL-2.0-only
/* Separate test executable. Trace the guest calls used by a LINK reply. */
#include <lkl.h>
#include <stdio.h>
#include <stdlib.h>
long __real_lkl_syscall(long number, long *params);
long __wrap_lkl_syscall(long number, long *params)
{
    long ret = __real_lkl_syscall(number, params);
    if (!getenv("LINK_TEST_TRACE")) return ret;
    const char *name;
    switch (number) {
    case __lkl__NR_linkat: name = "linkat"; break;
    case __lkl__NR_fstat: name = "fstat"; break;
    case __lkl__NR_newfstatat: name = "fstatat"; break;
    case __lkl__NR_openat: name = "openat"; break;
    case __lkl__NR_close: name = "close"; break;
    default: return ret;
    }
    fprintf(stderr, "LINK_TEST %s %ld\n", name, ret);
    return ret;
}
