// SPDX-License-Identifier: GPL-2.0-only
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>
#include <string.h>
#include <lkl.h>
#include "readahead.h"

int readahead_open(const char *mountpoint)
{
    /* stat() would wait for the as-yet-unhandled FUSE INIT. O_PATH and
     * fdinfo obtain the host mount ID without calling its filesystem. */
    int pathfd = open(mountpoint, O_PATH | O_DIRECTORY | O_CLOEXEC);
    if (pathfd < 0)
        return -errno;
    char path[128];
    snprintf(path, sizeof(path), "/proc/self/fdinfo/%d", pathfd);
    FILE *info = fopen(path, "re");
    if (!info) {
        int e = -errno;
        close(pathfd);
        return e;
    }
    unsigned int mount_id = 0;
    char *line = NULL;
    size_t size = 0;
    while (getline(&line, &size, info) >= 0)
        if (sscanf(line, "mnt_id: %u", &mount_id) == 1)
            break;
    free(line);
    fclose(info);
    if (!mount_id) {
        close(pathfd);
        return -ENOENT;
    }

    info = fopen("/proc/self/mountinfo", "re");
    if (!info) {
        int e = -errno;
        close(pathfd);
        return e;
    }
    unsigned int id, major, minor;
    int fd = -ENOENT;
    line = NULL;
    size = 0;
    while (getline(&line, &size, info) >= 0) {
        if (sscanf(line, "%u %*u %u:%u", &id, &major, &minor) != 3 || id != mount_id)
            continue;
        snprintf(path, sizeof(path), "/sys/class/bdi/%u:%u/read_ahead_kb", major, minor);
        fd = open(path, O_WRONLY | O_CLOEXEC);
        if (fd < 0)
            fd = -errno;
        break;
    }
    free(line);
    fclose(info);
    close(pathfd);
    return fd;
}

/* The process runs one LKL instance with one mounted Btrfs filesystem.
 * After mount and before guest chroot, find its unique filesystem BDI.
 * These are exclusively LKL calls. Never tune the backing block devices. */
int readahead_guest_btrfs(int kb)
{
    int error, fd = -1;
    struct lkl_dir *dir = lkl_opendir("/sysfs/class/bdi", &error);
    if (!dir) return error;
    struct lkl_linux_dirent64 *de;
    while ((de = lkl_readdir(dir))) {
        const char *name = de->d_name;
        if (strncmp(name, "btrfs-", 6) || !name[6] ||
            name[6 + strspn(name + 6, "0123456789")]) continue;
        if (fd >= 0) { error = -EEXIST; goto out; }
        int bdi = lkl_sys_openat(lkl_dirfd(dir), name, LKL_O_RDONLY | LKL_O_DIRECTORY, 0);
        if (bdi < 0) { error = bdi; goto out; }
        fd = lkl_sys_openat(bdi, "read_ahead_kb", LKL_O_RDWR, 0);
        lkl_sys_close(bdi);
        if (fd < 0) { error = fd; goto out; }
    }
    error = lkl_errdir(dir);
    if (error) goto out;
    if (fd < 0) { error = -ENOENT; goto out; }
    char value[32], actual[32];
    int len = snprintf(value, sizeof(value), "%d\n", kb);
    long ret = lkl_sys_write(fd, value, len);
    if (ret != len) { error = ret < 0 ? ret : -EIO; goto out; }
    ret = lkl_sys_pread64(fd, actual, sizeof(actual), 0);
    if (ret != len || memcmp(value, actual, len)) error = ret < 0 ? ret : -EIO;
out:
    if (fd >= 0) lkl_sys_close(fd);
    lkl_closedir(dir);
    return error;
}
