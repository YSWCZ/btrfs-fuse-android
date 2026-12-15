#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Check hard-link identity, current attributes, errors and guest reply calls."""
import argparse
import errno
import importlib
import os
from pathlib import Path
import re
import stat

from release_common import Image, sha256, write_json
Probe = importlib.import_module('test-dir-sync').Probe


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--bundle', type=Path, required=True)
    p.add_argument('--probe', type=Path)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--options', default='')
    p.add_argument('--expect-call', choices=('fstat', 'fstatat'), default='fstat')
    a = p.parse_args()
    b = Probe(a.bundle)
    production = sha256(b.driver)
    if a.probe:
        b.driver = a.probe.resolve()
        os.environ['LINK_TEST_TRACE'] = '1'
        assert sha256(b.driver) != production
    else:
        os.environ.pop('LINK_TEST_TRACE', None)
    steps, errors = [], []
    with Image(b, Path('/dev'), a.output, memory_mib=128, options=a.options) as disk:
        disk.start(extra=('-d',))
        root, log = disk.mount, disk.output/'driver.log'
        folder = root/'before'
        folder.mkdir()
        folder.rename(root/'after')
        folder = root/'after'
        source = root/'source'
        payload = b'link-reply'*1024
        source.write_bytes(payload)
        target = folder/'target'
        target.symlink_to('../source')
        for path, prefix in ((source, 'file'), (target, 'symlink')):
            identity = path.lstat().st_ino
            for i in range(24):
                name = folder/f'{prefix}-{i}'
                pos = log.stat().st_size
                os.link(path, name, follow_symlinks=False)
                trace = log.read_bytes()[pos:].decode()
                calls = re.findall(r'LINK_TEST (\w+) (-?\d+)', trace)
                if a.probe:
                    start = calls.index(('linkat', '0'))
                    reply = calls[start+1:]
                    assert reply == [(a.expect_call, '0')], calls
                    steps.append(calls)
                current = name.lstat()
                assert current.st_ino == identity and current.st_nlink == i+2
                assert stat.S_IFMT(current.st_mode) == stat.S_IFMT(path.lstat().st_mode)
                if prefix == 'file':
                    assert name.read_bytes() == payload
                else:
                    assert os.readlink(name) == '../source'
        for src, dst, expected in ((source, folder/'file-0', errno.EEXIST),
                                   (folder, root/'directory-link', errno.EPERM)):
            try:
                os.link(src, dst, follow_symlinks=False)
            except OSError as exc:
                assert exc.errno == expected, exc
                errors.append(exc.errno)
            else:
                raise AssertionError('invalid link succeeded')
        b.cli('subvolume', 'create', root/'subvol')
        try:
            os.link(source, root/'subvol/cross-root')
        except OSError as exc:
            assert exc.errno == errno.EXDEV, exc
            errors.append(exc.errno)
        else:
            raise AssertionError('cross-root link succeeded')
        source.rename(root/'renamed')
        os.link(root/'renamed', folder/'after-rename')
        def verify():
            inode = (root/'renamed').stat().st_ino
            for i in range(24):
                path = folder/f'file-{i}'
                assert path.stat().st_ino == inode and path.stat().st_nlink == 26
                assert path.read_bytes() == payload
                assert os.readlink(folder/f'symlink-{i}') == '../source'
            assert (folder/'after-rename').stat().st_ino == inode
            assert target.lstat().st_nlink == 25
        verify()
        disk.stop()
        disk.start(readonly=True)
        verify()
        try:
            os.link(root/'renamed', folder/'readonly')
        except OSError as exc:
            assert exc.errno == errno.EROFS, exc
            errors.append(exc.errno)
        else:
            raise AssertionError('read-only link succeeded')
        disk.stop()
        disk.offline()
        disk.success = True
    write_json(a.output/'result.json', dict(status='passed', driver_sha256=sha256(b.driver),
               production_sha256=production, options=a.options, guest_calls=steps,
               errors=errors, remount_and_offline=True))
    print(a.output.name, 'passed', len(steps), 'traced LINK replies')


if __name__ == '__main__':
    main()
