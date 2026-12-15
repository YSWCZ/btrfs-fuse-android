#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Bounded saturated fsynced overwrites on a private image or reserved sda21."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import statistics
import time

from release_common import Bundle, Image, ReservedTailPartition, MIB, host_state, memory, sha256, write_json


def percentile(values, q):
    return sorted(values)[min(len(values)-1, max(0, int(len(values)*q+.999999)-1))]


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--bundle', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--seconds', type=float, default=600)
    p.add_argument('--file-mib', type=int, default=128)
    p.add_argument('--sync-mib', type=int, default=32)
    p.add_argument('--memory', type=int, default=256)
    p.add_argument('--test-partition', type=Path)
    a = p.parse_args()
    if min(a.seconds, a.file_mib, a.sync_mib, a.memory) <= 0:
        p.error('time and sizes must be positive')
    b = Bundle(a.bundle)
    a.output.mkdir(parents=True, exist_ok=True)
    result = {'driver_sha256': sha256(b.driver), 'libfuse_sha256': sha256(b.path/'lib/libfuse3.so.4'),
              'requested_seconds': a.seconds, 'file_MiB': a.file_mib, 'sync_MiB': a.sync_mib,
              'memory_MiB': a.memory, 'backend': str(a.test_partition) if a.test_partition else 'tmpfs image',
              'host_before': host_state(), 'status': 'running'}
    syncs, rounds = [], []
    try:
        kind = ReservedTailPartition if a.test_partition else Image
        kwargs = {'partition': a.test_partition} if a.test_partition else {}
        with kind(b, Path('/dev'), a.output, size_mib=max(1024, a.file_mib*4),
                  memory_mib=a.memory, **kwargs) as disk:
            disk.start()
            started, count = time.monotonic(), 0
            last_print = started-15
            with (a.output/'rounds.jsonl').open('x') as events:
                while time.monotonic()-started < a.seconds or count == 0:
                    disk.guard()
                    block = os.urandom(MIB)
                    t = time.monotonic()
                    with (disk.mount/'payload').open('r+b' if count else 'xb', buffering=0) as f:
                        for i in range(a.file_mib):
                            assert f.write(block) == len(block)
                            if (i+1) % a.sync_mib == 0 or i+1 == a.file_mib:
                                ts = time.monotonic(); os.fsync(f.fileno())
                                syncs.append(time.monotonic()-ts)
                    seconds = time.monotonic()-t
                    row = {'round': count, 'elapsed_s': time.monotonic()-started,
                           'seconds': seconds, 'MiB_s': a.file_mib/seconds, **memory(disk.proc.pid)}
                    rounds.append(row)
                    events.write(json.dumps(row)+'\n'); events.flush()
                    count += 1
                    if time.monotonic()-last_print >= 15:
                        row['host'] = host_state()
                        write_json(a.output/'status.json', row)
                        print(json.dumps(row), flush=True)
                        last_print = time.monotonic()
            elapsed = time.monotonic()-started
            expected = hashlib.sha256()
            for _ in range(a.file_mib): expected.update(block)
            digest = expected.hexdigest()
            assert sha256(disk.mount/'payload') == digest
            disk.stop(); disk.start(readonly=True)
            assert sha256(disk.mount/'payload') == digest
            disk.stop(); disk.offline(); disk.success = True
            intervals = []
            for begin in range(0, int(elapsed)+1, 60):
                selected = [x for x in rounds if begin <= x['elapsed_s'] < begin+60]
                if selected:
                    intervals.append({'begin_s': begin, 'rounds': len(selected),
                                      'MiB_s': len(selected)*a.file_mib/sum(x['seconds'] for x in selected),
                                      'RSS_KiB_max': max(x['VmRSS_KiB'] for x in selected),
                                      'Swap_KiB_max': max(x['VmSwap_KiB'] for x in selected)})
            result.update(status='passed', workload_seconds=elapsed, rounds=count,
                          total_MiB=count*a.file_mib, total_MiB_s=count*a.file_mib/elapsed,
                          fsync_count=len(syncs), fsync_p50_s=statistics.median(syncs),
                          fsync_p95_s=percentile(syncs,.95), fsync_max_s=max(syncs),
                          intervals=intervals, final_sha256=digest,
                          checks=['fsync_after_every_write_interval', 'complete_payload_before_unmount',
                                  'readonly_remount_payload_sha256', 'offline_readonly_data_checksums'])
    except BaseException:
        import traceback
        result.update(status='failed', error=traceback.format_exc())
        raise
    finally:
        result['host_after'] = host_state()
        write_json(a.output/'result.json', result)


if __name__ == '__main__': main()
