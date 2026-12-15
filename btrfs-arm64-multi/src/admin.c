// SPDX-License-Identifier: GPL-2.0
#define _GNU_SOURCE
#include "admin.h"
#include "members.h"
#include "control.h"
#include "cache.h"
#include "inode.h"
#include "lkl-features.h"
#include <errno.h>
#include <fcntl.h>
#include <linux/fiemap.h>
#include <pthread.h>
#include <signal.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/random.h>
#include <sys/syscall.h>
#include <unistd.h>
#include <lkl.h>
#include <lkl_host.h>

static struct endpoint endpoint, secret;
static int listener = -1;
static int btrfs_sysfs = -1;
static pthread_t accept_thread;
static pthread_mutex_t workers_lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t workers_done = PTHREAD_COND_INITIALIZER;
struct worker {
    int sock;
    struct worker *next;
};
static struct worker *workers;
static unsigned int worker_count;

int admin_identify(unsigned int cmd, void *data, int fd, unsigned int uid, int tid)
{
    if (listener < 0)
        return -ENOTTY;
    if (uid != geteuid())
        return -EACCES;
    if (cmd == GET_ENDPOINT) {
        memcpy(data, &endpoint, sizeof(endpoint));
        return 0;
    }
    if (cmd == GET_BACKING_DEVICE) {
        struct backing_device *d = data;
        return members_primary_path(d->path, sizeof(d->path));
    }
    if (cmd == GET_GUEST_IDENTITY) {
        struct lkl_stat st;
        int ret = lkl_sys_fstat(fd, &st);
        if (ret) return ret;
        struct guest_identity *id = data;
        id->dev = st.st_dev;
        id->ino = st.st_ino;
        return 0;
    }
    if (cmd != GET_INTERNAL)
        return -ENOTTY;
    /* A worker asks FUSE about a real, live fd received using SCM_RIGHTS.
     * Only threads in our own process may obtain the corresponding LKL fd. */
    if (tid <= 0 || syscall(SYS_tgkill, getpid(), tid, 0) < 0)
        return -EACCES;
    struct internal_handle h = {.fd = fd};
    memcpy(h.verifier, &secret, sizeof(secret));
    memcpy(data, &h, sizeof(h));
    return 0;
}

static int resolve_fd(int host_fd, uint64_t *nodeid)
{
    struct internal_handle h = {0};
    if (ioctl(host_fd, GET_INTERNAL, &h) < 0 || memcmp(h.verifier, &secret, sizeof(secret)))
        return -EXDEV;
    if (!h.nodeid) return -ESTALE;
    if (nodeid) *nodeid = h.nodeid;
    return h.fd;
}

static long inside_ioctl(int fd, unsigned int cmd, void *data)
{
    return lkl_sys_ioctl(fd, cmd, (unsigned long)data);
}

/* Keep a reference to LKL's own sysfs before the FUSE backend chroots into
 * the volume. The Android host's sysfs is never involved. */
void admin_open_sysfs(void)
{
    const int flags = LKL_O_DIRECTORY | LKL_O_RDONLY;
    btrfs_sysfs = lkl_sys_open("/sysfs/fs/btrfs", flags, 0);
    if (btrfs_sysfs < 0 && lkl_mount_fs("sysfs") >= 0)
        btrfs_sysfs = lkl_sys_open("/sysfs/fs/btrfs", flags, 0);
}

static long read_number(int file, uint64_t *number)
{
    char value[32], *end;
    long n = lkl_sys_read(file, value, sizeof(value) - 1);
    if (n < 0)
        return n;
    value[n] = 0;
    errno = 0;
    *number = strtoull(value, &end, 10);
    return errno || end == value || (*end && *end != '\n') ? -EIO : 0;
}

static long get_send_protocol(uint64_t *number)
{
    if (btrfs_sysfs < 0)
        return -EOPNOTSUPP;
    int file = lkl_sys_openat(btrfs_sysfs, "features/send_stream_version", LKL_O_RDONLY, 0);
    if (file < 0)
        return file;
    long r = read_number(file, number);
    lkl_sys_close(file);
    return r;
}

static long scrub_limit(int fd, struct lkl_scrub_limit *limit, bool set)
{
    if (btrfs_sysfs < 0)
        return -EOPNOTSUPP;
    struct btrfs_ioctl_fs_info_args fs = {0};
    long r = inside_ioctl(fd, BTRFS_IOC_FS_INFO, &fs);
    if (r < 0)
        return r;
    char uuid[37], path[128], value[32];
    char *at = uuid;
    for (size_t i = 0; i < sizeof(fs.fsid); i++) {
        if (i == 4 || i == 6 || i == 8 || i == 10)
            *at++ = '-';
        at += sprintf(at, "%02x", fs.fsid[i]);
    }
    snprintf(path, sizeof(path), "%s/devinfo/%llu/scrub_speed_max", uuid,
             (unsigned long long)limit->devid);
    int file = lkl_sys_openat(btrfs_sysfs, path, set ? LKL_O_WRONLY : LKL_O_RDONLY, 0);
    if (file < 0)
        return file;
    if (set) {
        int n =
            snprintf(value, sizeof(value), "%llu\n", (unsigned long long)limit->bytes_per_second);
        r = lkl_sys_write(file, value, n);
        if (r >= 0)
            r = r == n ? 0 : -EIO;
    } else {
        r = read_number(file, &limit->bytes_per_second);
    }
    lkl_sys_close(file);
    return r;
}

struct stream_copy {
    int input, output;
    long error;
};

static void *drain_stream(void *arg)
{
    struct stream_copy *copy = arg;
    unsigned char buf[64 * 1024];
    for (;;) {
        long n = lkl_sys_read(copy->input, buf, sizeof(buf));
        if (n == -EINTR)
            continue;
        if (n <= 0) {
            copy->error = n;
            break;
        }
        long pos = 0;
        while (pos < n) {
            ssize_t w = write(copy->output, buf + pos, n - pos);
            if (w < 0 && errno == EINTR)
                continue;
            if (w <= 0) {
                copy->error = w ? -errno : -EIO;
                goto out;
            }
            pos += w;
        }
    }
out:
    lkl_sys_close(copy->input);
    return NULL;
}

static long send_stream(int subvol, int output, struct btrfs_ioctl_send_args *s)
{
    int pipefd[2];
    long ret = lkl_sys_pipe(pipefd);
    if (ret < 0)
        return ret;
    struct stream_copy copy = {.input = pipefd[0], .output = output};
    pthread_t thread;
    int e = pthread_create(&thread, NULL, drain_stream, &copy);
    if (e) {
        lkl_sys_close(pipefd[0]);
        lkl_sys_close(pipefd[1]);
        return -e;
    }
    s->send_fd = pipefd[1];
    s->clone_sources = s->clone_sources_count ? (void *)(s + 1) : NULL;
    ret = inside_ioctl(subvol, BTRFS_IOC_SEND, s);
    lkl_sys_close(pipefd[1]);
    pthread_join(thread, NULL);
    s->send_fd = -1;
    s->clone_sources = NULL;
    return copy.error ? copy.error : ret;
}

static int prepare_inherit(struct btrfs_ioctl_vol_args_v2 *v)
{
    v->qgroup_inherit = NULL;
    if (!(v->flags & BTRFS_SUBVOL_QGROUP_INHERIT))
        return 0;
    struct btrfs_qgroup_inherit *q = (void *)(v + 1);
    uint64_t slots = (v->size - sizeof(*q)) / sizeof(uint64_t);
    if (q->num_qgroups > slots)
        return -EINVAL;
    slots -= q->num_qgroups;
    if (q->num_ref_copies > slots / 2)
        return -EINVAL;
    slots -= 2 * q->num_ref_copies;
    if (q->num_excl_copies > slots / 2)
        return -EINVAL;
    v->qgroup_inherit = q;
    return 0;
}

static long execute_resolved(const struct request *r, void *data,
                             const struct handles *handles, int fd, int src)
{
    enum layout k = ioctl_layout(r->command);
    size_t base = _IOC_SIZE(r->command);
    if (r->command == BTRFS_IOC_RM_DEV_V2)
        return members_remove(fd, data);
    if (r->command == GET_SEND_PROTOCOL)
        return get_send_protocol(data);
    if (r->command == GET_SCRUB_LIMIT || r->command == SET_SCRUB_LIMIT)
        return scrub_limit(fd, data, r->command == SET_SCRUB_LIMIT);
    if (k == STREAM)
        return send_stream(fd, handles->fd[1], data);
    if (k == SCALAR || k == CLONE)
        return lkl_sys_ioctl(fd, r->command, k == CLONE ? (unsigned long)src : r->scalar);
    struct iovec iov;
    if (k == ENCODED_WRITE) {
        struct btrfs_ioctl_encoded_io_args *e = data;
        iov = (struct iovec){.iov_base = e + 1, .iov_len = r->bytes - base};
        e->iovcnt = 1;
        e->iov = &iov;
    }
    if (k == MAKE_SUBVOL || k == SNAPSHOT) {
        struct btrfs_ioctl_vol_args_v2 *v = data;
        int err = prepare_inherit(v);
        if (err)
            return err;
        v->fd = k == SNAPSHOT ? src : 0;
    }
    if (k == OLD_SNAPSHOT)
        ((struct btrfs_ioctl_vol_args *)data)->fd = src;
    if (k == CLONE_RANGE)
        ((struct btrfs_ioctl_clone_range_args *)data)->src_fd = src;
    if (k == DATA_CONTAINER) {
        uint64_t pointer = (uintptr_t)((unsigned char *)data + base);
        if (r->command == BTRFS_IOC_INO_PATHS)
            ((struct btrfs_ioctl_ino_path_args *)data)->fspath = pointer;
        else
            ((struct btrfs_ioctl_logical_ino_args *)data)->inodes = pointer;
    }
    uint64_t sequence = r->command == BTRFS_IOC_SYNC ? inode_batch_sequence() : 0;
    long result = inside_ioctl(fd, r->command, data);
    if (!result && r->command == BTRFS_IOC_SYNC) inode_batch_synced(sequence);
    if (k == DATA_CONTAINER) {
        if (r->command == BTRFS_IOC_INO_PATHS)
            ((struct btrfs_ioctl_ino_path_args *)data)->fspath = 0;
        else
            ((struct btrfs_ioctl_logical_ino_args *)data)->inodes = 0;
    }
    if (k == ENCODED_WRITE)
        ((struct btrfs_ioctl_encoded_io_args *)data)->iov = NULL;
    if (k == MAKE_SUBVOL || k == SNAPSHOT)
        ((struct btrfs_ioctl_vol_args_v2 *)data)->qgroup_inherit = NULL;
    if (r->command == BTRFS_IOC_DEV_INFO && result == 0)
        members_device_path(data);
    return result;
}

static int changes_cached_inode(unsigned int cmd)
{
    switch (cmd) {
    case BTRFS_IOC_CLONE: case BTRFS_IOC_CLONE_RANGE: case BTRFS_IOC_ENCODED_WRITE:
    case BTRFS_IOC_SUBVOL_CREATE: case BTRFS_IOC_SUBVOL_CREATE_V2:
    case BTRFS_IOC_SNAP_CREATE: case BTRFS_IOC_SNAP_CREATE_V2:
    case BTRFS_IOC_SNAP_DESTROY: case BTRFS_IOC_SNAP_DESTROY_V2:
    case BTRFS_IOC_SUBVOL_SETFLAGS: case BTRFS_IOC_SET_RECEIVED_SUBVOL:
    case FS_IOC_SETFLAGS:
        return 1;
    default: return 0;
    }
}

static long execute(const struct request *r, void *data, const struct handles *handles)
{
    enum layout k = ioctl_layout(r->command);
    const bool second =
        k == CLONE || k == CLONE_RANGE || k == SNAPSHOT || k == OLD_SNAPSHOT || k == STREAM;
    if (r->version != CONTROL_VERSION || r->reserved || handles->count != 1U + second)
        return -EPROTO;
    size_t base = _IOC_SIZE(r->command);
    if (k == UNSUPPORTED) return -ENOTTY;
    if (k != SCALAR && k != CLONE && r->bytes < base) return -EINVAL;
    long bytes = wire_size(r->command, data, k == ENCODED_WRITE ? r->bytes - base : 0);
    if (bytes < 0) return bytes;
    if ((unsigned long)bytes != r->bytes) return -EINVAL;
    /* Resolving the SCM_RIGHTS handles sends FUSE ioctls. Do this before
     * taking the mutation guard that excludes foreground dispatches. */
    uint64_t dst_id, src_id = 0;
    int fd = resolve_fd(handles->fd[0], &dst_id);
    if (fd < 0) return fd;
    int src = -1;
    if (second && k != STREAM) {
        src = resolve_fd(handles->fd[1], &src_id);
        if (src < 0) return src;
    }
    int modifies = changes_cached_inode(r->command);
    /* SCM_RIGHTS pins the two handles through the last notification.
     * Snapshot creation also needs a pre-flush of the source root. */
    struct cache_mutation mutation = {0};
    if (k == SNAPSHOT || k == OLD_SNAPSHOT) mutation.snapshot_source = src_id;
    /* A new empty root changes its parent, with no existing file data
     * to flush. Legacy SUBVOL_CREATE uses the generic FIXED layout. */
    bool empty_root = k == MAKE_SUBVOL || r->command == BTRFS_IOC_SUBVOL_CREATE;
    /* FS_IOC_SETFLAGS affects the pinned inode, including all hard links.
     * Keep subvolume flag changes on the full flush path. */
    if (k == CLONE || k == CLONE_RANGE || k == ENCODED_WRITE ||
        r->command == FS_IOC_SETFLAGS || mutation.snapshot_source || empty_root) {
        mutation.ids[mutation.count++] = dst_id;
        if (src_id && src_id != dst_id) mutation.ids[mutation.count++] = src_id;
    }
    bool destroy = r->command == BTRFS_IOC_SNAP_DESTROY ||
                   r->command == BTRFS_IOC_SNAP_DESTROY_V2;
    bool v2 = r->command == BTRFS_IOC_SNAP_DESTROY_V2 || k == MAKE_SUBVOL || k == SNAPSHOT;
    const struct btrfs_ioctl_vol_args_v2 *args = data;
    bool by_id = destroy && v2 && (args->flags & BTRFS_SUBVOL_SPEC_BY_ID);
    if ((destroy && !by_id) || ((empty_root || mutation.snapshot_source) && inode_caches_misses())) {
        const struct btrfs_ioctl_vol_args *legacy = data;
        mutation.parent = dst_id;
        mutation.name = v2 ? args->name : legacy->name;
        mutation.namelen = strnlen(mutation.name, v2 ? sizeof(args->name) : sizeof(legacy->name));
    }
    if (by_id) mutation.delete_tree = args->subvolid;
    int error = modifies ? cache_admin_begin(&mutation) : 0;
    if (error) return error;
    long result = execute_resolved(r, data, handles, fd, src);
    if (modifies) {
        if (result < 0) mutation.name = NULL;
        error = cache_admin_end(&mutation);
        if (error) {
            fprintf(stderr, "management cache invalidation failed after ioctl %#x: %s\n",
                    r->command, strerror(-error));
            if (result >= 0) result = error;
        }
    }
    return result;
}

static void *serve(void *arg)
{
    struct worker *w = arg;
    struct handles h = {0};
    struct request r = {0};
    struct reply reply = {0};
    void *data = NULL;
    sigset_t blocked;
    sigemptyset(&blocked);
    sigaddset(&blocked, SIGPIPE);
    pthread_sigmask(SIG_BLOCK, &blocked, NULL);
    if (recv_request(w->sock, &r, &h) < 0 || r.bytes > CONTROL_MAX)
        goto out;
    data = calloc(1, r.bytes ? r.bytes : 1);
    if (!data || recv_all(w->sock, data, r.bytes) < 0)
        goto out;
    if (r.command == ADD_MEMBER) {
        reply.result = -EPROTO;
        if (r.version == CONTROL_VERSION && !r.reserved && !r.bytes && r.scalar <= 1 && h.count == 2) {
            int fd = resolve_fd(h.fd[0], NULL);
            reply.result = fd < 0 ? fd : members_add(w->sock, fd, h.fd[1], r.scalar);
        }
    } else {
        reply.result = execute(&r, data, &h);
    }
    if (!send_all(w->sock, &reply, sizeof(reply)))
        send_all(w->sock, data, r.bytes);
out:
    for (unsigned int i = 0; i < h.count; i++)
        close(h.fd[i]);
    free(data);
    pthread_mutex_lock(&workers_lock);
    struct worker **slot = &workers;
    while (*slot != w)
        slot = &(*slot)->next;
    *slot = w->next;
    worker_count--;
    close(w->sock);
    pthread_cond_broadcast(&workers_done);
    pthread_mutex_unlock(&workers_lock);
    free(w);
    return NULL;
}

static void *accept_loop(void *unused)
{
    (void)unused;
    for (;;) {
        int sock = accept4(listener, NULL, NULL, SOCK_CLOEXEC);
        if (sock < 0) {
            if (errno == EINTR)
                continue;
            break;
        }
        struct ucred peer;
        socklen_t len = sizeof(peer);
        if (getsockopt(sock, SOL_SOCKET, SO_PEERCRED, &peer, &len) < 0 || peer.uid != geteuid()) {
            close(sock);
            continue;
        }
        struct timeval timeout = {.tv_sec = 30};
        setsockopt(sock, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout));
        setsockopt(sock, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout));
        pthread_mutex_lock(&workers_lock);
        struct worker *w = worker_count < 32 ? calloc(1, sizeof(*w)) : NULL;
        if (w) {
            w->sock = sock;
            w->next = workers;
            workers = w;
            worker_count++;
            pthread_t thread;
            if (!pthread_create(&thread, NULL, serve, w)) {
                pthread_detach(thread);
                pthread_mutex_unlock(&workers_lock);
                continue;
            }
            workers = w->next;
            worker_count--;
            free(w);
        }
        pthread_mutex_unlock(&workers_lock);
        close(sock);
    }
    return NULL;
}

int admin_start(void)
{
    if (getrandom(&endpoint, sizeof(endpoint), 0) != sizeof(endpoint) ||
        getrandom(&secret, sizeof(secret), 0) != sizeof(secret))
        return -EIO;
    listener = make_endpoint(&endpoint, 1);
    if (listener < 0)
        return listener;
    int e =
        listen(listener, 32) < 0 ? errno : pthread_create(&accept_thread, NULL, accept_loop, NULL);
    if (e) {
        close(listener);
        listener = -1;
    }
    return -e;
}

void admin_stop(void)
{
    if (listener < 0)
        return;
    shutdown(listener, SHUT_RDWR);
    pthread_join(accept_thread, NULL);
    close(listener);
    listener = -1;
    pthread_mutex_lock(&workers_lock);
    for (struct worker *w = workers; w; w = w->next)
        shutdown(w->sock, SHUT_RDWR);
    while (worker_count)
        pthread_cond_wait(&workers_done, &workers_lock);
    pthread_mutex_unlock(&workers_lock);
    if (btrfs_sysfs >= 0) {
        lkl_sys_close(btrfs_sysfs);
        btrfs_sysfs = -1;
    }
}
