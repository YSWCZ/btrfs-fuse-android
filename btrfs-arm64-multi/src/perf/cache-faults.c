// SPDX-License-Identifier: GPL-2.0-only
/* Test preload: a sentinel containing pre/post fails one inode notification.
 * Used only by disposable-image regression tests, never by the driver build. */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/fuse.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/uio.h>
#include <unistd.h>

ssize_t writev(int fd, const struct iovec *iov, int count)
{
    static ssize_t (*next)(int, const struct iovec *, int);
    static uint64_t first;
    static int seen;
    if (!next) next = dlsym(RTLD_NEXT, "writev");
    const char *path = getenv("LKLFUSE_FAULT_SENTINEL");
    if (path && count >= 2 && iov[0].iov_len == sizeof(struct fuse_out_header) &&
        iov[1].iov_len == sizeof(struct fuse_notify_inval_inode_out)) {
        struct fuse_out_header header;
        struct fuse_notify_inval_inode_out body;
        memcpy(&header, iov[0].iov_base, sizeof(header));
        memcpy(&body, iov[1].iov_base, sizeof(body));
        if (!header.unique && header.error == FUSE_NOTIFY_INVAL_INODE) {
            int marker = open(path, O_RDONLY | O_CLOEXEC);
            if (marker >= 0) {
                char mode[8] = {0};
                ssize_t bytes = read(marker, mode, sizeof(mode)-1);
                close(marker);
                if (!seen) { first = body.ino; seen = 1; }
                else if (body.ino == first) seen++;
                if (bytes > 0 && (!strncmp(mode,"pre",3) ||
                                 (!strncmp(mode,"post",4) && seen > 1))) {
                    unlink(path);
                    seen = 0;
                    errno = EIO;
                    return -1;
                }
            }
        }
    }
    return next(fd, iov, count);
}
