#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Delete by ID after remount with a cached parent and a cold root, or during rename."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import ctypes
import errno
import mmap
import os
from pathlib import Path
import runpy
import time

from release_common import Bundle, Image, sha256, write_json

helpers = runpy.run_path(str(Path(__file__).with_name('test-subvol-delete.py')))
volume, tree_id = helpers['volume'], helpers['tree_id']


class TestBundle(Bundle):
    hook = None

    def command(self, tool, *args, **kwargs):
        cmd = super().command(tool, *args, **kwargs)
        if tool == 'lklfuse' and self.hook:
            cmd[1:1] = ['--preload', str(self.hook)]
        return cmd


def exercise(disk, hook):
    b = disk.bundle
    client = ctypes.CDLL(str(b.path/'lib/libbtrfs-control.so'), use_errno=True)
    client.ioctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_void_p]
    root = disk.mount
    parent, other = root/'a', root/'b'
    target, moved = parent/'victim', other/'moved'
    hot = root/'hot'
    disk.start()
    parent.mkdir()
    other.mkdir()
    hot.write_bytes(b'H'*4096)
    def hold(path, flags=os.O_RDONLY):
        fd = os.open(path, flags)
        stack.callback(os.close, fd)
        return fd

    with ExitStack() as stack:
        volume(client, hold(parent), 'victim', 'create')
        (target/'file').write_bytes(b'A'*4096)
        tree = tree_id(client, hold(target))
    disk.stop()
    b.hook = hook
    gate = disk.output/'gate'
    if hook:
        os.environ['TEST_GATE'] = str(gate)
    disk.start(extra=('-d',))
    log = disk.output/'driver.log'
    with ExitStack() as stack:
        top = hold(root)
        before = parent.stat().st_size
        assert before > 0 and other.stat().st_size == 0
        assert hot.read_bytes() == hot.read_bytes() == b'H'*4096
        hot_id = hot.stat().st_ino
        if hook:
            old = hold(target/'file', os.O_RDWR)
            view = stack.enter_context(mmap.mmap(old, 0))
            view[:] = b'B'*4096
            pos = log.stat().st_size
            with ThreadPoolExecutor(max_workers=1) as pool:
                gate.touch()
                job = pool.submit(volume, client, top, '', 'id', tree)
                try:
                    deadline = time.monotonic()+3
                    while b'pre-flush window opened' not in log.read_bytes()[pos:]:
                        assert time.monotonic() < deadline
                        time.sleep(.001)
                    target.rename(moved)
                    target.mkdir()
                    (target/'file').write_bytes(b'kept')
                    assert moved.stat().st_ino and other.stat().st_size > 0
                    assert (moved/'file').stat().st_ino == os.fstat(old).st_ino
                finally:
                    gate.unlink()
                job.result()
            assert not moved.exists() and not (moved/'file').exists()
            after = other.stat().st_size
            assert after == 0 and (target/'file').read_bytes() == b'kept'
            assert os.pread(old, 4096, 0) == b'B'*4096
        else:
            # No lookup or READDIRPLUS of victim on this mount.
            pos = log.stat().st_size
            volume(client, top, '', 'id', tree)
            after = parent.stat().st_size
            assert after == 0 and not target.exists()
        assert hot.read_bytes() == b'H'*4096
        trace = log.read_bytes()[pos:]
        notices = trace.count(b'NOTIFY: code=2 ')
        entries = trace.count(b'NOTIFY: code=3 ')
        assert entries == int(bool(hook))
        if hook:
            assert f'opcode: WRITE (16), nodeid: {os.fstat(old).st_ino},'.encode() in trace
            assert b'test expire ENOSYS' in trace
        reads = trace.count(f'opcode: READ (15), nodeid: {hot_id},'.encode())
        try:
            volume(client, top, '', 'id', tree)
        except OSError as e:
            assert e.errno == errno.ENOENT, e
        else:
            raise AssertionError('deleted ID reused')
    disk.stop()
    b.hook = None
    disk.start(readonly=True)
    assert not os.listdir(other) and hot.read_bytes() == b'H'*4096
    if hook:
        assert (target/'file').read_bytes() == b'kept'
    else:
        assert not os.listdir(parent)
    disk.stop()
    disk.offline()
    disk.success = True
    return dict(status='passed', driver_sha256=sha256(b.driver), options=disk.options,
                moved_during_flush=bool(hook), parent_size_before=before, parent_size_after=after,
                inode_notices=notices, entry_notices=entries, hot_reads=reads, remount_and_offline=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bundle', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--options', default='cache_reads=1,attr_timeout=60,entry_timeout=60')
    parser.add_argument('--rename-hook', type=Path, help='test-only notification gate shared library')
    a = parser.parse_args()
    with Image(TestBundle(a.bundle), Path('/dev'), a.output, memory_mib=128, options=a.options) as disk:
        result = exercise(disk, a.rename_hook.resolve(strict=True) if a.rename_hook else None)
    write_json(a.output/'result.json', result)
    print(result)


if __name__ == '__main__':
    main()
