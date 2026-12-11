// SPDX-License-Identifier: GPL-2.0-only
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>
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
