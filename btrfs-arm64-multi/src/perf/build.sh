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
# The pinned object retains relocations to this local checksum symbol.
# Make it weak so our runtime-dispatched implementation replaces callers;
# retain the original software implementation under its existing alias.
"${OBJCOPY:-objcopy}" --globalize-symbol=__crc32c_le --weaken-symbol=__crc32c_le \
 --globalize-symbol=__crc32c_le_base lkl.o lkl-crc.o
# Export only the CRC crypto driver's inline name. No shash struct is mirrored
# in userspace. The helper validates the pinned ELF section and field first.
"${PYTHON:-python3}" "$src/perf/export-crc-driver.py" "${OBJCOPY:-objcopy}" lkl-crc.o
archive_tmp=$(mktemp "$out/objects/liblkl-perf.XXXXXX.a")
printf '!<arch>\n' > "$archive_tmp"
"${AR:-ar}" rcs "$archive_tmp" liblkl-perf.o lkl-crc.o
mv "$archive_tmp" liblkl-perf.a
"${CC:-cc}" ${CFLAGS:--O2 -g} -I"$sdk/include" -c "$src/perf/virtio_blk.c" -o virtio_blk.o
"${CC:-cc}" ${CFLAGS:--O2 -g} -DLKLFUSE_CRC_DRIVER_LABEL -c "$src/perf/crc32c.c" -o crc32c.o
make -B -C "$src" BUNDLE="$out" CFLAGS="${CFLAGS:--O2 -g} -DLKLFUSE_VIRTIO_FLUSH" \
 LKL_INCLUDE="$sdk/include" LKL_ARCHIVE="$out/objects/virtio_blk.o $out/objects/crc32c.o $out/objects/liblkl-perf.a"
