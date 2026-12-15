# SPDX-License-Identifier: GPL-2.0
# LKL_INCLUDE and LKL_ARCHIVE must come from the same ARM64 LKL build.
CC ?= cc
CFLAGS ?= -O2 -g
FUSE_FLAGS ?= $(shell pkg-config --cflags fuse3)
FUSE_LIB ?= $(shell pkg-config --libs fuse3)
LKL_INCLUDE ?= /usr/include
LKL_ARCHIVE ?= /usr/lib/liblkl.a
BUNDLE ?= ..
MEMBER_LIBS ?= -lblkid -luuid
all: $(BUNDLE)/libexec/lklfuse $(BUNDLE)/lib/libbtrfs-control.so

.PHONY: all perf
perf:
	sh perf/build.sh "$(LKL_SDK)" "$(BUNDLE)"

$(BUNDLE)/libexec/lklfuse: lklfuse.c admin.c members.c members.h control.c control.h lkl-features.h admin.h readahead.c readahead.h cache.c cache.h inode.c inode.h
	$(CC) $(CFLAGS) -fPIE -pie -D_FILE_OFFSET_BITS=64 -I$(LKL_INCLUDE) $(FUSE_FLAGS) lklfuse.c admin.c members.c control.c readahead.c cache.c inode.c $(MEMBER_LIBS) $(LKL_ARCHIVE) $(FUSE_LIB) -ldl -pthread -lrt -o $@

$(BUNDLE)/lib/libbtrfs-control.so: client.c control.c control.h lkl-features.h
	$(CC) $(CFLAGS) -fPIC -shared -Wall -Wextra client.c control.c -ldl -o $@
