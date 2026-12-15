#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Measure short, random and sequential reads on a freshly remounted private image."""
import argparse
import hashlib
import os
from pathlib import Path
import random
import re
import statistics
import time

from release_common import Bundle, Image, MIB, host_state, memory, sha256, write_json


def read_stats(log):
    requests = set(re.findall(r'unique: (\d+), opcode: READ \(15\)', log))
    sizes = [int(size)-16 for unique, size in re.findall(r'unique: (\d+), success, outsize: (\d+)', log)
             if unique in requests]
    assert len(sizes) == len(requests) and sizes and min(sizes) >= 0
    return {'read_count': len(sizes), 'returned_bytes': sum(sizes)}


def exercise(a, disk):
    # A distinct repeatable pattern per page detects wrong offsets and stale replies.
    payload = random.Random(15016).randbytes(a.mib*MIB+37)
    expected = hashlib.sha256(payload).digest()
    target = disk.mount/'payload'
    disk.start()
    start = time.monotonic_ns()
    with target.open('wb', buffering=0) as f:
        for offset in range(0, len(payload), MIB):
            part = memoryview(payload)[offset:offset+MIB]
            assert f.write(part) == len(part)
        os.fsync(f.fileno())
    elapsed = time.monotonic_ns()-start
    result = dict(driver_sha256=sha256(disk.bundle.driver), options=a.options,
                  memory_mib=a.memory, mib=a.mib, debug=a.debug, host=host_state(),
                  affinity=sorted(os.sched_getaffinity(0)), fsync_mib_s=len(payload)*1e9/elapsed/MIB)
    disk.stop()
    trace = a.output/'driver.log'
    for name in ('sequential', 'random', 'prefix', 'strided'):
        pos = trace.stat().st_size
        disk.start(readonly=True, extra=('-d',) if a.debug else ())
        dev = disk.mount.stat().st_dev
        bdi = Path(f'/sys/class/bdi/{os.major(dev)}:{os.minor(dev)}/read_ahead_kb')
        window = int(bdi.read_text())
        if a.expect_kib is not None:
            assert window == a.expect_kib, (window, a.expect_kib)
        row = {'window_kib': window}
        with target.open('rb', buffering=0) as f:
            if name == 'sequential':
                for key in ('remount_mib_s', 'reopen_mib_s'):
                    digest = hashlib.sha256()
                    start = time.monotonic_ns()
                    with target.open('rb', buffering=0) as stream:
                        while data := stream.read(MIB):
                            digest.update(data)
                    elapsed = time.monotonic_ns()-start
                    assert digest.digest() == expected
                    row[key] = len(payload)*1e9/elapsed/MIB
                row['requested_bytes'] = 2*len(payload)
            else:
                if name == 'random':
                    size = 4096
                    offsets = [4096*i for i in random.Random(16).sample(range(len(payload)//4096), 512)]
                elif name == 'prefix':
                    size = 65536
                    offsets = range(0, MIB, size)
                else:
                    size = 65536
                    offsets = range(0, len(payload)-size, MIB)
                times = []
                for off in offsets:
                    start = time.monotonic_ns()
                    data = os.pread(f.fileno(), size, off)
                    times.append(time.monotonic_ns()-start)
                    assert data == payload[off:off+size]
                row.update(total_ms=sum(times)/1e6, median_us=statistics.median(times)/1000,
                           p95_us=sorted(times)[(len(times)*95-1)//100]/1000,
                           requested_bytes=len(times)*size)
        row['memory'] = memory(disk.proc.pid)
        disk.stop()
        if a.debug:
            row.update(read_stats(trace.read_bytes()[pos:].decode(errors='replace')))
        result[name] = row
    disk.offline()
    disk.success = True
    result['status'] = 'passed'
    return result


def single_reads(a, b):
    sizes = {}
    with Image(b, Path('/dev'), a.output, memory_mib=a.memory, options=a.options) as disk:
        disk.start()
        path = disk.mount/'data'
        payload = random.Random(1601).randbytes(16*MIB)
        path.write_bytes(payload)
        disk.stop()
        trace = disk.output/'driver.log'
        for kib in (4, 64, 128, 256, 512, 1024, 2048):
            pos = trace.stat().st_size
            disk.start(readonly=True, extra=('-d',))
            with path.open('rb', buffering=0) as f:
                assert f.read(kib*1024) == payload[:kib*1024]
            disk.stop()
            row = read_stats(trace.read_bytes()[pos:].decode(errors='replace'))
            assert kib*1024 <= row['returned_bytes'] <= len(payload)
            sizes[kib] = row
        disk.offline()
        disk.success = True
    write_json(a.output/'result.json', dict(driver_sha256=sha256(b.driver),
                                            status='passed', requested_kib=sizes))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--bundle', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--memory', type=int, help='guest MiB, default 256 or 64 with --single')
    p.add_argument('--mib', type=int, default=96)
    p.add_argument('--options', default='')
    p.add_argument('--expect-kib', type=int)
    p.add_argument('--single', action='store_true', help='trace one read per remount, using a 16 MiB file')
    p.add_argument('--debug', action='store_true')
    a = p.parse_args()
    if a.memory is None:
        a.memory = 64 if a.single else 256
    if a.mib < 4 or a.memory < 64:
        p.error('use at least 4 MiB payload and 64 MiB guest memory')
    if a.single:
        if a.expect_kib is not None or a.mib != 96:
            p.error('--single uses a fixed payload and does not check the BDI setting')
        return single_reads(a, Bundle(a.bundle))
    with Image(Bundle(a.bundle), Path('/dev'), a.output, size_mib=max(512, 3*a.mib),
               memory_mib=a.memory, options=a.options) as disk:
        result = exercise(a, disk)
    write_json(a.output/'result.json', result)
    print(a.output.name, result['status'], round(result['sequential']['remount_mib_s']))


if __name__ == '__main__':
    main()
