#!/bin/sh
# SPDX-License-Identifier: GPL-2.0
set -eu
if [ "$#" -lt 2 ] || [ "$#" -gt 3 ]; then
    echo "usage: sh $0 BUILT_OUTPUT DIST_DIRECTORY [VERSION]" >&2
    exit 2
fi
built=$(realpath "$1")
dist=$(realpath -m "$2")
bundle=$(CDPATH= cd -- "$(dirname "$0")/../.." && pwd)
mkdir -p "$dist"
stage=$(mktemp -d "$dist/.perf-package.XXXXXX")
trap 'rmdir "$stage" 2>/dev/null || true' EXIT
cp -a "$bundle" "$stage/btrfs-arm64-perf"
install -m 755 "$built/libexec/lklfuse" "$stage/btrfs-arm64-perf/libexec/lklfuse"
install -m 755 "$built/lib/libbtrfs-control.so" "$stage/btrfs-arm64-perf/lib/libbtrfs-control.so"
archive=btrfs-arm64-perf-${3:-20261211-r8}.tar.gz
tar -C "$stage" -czf "$dist/$archive" btrfs-arm64-perf
(cd "$dist" && sha256sum "$archive" > "$archive.sha256")
# Keep the unpacked bundle available for direct use and review.
if [ -e "$dist/btrfs-arm64-perf" ]; then
    echo "archive created; unpacked bundle retained at $stage/btrfs-arm64-perf" >&2
else
    mv "$stage/btrfs-arm64-perf" "$dist/"
fi
echo "$dist/$archive"
