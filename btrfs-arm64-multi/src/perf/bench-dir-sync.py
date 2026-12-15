#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Measure fsync of a small directory with unrelated clean pinned files."""
import argparse
from contextlib import ExitStack
import os
from pathlib import Path
import statistics
import time

from release_common import Bundle, Image, sha256, write_json


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--bundle', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    a = p.parse_args()
    b = Bundle(a.bundle)
    timings = {}
    with Image(b, Path('/dev'), a.output, memory_mib=64, size_mib=1024) as disk:
        disk.start()
        pool, target = disk.mount/'pool', disk.mount/'small'
        pool.mkdir()
        target.mkdir()
        paths = [pool/str(i) for i in range(16384)]
        for path in paths:
            path.touch()
        disk.stop()
        disk.start()
        with ExitStack() as stack:
            fd = os.open(target, os.O_DIRECTORY | os.O_RDONLY)
            stack.callback(os.close, fd)
            for count in (0, len(paths)):
                for path in paths[:count]:
                    stack.callback(os.close, os.open(path, os.O_PATH))
                for dirty in (False, True):
                    ns = []
                    for i in range(21):
                        if dirty:
                            (target/f'{count}-{i}').touch()
                        start = time.monotonic_ns()
                        os.fsync(fd)
                        ns.append(time.monotonic_ns()-start)
                    timings[f'{count}-{"create" if dirty else "clean"}'] = dict(
                        samples_ns=ns, median_ms=statistics.median(ns[1:])/1e6)
        disk.stop()
        disk.start(readonly=True)
        assert set(os.listdir(target)) == {f'{c}-{i}' for c in (0, len(paths)) for i in range(21)}
        assert len(os.listdir(pool)) == len(paths)
        disk.stop()
        disk.offline()
        disk.success = True
    write_json(a.output/'result.json', dict(status='passed', driver_sha256=sha256(b.driver),
               remount_and_offline=True, timings=timings))
    print(a.output.name, {k: v['median_ms'] for k, v in timings.items()})


if __name__ == '__main__':
    main()
