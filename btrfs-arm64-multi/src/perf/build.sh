#!/bin/sh
# SPDX-License-Identifier: GPL-2.0
# Run on ARM64 Linux with fuse3/blkid/uuid development packages installed.
set -eu
if [ "$#" -ne 2 ]; then
    echo "usage: sh $0 LKL_SDK OUTPUT_BUNDLE" >&2
    exit 2
fi
sdk=$(realpath "$1")
# The archive contains a combined relocatable object. Replacing its block
# frontend relies on this exact LKL private virtio ABI and archive layout.
expected=b980f0ded6171b94edb65f70e2406d4ea43ff03df8488013ff9a9f7812f7112f
actual=$(sha256sum "$sdk/lib/liblkl.a")
if [ "${actual%% *}" != "$expected" ]; then
    echo "unsupported liblkl.a: use the archived arm64-multi-20261209 SDK" >&2
    exit 1
fi
out=$(realpath -m "$2")
src=$(CDPATH= cd -- "$(dirname "$0")/.." && pwd)
mkdir -p "$out/objects" "$out/libexec" "$out/lib"
cd "$out/objects"
"${AR:-ar}" x "$sdk/lib/liblkl.a" liblkl-in.o lkl.o
"${OBJCOPY:-objcopy}" --redefine-sym lkl_disk_add=lkl_disk_add_legacy \
 --redefine-sym lkl_disk_remove=lkl_disk_remove_legacy liblkl-in.o liblkl-perf.o
"${AR:-ar}" rcs liblkl-perf.a liblkl-perf.o lkl.o
"${CC:-cc}" ${CFLAGS:--O2 -g} -I"$sdk/include" -c "$src/perf/virtio_blk.c" -o virtio_blk.o
make -B -C "$src" BUNDLE="$out" CFLAGS="${CFLAGS:--O2 -g} -DLKLFUSE_VIRTIO_FLUSH" \
 LKL_INCLUDE="$sdk/include" LKL_ARCHIVE="$out/objects/virtio_blk.o $out/objects/liblkl-perf.a"
