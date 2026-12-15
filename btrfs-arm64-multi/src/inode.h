// SPDX-License-Identifier: GPL-2.0-only
#ifndef LKLFUSE_INODE_H
#define LKLFUSE_INODE_H
#ifndef FUSE_USE_VERSION
#define FUSE_USE_VERSION 35
#endif
#include <fuse3/fuse.h>
#include <stdbool.h>
#include <fuse3/fuse_lowlevel.h>

struct fuse_session *inode_session_new(struct fuse_args *args,
                                      const struct fuse_operations *ops);
uint64_t *inode_snapshot(uint64_t tree, uint64_t parent, bool all_dirs, size_t *count);
uint64_t inode_child_tree(uint64_t parent, const char *name);
int inode_subvol_entry(uint64_t tree, uint64_t *parent, char *name, size_t *length);
uint64_t *inode_snapshot_files(uint64_t source, size_t *count);
void inode_cache_changed(uint64_t id);
int inode_caches_misses(void);
int inode_prepare(void);
bool inode_large_batch(void);
uint64_t inode_batch_sequence(void);
void inode_batch_synced(uint64_t sequence);
size_t inode_live_count(void);
int inode_start(void);
void inode_stop(void);
int lklfuse_createat(int parent, const char *path, mode_t mode, struct fuse_file_info *fi);
int lklfuse_guest_dir_fd(const struct fuse_file_info *fi);
#endif
