#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Helpers for acceptance tests of an extracted userspace FUSE/LKL bundle."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

MIB = 1024 * 1024


def mounted_at(path):
    # ismount() returns False for a disconnected FUSE endpoint (ENOTCONN).
    # mountinfo still records it, and it must be unmounted before reuse.
    encoded = str(path).replace('\\', '\\134').replace(' ', '\\040')
    encoded = encoded.replace('\t', '\\011').replace('\n', '\\012')
    return any(line.split()[4] == encoded
               for line in Path('/proc/self/mountinfo').read_text().splitlines())


def sha256(path):
    h = hashlib.sha256()
    with Path(path).open('rb', buffering=0) as f:
        while block := f.read(MIB):
            h.update(block)
    return h.hexdigest()


def write_json(path, value):
    path = Path(path)
    temp = path.with_suffix(path.suffix + '.tmp')
    temp.write_text(json.dumps(value, indent=2) + '\n')
    temp.replace(path)


def memory(pid):
    lines = Path(f'/proc/{pid}/status').read_text().splitlines()
    return {line.split(':')[0] + '_KiB': int(line.split()[1]) for line in lines
            if line.startswith(('VmRSS:', 'VmHWM:', 'VmSwap:'))}


def host_state():
    result = {'loadavg': Path('/proc/loadavg').read_text().strip(),
              'memory_pressure': Path('/proc/pressure/memory').read_text().strip()}
    for name in ('capacity', 'status', 'temp'):
        p = Path('/sys/class/power_supply/battery') / name
        if p.exists():
            result['battery_' + name] = p.read_text().strip()
    return result


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Bundle:
    def __init__(self, path):
        self.path = Path(path).resolve()
        self.driver = self.path / 'libexec/lklfuse'

    def command(self, tool, *args, control=False):
        argv = [str(self.path/'lib/ld-linux-aarch64.so.1')]
        if control:
            argv += ['--preload', str(self.path/'lib/libbtrfs-control.so')]
        return argv + ['--inhibit-cache', '--library-path', str(self.path/'lib'),
                       str(self.path/'libexec'/tool), *map(str, args)]

    def run(self, tool, *args, control=False, timeout=120, check=True, **kwargs):
        # The wrappers also remove Android's unrelated preload/library path.
        env = os.environ.copy()
        env.pop('LD_PRELOAD', None)
        env.pop('LD_LIBRARY_PATH', None)
        return subprocess.run(self.command(tool, *args, control=control), env=env,
                              timeout=timeout, check=check, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              **kwargs)

    def cli(self, *args, **kwargs):
        return self.run('btrfs', *args, control=True, **kwargs).stdout


class Image:
    """Own only a newly created image; preserve it if a test or cleanup fails."""
    def __init__(self, bundle, image_dir, output, *, size_mib=256,
                 options='', reserve_mib=0, preallocate=False, memory_mib=256):
        self.bundle = bundle
        self.output = Path(output).resolve()
        self.output.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix='.userspace-release-', dir=image_dir))
        self.image = self.root/'disk.img'
        self.work = Path(tempfile.mkdtemp(prefix='userspace-release-mount-', dir='/dev'))
        self.mount = self.work/'mount'
        self.mount.mkdir()
        self.options = options
        self.memory_mib = memory_mib
        self.reserve_mib = reserve_mib
        self.proc = None
        self.log = (self.output/'driver.log').open('w+')
        self.success = False
        self.backend = self.image
        try:
            if shutil.disk_usage(self.root).free < (reserve_mib + size_mib)*MIB:
                raise RuntimeError('insufficient image space plus host reserve')
            with self.image.open('xb') as f:
                f.truncate(size_mib*MIB)
                if preallocate:
                    os.posix_fallocate(f.fileno(), 0, size_mib*MIB)
                    os.fsync(f.fileno())
            self.bundle.run('mkfs.btrfs', '--nodiscard', '-q', self.image)
            write_json(self.output/'image.json', {
                'image': str(self.image), 'mount': str(self.mount),
                'size_MiB': size_mib, 'preallocated': preallocate,
                'host_reserve_MiB': reserve_mib, 'options': options,
                'memory_MiB': memory_mib,
                'driver_sha256': sha256(bundle.driver),
                'bundle': str(bundle.path)})
        except BaseException:
            self.log.close()
            shutil.rmtree(self.root)
            shutil.rmtree(self.work)
            raise

    def start(self, *, readonly=False, extra=()):
        if self.proc is not None:
            raise RuntimeError('driver already started')
        opts = f'type=btrfs,mb={self.memory_mib}'
        if self.options:
            opts += ',' + self.options
        if readonly:
            opts += ',ro'
        env = os.environ.copy()
        env.pop('LD_PRELOAD', None)
        env.pop('LD_LIBRARY_PATH', None)
        self.proc = subprocess.Popen(self.bundle.command(
            'lklfuse', self.backend, self.mount, *extra, '-s', '-f', '-o', opts),
            env=env, stdout=self.log, stderr=self.log)
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise RuntimeError('driver exited: ' + (self.output/'driver.log').read_text())
            if mounted_at(self.mount):
                self.mount.stat()
                return
            time.sleep(.02)
        raise TimeoutError('mount startup')

    def stop(self):
        if mounted_at(self.mount):
            subprocess.run(['umount', str(self.mount)], check=True, timeout=60,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        if self.proc is not None:
            ret = self.proc.wait(timeout=60)
            self.proc = None
            if ret != 0:
                raise RuntimeError(f'driver exit status {ret}')

    def crash(self):
        if self.proc is None:
            raise RuntimeError('driver not started')
        self.proc.kill()
        assert self.proc.wait(timeout=30) == -9
        self.proc = None
        if mounted_at(self.mount):
            subprocess.run(['umount', str(self.mount)], check=True, timeout=30)

    def offline(self):
        if self.proc is not None or mounted_at(self.mount):
            raise RuntimeError('offline check requires stopped driver')
        out = self.bundle.run('btrfs', 'check', '--readonly', '--check-data-csum',
                              self.backend, timeout=180).stdout
        with (self.output/'offline-check.log').open('a') as f:
            f.write(out + '\n')
        return out

    def guard(self):
        if shutil.disk_usage(self.root).free < self.reserve_mib*MIB:
            raise RuntimeError('host free-space reserve reached')
        if self.proc is not None and self.proc.poll() is not None:
            raise RuntimeError(f'driver died: {self.proc.returncode}')

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            self.stop()
        except BaseException:
            # Disconnect only this test's driver to unblock its own FUSE I/O.
            if self.proc is not None and self.proc.poll() is None:
                self.proc.kill()
                self.proc.wait(timeout=30)
            if mounted_at(self.mount):
                subprocess.run(['umount', '-l', str(self.mount)], timeout=30, check=True)
            raise
        finally:
            self.log.close()
        shutil.rmtree(self.work)
        if exc_type is None and self.success:
            shutil.rmtree(self.root)
        else:
            print('Preserved test image: ' + str(self.image), flush=True)


class ReservedTailPartition(Image):
    """Destructive tests ONLY on this session's explicitly authorized sda21.

    Refuse every other block device, including NewData. Require the saved GPT
    manifest and exact live kernel geometry; never resize or recreate GPT here.
    The small Image allocated by the base class is just private scratch space.
    """
    def __init__(self, bundle, image_dir, output, *, partition, **kwargs):
        import stat
        manifest = json.loads(Path('/workspace/fusebtrfs-tail-20261211/manifest.json').read_text())
        partition = Path(partition).resolve()
        allowed = Path('/dev/block/sda21')
        s, expected = partition.stat(), allowed.stat()
        if not stat.S_ISBLK(s.st_mode) or s.st_rdev != expected.st_rdev:
            raise ValueError('only the explicitly reserved sda21 test partition is allowed')
        start = int(Path('/sys/class/block/sda21/start').read_text())*512
        size = int(Path('/sys/class/block/sda21/size').read_text())*512
        if (manifest['name'], manifest['partition'], start, size) != (
                'fusebtrfs-test', 21, 247852544*4096, 4*1024**3):
            raise ValueError('test partition geometry/manifest mismatch')
        if start != manifest['start_lba']*manifest['sector_size'] or size != manifest['size_bytes']:
            raise ValueError('test partition does not match authorized GPT manifest')
        super().__init__(bundle, image_dir, output, **kwargs)
        self.backend = partition
        bundle.run('mkfs.btrfs', '--nodiscard', '-q', '-f', '-L', 'fusebtrfs-test', partition)
        write_json(self.output/'raw-backend.json', {
            'partition': str(partition), 'start_bytes': start, 'size_bytes': size,
            'manifest': manifest, 'driver_sha256': sha256(bundle.driver)})
