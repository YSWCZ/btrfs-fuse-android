#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Bounded, mixed userspace FUSE/LKL soak on an owned test filesystem.

This is reliability evidence, not a throughput benchmark: writers are paced,
the guest volume is small, and host activity is not controlled. An optional raw
backend is restricted to the explicitly reserved sda21 test partition. No global
cache drop, global memory pressure or host power setting is changed.
"""
import argparse
from contextlib import ExitStack
import hashlib
import json
import mmap
import os
from pathlib import Path
import queue
import random
import shutil
import signal
import statistics
import threading
import time
import traceback

from release_common import Bundle, Image, ReservedTailPartition, MIB, host_state, memory, sha256, sync_dir, write_json


def percentile(values, q):
    return sorted(values)[max(0, min(len(values)-1, int(len(values)*q+.999999)-1))]


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--bundle', type=Path, required=True)
    p.add_argument('--image-dir', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--seconds', type=float, default=3600)
    p.add_argument('--options', default='')
    p.add_argument('--files', type=int, default=1024)
    p.add_argument('--image-mib', type=int, default=256)
    p.add_argument('--reserve-mib', type=int, default=0)
    p.add_argument('--preallocate', action='store_true')
    p.add_argument('--period', type=float, default=.2)
    p.add_argument('--test-partition', type=Path)
    a = p.parse_args()
    if (a.seconds <= 0 or a.files < 64 or a.period <= 0 or a.reserve_mib < 0
            or a.image_mib < 128):
        p.error('seconds/period must be positive, files >= 64, reserve >= 0')
    b = Bundle(a.bundle)
    a.output.mkdir(parents=True, exist_ok=True)
    result = {'driver_sha256': sha256(b.driver), 'options': a.options,
              'requested_seconds': a.seconds, 'immutable_files': a.files,
              'worker_period_s': a.period, 'host_before': host_state(),
              'started_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
              'status': 'running', 'checks': [],
              'backend': str(a.test_partition) if a.test_partition else 'file image'}
    stop = threading.Event()
    errors = queue.Queue()
    syncs, samples, snapshots = [], [], []
    counts = [0]*4
    locks = [threading.Lock() for _ in range(2)]
    expected = [{} for _ in range(2)]
    threads = []
    started = time.monotonic()

    def interrupted(signum, frame):
        raise InterruptedError(f'signal {signum}')
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)

    try:
        kind = ReservedTailPartition if a.test_partition else Image
        kwargs = {'partition': a.test_partition} if a.test_partition else {}
        with kind(b, a.image_dir, a.output, options=a.options,
                   reserve_mib=a.reserve_mib, preallocate=a.preallocate,
                   size_mib=a.image_mib, **kwargs) as disk:
            disk.start()
            m = disk.mount
            b.cli('subvolume', 'create', m/'work')
            root = m/'work'
            immutable = root/'immutable'
            immutable.mkdir()
            baseline = {}
            for i in range(a.files):
                directory = immutable/f'd{i//32:04d}'
                directory.mkdir(exist_ok=True)
                path = directory/f'f{i:06d}'
                payload = hashlib.shake_256(str(i).encode()).digest(4096)
                path.write_bytes(payload)
                baseline[path.relative_to(m).as_posix()] = hashlib.sha256(payload).hexdigest()
            for i in range(2):
                (root/f'writer{i}').mkdir()
                for slot in range(16):
                    name = f'writer{i}/slot{slot}'
                    payload = bytes([i+65])*4096
                    (root/name).write_bytes(payload)
                    expected[i][name] = payload
            b.cli('filesystem', 'sync', m)
            result['checks'].append('initial_tree_synced')

            def writer(index):
                rng = random.Random(20261211+index)
                try:
                    while not stop.is_set():
                        t = time.monotonic()
                        with locks[index]:
                            n = counts[index]
                            name = f'writer{index}/slot{n%16}'
                            path = root/name
                            old = expected[index][name]
                            payload = rng.randbytes((1+n%8)*4096)
                            temp = path.with_name(f'temporary-{n}')
                            with path.open('rb', buffering=0) as held:
                                with temp.open('xb', buffering=0) as f:
                                    assert f.write(payload) == len(payload)
                                    if n%8 == 0:
                                        ts = time.monotonic()
                                        os.fsync(f.fileno())
                                        syncs.append(time.monotonic()-ts)
                                temp.replace(path)
                                assert held.read() == old, 'replaced open fd changed'
                            if n%7 == 0:
                                with path.open('r+b', buffering=0) as f:
                                    with mmap.mmap(f.fileno(), 0) as mapping:
                                        mapping[:64] = bytes([n%251])*64
                                        mapping.flush()
                                    os.fsync(f.fileno())
                                payload = bytes([n%251])*64 + payload[64:]
                            if n%13 == 0:
                                with path.open('r+b', buffering=0) as f:
                                    f.truncate(len(payload)//2)
                                payload = payload[:len(payload)//2]
                            alias = path.with_name(f'alias-{n}')
                            os.link(path, alias)
                            assert alias.read_bytes() == payload
                            os.setxattr(path, 'user.release', str(n).encode())
                            assert os.getxattr(alias, 'user.release') == str(n).encode()
                            alias.unlink()
                            if n%11 == 0:
                                orphan = path.with_name(f'orphan-{n}')
                                orphan.write_bytes(payload)
                                with orphan.open('rb', buffering=0) as f:
                                    orphan.unlink()
                                    assert f.read() == payload
                            assert path.read_bytes() == payload
                            assert path.read_bytes() == payload
                            expected[index][name] = payload
                            if n%8 == 0:
                                sync_dir(path.parent)
                            counts[index] += 1
                        stop.wait(max(0, a.period-(time.monotonic()-t)))
                except BaseException:
                    errors.put(traceback.format_exc())
                    stop.set()

            def reader(index):
                rng = random.Random(700+index)
                paths = list(baseline)
                try:
                    while not stop.is_set():
                        for _ in range(8):
                            name = rng.choice(paths)
                            assert sha256(m/name) == baseline[name]
                            counts[index] += 1
                        # Exercise paginated scans while the other directories churn.
                        if counts[index]%128 == 0:
                            names = list(immutable.rglob('f*'))
                            assert len(names) == a.files
                        stop.wait(a.period)
                except BaseException:
                    errors.put(traceback.format_exc())
                    stop.set()

            for i in range(4):
                thread = threading.Thread(target=writer if i<2 else reader, args=(i,),
                                          name=f'mixed-{i}', daemon=True)
                thread.start()
                threads.append(thread)
            started = time.monotonic()
            deadline = started+a.seconds
            next_sample, next_snapshot = started, started+min(60, a.seconds/3)
            last_counts, last_progress = counts.copy(), started
            last_sync = 0
            snapshot_number = 0
            events = (a.output/'samples.jsonl').open('w')
            try:
                while time.monotonic() < deadline and not stop.is_set():
                    now = time.monotonic()
                    disk.guard()
                    if counts != last_counts:
                        last_counts, last_progress = counts.copy(), now
                    elif now-last_progress > 120:
                        raise TimeoutError('no worker progress for 120 seconds')
                    if now >= next_sample:
                        sample = {'elapsed_s': now-started, 'counts': counts.copy(),
                                  **memory(disk.proc.pid),
                                  'image_allocated_MiB': (None if a.test_partition else
                                                          disk.image.stat().st_blocks*512/MIB),
                                  'host_free_MiB': shutil.disk_usage(disk.root).free/MIB,
                                  'host': host_state()}
                        recent = syncs[last_sync:]
                        last_sync += len(recent)
                        sample.update(fsync_count=len(recent),
                                      fsync_p95_s=percentile(recent, .95) if recent else None,
                                      fsync_max_s=max(recent) if recent else None)
                        samples.append(sample)
                        events.write(json.dumps(sample)+'\n')
                        events.flush()
                        write_json(a.output/'status.json', sample)
                        print(json.dumps(sample), flush=True)
                        next_sample = now+30
                    if now >= next_snapshot:
                        # Freeze writers to obtain a precisely verifiable snapshot;
                        # readers continue to issue FUSE requests during management.
                        with ExitStack() as stack:
                            for lock in locks:
                                if not lock.acquire(timeout=60):
                                    raise TimeoutError('snapshot writer barrier')
                                stack.callback(lock.release)
                            saved = {name: hashlib.sha256(data).hexdigest()
                                     for group in expected for name, data in group.items()}
                            snap = m/f'snapshot{snapshot_number}'
                            ts = time.monotonic()
                            b.cli('subvolume', 'snapshot', '-r', root, snap, timeout=90)
                            snapshots.append({'number': snapshot_number,
                                              'seconds': time.monotonic()-ts})
                        for name, digest in saved.items():
                            assert sha256(snap/name) == digest
                        if snapshot_number:
                            b.cli('subvolume', 'delete', m/f'snapshot{snapshot_number-1}')
                        snapshot_number += 1
                        b.cli('filesystem', 'sync', m)
                        next_snapshot = time.monotonic()+min(60, a.seconds/3)
                    stop.wait(min(.5, max(0, deadline-time.monotonic())))
            finally:
                stop.set()
                for thread in threads:
                    thread.join(timeout=30)
                if any(thread.is_alive() for thread in threads):
                    disk.crash()
                    raise TimeoutError('worker failed to stop; test driver disconnected')
                events.close()
            if not errors.empty():
                raise AssertionError(errors.get())
            result['workload_seconds'] = time.monotonic()-started
            assert result['workload_seconds'] >= a.seconds, 'soak ended early'
            assert all(counts), 'worker did no work'
            result['checks'].append('mixed_workers_and_snapshot_contents')
            manifest = dict(baseline)
            manifest.update({'work/'+name: hashlib.sha256(data).hexdigest()
                             for group in expected for name, data in group.items()})
            if snapshot_number:
                manifest.update({f'snapshot{snapshot_number-1}/'+name: digest
                                 for name, digest in saved.items()})
                manifest.update({f'snapshot{snapshot_number-1}/'+name.removeprefix('work/'): digest
                                 for name, digest in baseline.items()})
            write_json(a.output/'manifest.json', manifest)
            b.cli('filesystem', 'sync', m)
            for name, digest in manifest.items():
                assert sha256(m/name) == digest, name
            result['memory_at_end'] = memory(disk.proc.pid)
            disk.stop()
            disk.start(readonly=True)
            for name, digest in manifest.items():
                assert sha256(m/name) == digest, name
            result['checks'].append('full_manifest_normal_unmount_readonly_remount')
            disk.stop()
            disk.offline()
            result['checks'].append('offline_readonly_metadata_and_data_checksums')
            result.update(status='passed', counts=counts, snapshots=snapshots,
                          samples=samples, verified_manifest_files=len(manifest),
                          fsync_count=len(syncs),
                          fsync_p50_s=statistics.median(syncs) if syncs else None,
                          fsync_p95_s=percentile(syncs, .95) if syncs else None,
                          fsync_max_s=max(syncs) if syncs else None)
            disk.success = True
    except BaseException:
        result.update(status='failed', error=traceback.format_exc())
        raise
    finally:
        stop.set()
        result['host_after'] = host_state()
        result['elapsed_total_s'] = time.monotonic()-started
        write_json(a.output/'result.json', result)


if __name__ == '__main__':
    main()
