#!/usr/bin/env python3
"""Validate r12 evidence, keeping prototype and historical results separate."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import shutil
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
    driver_hash = sha256(a.bundle/'libexec/lklfuse')
    required = ['final-64-default', 'final-64-cache', 'final-64-cache-held',
                'final-128-default-held', 'stat-default', 'stat-cache', 'stat-strict',
                'inode-default', 'inode-cache', 'mmap-default', 'mmap-cache',
                'backup', 'background', 'runtime']
    tests, matrix = {}, []
    for name in required:
        data = json.loads((root/name/'result.json').read_text())
        assert data['driver_sha256'] == driver_hash, name
        assert data['status'] == 'passed', name
        tests[name] = data
        if name.startswith('final-'):
            rows = data['rounds']
            assert len(rows) == (2 if data['memory_MiB'] == 128 else 4)
            assert all(x['reclaimed']['nodes'] <= 2 and
                       x['reclaimed']['opens'] == 0 and
                       x['reclaimed']['zero_ref_nodes'] == 0 for x in rows)
            log = (root/name/'driver.log').read_text()
            assert 'page allocation failure' not in log and 'Out of memory' not in log
            capacities = list(map(int, re.findall(r'guest fd table reserved for (\d+) descriptors', log)))
            assert len(capacities) == 2
            assert all(x == data['memory_MiB']*512 for x in capacities)
            matrix.append({'name': name, 'memory_MiB': data['memory_MiB'],
                           'files_per_round': data['files_per_round'], 'rounds': len(rows),
                           'hold_all_lookup_references': data['hold_lookup_references'],
                           'options': data['options'], 'reserved_slots': capacities[0],
                           'maximum_observed_nodes': max(x['scanned']['nodes'] for x in rows),
                           'maximum_observed_guest_fd': max(x['scanned']['max_guest_fd'] for x in rows),
                           'reclaimed_nodes': [x['reclaimed']['nodes'] for x in rows],
                           'status': 'passed'})
    management = json.loads((root/'management-cache.json').read_text())
    assert management['driver_sha256'] == driver_hash and len(management['checks']) == 11
    tests['management-cache'] = management
    baselines = {}
    for name in ('baseline-r11-64-cache', 'baseline-r11-64-cache-held'):
        baselines[name] = json.loads((root/name/'result.json').read_text())
        assert baselines[name]['status'] == 'passed'
        assert baselines[name]['driver_sha256'] != driver_hash
    summary = {
        'version': '0.3-perf12-20261212', 'status': 'local_candidate_validated',
        'ready_for_release': False, 'driver_sha256': driver_hash,
        'control_sha256': sha256(a.bundle/'lib/libbtrfs-control.so'),
        'libfuse_sha256': sha256(a.bundle/'lib/libfuse3.so.4'),
        'low_memory_matrix': matrix, 'final_runtime_tests': tests,
        'r11_current_baselines': baselines,
        'historical_failure': {
            'path': 'historical-r11-failure', 'status': 'failed_ENOMEM',
            'allocation_order': 6, 'requested_contiguous_KiB': 256,
            'free_KiB': 4352, 'largest_free_block_KiB': 128,
            'not_reproduced_in_current_r11_baselines': True},
        'prototype': {'path': 'lifetime-64-cache', 'version_label': 'r11_plus_reserve',
                      'driver_sha256': '801b5ccd92596e62c53c6c57c6fc1445f2c89722fbd4f451373b6080aa05acbe',
                      'counted_in_final_matrix': False},
        'limitations': ['reservation does not reduce inode/dentry/O_PATH memory costs',
                        'larger working sets can still return ENOMEM',
                        'no controlled throughput or RSS improvement established',
                        'fallback allocation path not fault-injected',
                        'no real power-loss or additional Android-device validation',
                        'r11 long tests are not r12 evidence'],
        'scope': {'userspace_only': True, 'test_images_directory': '/dev',
                  'NewData_accessed': False, 'native_project_modified': False,
                  'deployed': False, 'pushed': False}}
    write_json(a.output, summary)
    write_json(root/'summary.json', summary)
    source = Path(__file__).resolve().parents[1]
    snapshot = root/'source-snapshot'
    selected = [*source.glob('*.c'), *source.glob('*.h'), source/'Makefile',
                *source.joinpath('perf').glob('*.py'), *source.joinpath('perf').glob('*.sh'),
                *source.joinpath('perf').glob('*.c'), *source.parent.glob('*.md')]
    for original in selected:
        relative = original.relative_to(source.parent)
        target = snapshot/relative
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
                      'archive_sha256': sha256(a.archive), 'final_low_memory_rounds':
                      sum(x['rounds'] for x in matrix)}, indent=2))


if __name__ == '__main__':
    main()
