#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Validate r18 guest read-ahead evidence and archive the reviewed sources."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
import statistics
import tarfile

from release_common import sha256, write_json


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--results', type=Path, required=True)
    p.add_argument('--bundle', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--archive', type=Path, required=True)
    a = p.parse_args()
    root = a.results.resolve()
    driver = sha256(a.bundle/'libexec/lklfuse')
    control = sha256(a.bundle/'lib/libbtrfs-control.so')
    cli = sha256(a.bundle/'libexec/btrfs')
    baseline = '31671b1b3e49f2ba43f4e139e97d6bf48d5a41f113158af34f3903ee2d83d8fd'
    prototype = '60dc9426477b7e0024f2de38ee800ea7bae2c3d98e2ace62f2dded3eb31bc86a'
    assert driver == '23b07345de1d07250bbe5730b97aea5e0557b8715115071b1cea493bf9de62a0'

    def checked(name, digest=driver):
        d = json.loads((root/name/'result.json').read_text())
        assert d['driver_sha256'] == digest and d['status'] == 'passed', name
        return d

    def group(pattern, count, digest, mem, kb):
        rows = [checked(f.name, digest) for f in root.glob(pattern)]
        assert len(rows) == count
        for d in rows:
            assert not d['debug'] and d['memory_mib'] == mem and d['mib'] == 96
            assert d['affinity'] == list(range(6))
            for workload in ('sequential', 'random', 'prefix', 'strided'):
                assert d[workload]['window_kib'] == kb
        result = {'fsync_mib_s': statistics.median(d['fsync_mib_s'] for d in rows)}
        for workload in ('sequential', 'random', 'prefix', 'strided'):
            result[workload] = {k: statistics.median(d[workload][k] for d in rows)
                                for k in rows[0][workload] if k != 'memory'}
        return result

    timings, windows, sync = {}, {}, {}
    for mem in (64, 256):
        for label, digest in [('old', baseline), ('new', driver)]:
            pattern = f'final-{mem}-*-{label}'
            timings[f'{mem}-{label}'] = group(pattern, 8, digest, mem, 3072)
            for path in root.glob(pattern):
                log = (path/'driver.log').read_text()
                assert log.count('LKL Btrfs read-ahead: 1024 KiB') == (5 if label == 'new' else 0)
        for kb in (512, 1024, 1536, 2048, 3072, 4096):
            pattern = f'screen-{mem}-*-{kb}'
            window = group(pattern, 4, prototype, mem, 3072)
            counts = []
            for path in root.glob(pattern):
                log = (path/'driver.log').read_text()
                assert log.count(f'BDI {kb} write={len(str(kb))}') == 5
                io = re.findall(r'VIRTIO_READ count=([0-9]+) bytes=([0-9]+)', log)
                assert len(io) == 5
                counts.append(io)
            for index, phase in enumerate(('sequential', 'random', 'prefix', 'strided'), 1):
                window[phase]['virtio_read_bytes'] = statistics.median(int(row[index][1]) for row in counts)
                window[phase]['virtio_read_count'] = statistics.median(int(row[index][0]) for row in counts)
            windows[f'{mem}-{kb}'] = window
    for label, digest in [('old', baseline), ('new', driver)]:
        rows = [checked(f.name, digest) for f in root.glob('sync-*-'+label)]
        assert len(rows) == 4
        for d in rows:
            assert d['backend'] == 'tmpfs image' and d['memory_MiB'] == 64 and d['sync_MiB'] == 4
            assert d['fsync_count'] == 16*d['rounds'] and d['workload_seconds'] >= 12
        sync[label] = {k: statistics.median(d[k] for d in rows)
                       for k in ('fsync_p50_s', 'fsync_p95_s', 'total_MiB_s')}
        sync[label]['max_s'] = max(d['fsync_max_s'] for d in rows)
        sync[label]['total_fsyncs'] = sum(d['fsync_count'] for d in rows)
    bench = json.loads((root/'bench.json').read_text())
    assert bench['remount_sha256_ok'] and all(v for v in bench.values() if isinstance(v, bool))
    tests = {k: checked(k) for k in ('options', 'mount', 'lifetime', 'protocol', 'single', 'strict',
                                     'pins', 'pins-strict', 'unchanged')}
    tests['protocol-old'] = checked('protocol-old', baseline)
    assert tests['options']['guest_kib']['default'] == 1024
    assert tests['pins']['extra_ids'] == tests['pins-strict']['extra_ids'] == 0
    assert tests['unchanged']['options'] == 'guest_readahead_kb=0'
    assert 'LKL Btrfs read-ahead' not in (root/'unchanged/driver.log').read_text()
    assert tests['options']['windows_kib']['default'] == 3072
    assert len(tests['lifetime']['rounds']) == 2
    for row in tests['lifetime']['rounds']:
        assert row['scanned']['nodes'] >= 16384 and row['reclaimed']['nodes'] == 1
    for mode in (0, 1):
        for test in ('backup', 'stat-identity', 'inode-identity', 'data-container', 'clone-cache', 'edges', 'snap'):
            name = f'{test}-{mode}'
            tests[name] = checked(name)
            assert tests[name]['options'] == f'cache_reads={mode}'
        assert set(tests[f'backup-{mode}']['phases']) == {'backup'}
    for mode in ('0', '1', 'zero'):
        d = json.loads((root/f'cache-{mode}.json').read_text())
        assert d['driver_sha256'] == driver and len(d['checks']) == 13
        tests[f'cache-{mode}'] = d
    traces = {}
    for kb in (4096, 1024):
        d = checked('trace-'+str(kb), prototype)
        log = (root/f'trace-{kb}/driver.log').read_text()
        io = re.findall(r'VIRTIO_READ count=([0-9]+) bytes=([0-9]+)', log)
        assert len(io) == 8 and log.count(f'BDI {kb} write=4') == 8
        assert d['requested_kib'] == tests['single']['requested_kib']
        traces[kb] = {size: int(values[1]) for size, values in zip(d['requested_kib'], io[1:])}
    summary = {
        'version': '0.3-perf18-20261213', 'ready_for_release': False,
        'driver_sha256': driver, 'control_sha256': control, 'cli_sha256': cli,
        'libfuse_sha256': sha256(a.bundle/'lib/libfuse3.so.4'), 'r17_driver_sha256': baseline,
        'default_medians_8_runs': timings, 'bench': bench, 'sync': sync,
        'screening_only': {'prototype_sha256': prototype, 'single_virtio_bytes': traces,
                           'window_medians_4_runs': windows},
        'tests': tests, 'scope': 'ARM64 Android tmpfs, normal unmount only',
        'limitations': ['one host', 'slower strided reads, higher random P95 at 64 MiB',
                        'no power loss or forced interruption tests', 'no deployment or publication']}
    write_json(a.output, summary)
    write_json(root/'summary.json', summary)
    source = Path(__file__).resolve().parents[1]
    snapshot = root/'source-snapshot'
    selected = [*source.glob('*.c'), *source.glob('*.h'), source/'Makefile',
                source/'btrfs-progs-6.14.patch', *source.joinpath('perf').glob('*.py'),
                *source.joinpath('perf').glob('*.h'), *source.joinpath('perf').glob('*.sh'), *source.joinpath('perf').glob('*.c'),
                *source.parent.glob('*.md')]
    for original in selected:
        target = snapshot/original.relative_to(source.parent)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(original, target)
    hashes = {str(f.relative_to(root)): sha256(f) for f in sorted(root.rglob('*'))
              if f.is_file() and f.name != 'evidence-sha256.json'}
    write_json(root/'evidence-sha256.json', hashes)
    with tarfile.open(a.archive, 'w:gz') as archive:
        archive.add(root, arcname=root.name)
    with tarfile.open(a.archive) as archive:
        for relative, expected in hashes.items():
            file = archive.extractfile(root.name+'/'+relative)
            assert file and hashlib.file_digest(file, 'sha256').hexdigest() == expected, relative
    print(json.dumps({'status': 'passed', 'evidence_entries': len(hashes),
                      'archive_sha256': sha256(a.archive)}, indent=2))


if __name__ == '__main__':
    main()
