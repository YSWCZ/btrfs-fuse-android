#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Check and summarize the frozen r11 candidate's completed local evidence."""
import argparse
import json
from pathlib import Path

from release_common import write_json


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('results', type=Path)
    args = parser.parse_args()
    root = args.results.resolve()
    runtime = json.loads((root/'runtime.json').read_text())
    assert runtime['driver_sha256'] == 'c1c45e68c058aecb8e5d82429fde5f6517d40098d4b2db7a821645c7909dff09'
    assert runtime['control_sha256'] == '3b6b5cafe6886b3436e91767824e14cfd02c1f9c7b97ed40285aaa1dc4b84b7a'
    assert runtime['libfuse_sha256'] == '0fe60dafa682d3dbd7b50ce1726f59de3cebb96e282d92c5e8532c32b8f0a878'

    def read(name):
        return json.loads((root/name).read_text())

    def passed(name):
        data = read(name+'/result.json')
        assert data['status'] == 'passed', (name, data.get('error'))
        assert data['driver_sha256'] == runtime['driver_sha256'], name
        return data

    result = {'version': '0.3-perf11-20261212', 'runtime': runtime,
              'ready_for_release': False, 'stable_version_speedup_demonstrated': False,
              'soaks': {}, 'acceptance': {}, 'lifetime': {}}
    for suffix in ('default', 'cache', 'strict'):
        stat = passed('stat-'+suffix+'-reviewed')
        assert 'tar_roundtrip_keeps_three_contents_and_each_hardlink_pair' in stat['checks']
        assert 'cp_archive_keeps_three_contents_and_each_hardlink_pair' in stat['checks']
        passed('identity-'+suffix+'-reviewed')
    for name in ('acceptance-default', 'acceptance-cache'):
        data = passed(name)
        phases = data['phases']
        assert set(phases) == {'crash', 'space', 'backup', 'background', 'device'}
        assert len(phases['crash']['cycles']) == 6
        assert all(row['recovery_and_offline_data_checksums'] for row in phases['crash']['cycles'])
        result['acceptance'][name] = phases
    for name in ('cache-3600s', 'default-3600s', 'raw-default-300s'):
        data = passed(name)
        required = 300 if name.startswith('raw-') else 3600
        assert data['requested_seconds'] == required and data['workload_seconds'] >= required
        assert {'initial_tree_synced', 'mixed_workers_and_snapshot_contents',
                'full_manifest_normal_unmount_readonly_remount',
                'offline_readonly_metadata_and_data_checksums'} <= set(data['checks'])
        manifest = read(name+'/manifest.json')
        assert len(manifest) == data['verified_manifest_files'] == 2*data['immutable_files']+64
        samples = data['samples']
        last_half = [row for row in samples if row['elapsed_s'] >= data['workload_seconds']/2]
        observer_file = root/name/'inode-samples.jsonl'
        observed = [json.loads(line) for line in observer_file.read_text().splitlines()] if observer_file.exists() else []
        good = [row for row in observed if row['consistent']]
        result['soaks'][name] = {
            'backend': data['backend'], 'options': data['options'],
            'seconds': data['workload_seconds'], 'counts': data['counts'],
            'snapshots': len(data['snapshots']), 'manifest_files': len(manifest),
            'fsync_p95_ms': data['fsync_p95_s']*1000, 'fsync_max_ms': data['fsync_max_s']*1000,
            'sampled_RSS_max_MiB': max(row['VmRSS_KiB'] for row in samples)/1024,
            'sampled_Swap_max_MiB': max(row['VmSwap_KiB'] for row in samples)/1024,
            'last_half_RSS_plus_Swap_range_MiB': [
                min(row['VmRSS_KiB']+row['VmSwap_KiB'] for row in last_half)/1024,
                max(row['VmRSS_KiB']+row['VmSwap_KiB'] for row in last_half)/1024],
            'memory_after_manifest': data['memory_at_end'],
            'partial_observer_samples': len(observed), 'consistent_observer_samples': len(good),
            'observed_node_range': [min(row['nodes'] for row in good), max(row['nodes'] for row in good)] if good else None,
            'observer_note': 'Partial, approximate read-only coverage; concurrent table changes invalidate samples.'}
    data = passed('raw-saturated-600s')
    assert data['libfuse_sha256'] == runtime['libfuse_sha256'] and data['workload_seconds'] >= 600
    assert {'fsync_after_every_write_interval', 'complete_payload_before_unmount',
            'readonly_remount_payload_sha256', 'offline_readonly_data_checksums'} <= set(data['checks'])
    result['raw_saturated'] = {key: data[key] for key in (
        'workload_seconds', 'rounds', 'total_MiB', 'total_MiB_s', 'fsync_p95_s', 'fsync_max_s', 'intervals')}
    for name in ('lifetime-64-8192', 'lifetime-128-16384'):
        data = passed(name)
        assert len(data['rounds']) == 4
        assert all(row['reclaimed']['nodes'] <= 2 and row['reclaimed']['zero_ref_nodes'] == 0 for row in data['rounds'])
        result['lifetime'][name] = {
            'memory_MiB': data['memory_MiB'], 'files_per_round': data['files_per_round'],
            'reclaimed_nodes': [row['reclaimed']['nodes'] for row in data['rounds']]}
    recovery = read('low-memory-recovery/result.json')
    assert recovery['status'] == 'recovered_all_16384_files'
    assert recovery['offline_readonly_metadata_and_data_checksums']
    result['low_memory_limitation'] = recovery
    local = read('control-stat-local.json')
    assert local['status'] == 'passed' and local['control_sha256'] == runtime['control_sha256']
    assert passed('mount-runtime')['libfuse_sha256'] == runtime['libfuse_sha256']
    management = read('cache-management.json')
    assert management['driver_sha256'] == runtime['driver_sha256'] and len(management['checks']) == 11
    faults = read('cache-failures.json')
    assert len(faults) == 2
    assert all(row['ioctl_EIO'] and row['sentinel_consumed'] for row in faults)
    assert faults[0]['pre_rejected_and_retry_ok'] and faults[1]['post_disconnected_before_reply']
    suite = read('short-suite.json')
    failed = [row for row in suite['cases'] if row['returncode']]
    assert len(failed) == 1 and failed[0]['name'] == 'lifetime-64-cache'
    integrity = json.loads((root/'integrity-console.log').read_text())
    assert all(integrity[key] for key in ('clean_remount_ok', 'clean_offline_check_ok',
                                        'corrupt_read_eio', 'driver_checksum_error', 'corrupt_offline_check_rejected'))
    result['status'] = 'bounded_checks_passed_with_documented_memory_limit'
    result['limitations'] = ['64 MiB guest/16384 files returned ENOMEM; recovered data at 128 MiB, not a passed 64 MiB test',
                            'No controlled version speed comparison; paced mixed tests are reliability evidence',
                            'One device, process-crash recovery only; real power-loss and more Android devices remain',
                            'Host inode IDs are mount-local and may change after lookup references are reclaimed or remount',
                            'cache_reads remains opt-in; no production deployment or remote publication']
    write_json(root/'summary.json', result)
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
