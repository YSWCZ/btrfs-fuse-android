#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Validate r19 namespace cache evidence and archive the reviewed sources."""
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
    baseline = '23b07345de1d07250bbe5730b97aea5e0557b8715115071b1cea493bf9de62a0'
    assert driver == '14a04974530ea42e623c80b8c0ce09e79ce25ba1c660607872ebf50626f3c483'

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

    windows = {}
    for mem in (64, 256):
        for host, guest in ((3072, 1024), (2048, 1024), (2560, 1024), (3072, 1536), (2048, 1536), (1024, 1024)):
            pattern = f'screen-{mem}-*-{host}-{guest}'
            for path in root.glob(pattern):
                assert (path/'driver.log').read_text().count(f'LKL Btrfs read-ahead: {guest} KiB') == 5
            windows[f'{mem}-{host}-{guest}'] = group(pattern, 2, baseline, mem, host)
    timings, traces = {}, {}
    for label, digest in [('old', baseline), ('new', driver)]:
        for mode in ('0', '1', 'strict'):
            key = f'{mode}-{label}'
            d = checked('trace-'+key, digest)
            opts = 'cache_reads=1,entry_timeout=0,attr_timeout=0' if mode == 'strict' else 'cache_reads='+mode
            assert d['debug'] and d['batch']*len(d['samples_ns']) == 24 and d['options'] == opts
            assert d['hot_reads'] == (24 if label == 'old' or mode == '0' else 0)
            traces[key] = d['hot_reads']
            if mode == 'strict':
                continue
            for prefix, cpus, count in [('fixed', [4], 4), ('mixed', list(range(6)), 12)]:
                runs = sorted(root.glob(f'{prefix}-{mode}-*-{label}'), key=lambda f: int(f.name.split('-')[2]))
                rows = [checked(f.name, digest) for f in runs]
                assert len(rows) == count
                for row in rows:
                    assert row['affinity'] == cpus and row['options'] == opts
                    assert not row['debug'] and row['batch'] == 64 and len(row['samples_ns']) == 5
                    assert row['remount_and_offline']
                    assert row['cycle_us'] == statistics.median(row['samples_ns'])/64000
                values = [r['cycle_us'] for r in rows]
                timings[prefix+'-'+key] = {'median': statistics.median(values), 'runs': values}
                if prefix == 'mixed':
                    timings[prefix+'-'+key].update(first4=statistics.median(values[:4]),
                                                   later8=statistics.median(values[4:]))
        runs = sorted(root.glob(f'default-*-{label}'), key=lambda f: int(f.name.split('-')[1]))
        assert len(runs) == 8
        values = []
        for path in runs:
            row = checked(path.name, digest)
            assert row['affinity'] == list(range(6)) and not row['options'] and not row['debug']
            assert row['batch'] == 96 and len(row['samples_ns']) == 9 and row['remount_and_offline']
            assert row['cycle_us'] == statistics.median(row['samples_ns'])/96/1000
            values.append(row['cycle_us'])
        timings['default-'+label] = {'median': statistics.median(values), 'runs': values}
    print({k: round(v['median'], 2) for k, v in timings.items()}, traces)
    bench = json.loads((root/'bench.json').read_text())
    assert bench['remount_sha256_ok'] and all(v for v in bench.values() if isinstance(v, bool))
    tests = {k: checked(k) for k in ('options', 'mount', 'lifetime', 'protocol', 'single', 'strict',
                                     'pins', 'pins-strict', 'unchanged')}
    tests['base'] = checked('base', baseline)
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
        'version': '0.3-perf19-20261214', 'ready_for_release': False,
        'driver_sha256': driver, 'control_sha256': control, 'cli_sha256': cli,
        'libfuse_sha256': sha256(a.bundle/'lib/libfuse3.so.4'), 'r18_driver_sha256': baseline,
        'cycle_us': timings, 'hot_reads': traces, 'bench': bench,
        'r18_screening_only_2_runs': windows, 'tests': tests,
        'scope': 'ARM64 Android tmpfs, normal unmount only',
        'limitations': ['one host', 'variable default timings on CPUs 0-5',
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
