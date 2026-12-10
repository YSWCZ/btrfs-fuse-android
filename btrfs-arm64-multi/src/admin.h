// SPDX-License-Identifier: GPL-2.0
#ifndef LKL_BTRFS_ADMIN_H
#define LKL_BTRFS_ADMIN_H
int admin_start(void);
void admin_open_sysfs(void);
void admin_stop(void);
int admin_identify(unsigned int cmd, void *data, int lkl_fd, unsigned int caller_uid,
                   int caller_tid);
#endif
