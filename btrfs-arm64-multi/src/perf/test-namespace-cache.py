#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Measure reopen reads interleaved with name changes on a private tmpfs image."""
import argparse
import mmap
import os
from pathlib import Path
import stat
import statistics
import time

from release_common import Bundle, Image, host_state, sha256, write_json


def exercise(a, disk):
    disk.start(extra=('-d',) if a.debug else ())
    root = disk.mount
    hot, alias, tmp = root/'hot', root/'alias', root/'temp'
    data = bytes(range(256))*1024
    hot.write_bytes(data)
    os.link(hot, alias)
    ino = hot.stat().st_ino
    log = disk.output/'driver.log'
    for _ in range(2):
        assert hot.read_bytes() == data
    pos = log.stat().st_size
    samples = []
    for batch in range(a.rounds):
        start = time.monotonic_ns()
        for i in range(a.batch):
            name = root/f'file{i}'
            with tmp.open('xb') as f:
                f.write(b'content')
            tmp.rename(name)
            with hot.open('rb', buffering=0) as stream:
                assert stream.read(len(data)) == data
            name.unlink()
        samples.append(time.monotonic_ns()-start)
    result = dict(driver_sha256=sha256(disk.bundle.driver), options=a.options, debug=a.debug,
                  affinity=sorted(os.sched_getaffinity(0)), host=host_state(), batch=a.batch,
                  samples_ns=samples, cycle_us=statistics.median(samples)/a.batch/1000)
    if a.debug:
        trace = log.read_bytes()[pos:]
        result['hot_reads'] = trace.count(f'opcode: READ (15), nodeid: {ino},'.encode())
        for op in ('CREATE', 'RENAME', 'UNLINK'):
            assert trace.count(f'opcode: {op}'.encode()) == a.batch*a.rounds
    # Exercise *at creation through a renamed directory and check the pinned
    # objects and the old mapping across replacement of the original name.
    parent = root/'before'
    parent.mkdir()
    fd = os.open(parent, os.O_DIRECTORY)
    moved = root/'after'
    try:
        parent.rename(moved)
        os.mkdir('d'*255, dir_fd=fd)
        os.mkfifo('pipe', dir_fd=fd)
        os.symlink('../alias', 'link', dir_fd=fd)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.setxattr(alias, 'user.key', b'value')
    assert os.getxattr(hot, 'user.key') == b'value'
    os.removexattr(hot, 'user.key')
    assert hot.read_bytes() == data
    with hot.open('rb', buffering=0) as held, mmap.mmap(held.fileno(), 0, access=mmap.ACCESS_READ) as view:
        assert view[:] == data
        tmp.write_bytes(b'R'*len(data))
        tmp.replace(hot)
        assert hot.read_bytes() == b'R'*len(data) and view[:] == data
        with alias.open('r+b', buffering=0) as f:
            assert os.pwrite(f.fileno(), b'X'*4096, 0) == 4096
            os.fsync(f.fileno())
        data = b'X'*4096 + data[4096:]
        assert view[:] == held.read() == alias.read_bytes() == data
    with hot.open('wb') as f:
        f.write(b'new')
        f.flush()
        os.fsync(f.fileno())
    def verify():
        assert hot.read_bytes() == b'new' and alias.read_bytes() == data
        assert (moved/('d'*255)).is_dir() and stat.S_ISFIFO((moved/'pipe').stat().st_mode)
        assert os.readlink(moved/'link') == '../alias' and (moved/'link').read_bytes() == data
    verify()
    disk.stop()
    disk.start(readonly=True)
    verify()
    disk.stop()
    disk.offline()
    disk.success = True
    result.update(status='passed', remount_and_offline=True)
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--bundle', required=True, type=Path)
    p.add_argument('--output', required=True, type=Path)
    p.add_argument('--options', default='cache_reads=1')
    p.add_argument('--debug', action='store_true')
    p.add_argument('--batch', type=int, default=64)
    p.add_argument('--rounds', type=int, default=5)
    a = p.parse_args()
    if min(a.batch, a.rounds) < 1:
        p.error('batch and rounds must be positive')
    with Image(Bundle(a.bundle), Path('/dev'), a.output, memory_mib=64, options=a.options) as disk:
        result = exercise(a, disk)
    write_json(a.output/'result.json', result)
    print(a.output.name, result['cycle_us'], result.get('hot_reads'))


if __name__ == '__main__':
    main()
