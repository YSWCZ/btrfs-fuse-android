#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# Link a separate probe against the SDK objects produced by perf/build.sh.
set -eu
if [ "$#" -ne 3 ]; then
    echo "usage: sh $0 LKL_SDK BUILT_BUNDLE NEW_TEST_OUTPUT" >&2
    exit 2
fi
sdk=$(realpath "$1")
obj=$(realpath "$2/objects")
testdir=$(realpath -m "$3")
src=$(CDPATH= cd -- "$(dirname "$0")/.." && pwd)
mkdir "$testdir"
mkdir "$testdir/libexec"
cc -O2 -g -I"$sdk/include" -c "$src/perf/dir-sync-probe.c" -o "$testdir/probe.o"
make -B -C "$src" BUNDLE="$testdir" "$testdir/libexec/lklfuse" \
    CFLAGS="-O2 -g -DLKLFUSE_VIRTIO_FLUSH -Wl,--wrap=lkl_syscall,--wrap=inode_live_count" \
    LKL_INCLUDE="$sdk/include" \
    LKL_ARCHIVE="$obj/virtio_blk.o $obj/crc32c.o $obj/liblkl-perf.a $testdir/probe.o"
