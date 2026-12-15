#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Time FS_IOC_SETFLAGS and check dirty aliases, rename and read-only remount."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import ctypes
import errno
import mmap
import os
from pathlib import Path
import statistics
import time

from release_common import Bundle, Image, host_state, sha256, write_json

# The arm64 requests encode a long but transfer an int.
GETFLAGS, SETFLAGS = 0x80086601, 0x40086602
NODUMP, NOATIME = 0x40, 0x80


def flags(ioctl, fd, value=None):
    arg = ctypes.c_uint(value or 0)
    cmd = GETFLAGS if value is None else SETFLAGS
    ptr = ctypes.byref(arg)
    start = time.monotonic_ns()
    ret = ioctl(fd, cmd, ptr)
    elapsed = time.monotonic_ns() - start
    if ret < 0:
        raise OSError(ctypes.get_errno(), hex(cmd))
    return arg.value if value is None else elapsed


class Hooked(Bundle):
    def command(self, tool, *args, **kwargs):
        cmd = super().command(tool, *args, **kwargs)
        if self.hook and tool == 'lklfuse':
            cmd[1:1] = ['--preload', str(self.hook.resolve())]
        return cmd


def exercise(a, disk):
    b = disk.bundle
    ioctl = ctypes.CDLL(str(b.path/'lib/libbtrfs-control.so'), use_errno=True).ioctl
    ioctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_void_p]
    gate = disk.output/'gate'
    if b.hook:
        os.environ['TEST_GATE'] = str(gate)
    disk.start(extra=('-d',) if a.debug else ())
    root, log = disk.mount, disk.output/'driver.log'
    result = dict(driver_sha256=sha256(b.driver), options=a.options, pins=a.pins,
                  debug=a.debug, affinity=sorted(os.sched_getaffinity(0)), host=host_state())
    hot, path, alias = root/'hot', root/'target', root/'alias'
    payload, data = b'H'*65536, b'A'*4096
    hot.write_bytes(payload)
    path.write_bytes(data)
    os.link(path, alias)
    samples = []
    with ExitStack() as stack:
        def hold(p, mode=os.O_RDONLY):
            fd = os.open(p, mode)
            stack.callback(os.close, fd)
            return fd
        dst, other = hold(alias, os.O_RDWR), hold(path)
        assert os.fstat(dst).st_ino == os.fstat(other).st_ino
        expected = flags(ioctl, dst)
        for i in range(a.pins):
            p = root/f'cold{i}'
            p.touch()
            hold(p, os.O_PATH)
        ino = hot.stat().st_ino
        assert hot.read_bytes() == hot.read_bytes() == payload
        pos = log.stat().st_size
        for _ in range(a.iterations):
            expected ^= NODUMP
            samples.append(flags(ioctl, dst, expected))
            assert flags(ioctl, other) == expected
            assert hot.read_bytes() == payload
        if a.debug:
            window = log.read_bytes()[pos:]
            result.update(inode_notices=window.count(b'NOTIFY: code=2 '),
                          entry_notices=window.count(b'NOTIFY: code=3 '),
                          hot_reads=window.count(f'opcode: READ (15), nodeid: {ino},'.encode()))
        if a.edges:
            directory = root/'dir'
            directory.mkdir()
            parent = hold(directory)
            dirflags = flags(ioctl, parent) ^ NODUMP
            flags(ioctl, parent, dirflags)
            assert flags(ioctl, parent) == dirflags
            view = stack.enter_context(mmap.mmap(dst, 0))
            unrelated = stack.enter_context(mmap.mmap(hold(hot, os.O_RDWR), 0))
            moved = directory/'moved'
            data = b'B'*4096
            payload = b'Z' + payload[1:]
            expected ^= NOATIME
            pos = log.stat().st_size
            view[:] = data
            unrelated[0] = payload[0]
            with ThreadPoolExecutor(max_workers=1) as pool:
                if b.hook:
                    gate.touch()
                    job = pool.submit(flags, ioctl, other, expected)
                try:
                    if b.hook:
                        deadline = time.monotonic() + 4
                        while b'pre-flush window opened' not in log.read_bytes()[pos:]:
                            assert time.monotonic() < deadline
                            time.sleep(.001)
                    path.rename(moved)
                    path.write_bytes(b'new')
                finally:
                    if b.hook:
                        gate.unlink()
                if b.hook:
                    job.result()
                else:
                    flags(ioctl, other, expected)
            if a.debug:
                window = log.read_bytes()[pos:]
                needle = b'opcode: WRITE (16), nodeid: %d,'
                result.update(target_writes=window.count(needle % os.fstat(dst).st_ino),
                              unrelated_writes=window.count(needle % ino))
                assert result['target_writes'] >= 1
            assert flags(ioctl, dst) == flags(ioctl, hold(moved)) == expected
            assert flags(ioctl, hold(path)) != expected
            assert os.pread(other, len(data), 0) == view[:] == data
            assert unrelated[:] == payload
            unrelated.flush()
            result.update(renamed_during_flush=bool(b.hook), dirty_alias=True, directory_flags=dirflags)
    disk.stop()
    disk.start(readonly=True)
    with alias.open('rb') as f:
        assert flags(ioctl, f.fileno()) == expected
        try:
            flags(ioctl, f.fileno(), expected ^ NODUMP)
        except OSError as e:
            assert e.errno == errno.EROFS, e
            result['readonly_errno'] = e.errno
        else:
            raise AssertionError('SETFLAGS succeeded on read-only mount')
        assert flags(ioctl, f.fileno()) == expected and f.read() == data
    if a.edges:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            assert flags(ioctl, fd) == dirflags
        finally:
            os.close(fd)
        assert moved.samefile(alias) and moved.read_bytes() == data and path.read_bytes() == b'new'
    assert hot.read_bytes() == payload
    disk.stop()
    disk.offline()
    disk.success = True
    result.update(status='passed', remount_and_offline=True, samples_ns=samples,
                  median_ms=statistics.median(samples)/1e6)
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--bundle', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--pins', type=int, default=128)
    p.add_argument('--iterations', type=int, default=12)
    p.add_argument('--options', default='')
    p.add_argument('--edges', action='store_true')
    p.add_argument('--debug', action='store_true')
    p.add_argument('--rename-hook', type=Path)
    a = p.parse_args()
    if a.pins < 0 or a.iterations < 1 or (a.rename_hook and not a.edges):
        p.error('use nonnegative pins, positive iterations and --edges with --rename-hook')
    bundle = Hooked(a.bundle)
    bundle.hook = a.rename_hook
    with Image(bundle, Path('/dev'), a.output, size_mib=512,
               memory_mib=128, options=a.options) as disk:
        result = exercise(a, disk)
    write_json(a.output/'result.json', result)
    print(a.output.name, result['status'], result['median_ms'], result.get('inode_notices'),
          result.get('hot_reads'), result.get('target_writes'), result.get('unrelated_writes'))


if __name__ == '__main__':
    main()
