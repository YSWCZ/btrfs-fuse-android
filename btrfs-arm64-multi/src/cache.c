// SPDX-License-Identifier: GPL-2.0-only
#define _GNU_SOURCE
#include "cache.h"
#include "inode.h"
#include <fuse3/fuse_lowlevel.h>
#include <linux/fuse.h>
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/uio.h>
#include <unistd.h>

/* The single dispatch thread holds dispatch_lock from request reception
 * through the completed reply. Workers never notify with dispatch excluded:
 * invalidating dirty mappings can synchronously require FUSE writeback. */
static pthread_mutex_t dispatch_lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_mutex_t mutation_lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_mutex_t shutdown_lock = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t disconnected = PTHREAD_COND_INITIALIZER;
static pthread_t loop_thread;
static int unmounted;
static struct fuse_session *session;
static uint64_t epoch = 1;
static int enabled, poisoned, mutating;
static _Thread_local int dispatch_held;
static _Thread_local uint64_t unknown_request;

/* The generation tracks file data visible through an already cached open.
 * Namespace, lock, and xattr changes do not alter that data. */
static void track_request(const struct fuse_in_header *h)
{
    unknown_request = 0;
    switch (h->opcode) {
    case FUSE_LOOKUP: case FUSE_FORGET: case FUSE_GETATTR: case FUSE_READLINK:
    case FUSE_OPEN: case FUSE_READ: case FUSE_STATFS: case FUSE_RELEASE:
    case FUSE_FSYNC: case FUSE_GETXATTR: case FUSE_LISTXATTR: case FUSE_FLUSH:
    case FUSE_INIT: case FUSE_OPENDIR: case FUSE_READDIR: case FUSE_RELEASEDIR:
    case FUSE_FSYNCDIR: case FUSE_GETLK: case FUSE_ACCESS: case FUSE_INTERRUPT:
    case FUSE_BMAP: case FUSE_DESTROY: case FUSE_IOCTL: case FUSE_POLL:
    case FUSE_NOTIFY_REPLY: case FUSE_BATCH_FORGET: case FUSE_READDIRPLUS:
    case FUSE_LSEEK: case FUSE_SYMLINK: case FUSE_MKNOD: case FUSE_MKDIR:
    case FUSE_UNLINK: case FUSE_RMDIR: case FUSE_RENAME: case FUSE_LINK:
    case FUSE_SETXATTR:
    case FUSE_REMOVEXATTR: case FUSE_CREATE: case FUSE_SETLK: case FUSE_SETLKW:
    case FUSE_RENAME2:
        return;
    case FUSE_SETATTR: case FUSE_WRITE: case FUSE_FALLOCATE:
        inode_cache_changed(h->nodeid);
        return;
    case FUSE_COPY_FILE_RANGE:
        /* The header names the source, not the modified destination. */
        epoch++;
        return;
    default:
        unknown_request = h->unique;
        return;
    }
}

static ssize_t receive(int fd, void *buf, size_t size, void *unused)
{
    (void)unused;
    /* The preceding dispatch, including its reply, has finished. Never hold
     * this lock across the blocking read or across invalidation notifications. */
    cache_loop_done();
    ssize_t n = read(fd, buf, size);
    if (n < (ssize_t)sizeof(struct fuse_in_header)) return n;
    pthread_mutex_lock(&dispatch_lock);
    dispatch_held = 1;
    if (enabled) {
        struct fuse_in_header h;
        memcpy(&h, buf, sizeof(h));
        track_request(&h);
    }
    return n;
}

static ssize_t transmit(int fd, struct iovec *iov, int count, void *unused)
{
    (void)unused;
    ssize_t n = writev(fd, iov, count);
    /* Android sends an unsupported opcode on every open. Leave rejected
     * requests alone, but invalidate on successful future operations.
     * libfuse places the output header in the first vector. */
    if (unknown_request && n > 0 && count && iov[0].iov_len >= sizeof(struct fuse_out_header)) {
        struct fuse_out_header h;
        memcpy(&h, iov[0].iov_base, sizeof(h));
        if (h.unique == unknown_request && !h.error) epoch++;
    }
    return n;
}

int cache_start(struct fuse_session *fuse_session, int reads)
{
    /* Even without keep_cache, an already-open fd or MAP_SHARED mapping
     * can retain pages across an out-of-band management write. */
    session = fuse_session;
    loop_thread = pthread_self();
    enabled = reads;
    static const struct fuse_custom_io io = {.read = receive, .writev = transmit};
    return fuse_session_custom_io(session, &io, fuse_session_fd(session));
}

void cache_open(struct fuse_file_info *fi, uint64_t *last_epoch)
{
    if (!enabled) return;
    if (fi->flags & O_TRUNC) *last_epoch = 0;
    if (!poisoned && !mutating && (fi->flags & O_ACCMODE) == O_RDONLY &&
        !(fi->flags & (O_TRUNC | O_DIRECT))) {
        fi->keep_cache = *last_epoch == epoch;
        *last_epoch = epoch;
    }
}

static int invalidate(const uint64_t *ids, size_t count)
{
    int error = 0;
    for (size_t i = 0; i < count; i++) {
        int r;
        do { r = fuse_lowlevel_notify_inval_inode(session, ids[i], 0, 0); }
        while (r == -EINTR);
        if (r && r != -ENOENT && !error) error = r;
    }
    return error;
}

int cache_admin_begin(struct cache_mutation *m)
{
    pthread_mutex_lock(&mutation_lock);
    pthread_mutex_lock(&dispatch_lock);
    int error = poisoned ? -EIO : 0;
    mutating = 1;
    if (!error && !m->count) {
        uint64_t tree = m->name ? inode_child_tree(m->parent, m->name) : m->delete_tree;
        for (;;) {
            if (!tree) epoch++;
            size_t count;
            uint64_t *ids = inode_snapshot(tree, m->parent, false, &count);
            pthread_mutex_unlock(&dispatch_lock);
            error = ids ? invalidate(ids, count) : -ENOMEM;
            free(ids);
            pthread_mutex_lock(&dispatch_lock);
            /* A foreground rename can replace the target during writeback.
             * In that case flush all nodes once before proceeding. */
            if (error || !tree || m->delete_tree || inode_child_tree(m->parent, m->name) == tree) break;
            tree = 0;
        }
        /* ID-based deletion follows the tree even if it moved while the
         * lock was dropped. Resolve the current parent just before deletion.
         * The ioctl fd may belong to an entirely unrelated directory. */
        if (!error && m->delete_tree) {
            m->namelen = sizeof(m->deleted_name);
            error = inode_subvol_entry(tree, &m->parent, m->deleted_name, &m->namelen);
            if (m->parent) m->name = m->deleted_name;
        }
        /* Include nodes acquired during writeback. Reserve this list before
         * changing guest data so ENOMEM can still reject the operation. */
        if (!error) {
            /* A never-looked-up root has no positive dentry, but its
             * parent's attributes can still be cached. Cover directories
             * conservatively without discarding unrelated file data. */
            bool all_dirs = m->delete_tree && !m->parent;
            m->all = inode_snapshot(tree, m->parent, all_dirs, &m->count);
            if (!m->all) error = -ENOMEM;
        }
    } else if (!error) {
        size_t count = 0;
        uint64_t *files = NULL;
        if (m->snapshot_source) {
            files = inode_snapshot_files(m->snapshot_source, &count);
            if (!files) error = -ENOMEM;
        }
        pthread_mutex_unlock(&dispatch_lock);
        if (!error && count) error = invalidate(files, count);
        free(files);
        if (!error) error = invalidate(m->ids, m->count);
        pthread_mutex_lock(&dispatch_lock);
    }
    if (error) {
        mutating = 0;
        pthread_mutex_unlock(&dispatch_lock);
        pthread_mutex_unlock(&mutation_lock);
    }
    return error;
}

int cache_admin_end(struct cache_mutation *m)
{
    /* Every old READ reply has completed. Targeted notifications cover all
     * aliases without dropping the generation of unrelated cached files. */
    pthread_mutex_unlock(&dispatch_lock);
    int error = invalidate(m->all ? m->all : m->ids, m->count);
    /* Inode notifications leave both positive and negative dentries
     * intact. Node IDs are never reused, even if FORGET ran meanwhile. */
    if (!error && m->name && m->parent) {
        int r;
        do {
            r = fuse_lowlevel_notify_expire_entry(session, m->parent, m->name, m->namelen);
            if (r == -ENOSYS)
                r = fuse_lowlevel_notify_inval_entry(session, m->parent, m->name, m->namelen);
        } while (r == -EINTR);
        if (r && r != -ENOENT) error = r;
    }
    free(m->all);
    pthread_mutex_lock(&dispatch_lock);
    mutating = 0;
    if (error) poisoned = 1;
    pthread_mutex_unlock(&dispatch_lock);
    pthread_mutex_unlock(&mutation_lock);
    /* A partially invalidated connection cannot safely keep serving cached
     * reads, even through already-open fds. Abort this mount on a hard
     * post-mutation notification error rather than returning stale data. */
    if (error) {
        fuse_session_exit(session);
        /* libfuse installs a SIGPIPE handler specifically for waking a
         * session_exit from a different thread. Wait for normal unmount
         * before replying; do not close libfuse's fd behind its back. */
        pthread_mutex_lock(&shutdown_lock);
        while (!unmounted) {
            pthread_kill(loop_thread, SIGPIPE);
            struct timespec deadline;
            clock_gettime(CLOCK_REALTIME, &deadline);
            deadline.tv_sec++;
            pthread_cond_timedwait(&disconnected, &shutdown_lock, &deadline);
        }
        pthread_mutex_unlock(&shutdown_lock);
    }
    return error;
}

void cache_loop_done(void)
{
    if (dispatch_held) {
        pthread_mutex_unlock(&dispatch_lock);
        dispatch_held = 0;
    }
}

void cache_unmounted(void)
{
    pthread_mutex_lock(&shutdown_lock);
    unmounted = 1;
    pthread_cond_broadcast(&disconnected);
    pthread_mutex_unlock(&shutdown_lock);
}

void cache_stop(void)
{
    cache_loop_done();
    session = NULL;
}
