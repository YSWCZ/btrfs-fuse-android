#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Check out-of-band clone durability or measure clone cost with pinned nodes."""
import argparse
from contextlib import ExitStack
import ctypes
import mmap
import os
from pathlib import Path
import statistics
import time

from release_common import Bundle, Image, host_state, memory, sha256, write_json


def durability(disk, clone):
    m = disk.mount
    src, dst, alias = m/'src', m/'dst', m/'alias'
    src.write_bytes(b'B'*8192)
    dst.write_bytes(b'A'*8192)
    os.link(dst, alias)
    new = b'D'*64 + b'B'*8128
    expected = new[:2048] + b'C'*64 + new[2112:]
    with src.open('r+b', buffering=0) as s, dst.open('r+b', buffering=0) as d, \
            alias.open('r+b', buffering=0) as held, mmap.mmap(s.fileno(), 0) as source, \
            mmap.mmap(held.fileno(), 0) as target:
        assert target[:] == b'A'*8192
        source[:64] = b'D'*64
        target[128:192] = b'Z'*64
        clone(d, s)
        checks = {'held_alias': os.pread(held.fileno(), 8192, 0) == new,
                  'faulted_mapping': target[:] == new}
        target[2048:2112] = b'C'*64
        target.flush()
        os.fsync(held.fileno())
        os.fsync(s.fileno())
    # A snapshot still needs writeback of children not named by either fd.
    b = disk.bundle
    b.cli('subvolume', 'create', m/'sub')
    child = m/'sub/child'
    child.write_bytes(b'F'*8192)
    with child.open('r+b', buffering=0) as f, mmap.mmap(f.fileno(), 0) as dirty:
        dirty[:] = b'G'*8192
        b.cli('subvolume', 'snapshot', '-r', m/'sub', m/'snap')
    disk.stop()
    disk.start(readonly=True)
    actual = dst.read_bytes()
    checks.update(source_after_remount=src.read_bytes() == new,
                  destination_after_remount=actual == expected,
                  alias_after_remount=alias.read_bytes() == expected,
                  snapshot_after_remount=(m/'snap/child').read_bytes() == b'G'*8192)
    return {'checks': checks, 'prefix': actual[:4].hex(), 'dirty_destination': actual[128:132].hex(),
            'later_write': actual[2048:2052].hex()}


def measure(disk, clone, pins, iterations, debug):
    m = disk.mount
    times = []
    with ExitStack() as stack:
        for i in range(pins):
            path = m/f'f{i}'
            path.touch()
            stack.callback(os.close, os.open(path, os.O_PATH))
        sources = []
        for name in ('A', 'B'):
            path = m/name
            path.write_bytes(name.encode()*8192)
            sources.append(stack.enter_context(path.open('rb', buffering=0)))
        dst = m/'dst'
        dst.write_bytes(b'Z'*8192)
        d = stack.enter_context(dst.open('r+b', buffering=0))
        hot = m/'hot'
        hot.write_bytes(b'H'*4096)
        ino = hot.stat().st_ino
        for _ in range(3):
            assert hot.read_bytes() == b'H'*4096
        os.fsync(d.fileno())
        before = memory(disk.proc.pid)
        for i in range(iterations+2):
            s = sources[i % 2]
            start = time.perf_counter_ns()
            clone(d, s)
            duration = time.perf_counter_ns() - start
            if i >= 2:
                times.append(duration)
            expected = bytes([65 + i % 2])*8192
            assert os.pread(d.fileno(), 8192, 0) == expected
            assert hot.read_bytes() == b'H'*4096
        after = memory(disk.proc.pid)
    disk.stop()
    data = {'pins': pins, 'warmup': 2, 'ns': times, 'median_us': statistics.median(times)/1000,
            'before': before, 'after': after}
    if debug:
        log = (disk.output/'driver.log').read_text()
        data.update(notifications=log.count('NOTIFY: code=2 '),
                    hot_reads=log.count(f'opcode: READ (15), nodeid: {ino},'))
    disk.start(readonly=True)
    assert dst.read_bytes() == expected and hot.read_bytes() == b'H'*4096
    return data


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--bundle', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--options', default='')
    p.add_argument('--pins', type=int, help='benchmark instead of durability test')
    p.add_argument('--iterations', type=int, default=40)
    p.add_argument('--debug', action='store_true')
    a = p.parse_args()
    if a.iterations < 1 or (a.pins is not None and a.pins < 0):
        p.error('require positive iterations and nonnegative pins')
    b = Bundle(a.bundle)
    client = ctypes.CDLL(str(b.path/'lib/libbtrfs-control.so'), use_errno=True)
    client.ioctl.argtypes = [ctypes.c_int, ctypes.c_ulong]

    def clone(d, s):
        if client.ioctl(d.fileno(), 0x40049409, ctypes.c_int(s.fileno())) != 0:
            raise OSError(ctypes.get_errno(), 'clone')

    row = {'driver_sha256': sha256(b.driver), 'options': a.options, 'debug': a.debug,
           'host': host_state(), 'affinity': sorted(os.sched_getaffinity(0))}
    with Image(b, Path('/dev'), a.output, options=a.options, size_mib=4096, memory_mib=128) as disk:
        disk.start(extra=('-d',) if a.debug else ())
        if a.pins is None:
            row.update(durability(disk, clone))
        else:
            row.update(measure(disk, clone, a.pins, a.iterations, a.debug))
        disk.stop()
        disk.offline()
        row['offline_checksums'] = True
        disk.success = True
    row['status'] = 'passed' if all(row.get('checks', {}).values()) else 'failed'
    write_json(a.output/'result.json', row)
    print({k: v for k, v in row.items() if k not in ('host', 'ns', 'before', 'after')}, flush=True)
    return row['status'] == 'failed'


if __name__ == '__main__':
    raise SystemExit(main())
