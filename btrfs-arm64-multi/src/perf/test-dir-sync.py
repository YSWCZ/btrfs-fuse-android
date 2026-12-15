#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Check directory sync decisions and error propagation in a wrapped test build."""
import argparse
import errno
import os
from pathlib import Path
import re

from release_common import Bundle, Image, sha256, write_json


class Probe(Bundle):
    def command(self, tool, *args, **kwargs):
        cmd = super().command(tool, *args, **kwargs)
        if tool == 'lklfuse':
            cmd[cmd.index(str(self.path/'libexec/lklfuse'))] = str(self.driver)
        return cmd


def check(disk, fd, op, expected, failure=False):
    log = disk.output/'driver.log'
    offset = log.stat().st_size
    try:
        getattr(os, op)(fd)
    except OSError as exc:
        assert failure and exc.errno == errno.EIO, exc
    else:
        assert not failure, (op, expected)
    calls = re.findall(r'DIR_TEST (\w+) (\d+) (-?\d+)', log.read_bytes()[offset:].decode())
    assert [c[0] for c in calls] == expected, (expected, calls)
    assert len({c[1] for c in calls}) == 1
    assert [int(c[2]) for c in calls] == [0]*(len(expected)-1) + [-errno.EIO if failure else 0]
    return calls


def exercise(b, out, mem, nodes, fail):
    name = f'{mem}-{nodes}-{fail or "ok"}'
    os.environ['DIR_TEST_NODES'] = str(nodes)
    os.environ['DIR_TEST_FAIL'] = fail
    prefix = ['syncfs'] if nodes >= mem*256 else []
    steps = []
    with Image(b, Path('/dev'), out/name, memory_mib=mem) as disk:
        disk.start()
        folder = disk.mount/'folder'
        folder.mkdir()
        path = folder/'file'
        path.write_bytes(b'test')
        fd = os.open(folder, os.O_DIRECTORY | os.O_RDONLY)
        try:
            # mkdir + file + 1021 names, then a rename crosses 1024.
            for i in range(1021):
                (folder/str(i)).touch()
            if not fail:
                steps.append(check(disk, fd, 'fsync', ['fsync']))
            (folder/'0').rename(folder/'moved')
            op = 'fdatasync' if fail == 'fdatasync' or nodes == 16385 else 'fsync'
            expected = ['syncfs'] if fail == 'syncfs' else prefix+[op]
            steps.append(check(disk, fd, op, expected, bool(fail)))
            # A rejected syncfs must leave the batch pending. A successful
            # syncfs consumes it even if the subsequent directory sync fails.
            retry = prefix if not prefix or fail == 'syncfs' else []
            steps.append(check(disk, fd, 'fsync', retry+['fsync']))
            steps.append(check(disk, fd, 'fdatasync', ['fdatasync']))
        finally:
            os.close(fd)
        with path.open('r+b') as f:
            for op in ('fsync', 'fdatasync'):
                steps.append(check(disk, f.fileno(), op, [op]))
        disk.stop()
        os.environ['DIR_TEST_FAIL'] = ''
        disk.start(readonly=True)
        assert path.read_bytes() == b'test' and (folder/'moved').exists()
        fd = os.open(folder, os.O_DIRECTORY | os.O_RDONLY)
        try:
            steps.append(check(disk, fd, 'fsync', ['fsync']))
        finally:
            os.close(fd)
        disk.stop()
        disk.offline()
        disk.success = True
    return dict(case=name, steps=steps, remount_and_offline=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--bundle', type=Path, required=True)
    p.add_argument('--probe', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    a = p.parse_args()
    b = Probe(a.bundle)
    production = sha256(b.driver)
    b.driver = a.probe.resolve()
    assert sha256(b.driver) != production
    cases = [(64, 16383, ''), (64, 16384, ''), (64, 16385, ''),
             (128, 16384, ''), (128, 32768, '')]
    cases.extend((64, 16384, fail) for fail in ('syncfs', 'fsync', 'fdatasync'))
    rows = [exercise(b, a.output, *args) for args in cases]
    write_json(a.output/'result.json', dict(status='passed', driver_sha256=sha256(b.driver),
               production_sha256=production, cases=rows))
    print('passed', len(rows), 'cases')


if __name__ == '__main__':
    main()
