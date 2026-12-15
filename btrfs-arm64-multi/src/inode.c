// SPDX-License-Identifier: GPL-2.0-only
#define _GNU_SOURCE
#include "inode.h"
#include "cache.h"
#include "admin.h"
#include "control.h"
#include <lkl.h>
#include <linux/fuse.h>
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdatomic.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* The high-level libfuse API assigns identity to names. Hard links therefore
 * get different host page caches, and mmap writeback can overwrite an fsynced
 * update through another name. Use the low-level API for identity and keep the
 * existing guest I/O callbacks. Every live node pins its guest inode with an
 * O_PATH fd: rename/unlink cannot redirect it, and inode numbers cannot be
 * recycled while that node has lookup or open references. Btrfs tree IDs are
 * also essential: subvolumes have identical st_ino values, and deleting a
 * snapshot can recycle its anonymous st_dev while old O_PATH pins still exist.
 * Only the single FUSE dispatch thread mutates the table. Management
 * workers can copy IDs while dispatch is excluded.
 */
#define BUCKETS 4096
struct inode {
    fuse_ino_t id;
    uint64_t dev, tree, ino, lookups, opens;
    int fd;
    mode_t mode;
    struct inode *by_id, *by_key;
    uint64_t cache_epoch;
    struct inode *open_next, **open_prev;
};
static struct inode *ids[BUCKETS], *keys[BUCKETS];
static fuse_ino_t next_id = FUSE_ROOT_ID;
static size_t node_count, open_count;
/* Management syncs run concurrently with FUSE. A successful sync covers
 * only additions completed before it started. Keep later additions pending,
 * and never move the completed watermark backwards for overlapping syncs. */
#define DIR_BATCH 1024
static _Atomic uint64_t additions, synced_additions;

static void added_entry(void)
{
    atomic_fetch_add_explicit(&additions, 1, memory_order_release);
}

static struct inode *open_files;
/* Single-threaded dispatch completes fuse_reply_buf before the next read.
 * Only the requested, successfully read bytes are sent. Pages are demand
 * allocated and shared by all reads, including on the default mount. */
static _Alignas(4096) char read_buffer[1024 * 1024];
static int proc_fd = -1;
static const struct fuse_operations *fs;
static struct fuse_config cfg = {.entry_timeout = 1, .attr_timeout = 1};

/* Caller holds the exclusive dispatch lock. Never pass table pointers to
 * notification workers: FORGET and RELEASE can resume during writeback. */
uint64_t *inode_snapshot(uint64_t tree, uint64_t parent, bool all_dirs, size_t *count)
{
    uint64_t *list = malloc(node_count * sizeof(*list));
    if (!list) return NULL;
    *count = 0;
    for (size_t i = 0; i < BUCKETS; i++)
        for (struct inode *n = ids[i]; n; n = n->by_id) {
            if (tree && n->tree && n->tree != tree && n->id != parent &&
                !(all_dirs && S_ISDIR(n->mode))) continue;
            list[(*count)++] = n->id;
        }
    return list;
}

static size_t key_hash(uint64_t dev, uint64_t tree, uint64_t ino)
{
    return (ino ^ (ino >> 32) ^ (tree * UINT64_C(7046029254386353131)) ^
            (dev * UINT64_C(11400714819323198485))) % BUCKETS;
}

static struct inode *get(fuse_ino_t id)
{
    struct inode *n = ids[id % BUCKETS];
    while (n && n->id != id) n = n->by_id;
    return n;
}

/* A hard link shares the node, including its read-cache generation. */
void inode_cache_changed(uint64_t id)
{
    struct inode *n = get(id);
    if (n) n->cache_epoch = 0;
}

/* Snapshot creation leaves existing file contents unchanged. Before taking
 * it, flush possible MAP_SHARED writers in the source root. FUSE holds OPEN
 * until the last mapping and pending writeback release the file. A lookup
 * reference or host O_PATH alone cannot dirty data. Nested subvolumes are
 * separate Btrfs roots. Fall back to every open file for unknown tree IDs.
 * The caller holds dispatch_lock and pins the source through SCM_RIGHTS. */
uint64_t *inode_snapshot_files(uint64_t source, size_t *count)
{
    struct inode *root = get(source);
    uint64_t *list = malloc((open_count ? open_count : 1) * sizeof(*list));
    if (!list) return NULL;
    *count = 0;
    for (struct inode *n = open_files; n; n = n->open_next) {
        if (root && root->tree && n->tree && n->tree != root->tree) continue;
        list[(*count)++] = n->id;
    }
    return list;
}

/* Keep exactly one list entry per open file, independent of the number of
 * handles or aliases. Directory handles use their own callbacks. */
static void file_opened(struct inode *n)
{
    if (n->opens++ || !S_ISREG(n->mode)) return;
    n->open_prev = &open_files;
    n->open_next = open_files;
    if (open_files) open_files->open_prev = &n->open_next;
    open_files = n;
    open_count++;
}

static void put(struct inode *n)
{
    if (!n || n->id == FUSE_ROOT_ID || n->lookups || n->opens) return;
    struct inode **p = &ids[n->id % BUCKETS];
    while (*p != n) p = &(*p)->by_id;
    *p = n->by_id;
    p = &keys[key_hash(n->dev, n->tree, n->ino)];
    while (*p != n) p = &(*p)->by_key;
    *p = n->by_key;
    node_count--;
    lkl_sys_close(n->fd);
    free(n);
}

static void file_closed(struct inode *n)
{
    if (--n->opens) return;
    if (n->open_prev) {
        *n->open_prev = n->open_next;
        if (n->open_next) n->open_next->open_prev = n->open_prev;
        n->open_prev = NULL;
        n->open_next = NULL;
        open_count--;
    }
    put(n);
}

static void xlat(const struct lkl_stat *in, struct stat *out)
{
    memset(out, 0, sizeof(*out));
    out->st_dev = in->st_dev;
    out->st_ino = in->st_ino;
    out->st_mode = in->st_mode;
    out->st_nlink = in->st_nlink;
    out->st_uid = in->st_uid;
    out->st_gid = in->st_gid;
    out->st_rdev = in->st_rdev;
    out->st_size = in->st_size;
    out->st_blksize = in->st_blksize;
    out->st_blocks = in->st_blocks;
    out->st_atim = (struct timespec){in->lkl_st_atime, in->st_atime_nsec};
    out->st_mtim = (struct timespec){in->lkl_st_mtime, in->st_mtime_nsec};
    out->st_ctim = (struct timespec){in->lkl_st_ctime, in->st_ctime_nsec};
}

static int attributes(struct inode *n, struct stat *st)
{
    if (!n) return -ESTALE;
    struct lkl_stat s;
    int ret = lkl_sys_fstat(n->fd, &s);
    if (!ret) {
        xlat(&s, st);
        st->st_ino = n->id;
    }
    return ret;
}

/* Relative paths start at the pinned guest proc/self/fd directory, not at a
 * user-controlled pathname on the volume. Only decimal fd numbers and a single
 * kernel-supplied basename are used. The guest proc mount is never exposed on
 * the host. O_PATH descriptors are not used for data I/O or management ioctls.
 */
static void node_path(const struct inode *n, char path[32])
{
    snprintf(path, 32, "%d", n->fd);
}

static int subvol_info(int parent_fd, const char *name, struct btrfs_ioctl_get_subvol_info_args *info)
{
    int fd = lkl_sys_openat(parent_fd, name, LKL_O_RDONLY | LKL_O_DIRECTORY | LKL_O_NOFOLLOW, 0);
    if (fd < 0) return fd;
    int ret = lkl_sys_ioctl(fd, BTRFS_IOC_GET_SUBVOL_INFO, (unsigned long)info);
    lkl_sys_close(fd);
    return ret;
}

static int subvolume(int parent_fd, const char *name, uint64_t *tree)
{
    struct btrfs_ioctl_get_subvol_info_args info = {0};
    int ret = subvol_info(parent_fd, name, &info);
    if (ret == -ENOTTY) { *tree = 0; return 0; }
    if (ret < 0) return ret;
    /* The pinned 6.6 ioctl can leave a positive search-slot return value on
     * success for non-top-level roots; the output is still fully populated. */
    if (!info.treeid) return -EIO;
    *tree = info.treeid;
    return 0;
}

/* Called under dispatch_lock. Only probe a bounded single component. Zero
 * falls back to the full flush and lets Btrfs report invalid arguments. */
uint64_t inode_child_tree(uint64_t parent, const char *name)
{
    struct inode *p = get(parent);
    uint64_t tree;
    if (!p || !*name || strnlen(name, BTRFS_VOL_NAME_MAX + 1) > BTRFS_VOL_NAME_MAX ||
        strchr(name, '/') || !strcmp(name, ".") || !strcmp(name, "..")) return 0;
    return subvolume(p->fd, name, &tree) ? 0 : tree;
}

static struct inode *find_directory(uint64_t tree, uint64_t ino)
{
    if (!tree) return NULL;
    for (size_t i = 0; i < BUCKETS; i++)
        for (struct inode *n = ids[i]; n; n = n->by_id)
            if (n->tree == tree && n->ino == ino && S_ISDIR(n->mode)) return n;
    return NULL;
}

/* A positive dentry pins its child and parent. ID-based deletion can be
 * issued on an unrelated directory. Resolve the current backreference from
 * the pinned root immediately before the ioctl, even after a rename. */
int inode_subvol_entry(uint64_t tree, uint64_t *parent, char *name, size_t *length)
{
    struct inode *root = find_directory(tree, 256);
    if (!root) return 0;
    struct btrfs_ioctl_get_subvol_info_args info = {0};
    int ret = subvol_info(root->fd, ".", &info);
    if (ret < 0) return ret;
    if (info.treeid != tree) return -EIO;
    struct inode *p = find_directory(info.parent_id, info.dirid);
    if (!p) return 0;
    size_t len = strnlen(info.name, sizeof(info.name));
    if (!len || len == sizeof(info.name) || len >= *length) return -EIO;
    *parent = p->id;
    *length = len;
    memcpy(name, info.name, len + 1);
    return 0;
}

static struct inode *find_key(uint64_t dev, uint64_t tree, uint64_t ino)
{
    struct inode *n = keys[key_hash(dev, tree, ino)];
    while (n && (n->dev != dev || n->tree != tree || n->ino != ino)) n = n->by_key;
    return n;
}

/* Cold entries need a new pin. Always derive the real key from that fd,
 * even when getdents suggested an inode number or CREATE just succeeded. */
static int pin_child(int parent_fd, const char *name, uint64_t dev, uint64_t tree,
                     struct inode **node, struct stat *st)
{
    int fd = lkl_sys_openat(parent_fd, name, LKL_O_PATH | LKL_O_NOFOLLOW, 0);
    if (fd < 0) return fd;
    struct lkl_stat s;
    int ret = lkl_sys_fstat(fd, &s);
    if (ret) { lkl_sys_close(fd); return ret; }
    if (S_ISDIR(s.st_mode) && (s.st_ino == 256 || !strcmp(name, ".."))) {
        ret = subvolume(fd, ".", &tree);
        if (ret) { lkl_sys_close(fd); return ret; }
    } else if (s.st_dev != dev) {
        /* The name crossed a concurrently replaced subvolume. Retry from a
         * new kernel lookup instead of guessing the containing Btrfs root. */
        lkl_sys_close(fd); return -EAGAIN;
    }
    struct inode *n = find_key(s.st_dev, tree, s.st_ino);
    if (n) {
        lkl_sys_close(fd);
    } else {
        n = calloc(1, sizeof(*n));
        if (!n) { lkl_sys_close(fd); return -ENOMEM; }
        if (next_id == UINT64_MAX) { lkl_sys_close(fd); free(n); return -EOVERFLOW; }
        n->id = ++next_id;
        node_count++;
        n->dev = s.st_dev;
        n->tree = tree;
        n->ino = s.st_ino;
        n->fd = fd;
        n->mode = s.st_mode;
        size_t h = key_hash(s.st_dev, tree, s.st_ino);
        n->by_key = keys[h]; keys[h] = n;
        h = n->id % BUCKETS;
        n->by_id = ids[h]; ids[h] = n;
    }
    xlat(&s, st);
    *node = n;
    return 0;
}

static int acquire(int parent_fd, const char *name, uint64_t tree, struct inode **node,
                   struct stat *st)
{
    /* Most READDIRPLUS/LOOKUP results already have a pinned identity. Resolve
     * attributes once, then reuse that pin instead of opening/fstat/closing a
     * second O_PATH fd for every scan. A pinned inode cannot be recycled. For
     * a new identity we still fstat the newly opened fd, so a concurrent guest
     * namespace change cannot associate one inode's key with another's fd. */
    struct lkl_stat known;
    int ret = lkl_sys_fstatat(parent_fd, name, &known, LKL_AT_SYMLINK_NOFOLLOW);
    if (ret) return ret;
    /* A hard link cannot cross Btrfs roots. Ordinary children inherit the
     * parent's root ID; entering a subvolume (inode 256) or resolving '..'
     * queries the target directory, rather than inferring identity from dev. */
    if (S_ISDIR(known.st_mode) && (known.st_ino == 256 || !strcmp(name, ".."))) {
        ret = subvolume(parent_fd, name, &tree);
        if (ret) return ret;
    }
    struct inode *n = find_key(known.st_dev, tree, known.st_ino);
    if (n) {
        xlat(&known, st);
        *node = n;
        return 0;
    }
    return pin_child(parent_fd, name, known.st_dev, tree, node, st);
}

static void entry(struct inode *n, const struct stat *st, struct fuse_entry_param *e)
{
    memset(e, 0, sizeof(*e));
    e->ino = n->id;
    e->generation = 1; /* IDs are never reused during a mount. */
    e->attr = *st;
    /* The host reports one st_dev for this FUSE mount, even when guest Btrfs
     * roots have distinct devices. Guest st_ino alone would make tar/cp merge
     * independent files as hard links. Match the protocol identity, as the
     * high-level API does when use_ino is disabled. */
    e->attr.st_ino = n->id;
    e->attr_timeout = cfg.attr_timeout;
    e->entry_timeout = cfg.entry_timeout;
}

static void reply_entry(fuse_req_t req, struct inode *n, const struct stat *st)
{
    struct fuse_entry_param e;
    entry(n, st, &e);
    n->lookups++;
    if (fuse_reply_entry(req, &e)) { n->lookups--; put(n); }
}

static void ll_init(void *data, struct fuse_conn_info *conn)
{
    (void)data;
    if (fs->init) fs->init(conn, &cfg);
    /* No writeback cache: administrative operations bypass FUSE. */
    conn->want &= ~FUSE_CAP_WRITEBACK_CACHE;
}

bool inode_large_batch(void)
{
    /* Read the completed prefix first so an overlapping sync cannot make
     * subtraction underflow when its snapshot is newer than our first read. */
    uint64_t done = atomic_load_explicit(&synced_additions, memory_order_acquire);
    return inode_batch_sequence() - done >= DIR_BATCH;
}

uint64_t inode_batch_sequence(void)
{
    return atomic_load_explicit(&additions, memory_order_acquire);
}

void inode_batch_synced(uint64_t sequence)
{
    uint64_t old = atomic_load_explicit(&synced_additions, memory_order_acquire);
    while (old < sequence && !atomic_compare_exchange_weak_explicit(
               &synced_additions, &old, sequence, memory_order_acq_rel, memory_order_acquire)) {}
}

size_t inode_live_count(void)
{
    return node_count;
}

int inode_caches_misses(void)
{
    return cfg.negative_timeout != 0;
}

static void ll_lookup(fuse_req_t req, fuse_ino_t parent, const char *name)
{
    struct inode *p = get(parent), *n;
    struct stat st;
    int ret = p ? acquire(p->fd, name, p->tree, &n, &st) : -ESTALE;
    if (!ret) reply_entry(req, n, &st);
    else if (ret == -ENOENT && cfg.negative_timeout) {
        struct fuse_entry_param e = {.entry_timeout = cfg.negative_timeout};
        fuse_reply_entry(req, &e);
    } else fuse_reply_err(req, -ret);
}

static void ll_forget(fuse_req_t req, fuse_ino_t ino, uint64_t count)
{
    struct inode *n = get(ino);
    if (n) { n->lookups = count < n->lookups ? n->lookups-count : 0; put(n); }
    fuse_reply_none(req);
}

static void ll_forget_multi(fuse_req_t req, size_t count, struct fuse_forget_data *items)
{
    for (size_t i = 0; i < count; i++) {
        struct inode *n = get(items[i].ino);
        if (n) {
            n->lookups = items[i].nlookup < n->lookups ? n->lookups-items[i].nlookup : 0;
            put(n);
        }
    }
    fuse_reply_none(req);
}

static void ll_getattr(fuse_req_t req, fuse_ino_t ino, struct fuse_file_info *fi)
{
    (void)fi;
    struct stat st;
    int ret = attributes(get(ino), &st);
    if (ret) fuse_reply_err(req, -ret);
    else fuse_reply_attr(req, &st, cfg.attr_timeout);
}

static void ll_setattr(fuse_req_t req, fuse_ino_t ino, struct stat *st,
                       int valid, struct fuse_file_info *fi)
{
    struct inode *n = get(ino);
    if (!n) { fuse_reply_err(req, ESTALE); return; }
    char path[32]; node_path(n, path);
    int ret = 0;
    if (valid & FUSE_SET_ATTR_MODE)
        ret = lkl_sys_fchmodat2(n->fd, "", st->st_mode, LKL_AT_EMPTY_PATH | LKL_AT_SYMLINK_NOFOLLOW);
    if (!ret && (valid & (FUSE_SET_ATTR_UID | FUSE_SET_ATTR_GID)))
        ret = lkl_sys_fchownat(n->fd, "", valid & FUSE_SET_ATTR_UID ? st->st_uid : (uid_t)-1,
                              valid & FUSE_SET_ATTR_GID ? st->st_gid : (gid_t)-1,
                              LKL_AT_EMPTY_PATH | LKL_AT_SYMLINK_NOFOLLOW);
    if (!ret && (valid & FUSE_SET_ATTR_SIZE))
        ret = fs->truncate(path, st->st_size, fi);
    if (!ret && (valid & (FUSE_SET_ATTR_ATIME | FUSE_SET_ATTR_MTIME |
                          FUSE_SET_ATTR_ATIME_NOW | FUSE_SET_ATTR_MTIME_NOW))) {
        struct __lkl__kernel_timespec ts[2] = {{0, UTIME_OMIT}, {0, UTIME_OMIT}};
        if (valid & FUSE_SET_ATTR_ATIME) ts[0] = (struct __lkl__kernel_timespec){st->st_atim.tv_sec, st->st_atim.tv_nsec};
        if (valid & FUSE_SET_ATTR_MTIME) ts[1] = (struct __lkl__kernel_timespec){st->st_mtim.tv_sec, st->st_mtim.tv_nsec};
        if (valid & FUSE_SET_ATTR_ATIME_NOW) ts[0].tv_nsec = UTIME_NOW;
        if (valid & FUSE_SET_ATTR_MTIME_NOW) ts[1].tv_nsec = UTIME_NOW;
        ret = lkl_sys_utimensat(n->fd, "", ts, LKL_AT_EMPTY_PATH | LKL_AT_SYMLINK_NOFOLLOW);
    }
    struct stat result;
    if (!ret) ret = attributes(n, &result);
    if (ret) fuse_reply_err(req, -ret);
    else fuse_reply_attr(req, &result, cfg.attr_timeout);
}

static void ll_readlink(fuse_req_t req, fuse_ino_t ino)
{
    struct inode *n = get(ino);
    char buf[4097];
    int ret = n ? lkl_sys_readlinkat(n->fd, "", buf, sizeof(buf)-1) : -ESTALE;
    if (ret < 0) fuse_reply_err(req, -ret);
    else { buf[ret] = 0; fuse_reply_readlink(req, buf); }
}

/* A successful creation normally has no existing pin. Skip the initial
 * fstatat probe, but still validate the new fd and deduplicate its key. */
static void reply_created(fuse_req_t req, struct inode *parent, const char *name, int ret)
{
    struct inode *n;
    struct stat st;
    if (!ret) {
        added_entry();
        ret = pin_child(parent->fd, name, parent->dev, parent->tree, &n, &st);
    }
    if (ret) fuse_reply_err(req, -ret); else reply_entry(req, n, &st);
}

static void ll_mknod(fuse_req_t req, fuse_ino_t parent, const char *name, mode_t mode, dev_t dev)
{
    struct inode *p = get(parent);
    int ret = p ? lkl_sys_mknodat(p->fd, name, mode, dev) : -ESTALE;
    reply_created(req, p, name, ret);
}

static void ll_mkdir(fuse_req_t req, fuse_ino_t parent, const char *name, mode_t mode)
{
    struct inode *p = get(parent);
    int ret = p ? lkl_sys_mkdirat(p->fd, name, mode) : -ESTALE;
    reply_created(req, p, name, ret);
}

static void ll_unlink(fuse_req_t req, fuse_ino_t parent, const char *name)
{
    struct inode *n = get(parent);
    fuse_reply_err(req, n ? -lkl_sys_unlinkat(n->fd, name, 0) : ESTALE);
}

static void ll_rmdir(fuse_req_t req, fuse_ino_t parent, const char *name)
{
    struct inode *n = get(parent);
    fuse_reply_err(req, n ? -lkl_sys_unlinkat(n->fd, name, LKL_AT_REMOVEDIR) : ESTALE);
}

static void ll_symlink(fuse_req_t req, const char *target, fuse_ino_t parent, const char *name)
{
    struct inode *n = get(parent);
    int ret = n ? lkl_sys_symlinkat(target, n->fd, name) : -ESTALE;
    reply_created(req, n, name, ret);
}

static void ll_rename(fuse_req_t req, fuse_ino_t parent, const char *name,
                      fuse_ino_t newparent, const char *newname, unsigned int flags)
{
    struct inode *p = get(parent), *q = get(newparent);
    int ret = p && q ? lkl_sys_renameat2(p->fd, name, q->fd, newname, flags) : -ESTALE;
    if (!ret) added_entry();
    fuse_reply_err(req, -ret);
}

static void ll_link(fuse_req_t req, fuse_ino_t ino, fuse_ino_t parent, const char *name)
{
    struct inode *n = get(ino), *p = get(parent);
    int ret = n && p ? lkl_sys_linkat(n->fd, "", p->fd, name, LKL_AT_EMPTY_PATH) : -ESTALE;
    if (!ret) added_entry();
    /* linkat linked this pinned inode. Reuse its identity and query current
     * attributes directly, including the updated link count. No name lookup
     * or inode-key search is needed for the successful LINK reply. */
    struct stat st;
    if (!ret) ret = attributes(n, &st);
    if (ret) fuse_reply_err(req, -ret); else reply_entry(req, n, &st);
}

static void ll_open(fuse_req_t req, fuse_ino_t ino, struct fuse_file_info *fi)
{
    struct inode *n = get(ino);
    if (!n) { fuse_reply_err(req, ESTALE); return; }
    char path[32]; node_path(n, path);
    /* The proc fd entry is a magic link; the original lookup already pinned
     * the target without following symlinks. Do not apply O_NOFOLLOW to proc. */
    if (S_ISLNK(n->mode)) { fuse_reply_err(req, ELOOP); return; }
    int flags = fi->flags;
    fi->flags &= ~O_NOFOLLOW;
    fi->keep_cache = cfg.kernel_cache;
    int ret = fs->open(path, fi);
    fi->flags = flags;
    if (ret) { fuse_reply_err(req, -ret); return; }
    if (cfg.direct_io) fi->direct_io = 1;
    file_opened(n);
    cache_open(fi, &n->cache_epoch);
    if (fuse_reply_open(req, fi)) {
        fs->release(NULL, fi); file_closed(n);
    }
}

static void ll_create(fuse_req_t req, fuse_ino_t parent, const char *name,
                      mode_t mode, struct fuse_file_info *fi)
{
    struct inode *p = get(parent), *n;
    if (!p) { fuse_reply_err(req, ESTALE); return; }
    int ret = lklfuse_createat(p->fd, name, mode, fi);
    if (ret) { fuse_reply_err(req, -ret); return; }
    added_entry();
    struct stat st;
    ret = pin_child(p->fd, name, p->dev, p->tree, &n, &st);
    if (ret) { fs->release(NULL, fi); fuse_reply_err(req, -ret); return; }
    /* CREATE can carry O_TRUNC. Clear even a reused pin before replying. */
    n->cache_epoch = 0;
    struct fuse_entry_param e; entry(n, &st, &e);
    if (cfg.direct_io) fi->direct_io = 1;
    n->lookups++; file_opened(n);
    if (fuse_reply_create(req, &e, fi)) {
        fs->release(NULL, fi); n->lookups--; file_closed(n);
    }
}

static void ll_read(fuse_req_t req, fuse_ino_t ino, size_t size, off_t off, struct fuse_file_info *fi)
{
    (void)ino;
    char *buf = size <= sizeof(read_buffer) ? read_buffer : malloc(size);
    int ret = buf ? fs->read(NULL, buf, size, off, fi) : -ENOMEM;
    if (ret < 0) fuse_reply_err(req, -ret); else fuse_reply_buf(req, buf, ret);
    if (buf != read_buffer) free(buf);
}

static void ll_write(fuse_req_t req, fuse_ino_t ino, const char *buf, size_t size,
                     off_t off, struct fuse_file_info *fi)
{
    (void)ino;
    int ret = fs->write(NULL, buf, size, off, fi);
    if (ret < 0) fuse_reply_err(req, -ret); else fuse_reply_write(req, ret);
}

static void ll_release(fuse_req_t req, fuse_ino_t ino, struct fuse_file_info *fi)
{
    int ret = fs->release(NULL, fi);
    struct inode *n = get(ino);
    if (n) file_closed(n);
    fuse_reply_err(req, -ret);
}

static void ll_fsync(fuse_req_t req, fuse_ino_t ino, int datasync, struct fuse_file_info *fi)
{
    (void)ino;
    fuse_reply_err(req, -fs->fsync(NULL, datasync, fi));
}

static void ll_opendir(fuse_req_t req, fuse_ino_t ino, struct fuse_file_info *fi)
{
    struct inode *n = get(ino);
    if (!n) { fuse_reply_err(req, ESTALE); return; }
    char path[32]; node_path(n, path);
    int ret = fs->opendir(path, fi);
    if (ret) { fuse_reply_err(req, -ret); return; }
    n->opens++;
    if (fuse_reply_open(req, fi)) { fs->releasedir(NULL, fi); n->opens--; put(n); }
}

struct directory_reply {
    fuse_req_t req;
    char *buf;
    size_t size, used;
    int fd, plus, error;
    struct inode *parent;
    struct inode **refs;
    size_t count;
};

static int fill_directory(void *data, const char *name, const struct stat *st,
                           off_t off, enum fuse_fill_dir_flags flags)
{
    (void)flags;
    struct directory_reply *r = data;
    if (!r->plus) {
        /* Plain READDIR conveys no lookup reference. Do not leak the colliding
         * guest inode number or allocate an immediately unreferenced node.
         * This is libfuse's conventional unknown-inode value without use_ino;
         * READDIRPLUS and stat supply the actual host-visible identity. */
        struct stat attr = *st;
        attr.st_ino = (ino_t)-1;
        size_t size = fuse_add_direntry(r->req, r->buf+r->used, r->size-r->used, name, &attr, off);
        if (size > r->size-r->used) return 1;
        r->used += size;
        return 0;
    }
    /* Leave a non-fitting entry in the guest batch for the next request.
     * In particular, do not allocate and immediately discard a cold pin. */
    size_t left = r->size - r->used;
    if (FUSE_DIRENT_ALIGN(FUSE_NAME_OFFSET_DIRENTPLUS + strlen(name)) > left) return 1;
    struct inode *p = r->parent, *n = NULL;
    struct fuse_entry_param e = {0};
    if (!strcmp(name, ".") || !strcmp(name, "..")) {
        /* Neither entry gets a lookup reference. The parent can change
         * after rename, so use the plain READDIR unknown ino for '..'. */
        e.attr.st_mode = S_IFDIR;
        e.attr.st_ino = name[1] ? (ino_t)-1 : p->id;
    } else {
        /* d_ino is only a hint. A buffered name may have been replaced.
         * Revalidate hits by name and misses by opening the current name.
         * Btrfs subvolume roots (256) require their own tree ID. */
        struct stat attr;
        int cold = p->tree && st->st_ino != 256 &&
                   !find_key(p->dev, p->tree, st->st_ino);
        int ret = cold ? pin_child(r->fd, name, p->dev, p->tree, &n, &attr) :
                         acquire(r->fd, name, p->tree, &n, &attr);
        if (ret) { r->error = ret; return 1; }
        entry(n, &attr, &e);
    }
    size_t size = fuse_add_direntry_plus(r->req, r->buf+r->used, left, name, &e, off);
    if (size > left) { put(n); return 1; }
    if (n) {
        n->lookups++;
        r->refs[r->count++] = n;
    }
    r->used += size;
    return 0;
}

static void read_directory(fuse_req_t req, fuse_ino_t ino, size_t size, off_t off,
                            struct fuse_file_info *fi, int plus)
{
    struct inode *n = get(ino);
    if (!n) { fuse_reply_err(req, ESTALE); return; }
    struct directory_reply r = {.req = req, .size = size, .plus = plus,
                                .fd = lklfuse_guest_dir_fd(fi), .parent = n};
    /* Dispatch is serial. Reuse the read buffer and keep the rollback list
     * for a normal 4 KiB reply on the stack. Larger requests still work. */
    struct inode *refs[4096 / FUSE_NAME_OFFSET_DIRENTPLUS];
    r.buf = size <= sizeof(read_buffer) ? read_buffer : malloc(size);
    if (plus) r.refs = size <= 4096 ? refs :
        malloc(size / FUSE_NAME_OFFSET_DIRENTPLUS * sizeof(*r.refs));
    int ret = !r.buf || (plus && !r.refs) ? -ENOMEM :
        fs->readdir(NULL, &r, fill_directory, off, fi, 0);
    if (!ret && r.error && !r.used) ret = r.error;
    int failed = ret ? fuse_reply_err(req, -ret) : fuse_reply_buf(req, r.buf, r.used);
    if (ret || failed) {
        for (size_t i = 0; i < r.count; i++) { r.refs[i]->lookups--; put(r.refs[i]); }
    }
    if (r.buf != read_buffer) free(r.buf);
    if (r.refs != refs) free(r.refs);
}

static void ll_readdir(fuse_req_t req, fuse_ino_t ino, size_t size, off_t off, struct fuse_file_info *fi)
{ read_directory(req, ino, size, off, fi, 0); }

static void ll_readdirplus(fuse_req_t req, fuse_ino_t ino, size_t size, off_t off, struct fuse_file_info *fi)
{ read_directory(req, ino, size, off, fi, 1); }

static void ll_releasedir(fuse_req_t req, fuse_ino_t ino, struct fuse_file_info *fi)
{
    int ret = fs->releasedir(NULL, fi);
    struct inode *n = get(ino);
    if (n) { n->opens--; put(n); }
    fuse_reply_err(req, -ret);
}

static void ll_fsyncdir(fuse_req_t req, fuse_ino_t ino, int datasync, struct fuse_file_info *fi)
{ (void)ino; fuse_reply_err(req, -fs->fsyncdir(NULL, datasync, fi)); }

static void ll_statfs(fuse_req_t req, fuse_ino_t ino)
{
    struct inode *n = get(ino);
    if (!n) { fuse_reply_err(req, ESTALE); return; }
    char path[32]; node_path(n, path);
    struct statvfs st = {0};
    int ret = fs->statfs(path, &st);
    if (ret) fuse_reply_err(req, -ret); else fuse_reply_statfs(req, &st);
}

static void ll_access(fuse_req_t req, fuse_ino_t ino, int mask)
{
    struct inode *n = get(ino);
    fuse_reply_err(req, n ? -lkl_sys_faccessat2(n->fd, "", mask, LKL_AT_EMPTY_PATH) : ESTALE);
}

/* Unlike l* xattr calls, these follow the proc magic link to the pinned inode.
 * A proc magic link jumps directly to the held dentry, including a symlink
 * inode; it does not resolve the text stored in that symlink. */
static int xattr_path(fuse_ino_t ino, char path[32])
{
    struct inode *n = get(ino);
    if (!n) return -ESTALE;
    node_path(n, path);
    return 0;
}

static void ll_setxattr(fuse_req_t req, fuse_ino_t ino, const char *name,
                        const char *value, size_t size, int flags)
{
    char path[32]; int ret = xattr_path(ino, path);
    if (!ret) ret = lkl_sys_setxattr(path, name, value, size, flags);
    fuse_reply_err(req, -ret);
}

static void get_xattr(fuse_req_t req, fuse_ino_t ino, const char *name, size_t size)
{
    char path[32]; int ret = xattr_path(ino, path);
    char *buf = NULL;
    if (!ret && size && !(buf = malloc(size))) ret = -ENOMEM;
    if (!ret) ret = name ? lkl_sys_getxattr(path, name, buf, size) : lkl_sys_listxattr(path, buf, size);
    if (ret < 0) fuse_reply_err(req, -ret);
    else if (!size) fuse_reply_xattr(req, ret);
    else fuse_reply_buf(req, buf, ret);
    free(buf);
}

static void ll_getxattr(fuse_req_t req, fuse_ino_t ino, const char *name, size_t size)
{ get_xattr(req, ino, name, size); }

static void ll_listxattr(fuse_req_t req, fuse_ino_t ino, size_t size)
{ get_xattr(req, ino, NULL, size); }

static void ll_removexattr(fuse_req_t req, fuse_ino_t ino, const char *name)
{
    char path[32]; int ret = xattr_path(ino, path);
    if (!ret) ret = lkl_sys_removexattr(path, name);
    fuse_reply_err(req, -ret);
}

static void ll_ioctl(fuse_req_t req, fuse_ino_t ino, unsigned int cmd, void *arg,
                     struct fuse_file_info *fi, unsigned int flags,
                     const void *in, size_t in_size, size_t out_size)
{
    (void)arg; (void)in; (void)in_size;
    union { struct endpoint endpoint; struct internal_handle handle; struct backing_device device;
            struct guest_identity identity; } data = {0};
    size_t size = cmd == GET_ENDPOINT ? sizeof(data.endpoint) : cmd == GET_INTERNAL ?
        sizeof(data.handle) : cmd == GET_BACKING_DEVICE ? sizeof(data.device) :
        cmd == GET_GUEST_IDENTITY ? sizeof(data.identity) : 0;
    if (!fi || (flags & FUSE_IOCTL_COMPAT) || !size) { fuse_reply_err(req, ENOTTY); return; }
    if (out_size != size) { fuse_reply_err(req, EINVAL); return; }
    int fd = flags & FUSE_IOCTL_DIR ? lklfuse_guest_dir_fd(fi) : (int)fi->fh;
    const struct fuse_ctx *ctx = fuse_req_ctx(req);
    int ret = admin_identify(cmd, &data, fd, ctx->uid, ctx->pid);
    if (!ret && cmd == GET_INTERNAL) data.handle.nodeid = ino;
    if (ret) fuse_reply_err(req, -ret); else fuse_reply_ioctl(req, 0, &data, size);
}

static void ll_fallocate(fuse_req_t req, fuse_ino_t ino, int mode, off_t off, off_t len,
                         struct fuse_file_info *fi)
{ (void)ino; fuse_reply_err(req, -fs->fallocate(NULL, mode, off, len, fi)); }

static void ll_copy_file_range(fuse_req_t req, fuse_ino_t in, off_t in_off, struct fuse_file_info *in_fi,
                               fuse_ino_t out, off_t out_off, struct fuse_file_info *out_fi,
                               size_t len, int flags)
{
    (void)in; (void)out;
    ssize_t ret = fs->copy_file_range(NULL, in_fi, in_off, NULL, out_fi, out_off, len, flags);
    if (ret < 0) fuse_reply_err(req, -ret); else fuse_reply_write(req, ret);
}

static void ll_lseek(fuse_req_t req, fuse_ino_t ino, off_t off, int whence, struct fuse_file_info *fi)
{
    (void)ino;
    off_t ret = fs->lseek(NULL, off, whence, fi);
    if (ret < 0) fuse_reply_err(req, -ret); else fuse_reply_lseek(req, ret);
}

static const struct fuse_lowlevel_ops operations = {
    .init = ll_init, .lookup = ll_lookup, .forget = ll_forget, .forget_multi = ll_forget_multi,
    .getattr = ll_getattr, .setattr = ll_setattr, .readlink = ll_readlink,
    .mknod = ll_mknod, .mkdir = ll_mkdir, .unlink = ll_unlink, .rmdir = ll_rmdir,
    .symlink = ll_symlink, .rename = ll_rename, .link = ll_link,
    .open = ll_open, .create = ll_create, .read = ll_read, .write = ll_write,
    .release = ll_release, .fsync = ll_fsync, .opendir = ll_opendir,
    .readdir = ll_readdir, .readdirplus = ll_readdirplus, .releasedir = ll_releasedir,
    .fsyncdir = ll_fsyncdir, .statfs = ll_statfs, .access = ll_access,
    .setxattr = ll_setxattr, .getxattr = ll_getxattr, .listxattr = ll_listxattr,
    .removexattr = ll_removexattr, .ioctl = ll_ioctl, .fallocate = ll_fallocate,
    .copy_file_range = ll_copy_file_range, .lseek = ll_lseek,
};

struct fuse_session *inode_session_new(struct fuse_args *args, const struct fuse_operations *ops)
{
    static const struct fuse_opt opts[] = {
        {"entry_timeout=%lf", offsetof(struct fuse_config, entry_timeout), 0},
        {"attr_timeout=%lf", offsetof(struct fuse_config, attr_timeout), 0},
        {"negative_timeout=%lf", offsetof(struct fuse_config, negative_timeout), 0},
        {"kernel_cache", offsetof(struct fuse_config, kernel_cache), 1},
        {"direct_io", offsetof(struct fuse_config, direct_io), 1},
        {"noauto_cache", offsetof(struct fuse_config, auto_cache), 0},
        FUSE_OPT_END
    };
    fs = ops;
    if (fuse_opt_parse(args, &cfg, opts, NULL)) return NULL;
    return fuse_session_new(args, &operations, sizeof(operations), NULL);
}

int inode_prepare(void)
{
    /* Lookup references can outlive directory traversal. The default 1024-fd
     * soft limit is too small for pinned O_PATH identities on large trees. */
    struct lkl_rlimit64 limit = {1048576, 1048576};
    int ret = lkl_sys_prlimit64(0, LKL_RLIMIT_NOFILE, &limit, NULL);
    if (ret < 0) return ret;
    ret = lkl_mount_fs("proc");
    if (ret < 0) return ret;
    proc_fd = lkl_sys_open("/proc/self/fd", LKL_O_RDONLY | LKL_O_DIRECTORY, 0);
    if (proc_fd < 0) return proc_fd;
    /* The pinned LKL SDK implements vmalloc with kmalloc. Growing the fd
     * pointer array therefore needs physically contiguous guest pages, even
     * when plenty of fragmented memory is available. In particular the
     * 16384 -> 32768 expansion can fail after a large tree has been created
     * with 64 MiB. Reserve it before exposing the mount, while memory is still
     * unfragmented. F_DUPFD grows the shared table without allocating a file
     * for every slot; closing the duplicate leaves the capacity available.
     *
     * Budget one slot per 2 KiB of guest RAM, rounded up to a power of two:
     * roughly 0.4% of RAM for the pointer array and bitmaps. This is a startup
     * reserve, not a node limit; the table may still grow normally. Preserve
     * small-workload mounts if the best-effort reservation is unavailable.
     */
    struct lkl_sysinfo info;
    ret = lkl_sys_sysinfo(&info);
    if (ret < 0) return ret;
    uint64_t slots = (uint64_t)info.totalram * info.mem_unit / 2048;
    unsigned int capacity = 1024;
    while (capacity < slots && capacity < limit.rlim_cur) capacity <<= 1;
    while (capacity >= 1024) {
        int fd = lkl_sys_fcntl(proc_fd, LKL_F_DUPFD, capacity - 1);
        if (fd >= 0) {
            lkl_sys_close(fd);
            fprintf(stderr, "guest fd table reserved for %u descriptors\n", capacity);
            return 0;
        }
        if (fd != -ENOMEM) return fd;
        capacity >>= 1;
    }
    fprintf(stderr, "guest fd table reservation unavailable; using on-demand growth\n");
    return 0;
}

int inode_start(void)
{
    int ret = lkl_sys_fchdir(proc_fd);
    if (ret) return ret;
    struct inode *n = calloc(1, sizeof(*n));
    if (!n) return -ENOMEM;
    n->fd = lkl_sys_open("/", LKL_O_PATH | LKL_O_DIRECTORY, 0);
    struct lkl_stat st;
    ret = n->fd < 0 ? n->fd : lkl_sys_fstat(n->fd, &st);
    if (ret) { if (n->fd >= 0) lkl_sys_close(n->fd); free(n); return ret; }
    n->id = FUSE_ROOT_ID; n->lookups = 1;
    n->dev = st.st_dev; n->ino = st.st_ino; n->mode = st.st_mode;
    ret = subvolume(n->fd, ".", &n->tree);
    if (ret) { lkl_sys_close(n->fd); free(n); return ret; }
    node_count = 1;
    ids[n->id % BUCKETS] = n;
    keys[key_hash(n->dev, n->tree, n->ino)] = n;
    return 0;
}

void inode_stop(void)
{
    for (size_t i = 0; i < BUCKETS; i++) {
        while (ids[i]) {
            struct inode *n = ids[i]; ids[i] = n->by_id;
            lkl_sys_close(n->fd); free(n);
        }
        keys[i] = NULL;
    }
    node_count = open_count = 0;
    atomic_store_explicit(&additions, 0, memory_order_relaxed);
    atomic_store_explicit(&synced_additions, 0, memory_order_relaxed);
    open_files = NULL;
    if (proc_fd >= 0) { lkl_sys_close(proc_fd); proc_fd = -1; }
}
