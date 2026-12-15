#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Check explicit filesystem show without scanning unrelated mount entries."""
import argparse
import json
import os
from pathlib import Path
import subprocess

from release_common import Bundle, Image, sha256, write_json


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--bundle', type=Path, required=True)
    p.add_argument('--old-cli', type=Path, required=True)
    p.add_argument('--fault-library', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    a = p.parse_args()
    b = Bundle(a.bundle)
    a.output.mkdir(parents=True, exist_ok=True)
    result = {'driver_sha256': sha256(b.driver), 'cli_sha256': sha256(b.path/'libexec/btrfs'),
              'control_sha256': sha256(b.path/'lib/libbtrfs-control.so'), 'cases': []}
    with Image(b, Path('/dev'), a.output) as disk:
        disk.start()
        (disk.mount/'child').mkdir()
        table = a.output/'synthetic-mounts'
        # This inaccessible path belongs to the disposable test, not to any
        # real host data volume. It deterministically aborts the old scan.
        table.write_text(f'none {disk.work}/inaccessible btrfs rw 0 0\n')
        env = os.environ.copy()
        env.pop('LD_PRELOAD', None)
        env.pop('LD_LIBRARY_PATH', None)
        env['LKLFUSE_TEST_MOUNT_TABLE'] = str(table.resolve())
        preload = str(a.fault_library.resolve())+':'+str(b.path/'lib/libbtrfs-control.so')
        prefix = [str(b.path/'lib/ld-linux-aarch64.so.1'), '--preload', preload,
                  '--inhibit-cache', '--library-path', str(b.path/'lib')]
        old = subprocess.run([*prefix, str(a.old_cli.resolve()), 'filesystem', 'show',
                              '--mounted', str(disk.mount)], env=env, text=True,
                             capture_output=True, timeout=30)
        assert old.returncode != 0 and 'TEST_MOUNT_TABLE scan' in old.stderr
        result['old_cli_baseline'] = {'exit_code': old.returncode, 'stderr': old.stderr}
        for path in (disk.mount, disk.mount/'child'):
            for options in ([], ['--mounted'], ['--raw']):
                new = subprocess.run([*prefix, str(b.path/'libexec/btrfs'), 'filesystem',
                                      'show', *options, str(path)], env=env, text=True,
                                     capture_output=True, timeout=30)
                assert new.returncode == 0, new.stderr
                assert 'devid' in new.stdout and str(disk.image) in new.stdout
                assert 'TEST_MOUNT_TABLE scan' not in new.stderr, new.stderr
                result['cases'].append({'path_kind': 'mount' if path == disk.mount else 'child',
                                        'options': options, 'status': 'passed'})
        # An unrelated ordinary directory still follows upstream behavior.
        ordinary = subprocess.run([*prefix, str(b.path/'libexec/btrfs'), 'filesystem',
                                    'show', '--mounted', str(disk.work)], env=env,
                                  capture_output=True, text=True, timeout=30)
        assert ordinary.returncode != 0 and 'TEST_MOUNT_TABLE scan' in ordinary.stderr
        disk.stop()
        disk.offline()
        disk.success = True
    result.update(status='passed', explicit_managed_path_skips_mount_table=True,
                  ordinary_path_keeps_upstream_scan=True, host_mount_table_modified=False)
    write_json(a.output/'result.json', result)
    print(json.dumps(result, indent=2), flush=True)


if __name__ == '__main__':
    main()
