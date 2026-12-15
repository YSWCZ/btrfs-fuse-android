// SPDX-License-Identifier: GPL-2.0-only
#ifndef LKLFUSE_READAHEAD_H
#define LKLFUSE_READAHEAD_H

/* Open only this FUSE mount's host BDI setting, without issuing FUSE I/O. */
int readahead_open(const char *mountpoint);

int readahead_guest_btrfs(int kb);

#endif
