#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Exercise startup fd-reserve fallback using a separate wrapped test driver."""
import argparse
import errno
import hashlib
import json
import mmap
import os
from pathlib import Path
import re
import subprocess
import time

from release_common import Bundle, Image, mounted_at, sha256, sync_dir, write_json


def fault_start(disk, driver, mode):
    env = os.environ.copy()
    env.pop('LD_PRELOAD', None)
    env.pop('LD_LIBRARY_PATH', None)
    env['LKLFUSE_TEST_FD_RESERVE_FAULT'] = mode
    argv = disk.bundle.command('lklfuse')[:-1] + [str(driver), str(disk.image),
        str(disk.mount), '-s', '-f', '-o', 'type=btrfs,mb=64,cache_reads=1']
    disk.proc = subprocess.Popen(argv, env=env, stdout=disk.log, stderr=disk.log)
    if mode in ('fatal', 'sysinfo'):
        ret = disk.proc.wait(timeout=30)
        disk.proc = None
        assert ret != 0
        assert not mounted_at(disk.mount)
        return ret
    deadline = time.monotonic()+30
    while time.monotonic() < deadline:
        if disk.proc.poll() is not None:
            raise AssertionError((disk.output/'driver.log').read_text())
        if mounted_at(disk.mount):
            # The mount exists before guest boot completes. This request also
            # waits for inode_start and the FUSE dispatch loop to become ready.
            disk.mount.stat()
            return 0
        time.sleep(.02)
    raise TimeoutError('wrapped driver did not start')


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--bundle', type=Path, required=True)
    p.add_argument('--driver', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    a = p.parse_args()
    bundle, driver = Bundle(a.bundle), a.driver.resolve()
    if not driver.is_file():
        p.error('wrapped test driver does not exist')
    a.output.mkdir(parents=True, exist_ok=True)
    results = []
    expected = {'none': [32767], 'once': [32767, 16383],
                'twice': [32767, 16383, 8191],
                'all': [32767, 16383, 8191, 4095, 2047, 1023],
                'fatal': [32767], 'sysinfo': []}
    for mode, minimums in expected.items():
        output = a.output/mode
        with Image(bundle, Path('/dev'), output, memory_mib=64) as disk:
            exit_code = fault_start(disk, driver, mode)
            if mode not in ('fatal', 'sysinfo'):
                root = disk.mount
                folder = root/'files'
                folder.mkdir()
                pins = []
                try:
                    # More than the minimum fallback reserve proves growth is
                    # still possible; hold lookup refs so FORGET cannot hide it.
                    for i in range(1200):
                        path = folder/f'f{i:04d}'
                        path.write_bytes(hashlib.shake_256(str(i).encode()).digest(4096))
                        pins.append(os.open(path, os.O_PATH | os.O_NOFOLLOW))
                    for i in range(1200):
                        assert (folder/f'f{i:04d}').read_bytes() == hashlib.shake_256(str(i).encode()).digest(4096)
                    path = folder/'f0000'
                    alias = folder/'alias'
                    os.link(path, alias)
                    with alias.open('r+b', buffering=0) as held:
                        with mmap.mmap(held.fileno(), 0) as view:
                            view[:]
                            with path.open('r+b', buffering=0) as writer:
                                os.pwrite(writer.fileno(), b'B'*64, 0)
                                os.fsync(writer.fileno())
                            view[2048:2112] = b'C'*64
                            view.flush()
                            os.fsync(held.fileno())
                            assert view[:64] == b'B'*64
                            assert os.pread(held.fileno(), 64, 2048) == b'C'*64
                    sync_dir(folder)
                finally:
                    for pin in pins:
                        os.close(pin)
                disk.stop()
            log = (output/'driver.log').read_text()
            attempts = [(int(n), int(ret)) for n, ret in re.findall(
                r'FD_FAULT reserve minimum=(\d+) result=(-?\d+)', log)]
            assert [n for n, _ in attempts] == minimums, attempts
            assert f'FD_FAULT exit attempts={len(minimums)} live_duplicate=-1' in log
            if mode in ('none', 'once', 'twice'):
                assert attempts[-1][1] == minimums[-1], attempts
                assert f'FD_FAULT close duplicate={minimums[-1]} result=0' in log
                assert f'guest fd table reserved for {minimums[-1]+1} descriptors' in log
            elif mode == 'all':
                assert all(ret == -errno.ENOMEM for _, ret in attempts)
                assert 'using on-demand growth' in log
            elif mode == 'fatal':
                assert attempts[-1][1] == -errno.EIO
                assert 'cannot prepare guest inode handles' in log
            elif mode == 'sysinfo':
                assert 'FD_FAULT sysinfo injected=5' in log
                assert 'cannot prepare guest inode handles' in log
            # Use the frozen production driver for recovery and independent
            # verification. Faulted startup must leave the image mountable.
            disk.start(readonly=True)
            if mode in ('fatal', 'sysinfo'):
                assert list(disk.mount.iterdir()) == []
            else:
                assert len(list((disk.mount/'files').iterdir())) == 1201
                assert (disk.mount/'files/f0000').read_bytes()[:64] == b'B'*64
                assert (disk.mount/'files/alias').read_bytes()[2048:2112] == b'C'*64
                for i in range(1, 1200):
                    assert (disk.mount/f'files/f{i:04d}').read_bytes() == hashlib.shake_256(str(i).encode()).digest(4096)
            disk.stop()
            disk.offline()
            disk.success = True
        row = {'mode': mode, 'status': 'passed', 'startup_exit_code': exit_code,
               'attempts': attempts, 'duplicate_closed': True,
               'readonly_recovery_and_offline_checksums': True}
        results.append(row)
        write_json(a.output/'status.json', results)
        print(json.dumps(row), flush=True)
    write_json(a.output/'result.json', {'status': 'passed', 'test_driver_sha256': sha256(driver),
        'production_driver_sha256': sha256(bundle.driver), 'production_binary_modified': False,
        'modes': results, 'test_only_syscall_wrapper': True})


if __name__ == '__main__':
    main()
