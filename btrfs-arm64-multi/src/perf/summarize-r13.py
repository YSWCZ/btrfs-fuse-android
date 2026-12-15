#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Validate r13 management/recovery evidence and archive the reviewed sources."""
import argparse
import hashlib
import json
from pathlib import Path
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
    driver = sha256(a.bundle/'libexec/lklfuse')
    control = sha256(a.bundle/'lib/libbtrfs-control.so')
    cli = sha256(a.bundle/'libexec/btrfs')
    tests = {}
    required = ['acceptance-default-reviewed', 'acceptance-cache-reviewed',
                'low-memory-cache', 'data-container-final-cli', 'data-container-cache',
                'final-cli/data-container-strict', 'managed-show', 'runtime-final',
                'final-cli/stat-default', 'final-cli/stat-cache', 'final-cli/stat-strict',
                'final-cli/inode-default', 'final-cli/inode-cache', 'soak-cache-300s']
    for name in required:
        d = json.loads((root/name/'result.json').read_text())
        assert d['status'] == 'passed' and d['driver_sha256'] == driver, name
        if 'control_sha256' in d:
            assert d['control_sha256'] == control, name
        tests[name] = d
    assert tests['managed-show']['cli_sha256'] == cli
    for name in ('acceptance-default-reviewed', 'acceptance-cache-reviewed'):
        assert set(tests[name]['phases']) == {'crash', 'space', 'backup', 'background', 'device'}
        assert len(tests[name]['phases']['crash']['cycles']) == 6
    rows = tests['low-memory-cache']['rounds']
    assert len(rows) == 4 and all(x['reclaimed']['nodes'] <= 2 and
                                 not x['reclaimed']['zero_ref_nodes'] for x in rows)
    soak = tests['soak-cache-300s']
    assert soak['workload_seconds'] >= 300 and soak['verified_manifest_files'] == 2112
    faults = json.loads((root/'fd-reserve-r13/result.json').read_text())
    assert faults['status'] == 'passed' and faults['production_driver_sha256'] == driver
    assert len(faults['modes']) == 6
    management = json.loads((root/'management-cache.json').read_text())
    assert management['driver_sha256'] == driver and len(management['checks']) == 11
    notifications = json.loads((root/'cache-failures.json').read_text())
    assert [x['driver_status'] for x in notifications] == [0, 1]
    ordinary = json.loads((root/'ordinary-stat.json').read_text())
    assert ordinary['status'] == 'passed'
    failures = {}
    for path in root.rglob('result.json'):
        d = json.loads(path.read_text())
        if d.get('status') == 'failed':
            failures[str(path.relative_to(root))] = d.get('error', d.get('traceback', 'see log'))
    summary = {
        'version': '0.3-perf13-20261212', 'status': 'local_candidate_validated',
        'ready_for_release': False, 'driver_sha256': driver, 'control_sha256': control,
        'cli_sha256': cli, 'libfuse_sha256': sha256(a.bundle/'lib/libfuse3.so.4'),
        'final_tests': tests, 'startup_faults': faults, 'management_cache': management,
        'cache_notification_faults': notifications, 'ordinary_stat': ordinary,
        'preserved_failed_or_interrupted_results': failures,
        'soak_cli_variant': 'r13 driver and control with pre-r13 CLI; final rebuilt CLI separately validated',
        'r12_long_tests_inherited': False,
        'remaining': ['longer sustained tests on the final delivered bundle',
                      'real power-loss and additional Android devices',
                      'larger low-memory working sets can still return ENOMEM',
                      'no controlled throughput or RSS speedup demonstrated'],
        'scope': {'userspace_only': True, 'test_images_directory': '/dev',
                  'test_partition_sda21_used': False, 'native_project_modified': False,
                  'old_cli_automatically_probed_unrelated_host_mount_and_device_metadata': True,
                  'actual_data_volume_written': False, 'deployed': False, 'pushed': False}}
    write_json(a.output, summary)
    write_json(root/'summary.json', summary)
    source = Path(__file__).resolve().parents[1]
    snapshot = root/'source-snapshot'
    selected = [*source.glob('*.c'), *source.glob('*.h'), source/'Makefile',
                source/'btrfs-progs-6.14.patch', *source.joinpath('perf').glob('*.py'),
                *source.joinpath('perf').glob('*.sh'), *source.joinpath('perf').glob('*.c'),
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
