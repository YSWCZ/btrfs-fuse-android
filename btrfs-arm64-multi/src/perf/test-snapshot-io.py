#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Mixed ordinary I/O and snapshot creation with pinned cold files."""
import argparse
from contextlib import ExitStack
import ctypes
import mmap
import os
from pathlib import Path
import statistics
import struct
import time

from release_common import Bundle, Image, host_state, memory, sha256, write_json


def snapshot(client, parent, src, name, legacy=False):
    data = ctypes.create_string_buffer(4096)
    if legacy:
        struct.pack_into('=q', data, 0, src)
    else:
        struct.pack_into('=qQQ', data, 0, src, 0, 2)  # readonly
    offset = 8 if legacy else 56
    data[offset:offset+len(name)] = name.encode()
    start = time.perf_counter_ns()
    ret = client.ioctl(parent, 0x50009401 if legacy else 0x50009417, data)
    elapsed = time.perf_counter_ns()-start
    if ret < 0:
        raise OSError(ctypes.get_errno(), 'snapshot '+name)
    return elapsed


def run(a, disk):
    m = disk.mount
    b = disk.bundle
    client = ctypes.CDLL(str(b.path/'lib/libbtrfs-control.so'), use_errno=True)
    client.ioctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_void_p]
    b.cli('subvolume', 'create', m/'src')
    b.cli('subvolume', 'create', m/'other')
    child = m/'src/child'
    child.write_bytes(b'A'*8192)
    other = m/'other/child'
    other.write_bytes(b'O'*8192)
    alias = m/'src/alias'
    os.link(child, alias)
    hot, out = m/'src/hot', m/'src/output'
    payload = b'H'*65536
    hot.write_bytes(payload)
    out.write_bytes(b'0'*4096)
    hot_id = hot.stat().st_ino
    result = {'pins': a.pins, 'iterations': a.iterations, 'snapshots': a.snapshots,
              'affinity': sorted(os.sched_getaffinity(0)), 'options': a.options,
              'driver_sha256': sha256(b.driver), 'host': host_state(), 'debug': a.debug}
    times = []
    expected = {}
    with ExitStack() as stack:
        def opened(path, flags):
            fd = os.open(path, flags)
            stack.callback(os.close, fd)
            return fd
        for i in range(a.pins):
            path = m/('src' if i%2 else 'other')/f'cold{i}'
            path.touch()
            opened(path, os.O_PATH)
        src = opened(m/'src', os.O_RDONLY | os.O_DIRECTORY)
        parent = opened(m, os.O_RDONLY | os.O_DIRECTORY)
        # The original host fd is closed. With trackfd=False only the mapping
        # holds the file open. The alias survives a rename and an unlink.
        with child.open('r+b', buffering=0) as f:
            view = stack.enter_context(mmap.mmap(f.fileno(), 0, trackfd=False))
        child.rename(m/'src/renamed')
        (m/'src/renamed').unlink()
        outside = opened(other, os.O_RDWR)
        shadow = stack.enter_context(mmap.mmap(outside, 0))
        shadow[0:64] = b'Y'*64
        b.cli('filesystem', 'sync', m)
        for _ in range(3):
            assert hot.read_bytes() == payload
        fd = opened(out, os.O_RDWR)
        result['before'] = memory(disk.proc.pid)
        samples = []
        for batch in range(a.iterations):
            block = bytes([batch%251])*4096
            start = time.perf_counter_ns()
            for _ in range(a.batch):
                assert os.pwrite(fd, block, 0) == 4096
                with hot.open('rb', buffering=0) as f:
                    assert f.read(65536) == payload
            samples.append(time.perf_counter_ns()-start)
            assert os.pread(fd, 4096, 0) == block
        result.update(batch=a.batch, mixed_ns=samples, pair_us=statistics.median(samples)/a.batch/1000)
        os.fsync(fd)
        # Baseline the protocol trace after setup (including subvolume creation).
        def log():
            return (disk.output/'driver.log').read_text()
        pos = len(log()) if a.debug else 0
        for j in range(a.snapshots+1):
            name = f'snap{j}'
            data = bytes([j%240+1])*8192
            view[:] = data
            elapsed = snapshot(client, parent, src, name, legacy=(j == 0))
            if j:
                times.append(elapsed)
            assert (m/name/'alias').read_bytes() == data
            assert hot.read_bytes() == payload
            expected[name] = data
        if a.debug:
            trace = log()
            reads = f'opcode: READ (15), nodeid: {hot_id},'
            result.update(notifications=trace[pos:].count('NOTIFY: code=2 '),
                          mixed_hot_reads=trace[:pos].count(reads), snapshot_hot_reads=trace[pos:].count(reads))
        result.update(snapshot_ns=times, snapshot_ms=statistics.median(times)/1e6,
                      after=memory(disk.proc.pid))
        view[:] = b'Z'*8192
        view.flush()
        shadow.flush()
    disk.stop()
    disk.start(readonly=True)
    assert alias.read_bytes() == b'Z'*8192 and other.read_bytes() == b'Y'*64+b'O'*8128
    assert hot.read_bytes() == payload and out.read_bytes() == block
    for name, data in expected.items():
        assert (m/name/'alias').read_bytes() == data
        assert (m/name/'hot').read_bytes() == payload
        assert (m/name/'output').read_bytes() == block
    disk.stop()
    disk.offline()
    result.update(status='passed', remount_and_offline=True)
    disk.success = True
    return result


def edges(disk):
    """Exercise buffer boundaries and out-of-order closes across snapshot calls."""
    m, b = disk.mount, disk.bundle
    client = ctypes.CDLL(str(b.path/'lib/libbtrfs-control.so'), use_errno=True)
    client.ioctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_void_p]
    root = m/'source'
    b.cli('subvolume', 'create', root)
    big = root/'big'
    data = os.urandom(2*1024*1024+37)
    big.write_bytes(data)
    tiny = root/'tiny'
    tiny.write_bytes(b'abc')
    def check_reads():
        with big.open('rb', buffering=0) as f, tiny.open('rb', buffering=0) as small:
            for size in (0, 1, 4095, 4096, 4097, 65536, 1048575, 1048576, 1048577, len(data)+1):
                for off in (0, 7, len(data)-13, len(data), len(data)+1):
                    assert os.pread(f.fileno(), size, off) == data[off:off+size]
                assert os.pread(small.fileno(), 1048576, 0) == b'abc'
    check_reads()
    links = []
    saved = {}
    with ExitStack() as stack:
        src = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        stack.callback(os.close, src)
        views = {}
        handles = []
        for i in range(5):
            path, link = root/f'f{i}', root/f'link{i}'
            links.append(link)
            handle = stack.enter_context(path.open('w+b', buffering=0))
            handles.append(handle)
            handle.write(b'x'*8192)
            os.link(path, link)
            with link.open('r+b', buffering=0) as second:
                views[i] = stack.enter_context(mmap.mmap(second.fileno(), 0, trackfd=False))
        for i in (4, 2, 0, 3, 1):
            handles[i].close()
        current = {}
        for j, closed in enumerate((2, 4, 0, 1, 3)):
            for i, view in views.items():
                current[i] = bytes([i*10+j])*8192
                view[:] = current[i]
            name = f's{j}'
            # Use the source itself as the destination parent. Nested snapshots
            # are independent roots and must not be recursively copied.
            snapshot(client, src, src, name, legacy=(j == 0))
            saved[name] = dict(current)
            views.pop(closed).close()
        for i, link in enumerate(links):
            assert link.read_bytes() == current[i]
            with (root/f'f{i}').open('r+b', buffering=0) as f:
                os.posix_fallocate(f.fileno(), 0, 16384)
                assert link.read_bytes() == current[i]+bytes(8192)
                os.ftruncate(f.fileno(), 4097)
                assert link.read_bytes() == current[i][:4097]
            with (root/f'f{i}').open('wb') as f:
                assert link.read_bytes() == b''
                f.write(b'end')
            assert link.read_bytes() == b'end'
    disk.stop()
    disk.start(readonly=True)
    check_reads()
    for name, files in saved.items():
        for i, content in files.items():
            assert (root/name/links[i].name).read_bytes() == content
            assert (root/name/f'f{i}').read_bytes() == content
            assert links[i].read_bytes() == b'end'
    disk.stop()
    disk.offline()
    disk.success = True
    return {'status': 'passed', 'driver_sha256': sha256(b.driver), 'remount_and_offline': True,
            'options': disk.options, 'snapshots': len(saved), 'boundary_reads': True}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--bundle', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--options', default='')
    p.add_argument('--pins', type=int, default=4096)
    p.add_argument('--iterations', type=int, default=9)
    p.add_argument('--batch', type=int, default=256)
    p.add_argument('--snapshots', type=int, default=8)
    p.add_argument('--edges', action='store_true', help='check mapping lifetimes and short reads instead of timing')
    p.add_argument('--debug', action='store_true')
    a = p.parse_args()
    if a.pins < 0 or min(a.iterations, a.batch, a.snapshots) < 1:
        p.error('nonnegative pins and positive iteration counts required')
    with Image(Bundle(a.bundle), Path('/dev'), a.output, options=a.options,
               size_mib=4096, memory_mib=128) as disk:
        disk.start(extra=('-d',) if a.debug else ())
        result = edges(disk) if a.edges else run(a, disk)
    write_json(a.output/'result.json', result)
    print({k:v for k,v in result.items() if k not in ('before','after','host','snapshot_ns','mixed_ns')})


if __name__ == '__main__':
    main()
