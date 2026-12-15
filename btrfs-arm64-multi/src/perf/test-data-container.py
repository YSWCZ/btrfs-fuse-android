#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Exercise Btrfs pointer-output ioctls through the userspace control relay."""
import argparse
import ctypes
import errno
import fcntl
import hashlib
import json
import mmap
import os
from pathlib import Path
import socket
import struct
import traceback

from release_common import Bundle, Image, sha256, sync_dir, write_json

INO_PATHS, LOGICAL_INO, LOGICAL_INO_V2 = 0xc0389423, 0xc0389424, 0xc038943b


class Args(ctypes.Structure):
    _fields_ = [('object', ctypes.c_uint64), ('size', ctypes.c_uint64),
                ('reserved', ctypes.c_uint64 * 3), ('flags', ctypes.c_uint64),
                ('pointer', ctypes.c_uint64)]


class Control:
    def __init__(self, path):
        self.lib = ctypes.CDLL(str(path), use_errno=True)
        self.lib.ioctl.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_void_p]
        self.lib.ioctl.restype = ctypes.c_int

    def call(self, fd, cmd, args, expected=0):
        before = bytes(args)
        ctypes.set_errno(0)
        ret = self.lib.ioctl(fd, cmd, ctypes.byref(args))
        error = ctypes.get_errno()
        assert bytes(args) == before, 'input struct or original pointer changed'
        assert (ret, error if ret < 0 else 0) == ((-1, expected) if expected else (0, 0)), (hex(cmd), ret, error, expected)


def guest_ino(path):
    with path.open('rb', buffering=0) as held:
        identity = bytearray(16)
        fcntl.ioctl(held.fileno(), 0x8010b7e3, identity, True)
        return struct.unpack('=QQ', identity)[1]


def paths(control, fd, inode, size=4096, expected=0, reserved=False):
    # Guard bytes catch copies past the requested output size. The C library
    # must copy output to the pointed-to buffer, leaving the fixed args intact.
    buf = ctypes.create_string_buffer(b'Z'*(size+64), size+64)
    args = Args(object=inode, size=size, pointer=ctypes.addressof(buf))
    if reserved:
        args.reserved[:] = [11, 22, 33]
        args.flags = 44
    control.call(fd, INO_PATHS, args, expected)
    assert buf.raw[size:] == b'Z'*64
    if expected or size < 16:
        return [], None
    left, missing, count, missed = struct.unpack_from('=4I', buf)
    assert count <= (size-16)//8
    values = []
    for i in range(count):
        offset = 16+struct.unpack_from('=Q', buf, 16+8*i)[0]
        assert 16+8*count <= offset < size
        end = buf.raw.find(b'\0', offset, size)
        assert end >= 0
        values.append(os.fsdecode(buf.raw[offset:end]))
    return values, (left, missing, count, missed)


def logical(control, fd, cmd, address, inode, tree, size=65536, expected=0, flags=0):
    buf = ctypes.create_string_buffer(b'Z'*(size+64), size+64)
    args = Args(object=address, size=size, flags=flags, pointer=ctypes.addressof(buf))
    control.call(fd, cmd, args, expected)
    assert buf.raw[size:] == b'Z'*64
    if expected or size < 16:
        return
    left, missing, count, missed = struct.unpack_from('=4I', buf)
    assert count % 3 == 0 and count <= (size-16)//8
    records = [struct.unpack_from('=3Q', buf, 16+8*i) for i in range(0, count, 3)]
    if size >= 4096:
        assert any(i == inode and root == tree for i, off, root in records), records


def raw_request(fd, cmd, size, pointer, extra):
    identity = bytearray(16)
    fcntl.ioctl(fd, 0x8010b7e0, identity, True)
    data = struct.pack('=7Q', 258, size, 0, 0, 0, 0, pointer)+b'\0'*extra
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.connect(b'\0lkl-btrfs'+identity)
        sock.sendmsg([b'\1'], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, struct.pack('=i', fd))])
        sock.sendall(struct.pack('=4IQ', 1, cmd, len(data), 0, 0)+data)
        reply = bytearray()
        while len(reply) < 8+len(data):
            part = sock.recv(8+len(data)-len(reply))
            assert part
            reply.extend(part)
        return struct.unpack_from('=q', reply)[0], bytes(reply[8:])


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--bundle', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--options', default='')
    a = p.parse_args()
    b = Bundle(a.bundle)
    ctl = Control(b.path/'lib/libbtrfs-control.so')
    result = {'status': 'running', 'driver_sha256': sha256(b.driver),
              'control_sha256': sha256(b.path/'lib/libbtrfs-control.so'),
              'options': a.options, 'checks': []}
    a.output.mkdir(parents=True, exist_ok=True)
    try:
        with Image(b, Path('/dev'), a.output, memory_mib=128, options=a.options) as disk:
            disk.start()
            m = disk.mount
            for name in ('a', 'b'):
                b.cli('subvolume', 'create', m/name)
                (m/name/'nested').mkdir()
                payload = hashlib.shake_256(name.encode()).digest(131072)
                (m/name/'nested/file').write_bytes(payload)
                os.link(m/name/'nested/file', m/name/'alias')
                sync_dir(m/name)
            b.cli('subvolume', 'snapshot', '-r', m/'a', m/'snap')
            b.cli('filesystem', 'sync', m)
            inode = guest_ino(m/'a/nested/file')
            result['guest_inode'] = inode
            for name in ('a', 'b', 'snap'):
                fd = os.open(m/name, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    assert guest_ino(m/name/'nested/file') == inode
                    found, info = paths(ctl, fd, inode, reserved=True)
                    assert set(found) == {'nested/file', 'alias'}, (name, found)
                    cli = b.cli('inspect-internal', 'inode-resolve', inode, m/name)
                    assert set(cli.splitlines()) == {str(m/name/'nested/file'), str(m/name/'alias')}, cli
                finally:
                    os.close(fd)
            result['checks'].append('inode_resolve_cli_and_raw_hardlinks_across_subvolumes_and_snapshot')
            fd = os.open(m/'a', os.O_RDONLY | os.O_DIRECTORY)
            try:
                paths(ctl, fd, 2**63, expected=errno.ENOENT)
                for size in (0, 1, 15, 16, 17, 24, 32, 64):
                    paths(ctl, fd, inode, size=size)
                result['checks'].append('small_buffers_and_missing_inode_preserve_guards')
                # Explicit cap and u32 length semantics of the pinned guest.
                for size in (8192, 2**32+4096):
                    buf = ctypes.create_string_buffer(b'Z'*8192, 8192)
                    args = Args(object=inode, size=size, pointer=ctypes.addressof(buf))
                    ctl.call(fd, INO_PATHS, args)
                    assert buf.raw[4096:] == b'Z'*4096
                result['checks'].append('ino_paths_size_cap_and_u32_semantics')
                # A client cannot make the daemon dereference a pointer from
                # the wire, nor can it declare a shorter tail than the ioctl
                # will write. Confirm rejection and daemon pointer scrubbing.
                ret, reply = raw_request(fd, INO_PATHS, 4096, 1, 4095)
                assert ret == -errno.EINVAL
                ret, reply = raw_request(fd, INO_PATHS, 4096, 1, 4096)
                assert ret == 0 and struct.unpack_from('=Q', reply, 48)[0] == 0
                result['checks'].append('wire_size_mismatch_rejected_and_wire_pointer_never_dereferenced')
                # Non-inline payload: FIEMAP returns its guest logical address.
                with (m/'a/nested/file').open('rb', buffering=0) as held:
                    fiemap = ctypes.create_string_buffer(32+56)
                    struct.pack_into('=QQIIII', fiemap, 0, 0, 2**64-1, 1, 0, 1, 0)
                    assert ctl.lib.ioctl(held.fileno(), 0xc020660b, fiemap) == 0
                    assert struct.unpack_from('=I', fiemap, 20)[0] == 1
                    address = struct.unpack_from('=Q', fiemap, 40)[0]
                root = int(b.cli('inspect-internal', 'rootid', m/'a').strip())
                result['logical_address'], result['tree_id'] = address, root
                for cmd in (LOGICAL_INO, LOGICAL_INO_V2):
                    for size in (0, 1, 15, 16, 24, 4096, 65536):
                        logical(ctl, fd, cmd, address, inode, root, size=size)
                logical(ctl, fd, LOGICAL_INO_V2, address, inode, root, flags=1)
                for cmd, size in ((LOGICAL_INO, 1024*1024), (LOGICAL_INO_V2, 2**32+65536)):
                    buf = ctypes.create_string_buffer(b'Z'*(65536+64), 65536+64)
                    args = Args(object=address, size=size, pointer=ctypes.addressof(buf))
                    ctl.call(fd, cmd, args)
                    assert buf.raw[65536:] == b'Z'*64
                args = Args(object=address, size=4096, flags=2, pointer=0)
                ctl.call(fd, LOGICAL_INO_V2, args, errno.EINVAL)
                args.pointer = 1
                ctl.call(fd, LOGICAL_INO_V2, args, errno.EINVAL)
                args.flags = 0
                args.reserved[0] = 1
                ctl.call(fd, LOGICAL_INO_V2, args, errno.EINVAL)
                logical(ctl, fd, LOGICAL_INO_V2, 2**63, inode, root, expected=errno.ENOENT)
                result['checks'].append('logical_ino_v1_v2_tuples_flags_small_buffers_and_errors')
                for cmd in (INO_PATHS, LOGICAL_INO, LOGICAL_INO_V2):
                    obj = inode if cmd == INO_PATHS else address
                    for pointer in (0, 1):
                        ctl.call(fd, cmd, Args(object=obj, size=4096, pointer=pointer), errno.EFAULT)
                    for pointer in (0, 1):
                        ctypes.set_errno(0)
                        assert ctl.lib.ioctl(fd, cmd, ctypes.c_void_p(pointer)) == -1
                        assert ctypes.get_errno() == errno.EFAULT
                    # A protected output mapping must produce EFAULT rather
                    # than terminate the client. The following valid request
                    # also checks continued use after the error.
                    memory = mmap.mmap(-1, 8192)
                    view = ctypes.c_char.from_buffer(memory)
                    at = ctypes.addressof(view)
                    libc = ctypes.CDLL(None, use_errno=True)
                    assert libc.mprotect(ctypes.c_void_p(at+4096), 4096, 0) == 0
                    try:
                        ctl.call(fd, cmd, Args(object=obj, size=4096, pointer=at+2048), errno.EFAULT)
                    finally:
                        assert libc.mprotect(ctypes.c_void_p(at+4096), 4096, 3) == 0
                        del view
                        memory.close()
                    if cmd == INO_PATHS:
                        assert set(paths(ctl, fd, inode)[0]) == {'nested/file', 'alias'}
                    else:
                        logical(ctl, fd, cmd, address, inode, root)
                result['checks'].append('null_invalid_and_partial_output_pointers_return_EFAULT_and_retry')
            finally:
                os.close(fd)
            disk.stop()
            disk.start(readonly=True)
            for name, seed in (('a', 'a'), ('b', 'b'), ('snap', 'a')):
                expected = hashlib.shake_256(seed.encode()).digest(131072)
                assert (disk.mount/name/'nested/file').read_bytes() == expected
                assert (disk.mount/name/'alias').read_bytes() == expected
            disk.stop()
            disk.offline()
            disk.success = True
        result.update(status='passed')
        result['checks'].append('readonly_remount_all_contents_and_offline_checksums')
    except BaseException:
        result.update(status='failed', traceback=traceback.format_exc())
        raise
    finally:
        write_json(a.output/'result.json', result)
    print(json.dumps(result, indent=2), flush=True)


if __name__ == '__main__':
    main()
