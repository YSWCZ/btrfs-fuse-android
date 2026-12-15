// SPDX-License-Identifier: GPL-2.0
#define _GNU_SOURCE
#include "control.h"
#include "lkl-features.h"
#include <errno.h>
#include <stddef.h>
#include <linux/fiemap.h>
#include <string.h>
#include <sys/un.h>
#include <unistd.h>

_Static_assert(sizeof(struct btrfs_ioctl_ino_path_args) == 56 &&
               offsetof(struct btrfs_ioctl_ino_path_args, fspath) == 48,
               "unexpected INO_PATHS pointer layout");
_Static_assert(sizeof(struct btrfs_ioctl_logical_ino_args) == 56 &&
               offsetof(struct btrfs_ioctl_logical_ino_args, inodes) == 48,
               "unexpected LOGICAL_INO pointer layout");

enum layout ioctl_layout(unsigned int cmd)
{
    switch (cmd) {
    case BTRFS_IOC_SNAP_CREATE:
        return OLD_SNAPSHOT;
    case BTRFS_IOC_SNAP_CREATE_V2:
        return SNAPSHOT;
    case BTRFS_IOC_SUBVOL_CREATE_V2:
        return MAKE_SUBVOL;
    case BTRFS_IOC_CLONE:
        return CLONE;
    case BTRFS_IOC_CLONE_RANGE:
        return CLONE_RANGE;
    case BTRFS_IOC_SEND:
        return STREAM;
    case BTRFS_IOC_ENCODED_WRITE:
        return ENCODED_WRITE;
    case BTRFS_IOC_INO_PATHS:
    case BTRFS_IOC_LOGICAL_INO:
    case BTRFS_IOC_LOGICAL_INO_V2:
        return DATA_CONTAINER;
    case BTRFS_IOC_SPACE_INFO:
        return SPACE;
    case BTRFS_IOC_TREE_SEARCH_V2:
        return SEARCH;
    case FS_IOC_FIEMAP:
        return EXTENT_MAP;
    case BTRFS_IOC_BALANCE_CTL:
        return SCALAR;
    case BTRFS_IOC_SUBVOL_CREATE:
    case BTRFS_IOC_SNAP_DESTROY:
    case BTRFS_IOC_SNAP_DESTROY_V2:
    case BTRFS_IOC_SUBVOL_GETFLAGS:
    case BTRFS_IOC_SUBVOL_SETFLAGS:
    case BTRFS_IOC_GET_SUBVOL_INFO:
    case BTRFS_IOC_GET_SUBVOL_ROOTREF:
    case BTRFS_IOC_INO_LOOKUP:
    case BTRFS_IOC_INO_LOOKUP_USER:
    case BTRFS_IOC_DEFAULT_SUBVOL:
    case BTRFS_IOC_TREE_SEARCH:
    case BTRFS_IOC_SYNC:
    case BTRFS_IOC_START_SYNC:
    case BTRFS_IOC_WAIT_SYNC:
    case BTRFS_IOC_FS_INFO:
    case BTRFS_IOC_DEV_INFO:
    case BTRFS_IOC_GET_DEV_STATS:
    case BTRFS_IOC_GET_FEATURES:
    case BTRFS_IOC_GET_SUPPORTED_FEATURES:
    case BTRFS_IOC_GET_FSLABEL:
    case BTRFS_IOC_SET_FSLABEL:
    case BTRFS_IOC_SET_RECEIVED_SUBVOL:
    case BTRFS_IOC_QUOTA_CTL:
    case BTRFS_IOC_QGROUP_CREATE:
    case BTRFS_IOC_QGROUP_ASSIGN:
    case BTRFS_IOC_QGROUP_LIMIT:
    case BTRFS_IOC_QUOTA_RESCAN:
    case BTRFS_IOC_QUOTA_RESCAN_STATUS:
    case BTRFS_IOC_QUOTA_RESCAN_WAIT:
    case BTRFS_IOC_SCRUB:
    case BTRFS_IOC_SCRUB_CANCEL:
    case BTRFS_IOC_SCRUB_PROGRESS:
    case BTRFS_IOC_BALANCE_V2:
    case BTRFS_IOC_BALANCE_PROGRESS:
    case BTRFS_IOC_DEFRAG_RANGE:
    case BTRFS_IOC_RM_DEV_V2:
    case BTRFS_IOC_RESIZE:
    case FS_IOC_GETFLAGS:
    case FS_IOC_SETFLAGS:
    case GET_SCRUB_LIMIT:
    case SET_SCRUB_LIMIT:
    case GET_SEND_PROTOCOL:
        return FIXED;
    default:
        return UNSUPPORTED;
    }
}

long wire_size(unsigned int cmd, const void *data, size_t encoded_bytes)
{
    uint64_t count = 0, unit = 1;
    size_t base = _IOC_SIZE(cmd);
    switch (ioctl_layout(cmd)) {
    case SCALAR:
    case CLONE:
        return 0;
    case UNSUPPORTED:
        return -ENOTTY;
    case SNAPSHOT:
    case MAKE_SUBVOL: {
        const struct btrfs_ioctl_vol_args_v2 *v = data;
        if (v->flags & ~BTRFS_SUBVOL_CREATE_ARGS_MASK)
            return -EINVAL;
        if (v->flags & BTRFS_SUBVOL_QGROUP_INHERIT) {
            if (v->size < sizeof(struct btrfs_qgroup_inherit))
                return -EINVAL;
            count = v->size;
        }
        break;
    }
    case SPACE:
        count = ((const struct btrfs_ioctl_space_args *)data)->space_slots;
        unit = sizeof(struct btrfs_ioctl_space_info);
        break;
    case SEARCH:
        count = ((const struct btrfs_ioctl_search_args_v2 *)data)->buf_size;
        break;
    case EXTENT_MAP:
        count = ((const struct fiemap *)data)->fm_extent_count;
        unit = sizeof(struct fiemap_extent);
        break;
    case STREAM:
        count = ((const struct btrfs_ioctl_send_args *)data)->clone_sources_count;
        unit = sizeof(uint64_t);
        break;
    case ENCODED_WRITE:
        count = encoded_bytes;
        break;
    case DATA_CONTAINER: {
        /* All three structs put the output length at offset 8. The pinned
         * guest truncates it to u32 and caps the allocation per ioctl. The
         * pointer is not part of the wire: output follows the fixed struct. */
        count = cmd == BTRFS_IOC_INO_PATHS ?
            (uint32_t)((const struct btrfs_ioctl_ino_path_args *)data)->size :
            (uint32_t)((const struct btrfs_ioctl_logical_ino_args *)data)->size;
        uint64_t cap = cmd == BTRFS_IOC_INO_PATHS ? 4096 :
                       cmd == BTRFS_IOC_LOGICAL_INO ? 65536 : 16U * 1024 * 1024;
        if (count > cap) count = cap;
        break;
    }
    default:
        break;
    }
    if (count > (CONTROL_MAX - base) / unit)
        return -E2BIG;
    return (long)(base + count * unit);
}

int make_endpoint(const struct endpoint *id, int server)
{
    struct sockaddr_un addr = {.sun_family = AF_UNIX};
    static const char prefix[] = "lkl-btrfs";
    memcpy(addr.sun_path + 1, prefix, sizeof(prefix) - 1);
    memcpy(addr.sun_path + sizeof(prefix), id, sizeof(*id));
    socklen_t len = offsetof(struct sockaddr_un, sun_path) + sizeof(prefix) + sizeof(*id);
    int fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (fd < 0)
        return -errno;
    if ((server ? bind(fd, (void *)&addr, len) : connect(fd, (void *)&addr, len)) < 0) {
        int err = errno;
        close(fd);
        return -err;
    }
    return fd;
}

int send_all(int sock, const void *buf, size_t n)
{
    const char *p = buf;
    while (n) {
        ssize_t r = send(sock, p, n, MSG_NOSIGNAL);
        if (r < 0 && errno == EINTR)
            continue;
        if (r <= 0)
            return r ? -errno : -EPIPE;
        p += r;
        n -= (size_t)r;
    }
    return 0;
}

int recv_all(int sock, void *buf, size_t n)
{
    char *p = buf;
    while (n) {
        ssize_t r = recv(sock, p, n, 0);
        if (r < 0 && errno == EINTR)
            continue;
        if (r <= 0)
            return r ? -errno : -ECONNRESET;
        p += r;
        n -= (size_t)r;
    }
    return 0;
}

/* Only the first byte carries SCM_RIGHTS. Short stream I/O cannot duplicate fds. */
int send_request(int sock, const struct request *r, const struct handles *h)
{
    unsigned char byte = CONTROL_VERSION;
    struct iovec iov = {&byte, 1};
    union {
        struct cmsghdr align;
        char buf[CMSG_SPACE(2 * sizeof(int))];
    } ancillary = {0};
    struct msghdr m = {.msg_iov = &iov,
                       .msg_iovlen = 1,
                       .msg_control = ancillary.buf,
                       .msg_controllen = CMSG_SPACE(h->count * sizeof(int))};
    struct cmsghdr *c = CMSG_FIRSTHDR(&m);
    c->cmsg_level = SOL_SOCKET;
    c->cmsg_type = SCM_RIGHTS;
    c->cmsg_len = CMSG_LEN(h->count * sizeof(int));
    memcpy(CMSG_DATA(c), h->fd, h->count * sizeof(int));
    ssize_t s;
    do {
        s = sendmsg(sock, &m, MSG_NOSIGNAL);
    } while (s < 0 && errno == EINTR);
    return s == 1 ? send_all(sock, r, sizeof(*r)) : (s < 0 ? -errno : -EPIPE);
}

int recv_request(int sock, struct request *r, struct handles *h)
{
    unsigned char byte = 0;
    struct iovec iov = {&byte, 1};
    union {
        struct cmsghdr align;
        char buf[CMSG_SPACE(2 * sizeof(int))];
    } ancillary = {0};
    struct msghdr m = {.msg_iov = &iov,
                       .msg_iovlen = 1,
                       .msg_control = ancillary.buf,
                       .msg_controllen = sizeof(ancillary.buf)};
    ssize_t s;
    do {
        s = recvmsg(sock, &m, MSG_CMSG_CLOEXEC);
    } while (s < 0 && errno == EINTR);
    if (s <= 0)
        return s < 0 ? -errno : -ECONNRESET;
    for (struct cmsghdr *c = CMSG_FIRSTHDR(&m); c; c = CMSG_NXTHDR(&m, c)) {
        if (c->cmsg_level != SOL_SOCKET || c->cmsg_type != SCM_RIGHTS)
            continue;
        unsigned int n = (c->cmsg_len - CMSG_LEN(0)) / sizeof(int);
        const int *fds = (const int *)CMSG_DATA(c);
        for (unsigned int i = 0; i < n; i++) {
            if (h->count < 2)
                h->fd[h->count++] = fds[i];
            else
                close(fds[i]);
        }
    }
    if (!h->count || byte != CONTROL_VERSION || (m.msg_flags & MSG_CTRUNC))
        return -EPROTO;
    return recv_all(sock, r, sizeof(*r));
}
