#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""Verify that deliberately damaged data is rejected on a disposable image."""
import argparse
import errno
import json
import mmap
import os
from pathlib import Path
import subprocess
import tempfile
import time


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument('--bundle', type=Path, required=True)
parser.add_argument('--driver', type=Path, required=True)
parser.add_argument('--work-dir', type=Path, default=Path('/dev'))
parser.add_argument('--log-file', type=Path)
args = parser.parse_args()
bundle, driver = args.bundle.resolve(), args.driver.resolve()


def command(executable, *argv):
    return [str(bundle/'lib/ld-linux-aarch64.so.1'), '--inhibit-cache',
            '--library-path', str(bundle/'lib'), str(executable), *map(str, argv)]


with tempfile.TemporaryDirectory(prefix='btrfs-integrity-', dir=args.work_dir) as td:
    work = Path(td)
    image, mount = work/'disk.img', work/'mount'
    mount.mkdir()
    with image.open('xb') as f:
        f.truncate(512 * 2**20)
    subprocess.run(command(bundle/'libexec/mkfs.btrfs', '--nodiscard', '-q',
                           '-d', 'single', image), check=True,
                   stdout=subprocess.DEVNULL)
    proc = None
    log = (work/'driver.log').open('w+')

    def start(read_only=False):
        global proc
        options = 'type=btrfs,mb=128' + (',ro' if read_only else '')
        proc = subprocess.Popen(command(driver, image, mount, '-s', '-f', '-o', options),
                                stdout=log, stderr=log)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                log.seek(0)
                raise RuntimeError(log.read())
            if os.path.ismount(mount):
                mount.stat()
                return
            time.sleep(.02)
        raise TimeoutError('mount startup timed out')

    def stop():
        global proc
        if proc is None:
            return
        if os.path.ismount(mount):
            subprocess.run(['umount', str(mount)], check=True, timeout=30)
        elif proc.poll() is None:
            proc.terminate()
        assert proc.wait(timeout=30) == 0
        proc = None

    try:
        payload = os.urandom(2**20)
        start()
        with (mount/'payload').open('xb', buffering=0) as f:
            assert f.write(payload) == len(payload)
            os.fsync(f.fileno())
        stop()
        # Establish a clean remount before changing the unmounted image.
        start(read_only=True)
        assert (mount/'payload').read_bytes() == payload
        stop()
        clean = subprocess.run(command(bundle/'libexec/btrfs', 'check', '--readonly',
                                       '--check-data-csum', image),
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        assert clean.returncode == 0, clean.stdout
        with image.open('r+b', buffering=0) as f, mmap.mmap(f.fileno(), 0) as data:
            # Find the exact contiguous payload, not filesystem metadata.
            offset = data.find(payload)
            assert offset >= 0 and data.find(payload, offset + 1) == -1
            position = offset + 4096 + 19
            data[position] ^= 1
            data.flush()
            os.fsync(f.fileno())
        start(read_only=True)
        try:
            (mount/'payload').read_bytes()
        except OSError as error:
            assert error.errno == errno.EIO, error
        else:
            raise AssertionError('corrupted data was returned without EIO')
        stop()
        damaged = subprocess.run(command(bundle/'libexec/btrfs', 'check', '--readonly',
                                         '--check-data-csum', image),
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        assert damaged.returncode != 0, damaged.stdout
        assert 'csum' in damaged.stdout.lower(), damaged.stdout
        log.flush()
        assert 'csum failed' in (work/'driver.log').read_text()
        print(json.dumps({'clean_remount_ok': True, 'clean_offline_check_ok': True,
                          'corrupt_read_eio': True, 'driver_checksum_error': True,
                          'corrupt_offline_check_rejected': True,
                          'corrupt_offline_check_output': damaged.stdout}), flush=True)
    finally:
        try:
            stop()
        finally:
            if args.log_file:
                log.flush()
                args.log_file.write_text((work/'driver.log').read_text())
            log.close()
