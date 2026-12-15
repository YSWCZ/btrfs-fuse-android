#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Check bundled libfuse with a writable mtab and utab in a private namespace.

Only bind-mount private test directories over /etc and /run in this subprocess.
The host's mount table, bookkeeping files and other FUSE connections are untouched.
"""
import argparse
import ctypes
import json
import os
from pathlib import Path
import subprocess
import tempfile

from release_common import Bundle, Image, sha256, write_json


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--bundle', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    a = p.parse_args()
    b = Bundle(a.bundle)
    a.output.mkdir(parents=True, exist_ok=True)
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.unshare(0x20000):
        raise OSError(ctypes.get_errno(), 'cannot create private mount namespace')
    # The Android chroot root is not a mountpoint. Its visible /dev, /proc,
    # /sys and /workspace mounts already have no shared propagation; refuse a
    # shared mount instead of changing any host-visible propagation setting.
    assert not any(field.startswith('shared:') for line in Path('/proc/self/mountinfo').read_text().splitlines()
                   for field in line.split()[6:line.split().index('-')])
    with tempfile.TemporaryDirectory(prefix='userspace-mount-runtime-', dir='/dev') as temp:
        root = Path(temp)
        etc, run = root/'etc', root/'run'
        etc.mkdir(); (etc/'mtab').write_text('')
        (run/'mount').mkdir(parents=True); (run/'mount/utab').write_text('')
        assert Path('/etc/mtab').exists()
        for src, dst in ((etc, '/etc'), (run, '/run')):
            subprocess.run(['mount', '-n', '--bind', str(src), dst], check=True)
        result = {'driver_sha256': sha256(b.driver), 'libfuse_sha256': sha256(b.path/'lib/libfuse3.so.4'),
                  'private_mount_namespace': True, 'writable_mtab': True, 'utab_present': True}
        with Image(b, Path('/dev'), a.output) as disk:
            disk.start()
            (disk.mount/'file').write_bytes(b'portable-mount-runtime')
            disk.stop()
            disk.start(readonly=True)
            assert (disk.mount/'file').read_bytes() == b'portable-mount-runtime'
            disk.stop(); disk.offline(); disk.success = True
        assert (etc/'mtab').read_text() == ''
        assert (run/'mount/utab').read_text() == ''
        result.update(status='passed', bookkeeping_files_unchanged=True,
                      mount_unmount_remount_and_offline_checksums=True)
        for dst in ('/run', '/etc'):
            subprocess.run(['umount', '-n', dst], check=True)
    write_json(a.output/'result.json', result)
    print(json.dumps(result), flush=True)


if __name__ == '__main__': main()
