#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
set -eu
if [ "$#" -lt 3 ] || [ "$#" -gt 4 ]; then
    echo "usage: sh $0 LKL_SDK BUILT_BUNDLE NEW_TEST_OUTPUT [SOURCE_DIR]" >&2
    exit 2
fi
sdk=$(realpath "$1")
obj=$(realpath "$2/objects")
probe_src=$(CDPATH= cd -- "$(dirname "$0")/.." && pwd)
src=$probe_src
if [ "$#" -eq 4 ]; then src=$(realpath "$4"); fi
testdir=$(realpath -m "$3")
mkdir "$testdir"
mkdir "$testdir/libexec"
cc -O2 -g -I"$sdk/include" -c "$probe_src/perf/link-reply-probe.c" -o "$testdir/probe.o"
make -B -C "$src" BUNDLE="$testdir" "$testdir/libexec/lklfuse" \
    CFLAGS="-O2 -g -DLKLFUSE_VIRTIO_FLUSH -Wl,--wrap=lkl_syscall" \
    LKL_INCLUDE="$sdk/include" \
    LKL_ARCHIVE="$obj/virtio_blk.o $obj/crc32c.o $obj/liblkl-perf.a $testdir/probe.o"
