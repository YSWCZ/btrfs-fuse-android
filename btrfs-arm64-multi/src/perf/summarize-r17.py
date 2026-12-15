#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Validate r17 directory evidence and archive the reviewed sources."""
import argparse
import hashlib
import json
from pathlib import Path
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
    baseline = '19bcc976f0da8708afc57f467e0312f68268972f1292103740dc8ffdece0255e'
    assert driver == '31671b1b3e49f2ba43f4e139e97d6bf48d5a41f113158af34f3903ee2d83d8fd'

    def checked(name, digest=driver):
        d = json.loads((root/name/'result.json').read_text())
        assert d['driver_sha256'] == digest and d['status'] == 'passed', name
        return d

    harness = sha256(Path(__file__).with_name('test-small-tree.py'))
    timings, directories, protocol = {}, {}, {}
    for label, digest in [('old', baseline), ('new', driver)]:
        for prefix, count, files, scans, cpus in (
                ('final', 4, 10000, 8, list(range(6))), ('fixed', 6, 1536, 40, [4]),
                ('large', 4, 10000, 8, [4])):
            rows = [checked(f.name, digest) for f in root.glob(f'{prefix}-*-{label}')]
            assert len(rows) == count
            for d in rows:
                assert d['harness_sha256'] == harness and d['affinity'] == cpus
                assert not d['debug'] and not d['options'] and d['files'] == files and d['scans'] == scans
                for name, phase in d['phases'].items():
                    expected = 1 if name == 'cold_scan_stat' else scans if name.startswith('scan') else files
                    assert phase['operations'] == expected and phase['seconds'] > 0
            metrics = {name: {k: statistics.median(d['phases'][name][k] for d in rows)
                              for k in ('ops_s', 'seconds', 'p50_us', 'p95_us', 'p99_us')}
                       for name in rows[0]['phases']}
            timings[f'{prefix}-{label}'] = dict(files=files, scans=scans, cpus=cpus, runs=count,
                                                medians=metrics)
        for prefix, cpus in [('dirs', list(range(6))), ('one', [4])]:
            rows = [json.loads(f.read_text()) for f in root.glob(f'{prefix}-*-{label}.json')]
            assert len(rows) == 6
            for d in rows:
                assert d['driver_sha256'] == digest and d['cpus'] == cpus and d['handles'] == 768
                assert all(v for k, v in d.items() if k.endswith('_ok'))
            directories[f'{prefix}-{label}'] = {k: statistics.median(d[k] for d in rows)
                                                for k in rows[0] if k.endswith('_s')}
        dbg = checked('debug-'+label, digest)
        assert dbg['debug'] and dbg['files'] == 512 and dbg['harness_sha256'] == harness
        protocol[label] = {k: v['requests'] for k, v in dbg['phases'].items()}
        assert protocol[label]['create']['CREATE'] == 512
        assert protocol[label]['cold_scan_stat']['READDIRPLUS'] == 28
    bench = json.loads((root/'bench.json').read_text())
    assert bench['directory_cookies_ok'] and bench['remount_sha256_ok']
    assert all(v for v in bench.values() if isinstance(v, bool))
    tests = {k: checked(k) for k in ('options', 'mount', 'lifetime', 'protocol', 'single', 'strict',
                                     'pins-new', 'pins-strict')}
    tests['pins-old'] = checked('pins-old', baseline)
    assert tests['pins-old']['extra_ids'] > 0
    for name in ('pins-new', 'pins-strict'):
        assert tests[name]['allocated'] == tests[name]['entries'] == 1024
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
    summary = {
        'version': '0.3-perf17-20261213', 'ready_for_release': False,
        'driver_sha256': driver, 'control_sha256': control, 'cli_sha256': cli,
        'libfuse_sha256': sha256(a.bundle/'lib/libfuse3.so.4'), 'r16_driver_sha256': baseline,
        'tree': timings, 'directories_medians_6_runs': directories, 'debug_requests': protocol,
        'bench': bench, 'tests': tests, 'scope': 'ARM64 Android tmpfs, normal unmount only',
        'limitations': ['one host', 'scheduling and swap variation, mixed throughput results',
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
