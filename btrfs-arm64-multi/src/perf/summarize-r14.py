#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Validate r14 clone and recovery evidence and archive the reviewed sources."""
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
    baseline = '9c4c3bd29e76086df35442389c0a7b454c2c2165225f0d7777f5bf9ff5c04551'
    tests = {}

    def read(name):
        return json.loads((root/name).read_text())

    def checked(name, old=False, failed=False):
        d = read(name+'/result.json')
        assert d['driver_sha256'] == (baseline if old else driver), name
        assert d['status'] == ('failed' if failed else 'passed'), name
        if 'control_sha256' in d:
            assert d['control_sha256'] == control
        return d

    for mode in (0, 1):
        for test in ('acceptance', 'stat-identity', 'inode-identity', 'data-container'):
            name = f'{test}-{mode}'
            tests[name] = checked(name)
        phases = tests[f'acceptance-{mode}']['phases']
        assert set(phases) == {'crash', 'space', 'backup', 'background', 'device'}
        assert len(phases['crash']['cycles']) == 6
        for label in ('old', 'new'):
            name = f'durable-{label}-{mode}'
            failed = label == 'old' and mode == 0
            d = checked(name, label == 'old', failed)
            assert d['offline_checksums'] and d['options'] == f'cache_reads={mode}'
            assert d['checks']['destination_after_remount'] != failed
            assert d['checks']['held_alias'] != failed
            tests[name] = d
        faults = read(f'fault-{mode}.json')
        assert [x['driver_status'] for x in faults] == [0, 1]
        assert faults[0]['pre_rejected_and_retry_ok'] and faults[1]['post_disconnected_before_reply']
        tests[f'fault-{mode}'] = [{k:v for k,v in x.items() if k != 'log'} for x in faults]
    for mode in ('0', '1', '1,entry_timeout=0,attr_timeout=0'):
        d = read(f'extended-{mode}.json')
        assert d['driver_sha256'] == driver and len(d['checks']) == 13
        tests[f'extended-{mode}'] = d
    for name in ('runtime', 'show', 'lifetime', 'soak-default'):
        tests[name] = checked(name)
    assert tests['show']['cli_sha256'] == cli
    assert tests['soak-default']['workload_seconds'] >= 150
    rows = tests['lifetime']['rounds']
    assert len(rows) == 2 and all(r['scanned']['nodes'] >= 16384 and
                                  r['reclaimed']['nodes'] <= 2 for r in rows)
    for label in ('old', 'new'):
        name = 'debug-'+label
        tests[name] = checked(name, label == 'old')
    assert tests['debug-new']['notifications'] == 32 and tests['debug-new']['hot_reads'] == 1
    timings = {}
    for pins in (0, 1024, 4096):
        groups = {'old': [], 'new': []}
        for i, label in enumerate('old new new old old new new old'.split(), 1):
            d = checked(f'bench-{pins}-{i}-{label}', label == 'old')
            assert not d['debug'] and d['pins'] == pins and len(d['ns']) == 40
            assert d['offline_checksums'] and d['options'] == 'cache_reads=1'
            assert d['affinity'] == list(range(6))
            groups[label].append(statistics.median(d['ns'])/1000)
        timings[pins] = {k: {'runs_us': v, 'median_us': statistics.median(v)}
                         for k, v in groups.items()}
    summary = {
        'version': '0.3-perf14-20261213', 'status': 'local_candidate_validated',
        'ready_for_release': False, 'driver_sha256': driver, 'control_sha256': control,
        'cli_sha256': cli, 'libfuse_sha256': sha256(a.bundle/'lib/libfuse3.so.4'),
        'r13_driver_sha256': baseline, 'clone_8KiB_cache_reads_1': timings,
        'tests_including_failed_r13_default': tests,
        'scope': 'userspace, /dev temporary images, no deployment or publication',
        'limitations': ['short tmpfs clone timing only', 'no physical power loss or multi-device-model validation',
                        'full invalidation still linear for snapshots', 'concurrent writers need coordination']}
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
