// SPDX-License-Identifier: GPL-2.0
#define _GNU_SOURCE
#include "control.h"
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/magic.h>
#include <limits.h>
#include <mntent.h>
#include <stdarg.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/statfs.h>
#include <sys/syscall.h>
#include <sys/uio.h>
#include <unistd.h>

static int identify(int fd, struct endpoint *ep)
{
    return syscall(SYS_ioctl, fd, GET_ENDPOINT, ep);
}

int lkl_btrfs_is_mount(int fd)
{
    struct endpoint ep;
    return identify(fd, &ep) == 0;
}

int lkl_btrfs_add_device(int fsfd, int devfd, int force, int (*prepare)(void *), void *ctx)
{
    struct endpoint ep;
    if (identify(fsfd, &ep) < 0)
        return -errno;
    int sock = make_endpoint(&ep, 0);
    if (sock < 0)
        return sock;
    struct request r = {.version = CONTROL_VERSION, .command = ADD_MEMBER, .scalar = !!force};
    struct handles h = {.fd = {fsfd, devfd}, .count = 2};
    struct reply msg = {0};
    int e = send_request(sock, &r, &h);
    if (!e) e = recv_all(sock, &msg, sizeof(msg));
    if (!e && msg.result == MEMBER_READY) {
        int prepared = prepare(ctx);
        msg.result = prepared;
        e = send_all(sock, &msg, sizeof(msg));
        if (!e) e = recv_all(sock, &msg, sizeof(msg));
        if (!e && prepared) e = prepared;
    } else if (!e && msg.result >= 0) {
        e = -EPROTO;
    }
    close(sock);
    return e ? e : (int)msg.result;
}

static int identify_path(const char *path)
{
    struct stat st;
    if (stat(path, &st) < 0 || (!S_ISREG(st.st_mode) && !S_ISDIR(st.st_mode)))
        return 0;
    int fd = open(path, O_RDONLY | O_NONBLOCK | O_CLOEXEC | O_NOCTTY);
    if (fd < 0)
        return 0;
    struct endpoint ep;
    int found = identify(fd, &ep) == 0;
    close(fd);
    return found;
}

int statfs(const char *path, struct statfs *s)
{
    int r = syscall(SYS_statfs, path, s);
    int saved = errno;
    if (!r && s->f_type == FUSE_SUPER_MAGIC && identify_path(path))
        s->f_type = BTRFS_SUPER_MAGIC;
    errno = saved;
    return r;
}

int fstatfs(int fd, struct statfs *s)
{
    int r = syscall(SYS_fstatfs, fd, s);
    int saved = errno;
    struct endpoint ep;
    if (!r && s->f_type == FUSE_SUPER_MAGIC && !identify(fd, &ep))
        s->f_type = BTRFS_SUPER_MAGIC;
    errno = saved;
    return r;
}

struct mntent *getmntent(FILE *stream)
{
    static _Thread_local struct backing_device device;
    struct mntent *(*next)(FILE *) = dlsym(RTLD_NEXT, "getmntent");
    struct mntent *entry = next(stream);
    int saved = errno;
    if (entry && !strcmp(entry->mnt_type, "fuse.lklfuse")) {
        int fd = open(entry->mnt_dir, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
        if (fd >= 0) {
            struct endpoint ep;
            if (!identify(fd, &ep)) {
                entry->mnt_type = (char *)"btrfs";
                if (!syscall(SYS_ioctl, fd, GET_BACKING_DEVICE, &device))
                    entry->mnt_fsname = device.path;
            }
            close(fd);
        }
    }
    errno = saved;
    return entry;
}

static long encoded_length(const struct btrfs_ioctl_encoded_io_args *e)
{
    if (e->iovcnt > IOV_MAX)
        return -EINVAL;
    size_t total = 0;
    for (unsigned long i = 0; i < e->iovcnt; i++) {
        if (e->iov[i].iov_len > CONTROL_MAX - total)
            return -E2BIG;
        total += e->iov[i].iov_len;
    }
    return total;
}

static int prepare(unsigned int cmd, enum layout k, unsigned long arg, void *wire, size_t bytes,
                   struct handles *h)
{
    size_t base = _IOC_SIZE(cmd);
    if (k == SCALAR)
        return 0;
    if (k == CLONE) {
        h->fd[h->count++] = (int)arg;
        return 0;
    }
    if (base && !arg)
        return -EFAULT;
    /* These two legacy ioctls encode sizeof(long) but actually access an int. */
    if (base)
        memcpy(wire, (void *)arg,
               cmd == FS_IOC_GETFLAGS || cmd == FS_IOC_SETFLAGS ? sizeof(int) : base);
    unsigned char *tail = (unsigned char *)wire + base;
    if (k == OLD_SNAPSHOT) {
        struct btrfs_ioctl_vol_args *v = wire;
        h->fd[h->count++] = v->fd;
        v->fd = -1;
    } else if (k == CLONE_RANGE) {
        struct btrfs_ioctl_clone_range_args *c = wire;
        h->fd[h->count++] = c->src_fd;
        c->src_fd = -1;
    } else if (k == MAKE_SUBVOL || k == SNAPSHOT) {
        struct btrfs_ioctl_vol_args_v2 *v = wire;
        if (k == SNAPSHOT)
            h->fd[h->count++] = v->fd;
        v->fd = -1;
        if (bytes > base) {
            if (!v->qgroup_inherit)
                return -EFAULT;
            memcpy(tail, v->qgroup_inherit, bytes - base);
        }
        v->qgroup_inherit = NULL;
    } else if (k == STREAM) {
        struct btrfs_ioctl_send_args *s = wire;
        h->fd[h->count++] = s->send_fd;
        s->send_fd = -1;
        if (bytes > base) {
            if (!s->clone_sources)
                return -EFAULT;
            memcpy(tail, s->clone_sources, bytes - base);
        }
        s->clone_sources = NULL;
    } else if (k == ENCODED_WRITE) {
        struct btrfs_ioctl_encoded_io_args *e = wire;
        for (unsigned long i = 0; i < e->iovcnt; i++) {
            memcpy(tail, e->iov[i].iov_base, e->iov[i].iov_len);
            tail += e->iov[i].iov_len;
        }
        e->iov = NULL;
    }
    if ((k == SNAPSHOT || k == OLD_SNAPSHOT || k == CLONE_RANGE || k == CLONE) &&
        syncfs(h->fd[1]) < 0)
        return -errno;
    return 0;
}

static long relay(int fd, unsigned int cmd, unsigned long arg, const struct endpoint *ep)
{
    enum layout k = ioctl_layout(cmd);
    if (k == UNSUPPORTED)
        return -ENOTTY;
    if (k != CLONE && k != SCALAR && _IOC_SIZE(cmd) && !arg)
        return -EFAULT;
    long extra = k == ENCODED_WRITE ? encoded_length((void *)arg) : 0;
    if (extra < 0)
        return extra;
    long bytes = wire_size(cmd, (void *)arg, extra);
    if (bytes < 0)
        return bytes;
    void *wire = calloc(1, bytes ? (size_t)bytes : 1);
    if (!wire)
        return -ENOMEM;
    struct handles h = {.fd = {fd}, .count = 1};
    long error = prepare(cmd, k, arg, wire, bytes, &h);
    if (error)
        goto out;
    if ((cmd == BTRFS_IOC_SYNC || cmd == BTRFS_IOC_SUBVOL_SETFLAGS) && syncfs(fd) < 0) {
        error = -errno;
        goto out;
    }
    int sock = make_endpoint(ep, 0);
    if (sock < 0) {
        error = sock;
        goto out;
    }
    struct request r = {.version = CONTROL_VERSION,
                        .command = cmd,
                        .bytes = bytes,
                        .scalar = k == SCALAR ? arg : 0};
    struct reply reply;
    if (!(error = send_request(sock, &r, &h)) && !(error = send_all(sock, wire, bytes)) &&
        !(error = recv_all(sock, &reply, sizeof(reply))) &&
        !(error = recv_all(sock, wire, bytes))) {
        error = reply.result;
        if (bytes && (_IOC_DIR(cmd) & _IOC_READ) && k != SCALAR && k != CLONE &&
            k != ENCODED_WRITE && k != STREAM)
            memcpy((void *)arg, wire, cmd == FS_IOC_GETFLAGS ? sizeof(int) : (size_t)bytes);
    }
    close(sock);
out:
    free(wire);
    return error;
}

int ioctl(int fd, unsigned long cmd, ...)
{
    va_list ap;
    va_start(ap, cmd);
    unsigned long arg = 0;
    enum layout k = ioctl_layout((unsigned int)cmd);
    if (k == SCALAR || k == CLONE)
        arg = (unsigned long)va_arg(ap, int);
    else if (_IOC_SIZE(cmd) || k == UNSUPPORTED)
        arg = (unsigned long)va_arg(ap, void *);
    va_end(ap);
    if (_IOC_TYPE(cmd) != BTRFS_IOCTL_MAGIC && k == UNSUPPORTED)
        return syscall(SYS_ioctl, fd, cmd, arg);
    struct endpoint ep;
    int saved = errno;
    if (identify(fd, &ep) < 0) {
        errno = saved;
        return syscall(SYS_ioctl, fd, cmd, arg);
    }
    errno = saved;
    long ret = relay(fd, (unsigned int)cmd, arg, &ep);
    if (ret < 0) {
        errno = -ret;
        return -1;
    }
    return ret;
}
