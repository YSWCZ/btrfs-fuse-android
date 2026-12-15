#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# Build a separate test executable; never replace a delivered driver with it.
set -eu
if [ "$#" -ne 2 ]; then
    echo "usage: sh $0 LKL_SDK TEST_OUTPUT" >&2
    exit 2
fi
sdk=$(realpath "$1")
out=$(realpath -m "$2")
src=$(CDPATH= cd -- "$(dirname "$0")/.." && pwd)
sh "$src/perf/build.sh" "$sdk" "$out"
"${CC:-cc}" ${CFLAGS:--O2 -g} -I"$sdk/include" -c "$src/perf/fd-reserve-faults.c" \
    -o "$out/objects/fd-reserve-faults.o"
make -B -C "$src" BUNDLE="$out" \
    CFLAGS="${CFLAGS:--O2 -g} -DLKLFUSE_VIRTIO_FLUSH -Wl,--wrap=lkl_syscall" \
    LKL_INCLUDE="$sdk/include" \
    LKL_ARCHIVE="$out/objects/virtio_blk.o $out/objects/crc32c.o $out/objects/liblkl-perf.a $out/objects/fd-reserve-faults.o"
