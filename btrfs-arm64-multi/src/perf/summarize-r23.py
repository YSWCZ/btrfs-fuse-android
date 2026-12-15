#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Validate r23 file flags evidence and archive the reviewed sources."""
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
    baseline = '50ff6732861695e0c73a895b5110d4e25409a5bb07440cf0cfa65aea7cf83b8b'
    assert driver == '00b6185837e854c736175047b8845e5e7e8639bc5b2933439cae040fbb20d612'

    def checked(name, digest=driver):
        d = json.loads((root/name/'result.json').read_text())
        assert d['driver_sha256'] == digest and d['status'] == 'passed', name
        return d

    def check_flags(name, digest, opts, mode):
        d = checked(name, digest)
        assert d['debug'] and d['options'] == opts and d['pins'] == 128
        assert d['remount_and_offline'] and d['readonly_errno'] == 30
        assert d['dirty_alias'] and d['renamed_during_flush'] and d['directory_flags'] == 64
        assert d['target_writes'] == 1 and d['unrelated_writes'] == int(digest == baseline)
        assert d['inode_notices'] == (24 if digest == driver else 3144)
        assert not d['entry_notices'] and len(d['samples_ns']) == 12
        assert d['hot_reads'] == (0 if mode and digest == driver else 12)
        traces[name] = d

    timings, traces = {}, {}
    for mode in (0, 1):
        opts = 'cache_reads=1' if mode else ''
        for label, digest in [('old', baseline), ('new', driver)]:
            for pins in (0, 4096):
                runs = sorted(root.glob(f'flags-{mode}-{pins}-*-{label}'))
                assert len(runs) == 4
                values = []
                for path in runs:
                    row = checked(path.name, digest)
                    assert row['affinity'] == list(range(6)) and row['options'] == opts
                    assert not row['debug'] and row['pins'] == pins and len(row['samples_ns']) == 12
                    assert row['remount_and_offline'] and row['readonly_errno'] == 30
                    assert row['median_ms'] == statistics.median(row['samples_ns'])/1e6
                    values.append(row['median_ms'])
                timings[f'{mode}-{pins}-{label}'] = {'median': statistics.median(values), 'runs': values}
            check_flags(f'trace-{mode}-{label}', digest, opts, mode)
            for kind in ('cold', 'move'):
                name = f'{kind}-{mode}-{label}'
                d = checked(name, digest)
                assert d['options'] == f'cache_reads={mode},attr_timeout=60,entry_timeout=60'
                assert d['parent_size_before'] > 0 and d['parent_size_after'] == 0
                assert d['remount_and_offline'] and d['moved_during_flush'] == (kind == 'move')
                assert d['entry_notices'] == int(kind == 'move')
                assert d['inode_notices'] == {'cold': 3, 'move': 5}[kind]
                assert d['hot_reads'] == (0 if mode else 1)
                traces[name] = d
        name = f'id-{mode}'
        d = checked(name)
        assert d['by_id'] and not d['stale'] and d['remount_and_offline']
        assert d['inode_notices'] == 36 and d['entry_notices'] == 12 and d['options'] == opts
        assert d['hot_reads'] == (0 if mode else 12)
        traces[name] = d
        for ttl in (0, 60):
            extra = f'cache_reads={mode},entry_timeout={ttl},attr_timeout={ttl},negative_timeout=60'
            check_flags(f'flags-edges-{mode}-{ttl}', driver, extra, mode)
            name = f'delete-edges-{mode}-{ttl}'
            d = checked(name)
            assert d['options'] == f'cache_reads={mode},entry_timeout={ttl},attr_timeout={ttl},negative_timeout=60'
            assert d['concurrent_checks'] == 96 and d['recreated'] == 24
            assert d['remount_and_offline'] and not d['stale']
            assert not d['by_id'] and d['inode_notices'] == 48 and d['entry_notices'] == 12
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
    race = checked('race')
    assert race['inode_notices'] == 13 and race['enosys'] == 3 and race['remount_and_offline']
    traces['race'] = race
    bench = json.loads((root/'bench.json').read_text())
    assert bench['remount_sha256_ok'] and all(v for v in bench.values() if isinstance(v, bool))
    tests = {k: checked(k) for k in ('options', 'mount', 'lifetime128', 'lifetime8192', 'protocol', 'single', 'strict',
                                     'pins', 'pins-strict', 'unchanged')}
    assert tests['options']['guest_kib']['default'] == 1024
    assert tests['pins']['extra_ids'] == tests['pins-strict']['extra_ids'] == 0
    assert tests['unchanged']['options'] == 'guest_readahead_kb=0'
    assert 'LKL Btrfs read-ahead' not in (root/'unchanged/driver.log').read_text()
    assert tests['options']['windows_kib']['default'] == 3072
    for name, mem, count in [('lifetime128', 128, 16384), ('lifetime8192', 64, 8192)]:
        d = tests[name]
        assert d['memory_MiB'] == mem and d['files_per_round'] == count
        assert len(d['rounds']) == 2 and d['hold_lookup_references']
        for row in d['rounds']:
            assert row['scanned']['nodes'] >= count and row['reclaimed']['nodes'] == 1
    incomplete = json.loads((root/'lifetime/incomplete.json').read_text())
    partial = json.loads((root/'lifetime/status.json').read_text())
    assert partial['driver_sha256'] == driver and partial['memory_MiB'] == 64
    assert partial['files_per_round'] == 16384 and len(partial['rounds']) == 1
    assert incomplete['status'] == 'incomplete' and not incomplete['remount_and_offline']
    assert incomplete['test_session_exit'] == 143 and incomplete['disconnected_mount_removed']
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
        'version': '0.3-perf23-20261214', 'ready_for_release': False,
        'driver_sha256': driver, 'control_sha256': control, 'cli_sha256': cli,
        'libfuse_sha256': sha256(a.bundle/'lib/libfuse3.so.4'), 'r22_driver_sha256': baseline,
        'setflags_ms': timings, 'traces': traces, 'bench': bench,
        'tests': tests,
        'incomplete_lifetime_64MiB_16384': incomplete,
        'scope': 'ARM64 Android tmpfs, one interrupted test session with exit 143',
        'limitations': ['one host', 'short tmpfs measurements on CPUs 0-5',
                        'directory fsync stalled in 64 MiB guest with 16384 pinned files',
                        'no intentional interruption or power loss tests', 'no deployment or publication']}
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
    print(json.dumps({'evidence_verified': True, 'incomplete_tests': 1, 'evidence_entries': len(hashes),
                      'archive_sha256': sha256(a.archive)}, indent=2))


if __name__ == '__main__':
    main()
