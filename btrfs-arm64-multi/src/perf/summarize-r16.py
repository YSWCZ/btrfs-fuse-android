#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Validate r16 read-ahead evidence and archive the reviewed sources."""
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
    baseline = '6e0642a34aae819309ac9e13aa01cd2cf7e111da0e38c612ff37fd9e1d99d2eb'
    prototype = 'a600e2d4eaac71b9594f2438bb942867daf6f65b5a693e399f1ecb12077b0765'
    assert driver == '19bcc976f0da8708afc57f467e0312f68268972f1292103740dc8ffdece0255e'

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

    timings = {}
    for mem in (256, 64):
        for label, digest, kb in [('old', baseline, 2048), ('new', driver, 3072)]:
            timings[f'{mem}-{label}'] = group(f'final-{mem}-*-{label}', 8, digest, mem, kb)
    windows = {kb: group(f'window-*-{kb}', 6, prototype, 256, kb) for kb in (2048, 2560, 3072, 4096)}
    bench = {}
    for label, digest, kb in [('old', baseline, 2048), ('new', driver, 3072)]:
        rows = []
        for path in root.glob(f'bench-*-{label}.json'):
            assert path.with_suffix('.sha256').read_text().split()[0] == digest
            d = json.loads(path.read_text())
            assert d['actual_readahead_KiB'] == kb and d['remount_sha256_ok']
            assert d['entries'] == 600 and d['MiB'] == 96 and not d['options']
            assert all(v for v in d.values() if isinstance(v, bool))
            rows.append(d)
        assert len(rows) == 8
        bench[label] = {k: statistics.median(d[k] for d in rows) for k in rows[0] if k.endswith('_s')}
    tests = {k: checked(k) for k in ('options', 'mount', 'lifetime', 'protocol', 'single-new')}
    tests['single-old'] = checked('single-old', baseline)
    tests['debug-2048'] = checked('debug-2048', baseline)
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
        'version': '0.3-perf16-20261213', 'ready_for_release': False,
        'driver_sha256': driver, 'control_sha256': control, 'cli_sha256': cli,
        'libfuse_sha256': sha256(a.bundle/'lib/libfuse3.so.4'), 'r15_driver_sha256': baseline,
        'default_medians_8_runs': timings, 'bench_medians_8_runs': bench,
        'screening_only': {'prototype_sha256': prototype, 'window_medians_6_runs': windows},
        'tests': tests, 'scope': 'ARM64 Android tmpfs, normal unmount only',
        'limitations': ['one host', 'additional read-ahead for some short reads',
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
