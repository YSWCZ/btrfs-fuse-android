// SPDX-License-Identifier: GPL-2.0
#ifndef LKL_BTRFS_FEATURES_H
#define LKL_BTRFS_FEATURES_H
#include <stdint.h>
#include <sys/ioctl.h>

struct lkl_scrub_limit {
    uint64_t devid, bytes_per_second;
};
#define GET_SCRUB_LIMIT _IOWR(0xb7, 0xe2, struct lkl_scrub_limit)
#define SET_SCRUB_LIMIT _IOW(0xb7, 0xe3, struct lkl_scrub_limit)
#define GET_SEND_PROTOCOL _IOR(0xb7, 0xe5, uint64_t)
/* These optional hooks are supplied only to the bundled btrfs process. */
int lkl_btrfs_is_mount(int fd) __attribute__((weak));
int lkl_btrfs_add_device(int fsfd, int devfd, int force,
                         int (*prepare)(void *), void *context) __attribute__((weak));
#endif
