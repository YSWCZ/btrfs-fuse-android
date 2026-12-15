#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Validate r21 subvolume deletion evidence and archive the reviewed sources."""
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
    baseline = '5cbf4a24bc5a884b98584fd22d12f2cc79b0c3c8d8047109193e05822fcd0f81'
    assert driver == '4c30ff140ab6383b0b46708829a454b73ea3b10103c9bf5dbd73f9d76389a082'

    def checked(name, digest=driver):
        d = json.loads((root/name/'result.json').read_text())
        assert d['driver_sha256'] == digest, name
        if digest == baseline:
            assert d['status'] == 'stale_positive' and d['stale'] == [f'vol{i}' for i in range(12)]
        else:
            assert d['status'] == 'passed', name
        return d

    timings, traces = {}, {}
    for mode in (0, 1):
        opts = 'cache_reads=1' if mode else ''
        for label, digest in [('old', baseline), ('new', driver)]:
            for pins in (0, 4096):
                runs = sorted(root.glob(f'delete-{mode}-{pins}-*-{label}'))
                assert len(runs) == 4
                values = []
                for path in runs:
                    row = checked(path.name, digest)
                    assert row['affinity'] == list(range(6)) and row['options'] == opts
                    assert not row['debug'] and row['pins'] == pins and len(row['samples_ns']) == 12
                    assert row['remount_and_offline']
                    assert row['median_ms'] == statistics.median(row['samples_ns'])/1e6
                    values.append(row['median_ms'])
                timings[f'{mode}-{pins}-{label}'] = {'median': statistics.median(values), 'runs': values}
            name = f'trace-{mode}-{label}'
            d = checked(name, digest)
            assert d['debug'] and d['options'] == opts and d['pins'] == 128
            assert d['inode_notices'] == (48 if label == 'new' else 3456)
            assert d['entry_notices'] == (12 if label == 'new' else 0)
            assert d['hot_reads'] == (0 if mode and label == 'new' else 12)
            traces[name] = d
        for prefix in ('delete-edges', 'held-edges'):
            for ttl in (0, 60):
                name = f'{prefix}-{mode}-{ttl}'
                d = checked(name)
                assert d['options'] == f'cache_reads={mode},entry_timeout={ttl},attr_timeout={ttl},negative_timeout=60'
                assert d['concurrent_checks'] == 96 and d['recreated'] == 24
                assert d['remount_and_offline'] and not d['stale']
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
    for prefix, opts in [('probe-default-', ''), ('probe-', 'cache_reads=1,entry_timeout=60,attr_timeout=60')]:
        for label, digest in [('old', baseline), ('new', driver)]:
            name = prefix+label
            meta = json.loads((root/name/'image.json').read_text())
            assert meta['options'] == opts and meta['driver_sha256'] == digest
            rows = json.loads((root/name/'probe.json').read_text())
            assert [r['i'] for r in rows] == [0, 1, 2]
            for row in rows:
                assert row['ret'] == 0 and not row['listed']
                assert row['visible'] == row['child'] == row['child_after'] == (label == 'old')
                assert (row['recreated'] == row['old']) == (label == 'old')
            traces[name] = rows
    held = json.loads((root/'held/probe.json').read_text())
    assert len(held) == 3 and all(r['old_fd_read'] == 'old' for r in held)
    assert held[2]['again'] == -1 and held[2]['again_errno'] == 2
    traces['held'] = held
    race = checked('race')
    assert race['inode_notices'] == 13 and race['enosys'] == 3 and race['remount_and_offline']
    traces['race'] = race
    bench = json.loads((root/'bench.json').read_text())
    assert bench['remount_sha256_ok'] and all(v for v in bench.values() if isinstance(v, bool))
    tests = {k: checked(k) for k in ('options', 'mount', 'lifetime', 'protocol', 'single', 'strict',
                                     'pins', 'pins-strict', 'unchanged')}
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
    summary = {
        'version': '0.3-perf21-20261214', 'ready_for_release': False,
        'driver_sha256': driver, 'control_sha256': control, 'cli_sha256': cli,
        'libfuse_sha256': sha256(a.bundle/'lib/libfuse3.so.4'), 'r20_driver_sha256': baseline,
        'delete_ms': timings, 'traces': traces, 'bench': bench,
        'tests': tests,
        'scope': 'ARM64 Android tmpfs, normal unmount only',
        'limitations': ['one host', 'short tmpfs measurements on CPUs 0-5',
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
