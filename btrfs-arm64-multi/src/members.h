// SPDX-License-Identifier: GPL-2.0
#ifndef LKL_BTRFS_MEMBERS_H
#define LKL_BTRFS_MEMBERS_H
#include <stddef.h>
#include <linux/btrfs.h>
int members_option(const char *path);
int members_open(const char *primary, int part, int ro, const char *type);
int members_register(void);
int members_scan(void);
int members_mounted(const char *mountpoint, int allow_missing);
int members_unmount(char *mountpoint);
int members_primary_path(char *path, size_t size);
void members_device_path(struct btrfs_ioctl_dev_info_args *info);
long members_add(int socket, int fsfd, int hostfd, int force);
long members_remove(int fsfd, struct btrfs_ioctl_vol_args_v2 *args);
void members_close(void);
#endif
