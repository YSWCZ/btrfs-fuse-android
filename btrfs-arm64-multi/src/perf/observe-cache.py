#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Read only cache counters in an owned, unstripped PIE test driver.

This does not stop the process or change its memory. Counter snapshots are
approximate: the test driver continues to run while /proc/PID/mem is read.
Requires permission to read that test process's memory and an nm utility.
"""
import argparse
import json
import os
from pathlib import Path
import struct
import subprocess
import time


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--driver', type=Path, required=True)
    p.add_argument('--pid', type=int, required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--interval', type=float, default=30)
    a = p.parse_args()
    if a.interval <= 0:
        p.error('interval must be positive')
    driver = a.driver.resolve()
    proc = Path(f'/proc/{a.pid}')
    assert os.fsencode(driver) in (proc/'cmdline').read_bytes().split(b'\0')
    # The bundle is an ELF64 little-endian PIE with its first PT_LOAD at zero.
    with driver.open('rb') as f:
        header = f.read(64)
        assert header[:6] == b'\x7fELF\x02\x01'
        assert struct.unpack_from('<H', header, 16)[0] == 3
        phoff = struct.unpack_from('<Q', header, 32)[0]
        entsize, count = struct.unpack_from('<HH', header, 54)
        f.seek(phoff)
        phdrs = [f.read(entsize) for _ in range(count)]
        assert min(struct.unpack_from('<Q', h, 16)[0] for h in phdrs
                   if struct.unpack_from('<I', h)[0] == 1) == 0
    base = int(next(line.split('-')[0] for line in (proc/'maps').read_text().splitlines()
                    if str(driver) in line and line.split()[2] == '00000000'), 16)
    names = {'node_count': '<Q', 'epoch': '<Q', 'enabled': '<i',
             'poisoned': '<i', 'mutating': '<i'}
    symbols = {v.split()[2]: int(v.split()[0], 16) for v in subprocess.check_output(
        ['nm', '-an', str(driver)], text=True).splitlines()
        if len(v.split()) == 3 and v.split()[2] in names}
    assert set(symbols) == set(names)
    def identity():
        return (proc/'stat').read_text().rsplit(')', 1)[1].split()[19]
    original = identity()
    a.output.parent.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    fd = os.open(proc/'mem', os.O_RDONLY)
    try:
        with a.output.open('w') as out:
            while proc.exists():
                try:
                    if identity() != original:
                        break
                    row = {'observer_elapsed_s': time.monotonic()-started,
                           'utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                           'pid': a.pid}
                    for name, fmt in names.items():
                        raw = os.pread(fd, struct.calcsize(fmt), base+symbols[name])
                        if len(raw) != struct.calcsize(fmt):
                            return
                        row[name] = struct.unpack(fmt, raw)[0]
                except (FileNotFoundError, ProcessLookupError):
                    break
                out.write(json.dumps(row)+'\n')
                out.flush()
                print(json.dumps(row), flush=True)
                time.sleep(a.interval)
    finally:
        os.close(fd)


if __name__ == '__main__':
    main()
