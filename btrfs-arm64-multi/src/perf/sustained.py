#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""Repeated, synced overwrites on a disposable image; never opens real devices.

Use tmpfs to isolate software overhead, or an image directory on persistent
storage to include host writeback. Reports every round, not just cached writes.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time

p = argparse.ArgumentParser(description=__doc__)
p.add_argument('--bundle', type=Path, required=True)
p.add_argument('--driver', type=Path, required=True)
p.add_argument('--image-dir', type=Path, required=True)
p.add_argument('--work-dir', type=Path, default=Path('/dev'))
p.add_argument('--label', required=True)
p.add_argument('--memory', type=int, default=256)
p.add_argument('--mib', type=int, default=256)
p.add_argument('--rounds', type=int, default=32)
p.add_argument('--sync-mib', type=int, default=64)
p.add_argument('--options', default='')
p.add_argument('--log-file', type=Path)
a = p.parse_args()
if min(a.memory, a.mib, a.rounds, a.sync_mib) < 1:
    p.error('memory, mib, rounds and sync-mib must be positive')
b = a.bundle.resolve()
driver = a.driver.resolve()

def cmd(exe, *args):
    return [str(b/'lib/ld-linux-aarch64.so.1'), '--inhibit-cache',
            '--library-path', str(b/'lib'), str(exe), *map(str, args)]

def checksum(path):
    h = hashlib.sha256()
    with path.open('rb', buffering=0) as f:
        while block := f.read(1024*1024):
            h.update(block)
    return h.hexdigest()

def percentile(values, q):
    return sorted(values)[max(0, int(len(values)*q + .999999)-1)]

with tempfile.TemporaryDirectory(prefix='.btrfs-sustained-', dir=a.image_dir) as td, \
        tempfile.TemporaryDirectory(prefix='btrfs-sustained-mount-', dir=a.work_dir) as work:
    td, work = Path(td), Path(work)
    image, mount = td/'disk.img', work/'mount'
    mount.mkdir()
    with image.open('xb') as f:
        f.truncate(max(1024, a.mib*4)*2**20)
    subprocess.run(cmd(b/'libexec/mkfs.btrfs', '--nodiscard', '-q', image),
                   check=True, stdout=subprocess.DEVNULL)
    proc = None
    log = (work/'driver.log').open('w+')
    def start():
        global proc
        opts = f'type=btrfs,mb={a.memory}' + (','+a.options if a.options else '')
        proc = subprocess.Popen(cmd(driver, image, mount, '-s', '-f', '-o', opts),
                                stdout=log, stderr=log)
        deadline = time.monotonic()+30
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                log.seek(0)
                raise RuntimeError(log.read())
            if os.path.ismount(mount):
                mount.stat()
                return
            time.sleep(.02)
        proc.terminate()
        proc.wait(timeout=30)
        proc = None
        raise TimeoutError('mount startup timed out')
    def stop():
        global proc
        if proc is None:
            return
        if os.path.ismount(mount):
            subprocess.run(['umount', str(mount)], check=True, timeout=60)
        assert proc.wait(timeout=60) == 0
        proc = None
    rounds, syncs, writes = [], [], []
    try:
        start()
        host_memory_pressure_before = Path('/proc/pressure/memory').read_text()
        before = Path(f'/proc/{proc.pid}/stat').read_text().rsplit(')', 1)[1].split()
        elapsed_start = time.monotonic()
        for i in range(a.rounds):
            # Changing incompressible payload prevents compression/dedup wins.
            data = os.urandom(2**20)
            t = time.monotonic()
            with (mount/'payload').open('r+b' if i else 'xb', buffering=0) as f:
                for j in range(a.mib):
                    w = time.monotonic()
                    assert f.write(data) == len(data)
                    writes.append(time.monotonic()-w)
                    if (j+1) % a.sync_mib == 0 or j+1 == a.mib:
                        t_sync = time.monotonic()
                        os.fsync(f.fileno())
                        syncs.append(time.monotonic()-t_sync)
            duration = time.monotonic()-t
            status = Path(f'/proc/{proc.pid}/status').read_text().splitlines()
            mem = {line.split(':')[0]: int(line.split()[1]) for line in status
                   if line.startswith(('VmRSS:', 'VmSwap:'))}
            r = {'round': i, 'seconds': duration, 'MiB_s': a.mib/duration, **mem}
            rounds.append(r)
            print(json.dumps(r), file=sys.stderr, flush=True)
        elapsed = time.monotonic()-elapsed_start
        after = Path(f'/proc/{proc.pid}/stat').read_text().rsplit(')', 1)[1].split()
        cpu = sum(int(after[n])-int(before[n]) for n in (11, 12))/os.sysconf('SC_CLK_TCK')
        expected = hashlib.sha256()
        for _ in range(a.mib):
            expected.update(data)
        assert checksum(mount/'payload') == expected.hexdigest()
        stop()
        start()
        assert checksum(mount/'payload') == expected.hexdigest()
        stop()
        result = {'label': a.label, 'memory_MiB': a.memory, 'file_MiB': a.mib,
                  'sync_MiB': a.sync_mib, 'options': a.options, 'rounds': rounds,
                  'total_MiB_s': a.mib*a.rounds/elapsed, 'driver_cpu_s': cpu,
                  'fsync_p50_s': statistics.median(syncs),
                  'fsync_p95_s': percentile(syncs, .95), 'fsync_max_s': max(syncs),
                  'write_p95_s': percentile(writes, .95), 'write_max_s': max(writes),
                  'remount_sha256_ok': True,
                  'host_memory_pressure_before': host_memory_pressure_before,
                  'host_memory_pressure_after': Path('/proc/pressure/memory').read_text()}
        print(json.dumps(result), flush=True)
    finally:
        stop()
        if a.log_file:
            log.flush()
            a.log_file.write_text((work/'driver.log').read_text())
        log.close()
