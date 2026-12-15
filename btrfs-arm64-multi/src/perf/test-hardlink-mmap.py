#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Check that a disjoint mmap write through a hard link preserves an fsynced write."""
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
    a = p.parse_args()
    b = Bundle(a.bundle)
    old = b'A'*8192
    expected = b'B'*64 + old[64:2048] + b'C'*64 + old[2112:]
    result = {'driver_sha256': sha256(b.driver), 'options': a.options,
              'operations': ['fault clean MAP_SHARED alias page containing A',
                             'pwrite source bytes [0,64) with B, fsync source',
                             'write mmap alias bytes [2048,2112) with C, msync and fsync alias']}
    with Image(b, a.image_dir, a.output, options=a.options) as disk:
        disk.start()
        source, alias = disk.mount/'source', disk.mount/'alias'
        source.write_bytes(old)
        os.link(source, alias)
        assert source.stat().st_ino == alias.stat().st_ino
        with alias.open('r+b', buffering=0) as held:
            with mmap.mmap(held.fileno(), 0) as mapping:
                assert mapping[:] == old
                with source.open('r+b', buffering=0) as f:
                    assert os.pwrite(f.fileno(), b'B'*64, 0) == 64
                    os.fsync(f.fileno())
                mapping[2048:2112] = b'C'*64
                mapping.flush()
                os.fsync(held.fileno())
        disk.stop()
        disk.start(readonly=True)
        actual = source.read_bytes()
        assert alias.read_bytes() == actual
        result.update(remount_matches_expected=actual == expected,
                      fsynced_prefix_preserved=actual[:64] == b'B'*64,
                      mmap_range_preserved=actual[2048:2112] == b'C'*64,
                      actual_prefix_hex=actual[:64].hex(),
                      expected_sha256=hashlib.sha256(expected).hexdigest(),
                      actual_sha256=hashlib.sha256(actual).hexdigest())
        (a.output/'actual.bin').write_bytes(actual)
        (a.output/'expected.bin').write_bytes(expected)
        disk.stop()
        disk.offline()
        result['offline_data_checksums_passed'] = True
        disk.success = True
    result['status'] = 'passed' if result['remount_matches_expected'] else 'failed'
    write_json(a.output/'result.json', result)
    print(result, flush=True)
    return result['status'] != 'passed'


if __name__ == '__main__':
    sys.exit(main())
