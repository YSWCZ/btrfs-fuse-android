#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Time one client on a disposable tree. Keep protocol diagnostics separate."""
import argparse
from collections import Counter
import math
import os
from pathlib import Path
import random
import re
import time

from release_common import Bundle, Image, host_state, memory, sha256, write_json


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--bundle', required=True, type=Path)
    p.add_argument('--output', required=True, type=Path)
    p.add_argument('--files', type=int, default=10000)
    p.add_argument('--scans', type=int, default=8)
    p.add_argument('--debug', action='store_true')
    p.add_argument('--options', default='')
    a = p.parse_args()
    if min(a.files, a.scans) < 1 or not __debug__:
        p.error('positive counts and enabled assertions required')
    b = Bundle(a.bundle)
    phases = {}
    report = dict(driver_sha256=sha256(b.driver), harness_sha256=sha256(__file__),
                  affinity=sorted(os.sched_getaffinity(0)), files=a.files, scans=a.scans,
                  debug=a.debug, options=a.options, before=host_state(), phases=phases)
    names = [f'f{i:06d}-' + 'x' * 48 for i in range(a.files)]
    data = [i.to_bytes(8, 'little') * 512 for i in range(a.files)]
    order = list(range(a.files))
    random.Random(17).shuffle(order)
    with Image(b, '/dev', a.output, size_mib=4096, options=a.options) as img:
        src, dst = img.mount/'src', img.mount/'dst'
        paths = [src/n for n in names]
        copies = [dst/n for n in names]

        def timed(name, indices, operation):
            times = []
            start_log = os.fstat(img.log.fileno()).st_size
            start = time.perf_counter_ns()
            for i in indices:
                begin = time.perf_counter_ns()
                operation(i)
                times.append(time.perf_counter_ns() - begin)
            seconds = (time.perf_counter_ns() - start) / 1e9
            times.sort()
            row = dict(seconds=seconds, ops_s=len(times)/seconds, operations=len(times),
                       memory=memory(img.proc.pid))
            for q in (50, 95, 99):
                row[f'p{q}_us'] = times[math.ceil(len(times)*q/100)-1] / 1000
            if a.debug:
                time.sleep(.05)
                with (img.output/'driver.log').open('rb') as log:
                    log.seek(start_log)
                    row['requests'] = Counter(re.findall(r'opcode: ([A-Z_]+) \(', log.read().decode(errors='replace')))
            phases[name] = row
            print(name, round(row['ops_s'], 1), row.get('requests', ''), flush=True)

        def create(i):
            with paths[i].open('xb', buffering=0) as f:
                assert f.write(data[i]) == 4096

        def read(i):
            with paths[i].open('rb', buffering=0) as f:
                assert f.read(4097) == data[i]

        def copy(i):
            with paths[i].open('rb', buffering=0) as f, copies[i].open('xb', buffering=0) as g:
                chunk = f.read(4097)
                assert chunk == data[i] and g.write(chunk) == 4096

        def scan(_):
            assert sorted(os.listdir(src)) == names

        def scan_stat(_):
            with os.scandir(src) as it:
                assert sorted(e.name for e in it if e.stat().st_size == 4096) == names

        def mixed(i):
            if i % 4 == 0:
                assert paths[i].stat().st_size == 4096
            elif i % 4 == 1:
                read(i)
            elif i % 4 == 2:
                assert copies[i].read_bytes() == data[i]
            else:
                with copies[i].open('r+b', buffering=0) as f:
                    assert f.write(b'Z') == 1

        def sync():
            b.cli('filesystem', 'sync', img.mount)

        extra = ('-d',) if a.debug else ()
        img.start(extra=extra)
        src.mkdir()
        dst.mkdir()
        files = range(a.files)
        timed('create', files, create)
        img.stop()
        img.start(extra=extra)
        timed('cold_scan_stat', range(1), scan_stat)
        timed('scan_stat', range(a.scans), scan_stat)
        timed('scan_names', range(a.scans), scan)
        img.stop()
        img.start(extra=extra)
        timed('read', files, read)
        timed('reopen', files, read)
        timed('copy', files, copy)
        sync()
        timed('mixed', order, mixed)
        sync()
        for i in files:
            expected = b'Z' + data[i][1:] if i % 4 == 3 else data[i]
            assert copies[i].read_bytes() == expected
        timed('unlink', files, lambda i: copies[i].unlink())
        img.stop()
        img.start(readonly=True)
        scan(None)
        assert not os.listdir(dst)
        for i in files:
            read(i)
        img.stop()
        img.offline()
        img.success = True
    report.update(status='passed', after=host_state())
    write_json(a.output/'result.json', report)


if __name__ == '__main__':
    main()
