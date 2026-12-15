#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Summarize completed r10/r10p1 follow-up evidence without upgrading release status."""
import argparse
import hashlib
import json
from pathlib import Path

from release_common import write_json


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('results', type=Path)
    a = p.parse_args()
    root = a.results.resolve()
    driver = '5f4669820f42060fcadddcd23e9db4b85e50cf0f7d2c8beea9e8cfd2f34110f7'
    portable = '0fe60dafa682d3dbd7b50ce1726f59de3cebb96e282d92c5e8532c32b8f0a878'

    def passed(name):
        value = json.loads((root/name/'result.json').read_text())
        assert value['status'] == 'passed', (name, value.get('error'))
        assert value['driver_sha256'] == driver
        return value

    result = {'driver_sha256': driver, 'portable_libfuse_sha256': portable,
              'ready_for_release': False, 'stable_version_speedup_demonstrated': False,
              'lifetime': {}, 'soaks': {}, 'saturated': {}, 'acceptance': {}}
    soak_checks = {'initial_tree_synced', 'mixed_workers_and_snapshot_contents',
                   'full_manifest_normal_unmount_readonly_remount',
                   'offline_readonly_metadata_and_data_checksums'}
    for name in ('lifetime-128-default', 'lifetime-64-cache', 'portable-lifetime-64-large'):
        d = passed(name)
        result['lifetime'][name] = {
            'files_per_round': d['files_per_round'], 'rounds': len(d['rounds']),
            'memory_MiB': d['memory_MiB'],
            'reclaimed_nodes_per_round': [x['reclaimed']['nodes'] for x in d['rounds']],
            'reclaimed_RSS_MiB_per_round': [x['reclaimed']['VmRSS_KiB']/1024 for x in d['rounds']],
            'reclaimed_zero_ref_nodes_max': max(x['reclaimed']['zero_ref_nodes'] for x in d['rounds'])}
    for name in ('portable-raw-default-3600s', 'portable-cache-3600s'):
        d = passed(name)
        assert d['workload_seconds'] >= 3600
        assert soak_checks <= set(d['checks']), name
        assert len(d['counts']) == 4 and all(d['counts']) and d['snapshots'], name
        assert d['verified_manifest_files'] == 2*d['immutable_files']+64, name
        manifest = json.loads((root/name/'manifest.json').read_text())
        assert len(manifest) == d['verified_manifest_files'], name
        runtime = json.loads((root/name/'runtime.json').read_text())
        assert runtime['libfuse_sha256'] == portable
        samples = d['samples']
        last_half = [x for x in samples if x['elapsed_s'] >= d['workload_seconds']/2]
        observers = []
        for path in (root/name).glob('*inode-samples.jsonl'):
            observers += [json.loads(line) for line in path.read_text().splitlines()]
        good = [x for x in observers if x['consistent']]
        result['soaks'][name] = {
            'runtime': runtime, 'seconds': d['workload_seconds'], 'counts': d['counts'],
            'snapshots': len(d['snapshots']), 'verified_manifest_files': d['verified_manifest_files'],
            'fsync_p95_ms': d['fsync_p95_s']*1000, 'fsync_max_ms': d['fsync_max_s']*1000,
            'sampled_RSS_max_MiB': max(x['VmRSS_KiB'] for x in samples)/1024,
            'sampled_Swap_max_MiB': max(x['VmSwap_KiB'] for x in samples)/1024,
            'sampled_RSS_plus_Swap_max_MiB': max(x['VmRSS_KiB']+x['VmSwap_KiB'] for x in samples)/1024,
            'last_half_RSS_plus_Swap_range_MiB': [min(x['VmRSS_KiB']+x['VmSwap_KiB'] for x in last_half)/1024,
                                                  max(x['VmRSS_KiB']+x['VmSwap_KiB'] for x in last_half)/1024],
            'memory_after_manifest': d['memory_at_end'],
            'approximate_inode_observer_samples': len(observers), 'consistent_inode_samples': len(good),
            'consistent_inode_node_range': [min(x['nodes'] for x in good), max(x['nodes'] for x in good)] if good else None,
            'observation_note': 'Read-only, approximate samples; chain changes invalidate a sample. Check observer status files for partial coverage.'}
    for name in ('portable-tmpfs-saturated-600s', 'portable-raw-saturated-600s'):
        d = passed(name)
        assert d['libfuse_sha256'] == portable and d['workload_seconds'] >= 600
        assert {'complete_payload_before_unmount', 'readonly_remount_payload_sha256',
                'offline_readonly_data_checksums'} <= set(d['checks']), name
        # Early tmpfs run used this wording before it was clarified. Both mean
        # that fsync was called after each interval; neither proves power loss.
        assert {'fsync_after_every_write_interval', 'fsync_preserved_every_interval'} & set(d['checks']), name
        result['saturated'][name] = {k: d[k] for k in (
            'workload_seconds', 'rounds', 'total_MiB', 'total_MiB_s',
            'fsync_p95_s', 'fsync_max_s', 'intervals', 'checks')}
    for name in ('portable-acceptance-cache', 'portable-device-default',
                 'portable-identity-default', 'portable-identity-cache', 'mount-runtime-portable'):
        passed(name)
    retry = json.loads((root/'portable-acceptance-default-summary.json').read_text())
    assert retry['status'] == 'passed_with_environment_retry'
    assert retry['driver_sha256'] == driver and retry['libfuse_sha256'] == portable
    default = json.loads((root/retry['initial_result']).read_text())
    device = passed('portable-device-default')
    cache = passed('portable-acceptance-cache')
    assert default['driver_sha256'] == driver and default['status'] == 'failed'
    assert set(default['phases']) == {'crash', 'space', 'backup', 'background'}
    assert set(device['phases']) == {'device'}
    assert set(cache['phases']) == {'crash', 'space', 'backup', 'background', 'device'}
    for name, phases in (('default_with_environment_retry', {**default['phases'], **device['phases']}),
                         ('cache', cache['phases'])):
        assert len(phases['crash']['cycles']) == 6
        assert all(x['recovery_and_offline_data_checksums'] for x in phases['crash']['cycles'])
        result['acceptance'][name] = phases
    result['default_acceptance_environment_retry'] = retry
    interrupted = json.loads((root/'raw-default-3600s/result.json').read_text())
    recovery = json.loads((root/'raw-default-3600s/post-SIGTERM-verification.json').read_text())
    assert interrupted['status'] == 'failed' and recovery['status'] == 'passed'
    assert recovery['interrupted_soak_counted_as_hour'] is False
    result['interrupted_raw_soak'] = {
        'status': 'interrupted_not_counted_as_hour',
        'elapsed_total_s': interrupted['elapsed_total_s'], 'recovery': recovery}
    result['status'] = 'followup_checks_passed_with_known_backup_blocker'
    result['known_blocker'] = {
        'issue': 'stat reports colliding inode numbers across subvolumes; tar can restore wrong hardlinks',
        'reproduction': 'stat-identity-repro/result.json',
        'fixed_candidate': 'r11; validation recorded separately; do not inherit r10 timings'}
    result['remaining'] = ['cross-device Android validation and real power-loss tests',
                           'longer saturation and larger workloads than this bounded run',
                           'experimental cache remains opt-in; no production deployment in this task']
    write_json(root/'summary.json', result)
    # Bind the conclusion to the exact evidence bytes. Failed and partial runs
    # remain in the manifest, so later packaging cannot silently omit them.
    evidence = {}
    for path in sorted(root.rglob('*')):
        if path.is_file() and path.suffix in ('.json', '.jsonl', '.log', '.py') and path.name != 'evidence-sha256.json':
            evidence[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    write_json(root/'evidence-sha256.json', evidence)
    print(json.dumps(result, indent=2))


if __name__ == '__main__': main()
