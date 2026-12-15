#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Check both subvolume creation ioctls with pinned files and cached misses."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import ctypes
import errno
import mmap
import os
from pathlib import Path
import statistics
import struct
from threading import Event
import time

from release_common import Bundle, Image, host_state, sha256, write_json


def create(client, parent, name, v2, source=None):
    args = ctypes.create_string_buffer(4096)
    if source is None:
        cmd = 0x50009418 if v2 else 0x5000940e
    else:
        cmd = 0x50009417 if v2 else 0x50009401
        struct.pack_into('=q', args, 0, source)
    offset = 56 if v2 else 8
    raw = name.encode()
    args[offset:offset+len(raw)] = raw
    start = time.monotonic_ns()
    ret = client.ioctl(parent, cmd, args)
    elapsed = time.monotonic_ns()-start
    if ret < 0:
        raise OSError(ctypes.get_errno(), name)
    return elapsed


def exercise(a, disk):
    client = ctypes.CDLL(str(disk.bundle.path/'lib/libbtrfs-control.so'), use_errno=True)
    client.ioctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_void_p]
    disk.start(extra=('-d',) if a.debug else ())
    root = disk.mount
    parent = root/'parent'
    parent.mkdir()
    hot, dirty = root/'hot', root/'dirty'
    payload = b'H'*65536
    hot.write_bytes(payload)
    dirty.write_bytes(b'A'*4096)
    alias = root/'alias'
    os.link(dirty, alias)
    trace = disk.output/'driver.log'
    result = dict(driver_sha256=sha256(disk.bundle.driver), options=a.options,
                  pins=a.pins, debug=a.debug, affinity=sorted(os.sched_getaffinity(0)), host=host_state())
    times, names, missing = [], [], []
    with ExitStack() as stack:
        def opened(path, flags):
            fd = os.open(path, flags)
            stack.callback(os.close, fd)
            return fd
        for i in range(a.pins):
            path = root/f'cold{i}'
            path.touch()
            opened(path, os.O_PATH)
        dst = opened(parent, os.O_RDONLY | os.O_DIRECTORY)
        parent = parent.rename(root/'renamed')
        held = opened(dirty, os.O_RDWR)
        view = stack.enter_context(mmap.mmap(held, 4096))
        view[:] = b'B'*4096
        ino = hot.stat().st_ino
        assert hot.read_bytes() == hot.read_bytes() == payload
        pos = trace.stat().st_size
        for i in range(a.iterations):
            name = f'sub{i}'
            times.append(create(client, dst, name, i % 2))
            names.append(name)
            assert (parent/name).is_dir() and hot.read_bytes() == payload
        if a.debug:
            log = trace.read_bytes()[pos:]
            result.update(inode_notices=log.count(b'NOTIFY: code=2 '),
                          entry_notices=log.count(b'NOTIFY: code=3 '),
                          hot_reads=log.count(f'opcode: READ (15), nodeid: {ino},'.encode()))
        assert view[:] == b'B'*4096
        view[:8] = b'C'*8
        view.flush()
        os.fsync(held)
        assert alias.read_bytes() == view[:]
        for v2 in (False, True):
            try:
                create(client, dst, names[0], v2)
            except OSError as e:
                assert e.errno == errno.EEXIST
            else:
                raise AssertionError('duplicate creation succeeded')
        source = opened(parent/names[0], os.O_RDONLY | os.O_DIRECTORY)
        (parent/names[0]/'file').write_bytes(b'source')
        for src in (None, source):
            for v2 in (False, True):
                name = ('snap' if src else 'empty') + ('新'+'x'*247 if v2 else 'old')
                assert not (parent/name).exists()
                create(client, dst, name, v2, src)
                names.append(name)
                if not (parent/name).is_dir():
                    missing.append(('snapshot' if src else 'empty') + ('-v2' if v2 else '-legacy'))
                elif src:
                    assert (parent/name/'file').read_bytes() == b'source'
        if a.concurrent:
            # Prime a miss on every reader, keep looking up the same name
            # while the ioctl runs, then verify after its reply on each thread.
            def reader(path, ready, done):
                absent = not path.exists()
                ready.set()
                while not done.wait(.0001):
                    path.exists()
                return absent and path.is_dir()

            with ThreadPoolExecutor(max_workers=4) as pool:
                for i in range(32):
                    name = ('snap' if i % 4 >= 2 else 'empty') + f'-race-{i}'
                    done = Event()
                    ready = [Event() for _ in range(4)]
                    futures = [pool.submit(reader, parent/name, e, done) for e in ready]
                    try:
                        assert all(e.wait(5) for e in ready)
                        create(client, dst, name, i % 2, source if i % 4 >= 2 else None)
                    finally:
                        done.set()
                    if not all(f.result() for f in futures):
                        missing.append(name)
                    names.append(name)
            result['concurrent_checks'] = 32*4
    disk.stop()
    disk.start(readonly=True)
    assert {p.name for p in parent.iterdir()} == set(names)
    for name in names:
        assert (parent/name).is_dir()
        if name.startswith('snap'):
            assert (parent/name/'file').read_bytes() == b'source'
    assert dirty.read_bytes() == alias.read_bytes() == b'C'*8+b'B'*4088
    assert hot.read_bytes() == payload
    disk.stop()
    disk.offline()
    disk.success = True
    result.update(status='passed' if not missing else 'stale_negative', missing=missing,
                  remount_and_offline=True, samples_ns=times, median_ms=statistics.median(times)/1e6)
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--bundle', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--pins', type=int, default=128)
    p.add_argument('--iterations', type=int, default=12)
    p.add_argument('--options', default='')
    p.add_argument('--concurrent', action='store_true')
    p.add_argument('--debug', action='store_true')
    a = p.parse_args()
    if a.pins < 0 or a.iterations < 1:
        p.error('use nonnegative pins and positive iterations')
    with Image(Bundle(a.bundle), Path('/dev'), a.output, size_mib=1024,
               memory_mib=128, options=a.options) as disk:
        result = exercise(a, disk)
    write_json(a.output/'result.json', result)
    print(a.output.name, result['status'], result['median_ms'], result.get('inode_notices'),
          result.get('entry_notices'), result.get('hot_reads'), result['missing'])
    if result['missing']:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
