#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Archive small-files.py runs and summarize timings separately from sampling."""
import argparse
import bisect
from collections import defaultdict
import gzip
import hashlib
import json
from pathlib import Path
import statistics
import subprocess


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--inputs', type=Path, required=True)
    parser.add_argument('--driver', type=Path, required=True)
    parser.add_argument('--archive', type=Path, required=True)
    parser.add_argument('--summary', type=Path, required=True)
    parser.add_argument('--initial-harness', type=Path,
                        help='preserve the earlier harness used before capacity/wait diagnostics')
    args = parser.parse_args()
    runs = [json.loads(p.read_text()) for p in sorted(args.inputs.glob('[0-9][0-9]-*.json'))]
    if not runs:
        parser.error('no numbered run JSON files found')
    driver_hash = hashlib.sha256(args.driver.read_bytes()).hexdigest()
    assert all(r['driver_sha256'] == driver_hash for r in runs)
    assert all(r['all_files_remount_verified'] for r in runs)
    initial_source = args.initial_harness.read_text() if args.initial_harness else None
    initial_hash = hashlib.sha256(initial_source.encode()).hexdigest() if initial_source else None
    for r in runs:
        # Earlier runs used a fixed 512 MiB capacity. This preserves the raw
        # measurements while making their workload configuration explicit.
        r.setdefault('image_MiB', 512)
        if 'harness_sha256' not in r:
            assert initial_hash, 'supply --initial-harness for earlier reports'
            r['harness_sha256'] = initial_hash
    symbols = []
    for line in subprocess.check_output(['nm', '-n', str(args.driver)], text=True).splitlines():
        fields = line.split()
        if len(fields) == 3 and fields[1] in 'tTwW':
            symbols.append((int(fields[0], 16), fields[2]))
    addresses = [row[0] for row in symbols]
    offsets = {pc for r in runs for wait in r.get('slow_semaphore_waits', [])
               for pc in wait['pc_offsets']}
    decoded = {}
    for pc in offsets:
        index = bisect.bisect_right(addresses, pc - 1) - 1
        assert index >= 0
        decoded[pc] = symbols[index][1]
    waits = []
    for r in runs:
        if 'slow_semaphore_waits' not in r:
            continue
        phases = {}
        for name, phase in r['phases'].items():
            begin, end = phase['interval_raw_ns']
            selected = [w for w in r['slow_semaphore_waits']
                        if begin <= w['start_raw_ns'] <= w['end_raw_ns'] <= end
                        and '__reserve_bytes' in [decoded[pc] for pc in w['pc_offsets']]]
            phases[name] = {
                'reserve_wait_count_ge_5ms': len(selected),
                'reserve_wait_ms': sum((w['end_raw_ns'] - w['start_raw_ns']) / 1e6
                                       for w in selected),
                'example_stack': ([decoded[pc] for pc in selected[0]['pc_offsets']]
                                  if selected else [])}
        waits.append({'label': r['label'], 'image_MiB': r['image_MiB'],
                      'memory_MiB': r['memory_MiB'], 'phases': phases})
    groups = defaultdict(list)
    for r in runs:
        if not r['diagnostic']:
            groups[r['image_MiB'], r['memory_MiB'], r['clients']].append(r)
    timing = []
    for (image, memory, clients), group in sorted(groups.items()):
        phases = {}
        for name in group[0]['phases']:
            rows = [r['phases'][name] for r in group]
            phases[name] = {
                'operations': rows[0]['operations'],
                'median_operations_s': statistics.median(row['operations_s'] for row in rows),
                'min_operations_s': min(row['operations_s'] for row in rows),
                'max_operations_s': max(row['operations_s'] for row in rows),
                'median_seconds': statistics.median(row['seconds'] for row in rows),
                'median_driver_cpu_s': statistics.median(row['driver_cpu_s'] for row in rows),
                'median_client_p95_us': statistics.median(row['latency']['p95_us'] for row in rows),
                'median_fsync_p95_us': (statistics.median(row['fsync']['p95_us'] for row in rows)
                                        if rows[0]['fsync'] else None)}
        timing.append({'image_MiB': image, 'memory_MiB': memory, 'clients': clients,
                       'runs': [r['label'] for r in group], 'phases': phases})
    environment = defaultdict(list)
    for r in runs:
        for state in [r['host_before'], r['host_after']] + [p['host_after'] for p in r['phases'].values()]:
            for key, value in state.items():
                if isinstance(value, dict):
                    for field in ('scaling_max_freq', 'capacity', 'temp'):
                        if field in value:
                            try:
                                environment[f'{key}/{field}'].append(int(value[field]))
                            except ValueError:
                                pass
    summary = {'driver_sha256': driver_hash, 'full_runs': len(runs),
               'all_files_remount_verified': True,
               'max_driver_Swap_KiB': max(p['driver_Swap_KiB'] for r in runs for p in r['phases'].values()),
               'timing_groups': timing, 'wait_attribution': waits,
               'environment_ranges': {k: [min(v), max(v)] for k, v in environment.items()},
               'scope': 'Userspace FUSE/LKL r8; temporary tmpfs images; no driver changes.',
               'limits': ['Client timing includes validation and scheduling.',
                          'Callback/wait/debug sampling runs are excluded from speed summaries.',
                          'Sparse image capacity affects Btrfs metadata allocation and reservation.',
                          'These short tmpfs runs do not measure physical storage or long-term stability.']}
    archive = {'runs': runs, 'symbolized_offsets': {hex(k): v for k, v in sorted(decoded.items())},
               'initial_harness_source': initial_source, 'summary': summary}
    args.archive.write_bytes(gzip.compress((json.dumps(archive, separators=(',', ':')) + '\n').encode(), mtime=0))
    args.summary.write_text(json.dumps(summary, indent=2) + '\n')
    print(json.dumps({'runs': len(runs), 'archive_bytes': args.archive.stat().st_size}))


if __name__ == '__main__':
    main()
