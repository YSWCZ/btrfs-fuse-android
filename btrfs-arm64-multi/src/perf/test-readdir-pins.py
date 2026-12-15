#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Check READDIRPLUS reference accounting and buffered entry replacement."""
import argparse
import ctypes
import importlib.util
import os
from pathlib import Path
import stat
import struct

from release_common import Bundle, Image, sha256, write_json

spec = importlib.util.spec_from_file_location('observe_inodes', Path(__file__).with_name('observe-inodes.py'))
observer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(observer)


def getdents(fd):
    libc = ctypes.CDLL(None, use_errno=True)
    buf = ctypes.create_string_buffer(4096)
    n = libc.getdents64(fd, buf, len(buf))
    if n < 0:
        raise OSError(ctypes.get_errno(), 'getdents64')
    entries = []
    i = 0
    while i < n:
        ino, off, length, dtype = struct.unpack_from('=QqHB', buf, i)
        assert 20 <= length <= n-i
        name = buf[i+19:i+length].split(b'\0')[0].decode()
        entries.append((name, ino, off, dtype))
        i += length
    return entries


def exercise(img, a):
    parent = img.mount/'parent'
    child = parent/'child'
    names = [f'f{i:04d}-' + 'x'*(249 if i % 3 else 48) for i in range(1024)]
    img.start()
    parent.mkdir()
    child.mkdir()
    for i, name in enumerate(names):
        (child/name).write_bytes(i.to_bytes(4, 'little'))
    img.stop()
    img.start()
    obs = observer.InodeObserver(img.bundle.driver, img.proc.pid)
    try:
        child.stat()
        before = obs.snapshot()
        with os.scandir(child) as stream:
            seen = {e.name: e.stat().st_ino for e in stream}
        after = obs.snapshot()
        assert before['consistent'] and after['consistent']
        assert set(seen) == set(names) and len(set(seen.values())) == len(names)
        allocated = after['last_node_id'] - before['last_node_id']
        assert allocated >= len(names)
        if not a.baseline:
            assert allocated == len(names), (before, after)
        # Read another directory with one kernel page per call. A stale
        # getdents batch must not override the identity of a replaced name.
        paged = img.mount/'paged'
        paged.mkdir()
        for name in names[:180]:
            (paged/name).write_bytes(b'old')
        os.link(child/names[0], paged/'alias')
        os.symlink('alias', paged/'sym')
        fd = os.open(paged, os.O_RDONLY | os.O_DIRECTORY)
        try:
            first = getdents(fd)
            assert first[0][0] == '.' and first[1][0] == '..'
            assert first[0][3] == first[1][3] == 4
            assert first[0][1] == os.fstat(fd).st_ino
            target = names[60]
            assert target not in {e[0] for e in first}
            with (paged/target).open('rb') as held:
                # Exchange preserves both names and the old open descriptor.
                libc = ctypes.CDLL(None, use_errno=True)
                assert libc.renameat2(fd, target.encode(), fd, b'alias', 2) == 0
                assert held.read() == b'old'
                assert os.fstat(held.fileno()).st_ino == (paged/'alias').stat().st_ino
                assert os.path.samefile(paged/target, child/names[0])
                remaining = []
                while page := getdents(fd):
                    remaining.extend(page)
                    for name, ino, _, _ in page:
                        current = os.stat(name, dir_fd=fd, follow_symlinks=False)
                        if ino != 2**64-1:
                            assert ino == current.st_ino, name
                assert target in {e[0] for e in remaining}
                assert stat.S_ISLNK((paged/'sym').lstat().st_mode)
                assert (paged/target).read_bytes() == bytes(4)
                assert (paged/'sym').read_bytes() == b'old'
            paged.rename(parent/'moved')
            paged.mkdir()
            newfile = os.open('created', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=fd)
            try:
                assert os.write(newfile, b'moved') == 5
                os.fsync(newfile)
            finally:
                os.close(newfile)
            os.fsync(fd)
            assert not os.listdir(paged)
            os.lseek(fd, 0, os.SEEK_SET)
            assert set(os.listdir(fd)) == set(names[:180]) | {'alias', 'sym', 'created'}
        finally:
            os.close(fd)
    finally:
        obs.close()
    img.stop()
    img.start(readonly=True)
    assert (parent/'moved/created').read_bytes() == b'moved'
    assert (parent/'moved/sym').read_bytes() == b'old'
    assert os.path.samefile(parent/'moved'/target, child/names[0])
    assert not os.listdir(paged)
    img.stop()
    img.offline()
    img.success = True
    return dict(status='passed', before=before, after=after, entries=len(names),
                allocated=allocated, extra_ids=allocated-len(names), options=a.options,
                driver_sha256=sha256(img.bundle.driver), baseline=a.baseline)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--bundle', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--baseline', action='store_true')
    p.add_argument('--options', default='')
    a = p.parse_args()
    with Image(Bundle(a.bundle), '/dev', a.output, size_mib=1024, options=a.options) as img:
        result = exercise(img, a)
    write_json(a.output/'result.json', result)
    print(result)


if __name__ == '__main__':
    main()
