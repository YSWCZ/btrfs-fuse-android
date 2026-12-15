#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Preserve independent subvolume files and real hard links through tar/cp."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import subprocess
import struct
import tempfile
import traceback

from release_common import Bundle, Image, sha256, write_json


def check_tree(root, expected):
    for name, payload in expected.items():
        path = root/name/'file'
        alias = root/name/'alias'
        assert path.read_bytes() == payload, str(path)
        assert alias.read_bytes() == payload, str(alias)
        assert os.path.samefile(path, alias), f'lost hard link in {name}'
    paths = [root/name/'file' for name in expected]
    for i, first in enumerate(paths):
        for second in paths[i+1:]:
            assert not os.path.samefile(first, second), f'false hard link: {first}, {second}'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bundle', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--options', default='')
    parser.add_argument('--debug', action='store_true')
    args = parser.parse_args()
    bundle = Bundle(args.bundle)
    args.output.mkdir(parents=True, exist_ok=True)
    result = {'driver_sha256': sha256(bundle.driver),
              'libfuse_sha256': sha256(bundle.path/'lib/libfuse3.so.4'),
              'options': args.options, 'status': 'running', 'checks': []}
    try:
        with Image(bundle, Path('/dev'), args.output, options=args.options) as disk:
            disk.start(extra=('-d',) if args.debug else ())
            mount = disk.mount
            for name, byte in (('a', b'A'), ('b', b'B')):
                bundle.cli('subvolume', 'create', mount/name)
                (mount/name/'file').write_bytes(byte*8192)
                os.link(mount/name/'file', mount/name/'alias')
            bundle.cli('subvolume', 'snapshot', '-r', mount/'a', mount/'snapshot')
            # Give the live root content different from the snapshot, while
            # preserving its hard links; ordinary writes do not use management.
            (mount/'a/file').write_bytes(b'C'*8192)
            expected = {'a': b'C'*8192, 'b': b'B'*8192, 'snapshot': b'A'*8192}
            names = list(expected)
            result['stats'] = {
                name: {'ino': (mount/name/'file').stat().st_ino,
                       'dev': (mount/name/'file').stat().st_dev,
                       'nlink': (mount/name/'file').stat().st_nlink}
                for name in names}
            result['guest_identity'] = {}
            for name in names:
                with (mount/name/'file').open('rb', buffering=0) as held:
                    raw = bytearray(16)
                    fcntl.ioctl(held.fileno(), 0x8010b7e3, raw, True)
                    dev, ino = struct.unpack('=QQ', raw)
                    result['guest_identity'][name] = {'dev': dev, 'ino': ino}
            assert len({x['ino'] for x in result['guest_identity'].values()}) == 1
            # GETATTR must agree with LOOKUP, including after setattr and on
            # open handles. Retain handles through renaming and final unlink.
            for name in ('a', 'b'):
                path = mount/name/'file'
                before = path.stat().st_ino
                os.chmod(path, 0o640)
                with path.open('rb', buffering=0) as held:
                    assert os.fstat(held.fileno()).st_ino == before
                    assert path.stat().st_ino == before
            check_tree(mount, expected)
            result['checks'].append('stat_distinguishes_subvolumes_and_snapshot_but_unifies_real_hardlinks')
            for _ in range(12):
                for name in names:
                    assert set(os.listdir(mount/name)) == {'file', 'alias'}
            with tempfile.TemporaryDirectory(prefix='userspace-stat-backup-', dir='/dev') as temp:
                root = Path(temp)
                archive = root/'backup.tar'
                restored, copied = root/'restored', root/'copied'
                restored.mkdir(); copied.mkdir()
                subprocess.run(['tar', '-cf', str(archive), '-C', str(mount), *names],
                               check=True, capture_output=True)
                result['tar_listing'] = subprocess.check_output(['tar', '-tvf', str(archive)], text=True)
                subprocess.run(['tar', '-xf', str(archive), '-C', str(restored)],
                               check=True, capture_output=True)
                check_tree(restored, expected)
                result['checks'].append('tar_roundtrip_keeps_three_contents_and_each_hardlink_pair')
                subprocess.run(['cp', '-a', *[str(mount/name) for name in names], str(copied)],
                               check=True, capture_output=True)
                check_tree(copied, expected)
                result['checks'].append('cp_archive_keeps_three_contents_and_each_hardlink_pair')
            for name in ('a', 'b'):
                path = mount/name/'file'
                with path.open('rb', buffering=0) as held:
                    identity = os.fstat(held.fileno()).st_ino
                    moved = path.with_name('moved')
                    path.rename(moved)
                    assert moved.stat().st_ino == identity
                    moved.unlink(); (mount/name/'alias').unlink()
                    assert os.fstat(held.fileno()).st_ino == identity
                    path.write_bytes(b'N'*8192)
                    assert path.stat().st_ino != identity
                    assert held.read() == expected[name]
                    os.link(path, mount/name/'alias')
                expected[name] = b'N'*8192
            result['checks'].append('inode_stable_for_open_renamed_and_unlinked_file_not_reused_on_recreate')
            check_tree(mount, expected)
            disk.stop(); disk.start(readonly=True)
            check_tree(mount, expected)
            result['checks'].append('readonly_remount_preserves_contents_and_hardlinks')
            disk.stop(); disk.offline(); disk.success = True
            result['checks'].append('offline_readonly_metadata_and_data_checksums')
        result['status'] = 'passed'
    except BaseException:
        result.update(status='failed', error=traceback.format_exc())
        raise
    finally:
        write_json(args.output/'result.json', result)
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
