#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Validate r26 hard-link reply and release evidence and archive the reviewed sources."""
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
    baseline = 'df8732e3c62915b5331ba605c490a6d34ec1e1ee4af6a72bbd5aaf6988b68934'
    assert driver == '692ba9292491272624e766211d067e9ab8ea9edd8e1da61e754cc30f8ba428ca'

    def checked(name, digest=driver):
        d = json.loads((root/name/'result.json').read_text())
        assert d['driver_sha256'] == digest and d['status'] == 'passed', name
        return d

    timings, traces = {}, {}
    for label, digest in [('old', baseline), ('new', driver)]:
        timings[label] = []
        for repeat in range(3):
            d = checked(f'cost-{label}-{repeat}', digest)
            assert d['remount_and_offline'] and len(d['samples_ns']) == 9
            assert d['batch'] == 256
            assert d['link_us'] == statistics.median(d['samples_ns'][1:])/256/1000
            timings[label].append(d)
    probe = checked('probe', sha256(a.results.parent/'sync-probe/libexec/lklfuse'))
    management = checked('management', probe['driver_sha256'])
    assert management['production_sha256'] == driver
    assert [row['case'] for row in management['cases']] == ['success', 'failure', 'concurrent', 'reverse']
    assert all(row['remount_and_offline'] for row in management['cases'])
    assert probe['production_sha256'] == driver and len(probe['cases']) == 8
    for case in probe['cases']:
        assert case['remount_and_offline']
        mem, count, fault = case['case'].split('-')
        calls = case['steps']
        errors = [op for step in calls for op, fd, ret in step if int(ret) < 0]
        assert errors == ([] if fault == 'ok' else [fault])
        syncs = sum(op == 'syncfs' for step in calls for op, fd, ret in step)
        assert syncs == int(int(count) >= int(mem)*256) + int(fault == 'syncfs')
    for mode in (0, 1):
        name = f'flags-{mode}'
        d = checked(name)
        assert d['dirty_alias'] and d['renamed_during_flush'] and d['readonly_errno'] == 30
        assert d['target_writes'] == 1 and not d['unrelated_writes']
        assert d['inode_notices'] == 24 and d['remount_and_offline']
        assert d['hot_reads'] == (0 if mode else 12)
        traces[name] = d
        name = f'delete-{mode}'
        d = checked(name)
        assert d['concurrent_checks'] == 96 and not d['stale'] and d['remount_and_offline']
        traces[name] = d
        for name in (f'concurrent-{mode}', f'strict-negative-{mode}'):
            d = checked(name)
            assert d['entry_notices'] == 12 and not d['missing'] and d['remount_and_offline']
            assert 'negative_timeout=60' in d['options']
            if name.startswith('concurrent'):
                assert d['concurrent_checks'] == 128
            traces[name] = d
        d = checked(f'namespace-{mode}')
        # The kernel may split a single 256 KiB read across requests.
        log = (root/f'namespace-{mode}/driver.log').read_text()
        window = log[log.index('opcode: CREATE ', log.index('opcode: READ ')):log.index('opcode: MKDIR ')]
        reads = re.findall(r'unique: (\d+), opcode: READ \(15\)', window)
        replies = dict(re.findall(r'unique: (\d+), success, outsize: (\d+)', window))
        assert len(reads) == d['hot_reads'] and d['remount_and_offline']
        d['hot_bytes'] = sum(int(replies[unique])-16 for unique in reads)
        assert d['hot_bytes'] == (0 if mode else 24 * 256 * 1024)
        traces[f'namespace-{mode}'] = d
    bench = json.loads((root/'bench.json').read_text())
    assert bench['remount_sha256_ok'] and all(v for v in bench.values() if isinstance(v, bool))
    tests = {k: checked(k) for k in ('options', 'mount', 'pressure-0', 'pressure-1', 'protocol', 'single', 'strict',
                                     'pins', 'pins-strict', 'unchanged')}
    assert tests['options']['guest_kib']['default'] == 1024
    assert tests['pins']['extra_ids'] == tests['pins-strict']['extra_ids'] == 0
    assert tests['unchanged']['options'] == 'guest_readahead_kb=0'
    assert 'LKL Btrfs read-ahead' not in (root/'unchanged/driver.log').read_text()
    assert tests['options']['windows_kib']['default'] == 3072
    for mode in (0, 1):
        d = tests[f'pressure-{mode}']
        assert d['memory_MiB'] == 64 and d['files_per_round'] == 16384
        assert d['options'] == f'cache_reads={mode}'
        assert len(d['rounds']) == 2 and d['hold_lookup_references']
        assert 'readonly_remount_and_offline_data_checksums' in d['checks']
        for row in d['rounds']:
            assert row['created']['nodes'] >= 16384 and row['scanned']['nodes'] >= 16384
            assert row['reclaimed']['nodes'] <= d['baseline']['nodes'] + 1
            assert row['reclaimed']['opens'] == row['reclaimed']['zero_ref_nodes'] == 0
            assert row['directory_sync_ns'] > 0
        for test in ('backup', 'stat-identity', 'inode-identity', 'data-container', 'clone-cache', 'edges', 'snap'):
            name = f'{test}-{mode}'
            tests[name] = checked(name)
            assert tests[name]['options'] == f'cache_reads={mode}'
        assert set(tests[f'backup-{mode}']['phases']) == {'backup'}
    for mode in ('0', '1', 'zero'):
        d = json.loads((root/f'cache-{mode}.json').read_text())
        assert d['driver_sha256'] == driver and len(d['checks']) == 13
        tests[f'cache-{mode}'] = d
    links = {}
    for mode in (0, 1):
        name = f'link-{mode}'
        links[name] = checked(name)
        assert links[name]['remount_and_offline']
        assert links[name]['errors'] == [17, 1, 18, 30]
        name = f'link-probe-{mode}'
        links[name] = checked(name, sha256(a.results.parent/'link-probe-final/libexec/lklfuse'))
        assert links[name]['production_sha256'] == driver
        assert len(links[name]['guest_calls']) == 48
        for row in links[name]['guest_calls']:
            assert row[row.index(['linkat', '0'])+1:] == [['fstat', '0']]
        for kind in ('hardlink-cache', 'hardlink-mmap'):
            name = f'{kind}-{mode}'
            links[name] = checked(name)
    old_link = checked('link-old', sha256(a.results.parent/'old-link-probe/libexec/lklfuse'))
    assert old_link['production_sha256'] == baseline and len(old_link['guest_calls']) == 48
    for row in old_link['guest_calls']:
        assert row[row.index(['linkat', '0'])+1:] == [['fstatat', '0']]
    links['baseline'] = old_link
    summary = {
        'version': '0.3-perf26-20261215', 'ready_for_release': True,
        'release_channel': 'prerelease', 'ready_for_stable_release': False,
        'driver_sha256': driver, 'control_sha256': control, 'cli_sha256': cli,
        'libfuse_sha256': sha256(a.bundle/'lib/libfuse3.so.4'), 'r25_driver_sha256': baseline,
        'hardlink_cost': timings, 'hardlinks': links, 'probe': probe, 'management_sync': management, 'traces': traces, 'bench': bench,
        'tests': tests,
        'scope': 'ARM64 Android tmpfs, normal unmount only',
        'limitations': ['one host', 'three short runs per version with scheduling variation, no stable throughput claim',
                        'heuristic thresholds, no guarantee against guest memory exhaustion',
                        'no intentional interruption or power loss tests', 'no deployment, experimental release only']}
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
    print(json.dumps({'evidence_verified': True, 'incomplete_tests': 0, 'evidence_entries': len(hashes),
                      'archive_sha256': sha256(a.archive)}, indent=2))


if __name__ == '__main__':
    main()
