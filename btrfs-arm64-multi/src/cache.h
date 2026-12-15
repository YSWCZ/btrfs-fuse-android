// SPDX-License-Identifier: GPL-2.0-only
#ifndef LKLFUSE_CACHE_H
#define LKLFUSE_CACHE_H
#ifndef FUSE_USE_VERSION
#define FUSE_USE_VERSION 35
#endif
#include <fuse3/fuse.h>
#include <linux/limits.h>
struct fuse_session;
int cache_start(struct fuse_session *session, int enabled);
void cache_stop(void);
void cache_loop_done(void);
void cache_unmounted(void);
void cache_open(struct fuse_file_info *fi, uint64_t *last_epoch);
/* Zero-initialize. count == 0 snapshots the selected tree or all nodes. */
struct cache_mutation {
    uint64_t ids[2];
    size_t count;
    uint64_t *all;
    uint64_t parent; /* name notification after successful mutation */
    const char *name;
    size_t namelen;
    uint64_t delete_tree; /* nonzero for deletion by subvolume ID */
    char deleted_name[NAME_MAX + 1];
    uint64_t snapshot_source; /* pre-flush open files in this root */
};
int cache_admin_begin(struct cache_mutation *m);
int cache_admin_end(struct cache_mutation *m);
#endif
