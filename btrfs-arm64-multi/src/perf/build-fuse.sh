#!/bin/sh
# SPDX-License-Identifier: GPL-2.0-only
# Rebuild only the bundled mount runtime; the frozen LKL driver is unchanged.
set -eu
if [ "$#" -ne 2 ]; then
    echo "usage: sh $0 LIBFUSE_3_17_4_SOURCE_TAR_GZ OUTPUT_BUNDLE" >&2
    exit 2
fi
archive=$(realpath "$1")
out=$(realpath -m "$2")
expected=dd21d1545c05e73ada594b93fe593351b7dbf10940fd93b934b9395513108b34
actual=$(sha256sum "$archive")
if [ "${actual%% *}" != "$expected" ]; then
    echo "unsupported libfuse source archive; expected upstream fuse-3.17.4 tag tar.gz" >&2
    exit 1
fi
mkdir -p "$out/lib" "$out/runtime-build"
source_dir="$out/runtime-build/libfuse-fuse-3.17.4"
if [ ! -d "$source_dir" ]; then
    tar -xzf "$archive" -C "$out/runtime-build"
fi
build_dir="$out/runtime-build/build"
if [ ! -f "$build_dir/build.ninja" ]; then
    # 3.17.4 declares disable-mtab but does not wire it into this library's
    # compiler flags. Explicit IGNORE_MTAB removes the external mount helper.
    "${MESON:-meson}" setup "$build_dir" "$source_dir" --buildtype=release \
        -Ddisable-mtab=true -Dc_args=-DIGNORE_MTAB -Dutils=false \
        -Dexamples=false -Dtests=false -Duseroot=false
fi
"${NINJA:-ninja}" -C "$build_dir"
install -m 755 "$build_dir/lib/libfuse3.so.3.17.4" "$out/lib/libfuse3.so.4"
"${PYTHON:-python3}" - "$archive" "$out" <<'PY'
import hashlib, json, os, shlex, subprocess, sys
from pathlib import Path
archive, out = map(Path, sys.argv[1:])
library = out/'lib/libfuse3.so.4'
raw = library.read_bytes()
assert b'/nix/store/' not in raw and b'/run/mount/utab' not in raw and b'/bin/mount' not in raw
dynamic = subprocess.check_output(['readelf', '-d', str(library)], text=True)
assert 'Library soname: [libfuse3.so.4]' in dynamic
assert '(RPATH)' not in dynamic and '(RUNPATH)' not in dynamic
info = {'component': 'libfuse', 'version': '3.17.4',
        'source_url': 'https://github.com/libfuse/libfuse/archive/refs/tags/fuse-3.17.4.tar.gz',
        'source_sha256': hashlib.sha256(archive.read_bytes()).hexdigest(),
        'library_sha256': hashlib.sha256(raw).hexdigest(),
        'configure': ['--buildtype=release', '-Ddisable-mtab=true', '-Dc_args=-DIGNORE_MTAB',
                      '-Dutils=false', '-Dexamples=false', '-Dtests=false', '-Duseroot=false'],
        'compiler': subprocess.check_output(shlex.split(os.environ.get('CC', 'cc'))+['--version'], text=True).splitlines()[0],
        'scope': 'root mounts directly through /dev/fuse; no mtab/utab or external mount bookkeeping helper',
        'LKL_driver_rebuilt': False}
(out/'libfuse-build.json').write_text(json.dumps(info, indent=2)+'\n')
print(json.dumps(info, indent=2))
PY
