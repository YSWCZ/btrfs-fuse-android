#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Validate r15 snapshot and ordinary I/O evidence and archive the reviewed sources."""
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
    baseline = '6be0198eab299f633e0009d84cdfa8c540d8b80ad85051b1058797781ff4b818'
    assert driver == '6e0642a34aae819309ac9e13aa01cd2cf7e111da0e38c612ff37fd9e1d99d2eb'
    tests = {}

    def read(name):
        return json.loads((root/name).read_text())

    def checked(name, old=False):
        d = read(name+'/result.json')
        assert d['driver_sha256'] == (baseline if old else driver), name
        assert d['status'] == 'passed', name
        return d

    for mode in (0, 1):
        for test in ('backup', 'stat-identity', 'inode-identity', 'data-container', 'clone-cache', 'edges'):
            name = f'{test}-{mode}'
            tests[name] = checked(name)
            assert tests[name]['options'] == f'cache_reads={mode}'
        assert set(tests[f'backup-{mode}']['phases']) == {'backup'}
        assert tests[f'edges-{mode}']['remount_and_offline']
        assert tests[f'clone-cache-{mode}']['offline_checksums']
    for mode in ('0', '1', 'zero'):
        d = read(f'cache-{mode}.json')
        assert d['driver_sha256'] == driver and len(d['checks']) == 13
        tests[f'cache-{mode}'] = d
    for name in ('mount', 'lifetime', 'soak', 'probe-r14', 'probe-r15'):
        tests[name] = checked(name, name == 'probe-r14')
    assert tests['soak']['workload_seconds'] >= 150
    rows = tests['lifetime']['rounds']
    assert len(rows) == 2 and all(r['scanned']['nodes'] >= 16384 and
                                  r['reclaimed']['nodes'] == 1 for r in rows)
    probe = tests['probe-r15']
    assert (probe['notifications'], probe['mixed_hot_reads'], probe['snapshot_hot_reads']) == (24, 1, 0)
    timings = {}
    for mode in (0, 1):
        for pins in (0, 4096):
            groups = {'old': [], 'new': []}
            for i, label in enumerate('old new new old old new new old'.split(), 1):
                d = checked(f'io-{mode}-{pins}-{i}-{label}', label == 'old')
                assert not d['debug'] and d['pins'] == pins and len(d['snapshot_ns']) == 8
                assert d['remount_and_offline'] and d['options'] == f'cache_reads={mode}'
                assert d['affinity'] == list(range(6)) and len(d['mixed_ns']) == 9 and d['batch'] == 256
                groups[label].append((statistics.median(d['mixed_ns'])/256/1000,
                                      statistics.median(d['snapshot_ns'])/1e6))
            timings[f'cache{mode}_pins{pins}'] = {
                k: {'pair_us': statistics.median(x for x, y in v),
                    'snapshot_ms': statistics.median(y for x, y in v), 'runs_us_ms': v}
                for k, v in groups.items()}
    seq = {}
    for label in ('old', 'new'):
        runs = []
        for series, count in [('seq', 4), ('repeat', 8)]:
            paths = sorted(root.glob(f'{series}-*-{label}.json'))
            assert len(paths) == count
            for path in paths:
                if series == 'repeat':
                    digest = path.with_suffix('.sha256').read_text().split()[0]
                    assert digest == (baseline if label == 'old' else driver)
                d = read(path.name)
                assert d['label'] == label and d['MiB'] == 96 and d['entries'] == 600 and not d['options']
                assert d['remount_sha256_ok'] and all(x for x in d.values() if isinstance(x, bool))
                runs.append(d)
        seq[label] = {k: statistics.median(d[k] for d in runs) for k in runs[0] if k.endswith('_s')}
    summary = {
        'version': '0.3-perf15-20261213', 'status': 'local_candidate_validated',
        'ready_for_release': False, 'driver_sha256': driver, 'control_sha256': control,
        'cli_sha256': cli, 'libfuse_sha256': sha256(a.bundle/'lib/libfuse3.so.4'),
        'r14_driver_sha256': baseline, 'mixed_and_snapshot': timings,
        'default_96MiB_medians_12_runs': seq, 'tests': tests,
        'observer_setup': 'Initial observer rejected unlisted driver before workload. Layout reviewed, hash registered, rerun passed.',
        'scope': 'userspace, /dev temporary images, normal unmount only, no deployment or publication',
        'limitations': ['tmpfs timings only', 'no power loss, forced interruption or multi-model tests',
                        'snapshot scan scales with open files', 'concurrent writers need coordination']}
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
