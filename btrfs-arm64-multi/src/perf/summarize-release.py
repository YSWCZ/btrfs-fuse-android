#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Summarize completed release checks; incomplete work never counts as a pass."""
import argparse
import json
from pathlib import Path

from release_common import sha256, write_json


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--bundle', type=Path, required=True)
    p.add_argument('--results', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    a = p.parse_args()
    driver = sha256(a.bundle/'libexec/lklfuse')
    checks, blockers = {}, []

    def read(name):
        path = a.results/name/'result.json'
        if not path.is_file():
            return {'status': 'incomplete'}
        result = json.loads(path.read_text())
        if result.get('driver_sha256') != driver:
            return {'status': 'wrong_driver', 'observed': result.get('driver_sha256')}
        return result

    for name in ('acceptance-default-mountinfo', 'acceptance-cache'):
        r = read(name)
        phases = r.get('phases', {})
        complete = (r['status'] == 'passed'
                    and set(phases) == {'crash', 'space', 'backup', 'background', 'device'}
                    and len(phases.get('crash', {}).get('cycles', [])) >= 6)
        checks[name] = {'status': 'passed' if complete else (
                            'invalid_evidence' if r['status'] == 'passed' else r['status']),
                        'phases': list(phases)}
        if not complete:
            blockers.append(name + ': not fully passed')

    for phase in ('crash', 'space'):
        name = 'acceptance-default-persistent-'+phase
        r = read(name)
        complete = (r['status'] == 'passed' and set(r.get('phases', {})) == {phase})
        if phase == 'crash':
            complete = complete and len(r.get('phases', {}).get('crash', {}).get('cycles', [])) >= 6
        checks[name] = {'status': 'passed' if complete else (
                            'invalid_evidence' if r['status'] == 'passed' else r['status'])}
        if not complete:
            blockers.append(name + ': not fully passed')

    for name in ('cache-tmpfs', 'default-tmpfs', 'default-persistent-r2-final'):
        r = read(name)
        complete = (r['status'] == 'passed' and r.get('workload_seconds', 0) >= 3600
                    and set(r.get('checks', [])) >= {
                        'mixed_workers_and_snapshot_contents',
                        'full_manifest_normal_unmount_readonly_remount',
                        'offline_readonly_metadata_and_data_checksums'})
        entry = {'status': 'passed' if complete else (
                    'invalid_evidence' if r['status'] == 'passed' else r['status'])}
        if 'InterruptedError: signal 15' in r.get('error', ''):
            entry.update(status='interrupted', signal='SIGTERM', sender='unknown',
                         elapsed_s=r.get('elapsed_total_s'))
            recovery = a.results/name/'post-SIGTERM-verification.json'
            if recovery.exists():
                entry['post_interruption_verification'] = json.loads(recovery.read_text())
        if complete:
            samples = r['samples']
            entry.update(workload_seconds=r['workload_seconds'], counts=r['counts'],
                         verified_files=r['verified_manifest_files'],
                         snapshots=len(r['snapshots']),
                         max_VmRSS_KiB=max(s['VmRSS_KiB'] for s in samples),
                         max_VmSwap_KiB=max(s['VmSwap_KiB'] for s in samples),
                         fsync_p95_s=r['fsync_p95_s'], fsync_max_s=r['fsync_max_s'])
        checks[name] = entry
        if not complete:
            blockers.append(name + ': not fully passed')

    for label in ('r9-default', 'r9-cache', 'r9-zero-timeouts'):
        name = 'hardlink-baselines/'+label
        r = read(name)
        complete = (r['status'] == 'passed' and r.get('held_read_matches_write') is True
                    and r.get('held_mmap_matches_write') is True
                    and r.get('remount_and_offline_checksums') is True)
        checks[name] = {'status': 'passed' if complete else (
                            'invalid_evidence' if r['status'] == 'passed' else r['status']),
                        'held_fd': r.get('held_read_matches_write'),
                        'held_mmap': r.get('held_mmap_matches_write')}
        if not complete:
            blockers.append(name + ': held fd/mmap hard-link coherence not passed')

    for label in ('r9-default', 'r9-cache', 'r9-persistent-default'):
        name = 'hardlink-mmap-baselines/'+label
        r = read(name)
        complete = (r['status'] == 'passed' and r.get('remount_matches_expected') is True
                    and r.get('fsynced_prefix_preserved') is True
                    and r.get('offline_data_checksums_passed') is True)
        checks[name] = {'status': 'passed' if complete else (
                            'invalid_evidence' if r['status'] == 'passed' else r['status']),
                        'fsynced_prefix_preserved': r.get('fsynced_prefix_preserved')}
        if not complete:
            blockers.append(name + ': disjoint mmap write overwrites fsynced data')

    result = {'driver_sha256': driver, 'ready_for_release': not blockers,
              'checks': checks, 'blockers': blockers,
              'scope': 'Userspace FUSE/LKL Btrfs; no native kernel Btrfs results',
              'fsync_metric_scope': 'Timed temp-file fsync once per eight writer iterations; '
                                    'mmap/dir fsync and snapshot/sync commands are excluded',
              'limitations': [
                  'One-hour paced workloads; not an exhaustive reliability qualification',
                  'Persistent image is nested on the unchanged r2 FUSE volume',
                  'SIGKILL tests are not hardware power-loss tests',
                  'Host memory pressure and swapping were observed']}
    write_json(a.output, result)
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
