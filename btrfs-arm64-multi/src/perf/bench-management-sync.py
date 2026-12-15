#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Measure directory fsync after explicit management sync with 16384 pins."""
import argparse
from contextlib import ExitStack
import ctypes
import os
from pathlib import Path
import statistics
import time

from release_common import Bundle, Image, host_state, sha256, write_json


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--bundle', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--options', default='cache_reads=1')
    a = p.parse_args()
    b = Bundle(a.bundle)
    ioctl = ctypes.CDLL(str(b.path/'lib/libbtrfs-control.so'), use_errno=True).ioctl
    ioctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_void_p]
    result = dict(driver_sha256=sha256(b.driver), options=a.options, host=host_state(),
                  affinity=sorted(os.sched_getaffinity(0)), pins=16384, memory_MiB=64)
    samples = []
    with Image(b, Path('/dev'), a.output, size_mib=1024, memory_mib=64, options=a.options) as disk:
        disk.start()
        folder = disk.mount/'pool'
        folder.mkdir()
        with ExitStack() as stack:
            fd = os.open(folder, os.O_DIRECTORY | os.O_RDONLY)
            stack.callback(os.close, fd)
            for i in range(16384):
                path = folder/str(i)
                path.touch()
                stack.callback(os.close, os.open(path, os.O_PATH))
            assert ioctl(fd, 0x9408, None) == 0
            for round in range(5):
                before, after = ('', 'r') if round % 2 == 0 else ('r', '')
                for i in range(1024):
                    (folder/f'{before}{i}').rename(folder/f'{after}{i}')
                start = time.monotonic_ns()
                assert ioctl(fd, 0x9408, None) == 0
                committed = time.monotonic_ns()
                os.fsync(fd)
                end = time.monotonic_ns()
                samples.append(dict(management_sync_ns=committed-start, directory_sync_ns=end-committed, total_ns=end-start))
        disk.stop()
        disk.start(readonly=True)
        assert set(os.listdir(folder)) == {f'r{i}' if i < 1024 else str(i) for i in range(16384)}
        disk.stop()
        disk.offline()
        disk.success = True
    result.update(status='passed', remount_and_offline=True, samples=samples,
                  directory_median_ms=statistics.median(s['directory_sync_ns'] for s in samples)/1e6)
    write_json(a.output/'result.json', result)
    print(a.output.name, result['directory_median_ms'], flush=True)


if __name__ == '__main__':
    main()
