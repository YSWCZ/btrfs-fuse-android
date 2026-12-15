#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Check parsing and the effective per-mount BDI read-ahead settings."""
import argparse
import os
from pathlib import Path
from release_common import Bundle, Image, sha256, write_json


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--bundle', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    a = p.parse_args()
    b = Bundle(a.bundle)
    invalid = ['', '-1', '16385', '4096x', '4294967296', '9999999999999999999999']
    for value in invalid:
        proc = b.run('lklfuse', '-o', 'readahead_kb='+value, check=False)
        assert proc.returncode == 1 and 'readahead_kb must be' in proc.stdout, (value, proc)
    invalid_guest = invalid + ['1', '4095', '+4', '0x10', '16388']
    for value in invalid_guest:
        proc = b.run('lklfuse', '-o', 'guest_readahead_kb='+value, check=False)
        assert proc.returncode == 1 and 'guest_readahead_kb must be' in proc.stdout, (value, proc)
    windows, guest = {}, {}
    cases = {'': 3072, 'readahead_kb=0': None, 'readahead_kb=2048': 2048,
             'readahead_kb=16384': 16384, 'readahead_kb=2048,readahead_kb=4096': 4096}
    extra = {'guest_readahead_kb=0': (3072, 0), 'guest_readahead_kb=4': (3072, 4),
             'guest_readahead_kb=4096,readahead_kb=2048': (2048, 4096),
             'guest_readahead_kb=16384': (3072, 16384),
             'guest_readahead_kb=4,guest_readahead_kb=512': (3072, 512)}
    cases.update({key: pair[0] for key, pair in extra.items()})
    for i, (options, expected) in enumerate(cases.items()):
        with Image(b, Path('/dev'), a.output/f'case-{i}', memory_mib=64, options=options) as disk:
            disk.start(extra=('-d',))
            dev = disk.mount.stat().st_dev
            bdi = Path(f'/sys/class/bdi/{os.major(dev)}:{os.minor(dev)}/read_ahead_kb')
            actual = int(bdi.read_text())
            disk.stop()
            log = (disk.output/'driver.log').read_text()
            kb = extra.get(options, (None, 1024))[1]
            assert 'cannot verify LKL Btrfs read-ahead' not in log
            lines = [s for s in log.splitlines() if s.startswith('LKL Btrfs read-ahead:')]
            assert lines == ([f'LKL Btrfs read-ahead: {kb} KiB'] if kb else []), (lines, options)
            guest[options or 'default'] = kb
            if expected is None:
                # INIT input reflects this connection's initial host setting.
                initial = next(line for line in log.splitlines() if line.startswith('max_readahead='))
                expected = int(initial.split('=')[1], 16)//1024
            assert actual == expected, (options, actual, expected)
            windows[options or 'default'] = actual
            disk.offline()
            disk.success = True
    write_json(a.output/'result.json', dict(driver_sha256=sha256(b.driver), invalid=invalid,
                                            guest_kib=guest, invalid_guest=invalid_guest,
                                            windows_kib=windows, status='passed'))
    print(windows)


if __name__ == '__main__':
    main()
