#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Measure deletion by name or ID and verify subvolume lookup and identity after deletion."""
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


def invoke(client, parent, cmd, args):
    start = time.monotonic_ns()
    ret = client.ioctl(parent, cmd, args)
    elapsed = time.monotonic_ns() - start
    if ret < 0:
        raise OSError(ctypes.get_errno(), hex(cmd))
    return elapsed


def volume(client, parent, name, action, source=None):
    args = ctypes.create_string_buffer(4096)
    if action == 'id':
        struct.pack_into('=Q32xQ', args, 16, 16, source)
    else:
        offset = 8 if action == 'legacy' else 56
        raw = name.encode()
        args[offset:offset+len(raw)] = raw
        if action == 'snapshot':
            struct.pack_into('=qQQ', args, 0, source, 0, 2)
    cmds = dict(create=0x50009418, snapshot=0x50009417, legacy=0x5000940f,
                v2=0x5000943f, id=0x5000943f)
    return invoke(client, parent, cmds[action], args)


def tree_id(client, fd):
    info = ctypes.create_string_buffer(504)
    invoke(client, fd, 0x81f8943c, info)
    return struct.unpack_from('=Q', info)[0]


def reader(target, ready, done):
    before = (target/'alias').is_file()
    ready.set()
    while not done.wait(.0001):
        target.exists()
    return before and not target.exists() and not (target/'alias').exists()


def exercise(a, disk):
    b = disk.bundle
    c = ctypes.CDLL(str(b.path/'lib/libbtrfs-control.so'), use_errno=True)
    c.ioctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_void_p]
    disk.start(extra=('-d',) if a.debug else ())
    root = disk.mount
    trace = disk.output/'driver.log'
    result = dict(driver_sha256=sha256(b.driver), options=a.options, pins=a.pins,
                  debug=a.debug, by_id=a.by_id, affinity=sorted(os.sched_getaffinity(0)), host=host_state())
    hot = root/'hot'
    payload = b'H'*65536
    hot.write_bytes(payload)
    samples, stale, replacements = [], [], []
    with ExitStack() as stack:
        def hold(path, flags=os.O_RDONLY):
            fd = os.open(path, flags)
            stack.callback(os.close, fd)
            return fd
        top = hold(root)
        volume(c, top, 'container', 'create')
        parent = root/'container/parent'
        parent.mkdir()
        dst = hold(parent)
        parent = parent.rename(root/'container/renamed')
        for i in range(a.pins):
            path = root/f'cold{i}'
            path.touch()
            hold(path, os.O_PATH)
        trees = []
        for i in range(a.iterations):
            name = f'vol{i}'
            volume(c, dst, name, 'create')
            hold(parent/name, os.O_PATH)
            if a.by_id:
                fd = os.open(parent/name, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    trees.append(tree_id(c, fd))
                finally:
                    os.close(fd)
        ino = hot.stat().st_ino
        assert hot.read_bytes() == hot.read_bytes() == payload
        pos = trace.stat().st_size
        for i in range(a.iterations):
            name = f'vol{i}'
            if a.by_id:
                samples.append(volume(c, top, name, 'id', trees[i]))
            else:
                samples.append(volume(c, dst, name, 'v2' if i % 2 else 'legacy'))
            if (parent/name).exists():
                stale.append(name)
            assert hot.read_bytes() == payload
        if a.debug:
            log = trace.read_bytes()[pos:]
            result.update(inode_notices=log.count(b'NOTIFY: code=2 '),
                          entry_notices=log.count(b'NOTIFY: code=3 '),
                          hot_reads=log.count(f'opcode: READ (15), nodeid: {ino},'.encode()))
        assert not os.listdir(parent)
        if a.edges:
            volume(c, top, 'source', 'create')
            src = hold(root/'source')
            source = root/'source/file'
            source.write_bytes(b'S'*4096)
            os.link(source, root/'source/alias')
            unrelated = stack.enter_context(mmap.mmap(hold(hot, os.O_RDWR), 0))
            pool = stack.enter_context(ThreadPoolExecutor(max_workers=4))
            for i in range(24):
                action = ('legacy', 'v2', 'id')[i % 3]
                name = f'{i:02d}新'+'x'*250
                target = parent/name
                volume(c, dst, 'initial', 'snapshot' if i % 2 else 'create', src)
                old_dir = hold(parent/'initial')
                tree = tree_id(c, old_dir)
                (parent/'initial').rename(target)
                path = target/'file'
                if not i % 2:
                    path.write_bytes(b'A'*4096)
                    os.link(path, target/'alias')
                old = hold(target/'alias', os.O_RDONLY if i % 2 else os.O_RDWR)
                old_id = os.fstat(old).st_ino
                assert old_id == path.stat().st_ino != source.stat().st_ino
                view = stack.enter_context(mmap.mmap(old, 0, access=mmap.ACCESS_READ if i % 2 else mmap.ACCESS_WRITE))
                if not i % 2:
                    view[:] = b'D'*4096
                assert view[:] == (b'S' if i % 2 else b'D')*4096
                unrelated[i] = i
                done = Event()
                ready = [Event() for _ in range(4)]
                futures = [pool.submit(reader, target, e, done) for e in ready]
                try:
                    assert all(e.wait(5) for e in ready)
                    volume(c, top if action == 'id' else dst, name, action, tree)
                finally:
                    done.set()
                assert all(f.result() for f in futures), (action, i)
                assert not path.exists() and name not in os.listdir(parent)
                try:
                    volume(c, dst, name, 'v2')
                except OSError as e:
                    assert e.errno == errno.ENOENT, e
                else:
                    raise AssertionError('second deletion succeeded')
                volume(c, dst, name, 'create')
                assert target.stat().st_ino != os.fstat(old_dir).st_ino and not path.exists()
                path.write_bytes(b'new')
                assert path.stat().st_ino != old_id and path.read_bytes() == b'new'
                assert os.fstat(old).st_ino == old_id
                assert os.pread(old, 4096, 0) == (b'S' if i % 2 else b'D')*4096
                assert source.read_bytes() == b'S'*4096 and unrelated[:i+1] == bytes(range(i+1))
                replacements.append(name)
            unrelated.flush()
            payload = bytes(range(24)) + payload[24:]
            result.update(concurrent_checks=len(replacements)*4, recreated=len(replacements))
    disk.stop()
    disk.start(readonly=True)
    assert set(os.listdir(parent)) == set(replacements)
    for name in replacements:
        assert (parent/name/'file').read_bytes() == b'new' and not (parent/name/'alias').exists()
    if a.edges:
        assert (root/'source/alias').read_bytes() == b'S'*4096
    assert hot.read_bytes() == payload
    disk.stop()
    disk.offline()
    disk.success = True
    result.update(status='stale_positive' if stale else 'passed', stale=stale,
                  remount_and_offline=True, samples_ns=samples, median_ms=statistics.median(samples)/1e6)
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--bundle', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--pins', type=int, default=128)
    p.add_argument('--iterations', type=int, default=12)
    p.add_argument('--options', default='')
    p.add_argument('--by-id', action='store_true')
    p.add_argument('--edges', action='store_true')
    p.add_argument('--debug', action='store_true')
    a = p.parse_args()
    if a.pins < 0 or a.iterations < 1:
        p.error('use nonnegative pins and positive iterations')
    with Image(Bundle(a.bundle), Path('/dev'), a.output, size_mib=1024,
               memory_mib=128, options=a.options) as disk:
        result = exercise(a, disk)
    write_json(a.output/'result.json', result)
    print(a.output.name, result['status'], result['median_ms'], result.get('inode_notices'),
          result.get('entry_notices'), result.get('hot_reads'), len(result['stale']))
    if result['stale']:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
