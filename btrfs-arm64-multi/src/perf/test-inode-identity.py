#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Exercise shared hard-link page caches and pinned inode lifetimes."""
import argparse
import errno
import mmap
import os
from pathlib import Path
import stat

from release_common import Bundle, Image, ReservedTailPartition, sha256, sync_dir, write_json


def exercise(disk, bundle):
    m = disk.mount
    checks, durable = [], {}
    old = b'A'*8192
    for dirty_first in (False, True):
        source, alias = m/f'source-{dirty_first}', m/f'alias-{dirty_first}'
        source.write_bytes(old)
        os.link(source, alias)
        with alias.open('r+b', buffering=0) as held, source.open('r+b', buffering=0) as other:
            with mmap.mmap(held.fileno(), 0) as view:
                assert view[:] == old
                if dirty_first:
                    view[2048:2112] = b'C'*64
                os.pwrite(other.fileno(), b'B'*64, 0)
                os.fsync(other.fileno())
                assert view[:64] == b'B'*64
                assert os.pread(held.fileno(), 64, 0) == b'B'*64
                if not dirty_first:
                    view[2048:2112] = b'C'*64
                view.flush()
                os.fsync(held.fileno())
                expected = b'B'*64 + old[64:2048] + b'C'*64 + old[2112:]
                assert view[:] == expected
                assert os.pread(other.fileno(), 8192, 0) == expected
        durable[source.name] = durable[alias.name] = expected
        checks.append('dirty_mmap_before_pwrite' if dirty_first else 'fsynced_pwrite_before_dirty_mmap')

    source, alias = m/'truncated', m/'truncated-alias'
    source.write_bytes(old); os.link(source, alias)
    with alias.open('r+b', buffering=0) as held:
        with mmap.mmap(held.fileno(), 0) as view:
            assert view[:] == old
            with source.open('r+b', buffering=0) as f:
                os.ftruncate(f.fileno(), 1024); os.fsync(f.fileno())
            assert os.fstat(held.fileno()).st_size == 1024
            assert os.pread(held.fileno(), 8192, 0) == old[:1024]
            os.ftruncate(held.fileno(), 8192)
            assert view[:] == old[:1024]+bytes(7168)
            view[6144:6208] = b'D'*64
            view.flush(); os.fsync(held.fileno())
    durable[source.name] = durable[alias.name] = old[:1024]+bytes(5120)+b'D'*64+bytes(1984)
    checks.append('truncate_and_extend_shared_mapping')

    source, alias, target = m/'replaced', m/'old-alias', m/'replacement'
    source.write_bytes(old); os.link(source, alias); target.write_bytes(b'Z'*8192)
    with alias.open('r+b', buffering=0) as held:
        with mmap.mmap(held.fileno(), 0) as view:
            assert view[:] == old
            target.replace(source)
            assert source.read_bytes() == b'Z'*8192 and view[:] == old
            alias.rename(m/'moved-alias'); (m/'moved-alias').unlink()
            assert os.fstat(held.fileno()).st_nlink == 0
            alias.write_bytes(b'N'*8192)
            os.pwrite(held.fileno(), b'B'*64, 0)
            view[2048:2112] = b'C'*64
            view.flush(); os.fsync(held.fileno())
            assert view[:64] == b'B'*64 and view[2048:2112] == b'C'*64
            assert alias.read_bytes() == b'N'*8192
            assert source.read_bytes() == b'Z'*8192
    durable[source.name], durable[alias.name] = b'Z'*8192, b'N'*8192
    checks.append('replace_rename_unlink_and_recreate_with_live_fd_mmap')

    folder = m/'before'; folder.mkdir(); (folder/'file').write_bytes(b'parent')
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        folder.rename(m/'after')
        child = os.open('child', os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o640, dir_fd=fd)
        try: os.write(child, b'child'); os.fsync(child)
        finally: os.close(child)
        listing = set(os.listdir(fd))
        # Btrfs may bound an existing directory stream at its opening index.
        # A rewind sees later entries; operations relative to the held fd must
        # still refer to the renamed directory throughout.
        assert 'file' in listing and listing <= {'file', 'child'}, listing
        assert set(os.listdir(fd)) == {'file', 'child'}
        os.fsync(fd)
    finally: os.close(fd)
    durable['after/file'], durable['after/child'] = b'parent', b'child'
    checks.append('renamed_directory_handle_and_relative_create')

    target, link = m/'xattr-target', m/'symlink'
    target.write_bytes(b'xattrs'); link.symlink_to(target.name)
    os.setxattr(target, 'user.identity', b'original')
    assert os.getxattr(target, 'user.identity') == b'original'
    assert os.readlink(link) == target.name
    assert os.listxattr(link, follow_symlinks=False) == []
    try: os.setxattr(link, 'user.identity', b'wrong', follow_symlinks=False)
    except OSError as e: assert e.errno in (errno.EPERM, errno.EOPNOTSUPP), e
    else: raise AssertionError('user xattr on symlink unexpectedly succeeded')
    assert os.getxattr(target, 'user.identity') == b'original'
    os.utime(link, ns=(123456789000, 987654321000), follow_symlinks=False)
    assert link.lstat().st_mtime_ns == 987654321000
    assert target.stat().st_mtime_ns != 987654321000
    os.chmod(target, 0o640)
    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    checks.append('symlink_metadata_and_xattrs_do_not_follow_target')
    durable[target.name] = b'xattrs'

    # Equal guest inode numbers in independent Btrfs subvolumes must not merge.
    for sub in ('volume-a', 'volume-b'):
        bundle.cli('subvolume', 'create', m/sub)
    a, b = m/'volume-a/file', m/'volume-b/file'
    a.write_bytes(b'a'*8192); b.write_bytes(b'b'*8192)
    assert a.stat().st_ino != b.stat().st_ino, 'different subvolumes need distinct host inode numbers'
    with a.open('r+b', buffering=0) as af, b.open('r+b', buffering=0) as bf:
        with mmap.mmap(af.fileno(), 0) as av, mmap.mmap(bf.fileno(), 0) as bv:
            assert av[:] == b'a'*8192 and bv[:] == b'b'*8192
            os.pwrite(af.fileno(), b'c'*64, 0); os.fsync(af.fileno())
            assert av[:64] == b'c'*64 and bv[:] == b'b'*8192
            bv[2048:2112] = b'd'*64; bv.flush(); os.fsync(bf.fileno())
    durable['volume-a/file'] = b'c'*64+b'a'*8128
    durable['volume-b/file'] = b'b'*2048+b'd'*64+b'b'*6080
    bundle.cli('subvolume', 'snapshot', '-r', m/'volume-a', m/'snapshot')
    assert (m/'snapshot/file').stat().st_ino != a.stat().st_ino
    with (m/'snapshot/file').open('rb', buffering=0) as f:
        with mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as view:
            before = view[:]
            with a.open('r+b', buffering=0) as writer:
                os.pwrite(writer.fileno(), b'e'*64, 0); os.fsync(writer.fileno())
            assert view[:] == before
    durable['snapshot/file'] = durable['volume-a/file']
    durable['volume-a/file'] = b'e'*64+b'a'*8128
    checks.append('equal_guest_inode_numbers_in_subvolumes_and_snapshot_are_isolated')

    # Anonymous device numbers can be reused after snapshot deletion even
    # while the FUSE node table still pins old guest root inodes. Exercise more
    # than the two snapshots that missed this in the original short tests.
    previous = None
    for cycle in range(12):
        payload = bytes([70+cycle])*64+b'a'*8128
        with a.open('r+b', buffering=0) as writer:
            os.pwrite(writer.fileno(), payload[:64], 0)
            os.fsync(writer.fileno())
        durable['volume-a/file'] = payload
        snap = m/f'rotating-{cycle}'
        bundle.cli('subvolume', 'snapshot', '-r', m/'volume-a', snap)
        assert (snap/'file').read_bytes() == durable['volume-a/file']
        assert set(os.listdir(snap)) == {'file'}
        if previous is not None:
            bundle.cli('subvolume', 'delete', previous)
            bundle.cli('filesystem', 'sync', m)
        previous = snap
    durable['rotating-11/file'] = durable['volume-a/file']
    checks.append('12_snapshot_create_delete_cycles_with_retained_lookup_nodes')

    # Exceed the original guest soft fd limit with live LOOKUP references.
    many = m/'many'; many.mkdir()
    for i in range(1536): (many/f'f{i}').write_bytes(str(i).encode())
    entries = list(os.scandir(many))
    assert len(entries) == 1536
    assert all(e.stat().st_size == len(e.name[1:]) for e in entries)
    assert {p.name: p.read_bytes() for p in many.iterdir()} == {f'f{i}': str(i).encode() for i in range(1536)}
    checks.append('1536_live_lookup_references_and_readdirplus')
    sync_dir(many); sync_dir(m)
    for name, value in durable.items(): assert (m/name).read_bytes() == value, name
    bundle.cli('filesystem', 'sync', m)
    disk.stop(); disk.start(readonly=True)
    for name, value in durable.items(): assert (m/name).read_bytes() == value, name
    assert all((many/f'f{i}').read_bytes() == str(i).encode() for i in range(1536))
    assert os.getxattr(m/'xattr-target', 'user.identity') == b'original'
    assert (m/'symlink').lstat().st_mtime_ns == 987654321000
    disk.stop(); disk.offline()
    checks.append('readonly_remount_and_offline_data_checksums')
    disk.success = True
    return checks


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--bundle', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--options', default='')
    p.add_argument('--test-partition', type=Path)
    a = p.parse_args()
    b = Bundle(a.bundle)
    kind = ReservedTailPartition if a.test_partition else Image
    kwargs = {'partition': a.test_partition} if a.test_partition else {}
    result = {'driver_sha256': sha256(b.driver), 'options': a.options,
              'backend': str(a.test_partition) if a.test_partition else 'tmpfs image'}
    with kind(b, Path('/dev'), a.output, options=a.options, **kwargs) as disk:
        disk.start()
        result['checks'] = exercise(disk, b)
    result['status'] = 'passed'
    write_json(a.output/'result.json', result)
    print(result, flush=True)


if __name__ == '__main__': main()
