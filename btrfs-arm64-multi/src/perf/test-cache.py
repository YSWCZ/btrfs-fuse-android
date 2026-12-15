#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Exercise retained data and out-of-band management invalidations on tmpfs."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import ctypes
import errno
import hashlib
import json
import mmap
import os
from pathlib import Path
import subprocess
import struct
import tempfile
import time
import zlib


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--bundle', type=Path, required=True)
    p.add_argument('--driver', type=Path, required=True)
    p.add_argument('--control-library', type=Path, required=True)
    p.add_argument('--image-dir', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--options', default='cache_reads=1')
    p.add_argument('--debug', action='store_true')
    a = p.parse_args()
    b = a.bundle.resolve()
    driver = a.driver.resolve()
    client = ctypes.CDLL(str(a.control_library.resolve()), use_errno=True)
    client.ioctl.argtypes = [ctypes.c_int, ctypes.c_ulong]
    client.ioctl.restype = ctypes.c_int

    def ioctl(fd, cmd, arg):
        ret = client.ioctl(fd, cmd, arg)
        if ret < 0:
            raise OSError(ctypes.get_errno(), 'management ioctl')
        return ret

    def clone(source, dest):
        return ioctl(dest, 0x40049409, ctypes.c_int(source))

    def command(exe, *args):
        return [str(b/'lib/ld-linux-aarch64.so.1'), '--inhibit-cache',
                '--library-path', str(b/'lib'), str(exe), *map(str, args)]

    def cli(*args):
        env = os.environ.copy()
        env['LD_PRELOAD'] = str(a.control_library.resolve())
        return subprocess.check_output(command(b/'libexec/btrfs', *args), env=env, text=True)

    result = {'driver_sha256': hashlib.sha256(driver.read_bytes()).hexdigest(),
              'options': a.options, 'checks': []}
    def passed(name):
        result['checks'].append(name)
        print(name, flush=True)

    with tempfile.TemporaryDirectory(prefix='btrfs-cache-', dir=a.image_dir) as temp:
        root = Path(temp)
        image, mount = root/'disk.img', root/'mount'
        mount.mkdir()
        with image.open('xb') as f:
            f.truncate(4096*2**20)
        subprocess.run(command(b/'libexec/mkfs.btrfs', '--nodiscard', '-q', image), check=True)
        proc = None
        logpath = root/'driver.log'
        log = logpath.open('w+')
        def start():
            nonlocal proc
            proc = subprocess.Popen(command(driver, image, mount, '-s', '-f',
                                             *(['-d'] if a.debug else []), '-o',
                                             'type=btrfs,mb=256,'+a.options), stdout=log, stderr=log)
            deadline = time.monotonic()+30
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise RuntimeError(logpath.read_text())
                if os.path.ismount(mount):
                    mount.stat()
                    return
                time.sleep(.02)
            raise TimeoutError('mount startup')

        def stop():
            nonlocal proc
            if proc is not None:
                if os.path.ismount(mount):
                    subprocess.run(['umount', str(mount)], check=True, timeout=30)
                assert proc.wait(timeout=30)==0
                proc = None

        def warm(path, expected):
            assert path.read_bytes()==expected
            assert path.read_bytes()==expected

        try:
            start()
            src, dest = mount/'source', mount/'dest'
            old, new = b'a'*8192, b'b'*8192
            src.write_bytes(new)
            dest.write_bytes(old)
            warm(dest, old)
            saved = dest.stat()
            with src.open('rb') as s, dest.open('r+b') as d, dest.open('rb') as held:
                # A shared, already faulted mapping and held fd must refresh.
                with mmap.mmap(held.fileno(), 0, access=mmap.ACCESS_READ) as mapping:
                    assert mapping[:]==old
                    clone(s.fileno(), d.fileno())
                    assert os.pread(held.fileno(), len(new), 0)==new
                    assert mapping[:]==new
                os.utime(dest, ns=(saved.st_atime_ns,saved.st_mtime_ns))
                warm(dest,new)
            passed('same_size_mtime_held_fd_and_mmap')

            # Both names must share the node targeted by management.
            alias = mount/'alias'
            os.link(dest, alias)
            warm(alias,new)
            warm(dest,new)
            src.write_bytes(old)
            with src.open('rb') as s, dest.open('r+b') as d, alias.open('rb') as held:
                assert held.read()==new
                clone(s.fileno(),d.fileno())
                assert os.pread(held.fileno(),len(old),0)==old
                warm(alias,old)
                warm(dest,old)
            alias.write_bytes(new)
            warm(dest,new)
            passed('hardlink_management_and_fuse_write')

            with src.open('rb') as s, dest.open('r+b') as d:
                renamed=mount/'renamed'
                dest.rename(renamed)
                src.write_bytes(b'c'*8192)
                clone(s.fileno(),d.fileno())
                warm(renamed,b'c'*8192)
                warm(alias,b'c'*8192)
                alias.unlink()
                renamed.unlink()
                src.write_bytes(b'd'*8192)
                clone(s.fileno(),d.fileno())
                assert os.pread(d.fileno(),8192,0)==b'd'*8192
            passed('rename_and_unlinked_open_handle')

            dest.write_bytes(b'e'*8192)
            warm(dest,b'e'*8192)
            with src.open('rb') as s, dest.open('r+b') as d, dest.open('rb') as held:
                args = ctypes.create_string_buffer(32)
                # src_fd, src_offset, src_length, dest_offset
                args.raw=struct.pack('<qQQQ',s.fileno(),4096,4096,0)
                ioctl(d.fileno(),0x4020940d,args)
                assert os.pread(held.fileno(),8192,0)==b'd'*4096+b'e'*4096
            passed('clone_range_updates_cached_prefix')

            # Exercise the other direct data-mutation ioctl as well as clone.
            class Iovec(ctypes.Structure):
                _fields_=[('base',ctypes.c_void_p),('length',ctypes.c_size_t)]
            class Encoded(ctypes.Structure):
                _fields_=[('iov',ctypes.POINTER(Iovec)),('iovcnt',ctypes.c_ulong),
                          ('offset',ctypes.c_int64),('flags',ctypes.c_uint64),
                          ('length',ctypes.c_uint64),('unencoded_len',ctypes.c_uint64),
                          ('unencoded_offset',ctypes.c_uint64),('compression',ctypes.c_uint32),
                          ('encryption',ctypes.c_uint32),('reserved',ctypes.c_ubyte*64)]
            encoded_data=zlib.compress(b'z'*8192)
            compressed=ctypes.create_string_buffer(encoded_data)
            iov=Iovec(ctypes.cast(compressed,ctypes.c_void_p),len(encoded_data))
            encoded=Encoded(ctypes.pointer(iov),1,0,0,8192,8192,0,1,0)
            assert ctypes.sizeof(encoded)==128
            warm(dest,b'd'*4096+b'e'*4096)
            with dest.open('r+b') as d, dest.open('rb') as held:
                ioctl(d.fileno(),0x40809440,ctypes.byref(encoded))
                assert os.pread(held.fileno(),8192,0)==b'z'*8192
            warm(dest,b'z'*8192)
            passed('encoded_write_refreshes_open_and_reopened_reads')

            dest.write_bytes(b'truncated')
            warm(dest,b'truncated')
            replacement=mount/'replacement'
            replacement.write_bytes(b'replaced')
            replacement.replace(dest)
            warm(dest,b'replaced')
            passed('truncate_and_rename_replacement')

            # Dirty shared mappings are flushed by the pre-mutation notify;
            # completed management changes must not be overwritten afterward.
            dest.write_bytes(b'f'*8192)
            with src.open('rb') as s, dest.open('r+b') as d:
                with mmap.mmap(d.fileno(),8192) as mapping:
                    mapping[:]=b'g'*8192
                    clone(s.fileno(),d.fileno())
                    assert mapping[:]==b'd'*8192
                    assert os.pread(d.fileno(),8192,0)==b'd'*8192
            passed('dirty_mmap_before_management_clone')

            # Concurrent readers overlap mutation, then stop on a final known
            # version and check every still-open reader after the reply.
            size=1024*1024
            sources=[]
            for i in range(3):
                path=mount/f'version{i}'
                path.write_bytes(bytes([65+i])*size)
                sources.append(path)
            dest.write_bytes(b'A'*size)
            warm(dest,b'A'*size)
            readers=[os.open(dest,os.O_RDONLY) for _ in range(8)]
            try:
                with ThreadPoolExecutor(8) as pool:
                    for i in range(24):
                        expected=bytes([65+i%3])*size
                        futures=[pool.submit(os.pread,fd,size,0) for fd in readers]
                        with sources[i%3].open('rb') as s, dest.open('r+b') as d:
                            clone(s.fileno(),d.fileno())
                        for future in futures:
                            assert len(future.result(timeout=15))==size
                        assert all(os.pread(fd,size,0)==expected for fd in readers)
                        warm(dest,expected)
            finally:
                for fd in readers:os.close(fd)
            passed('concurrent_read_replies_and_24_clones')

            # A failed management mutation must release the guard and refresh.
            with dest.open('rb') as s, dest.open('r+b') as d:
                try:clone(s.fileno(),d.fileno())
                except OSError as e:assert e.errno==errno.EINVAL
                else:raise AssertionError('self clone unexpectedly succeeded')
            warm(dest,b'C'*size)
            passed('failed_ioctl_releases_guard')

            # Both fds refer to one node. Deduplication must still flush the
            # source page and discard old destination pages in a range clone.
            same = mount/'same'
            same.write_bytes(b'L'*4096+b'R'*4096)
            with same.open('r+b') as d, mmap.mmap(d.fileno(), 0) as view:
                assert view[4096:] == b'R'*4096
                view[:4096] = b'Q'*4096
                args = ctypes.create_string_buffer(struct.pack('<qQQQ',d.fileno(),0,4096,4096))
                ioctl(d.fileno(),0x4020940d,args)
                assert view[:] == b'Q'*8192
            passed('same_inode_dirty_nonoverlapping_clone_range')

            # Competing workers use different pinned fd pairs on one mount.
            # No operation must invalidate the wrong alias or lose a reply.
            def worker(i):
                out = mount/f'out-{i}'
                out.write_bytes(b'0'*8192)
                alias = mount/f'alias-{i}'
                os.link(out, alias)
                with out.open('r+b') as d, alias.open('rb') as held, \
                        mmap.mmap(held.fileno(), 0, access=mmap.ACCESS_READ) as view:
                    for j in range(16):
                        index = (i+j)%3
                        expected = bytes([65+index])*size
                        with sources[index].open('rb') as s:
                            clone(s.fileno(),d.fileno())
                        assert view[:] == expected[:8192]
                        assert os.fstat(held.fileno()).st_size == size
                        assert os.pread(held.fileno(),size,0) == expected
            with ThreadPoolExecutor(4) as pool:
                list(pool.map(worker, range(4)))
            passed('four_concurrent_workers_64_clones_with_alias_and_size_change')

            cli('subvolume','create',mount/'sub')
            (mount/'sub/item').write_bytes(b'snapshot-data')
            cli('subvolume','snapshot','-r',mount/'sub',mount/'snap')
            assert (mount/'snap/item').read_bytes()==b'snapshot-data'
            cli('subvolume','delete',mount/'snap')
            cli('filesystem','sync',mount)
            passed('subvolume_snapshot_delete_and_sync')
            stop()
            start()
            assert dest.read_bytes()==b'C'*size
            assert same.read_bytes() == b'Q'*8192
            for i in range(4):
                assert (mount/f'alias-{i}').read_bytes() == bytes([65+i%3])*size
            assert (mount/'sub/item').read_bytes()==b'snapshot-data'
            stop()
            passed('normal_unmount_remount')
        finally:
            stop()
            log.flush()
            a.output.with_suffix('.log').write_text(logpath.read_text())
            log.close()
    a.output.write_text(json.dumps(result,indent=2)+'\n')


if __name__=='__main__':main()
