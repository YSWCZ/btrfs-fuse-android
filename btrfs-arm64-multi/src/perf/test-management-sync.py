#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Check management sync batch accounting, failures and overlapping replies."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import ctypes
import errno
import os
from pathlib import Path
import time

from release_common import Image, sha256, write_json
from importlib import import_module

probe = import_module('test-dir-sync')
SYNC = 0x9408


def sync(ioctl, fd, fail=False):
    ret = ioctl(fd, SYNC, None)
    err = ctypes.get_errno() if ret < 0 else 0
    assert (ret, err) == ((-1, errno.EIO) if fail else (0, 0)), (ret, err)
    return dict(result=ret, errno=err)


def exercise(b, output, case):
    os.environ['DIR_TEST_NODES'] = '16384'
    os.environ['DIR_TEST_FAIL'] = 'btrfs_sync' if case == 'failure' else ''
    gate = (output/case/'gate').resolve()
    os.environ.pop('SYNC_TEST_GATE', None)
    if case in ('concurrent', 'reverse'):
        gate.parent.mkdir(parents=True, exist_ok=True)
        gate.touch()
        os.environ['SYNC_TEST_GATE'] = str(gate)
    ioctl = ctypes.CDLL(str(b.path/'lib/libbtrfs-control.so'), use_errno=True).ioctl
    ioctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_void_p]
    steps = []
    with Image(b, Path('/dev'), output/case, memory_mib=64) as disk:
        disk.start()
        folder = disk.mount/'folder'
        folder.mkdir()
        def create(prefix, count):
            for i in range(count):
                (folder/f'{prefix}{i}').touch()
        create('a', 1023)  # mkdir plus 1023 files equals one batch.
        fd = os.open(folder, os.O_DIRECTORY | os.O_RDONLY)
        try:
            if case in ('concurrent', 'reverse'):
                with ThreadPoolExecutor(max_workers=1) as pool:
                    job = pool.submit(sync, ioctl, fd)
                    try:
                        deadline = time.monotonic()+5
                        while b'SYNC_TEST committed' not in (disk.output/'driver.log').read_bytes():
                            assert time.monotonic() < deadline, 'management sync did not reach gate'
                            time.sleep(.001)
                        create('b', 1024)
                        if case == 'reverse':
                            steps.append(sync(ioctl, fd))
                        assert not job.done(), 'first sync reply escaped the overlap window'
                    finally:
                        gate.unlink(missing_ok=True)
                    steps.append(job.result(timeout=15))
            else:
                steps.append(sync(ioctl, fd, case == 'failure'))
            pending = case in ('failure', 'concurrent')
            steps.append(probe.check(disk, fd, 'fsync', (['syncfs'] if pending else [])+['fsync']))
            steps.append(probe.check(disk, fd, 'fdatasync', ['fdatasync']))
        finally:
            os.close(fd)
        names = set(os.listdir(folder))
        disk.stop()
        disk.start(readonly=True)
        assert set(os.listdir(folder)) == names
        disk.stop()
        disk.offline()
        disk.success = True
    return dict(case=case, steps=steps, files=len(names), remount_and_offline=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--bundle', type=Path, required=True)
    p.add_argument('--probe', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    a = p.parse_args()
    b = probe.Probe(a.bundle)
    production = sha256(b.driver)
    b.driver = a.probe.resolve()
    assert sha256(b.driver) != production
    cases = [exercise(b, a.output, case) for case in ('success', 'failure', 'concurrent', 'reverse')]
    write_json(a.output/'result.json', dict(status='passed', driver_sha256=sha256(b.driver),
               production_sha256=production, cases=cases))
    print('passed', len(cases), 'management sync cases')


if __name__ == '__main__':
    main()
