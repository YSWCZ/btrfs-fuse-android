#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Detect stale held-fd/mmap reads after an ordinary write through a hard link."""
import argparse
import hashlib
import mmap
import os
from pathlib import Path
import sys

from release_common import Bundle, Image, sha256, write_json


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--bundle', type=Path, required=True)
    p.add_argument('--image-dir', type=Path, default=Path('/dev'))
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--options', default='')
    p.add_argument('--debug', action='store_true')
    a = p.parse_args()
    b = Bundle(a.bundle)
    result = {'driver_sha256': sha256(b.driver), 'options': a.options}
    old, new = b'a'*8192, b'b'*8192
    with Image(b, a.image_dir, a.output, options=a.options) as disk:
        disk.start(extra=('-d',) if a.debug else ())
        source, alias = disk.mount/'source', disk.mount/'alias'
        source.write_bytes(old)
        os.link(source, alias)
        s, other = source.stat(), alias.stat()
        result['same_guest_inode'] = s.st_ino == other.st_ino and s.st_dev == other.st_dev
        result['link_counts'] = [s.st_nlink, other.st_nlink]
        assert result['same_guest_inode'] and result['link_counts'] == [2, 2]
        with alias.open('rb', buffering=0) as held:
            with mmap.mmap(held.fileno(), 0, access=mmap.ACCESS_READ) as mapping:
                assert held.read() == old and mapping[:] == old
                with source.open('r+b', buffering=0) as f:
                    assert f.write(new) == len(new)
                    os.fsync(f.fileno())
                read = os.pread(held.fileno(), len(new), 0)
                mapped = mapping[:]
                result.update(held_read_matches_write=read == new,
                              held_mmap_matches_write=mapped == new,
                              held_read_sha256=hashlib.sha256(read).hexdigest(),
                              held_mmap_sha256=hashlib.sha256(mapped).hexdigest(),
                              old_sha256=hashlib.sha256(old).hexdigest(),
                              new_sha256=hashlib.sha256(new).hexdigest(),
                              reopened_alias_matches_write=alias.read_bytes() == new,
                              source_matches_write=source.read_bytes() == new)
        disk.stop()
        disk.start(readonly=True)
        assert source.read_bytes() == new and alias.read_bytes() == new
        disk.stop()
        disk.offline()
        result['remount_and_offline_checksums'] = True
        # Evidence is in hashes and protocol log; the disposable image is clean.
        disk.success = True
    result['status'] = ('passed' if result['held_read_matches_write']
                        and result['held_mmap_matches_write'] else 'failed')
    write_json(a.output/'result.json', result)
    print(result, flush=True)
    return result['status'] != 'passed'


if __name__ == '__main__':
    sys.exit(main())
