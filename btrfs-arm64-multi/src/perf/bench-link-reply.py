#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Measure batches of hard-link creation on a private temporary image."""
import argparse
import os
from pathlib import Path
import statistics
import time
from release_common import Bundle, Image, host_state, sha256, write_json


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--bundle', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    a = p.parse_args()
    b = Bundle(a.bundle)
    samples = []
    with Image(b, Path('/dev'), a.output, memory_mib=128) as disk:
        disk.start()
        source = disk.mount/'source'
        data = b'hard-link benchmark'
        source.write_bytes(data)
        names = [disk.mount/f'alias-{i}' for i in range(256)]
        for _ in range(9):
            start = time.monotonic_ns()
            for name in names:
                os.link(source, name)
            samples.append(time.monotonic_ns()-start)
            assert source.stat().st_nlink == 257
            assert all(name.stat().st_ino == source.stat().st_ino for name in names)
            for name in names:
                name.unlink()
        os.link(source, names[0])
        disk.stop()
        disk.start(readonly=True)
        assert source.stat().st_nlink == 2 and source.stat().st_ino == names[0].stat().st_ino
        assert source.read_bytes() == names[0].read_bytes() == data
        disk.stop()
        disk.offline()
        disk.success = True
    result = dict(status='passed', driver_sha256=sha256(b.driver), batch=256,
                  samples_ns=samples, link_us=statistics.median(samples[1:])/256/1000,
                  host=host_state(), affinity=sorted(os.sched_getaffinity(0)),
                  remount_and_offline=True)
    write_json(a.output/'result.json', result)
    print(a.output.name, result['link_us'], flush=True)


if __name__ == '__main__':
    main()
