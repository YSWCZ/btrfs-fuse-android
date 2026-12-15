#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Inject pre/post clone notification failures on disposable FUSE mounts."""
import argparse
import ctypes
import errno
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ('bundle', 'driver', 'control-library', 'fault-library', 'output'):
        p.add_argument('--'+name, type=Path, required=True)
    p.add_argument('--options', default='cache_reads=1')
    a = p.parse_args()
    b = a.bundle.resolve()
    client = ctypes.CDLL(str(a.control_library.resolve()), use_errno=True)
    client.ioctl.argtypes = [ctypes.c_int, ctypes.c_ulong]
    client.ioctl.restype = ctypes.c_int
    def command(exe, *args):
        return [str(b/'lib/ld-linux-aarch64.so.1'), '--inhibit-cache',
                '--library-path', str(b/'lib'), str(exe), *map(str, args)]
    results = []
    with tempfile.TemporaryDirectory(prefix='btrfs-cache-fault-',dir='/dev') as temp:
        root = Path(temp)
        for mode in ('pre', 'post'):
            image, mount = root/f'{mode}.img', root/mode
            mount.mkdir()
            with image.open('xb') as file:
                file.truncate(4096*2**20)
            subprocess.run(command(b/'libexec/mkfs.btrfs','--nodiscard','-q',image),check=True)
            marker = root/f'{mode}-fail-once'
            logpath = root/f'{mode}.log'
            log = logpath.open('w+')
            env = os.environ.copy()
            env['LD_PRELOAD'] = str(a.fault_library.resolve())
            env['LKLFUSE_FAULT_SENTINEL'] = str(marker)
            proc = subprocess.Popen(command(a.driver.resolve(),image,mount,'-s','-f','-o',
                                            'type=btrfs,mb=256,'+a.options),
                                    env=env,stdout=log,stderr=log)
            fds = []
            try:
                deadline = time.monotonic()+30
                while not os.path.ismount(mount):
                    assert proc.poll() is None,logpath.read_text()
                    assert time.monotonic()<deadline
                    time.sleep(.02)
                (mount/'src').write_bytes(b'b'*8192)
                (mount/'dst').write_bytes(b'a'*8192)
                assert (mount/'dst').read_bytes()==b'a'*8192
                assert (mount/'dst').read_bytes()==b'a'*8192
                s=os.open(mount/'src',os.O_RDONLY);fds.append(s)
                d=os.open(mount/'dst',os.O_RDWR);fds.append(d)
                marker.write_text(mode)
                ctypes.set_errno(0)
                assert client.ioctl(d,0x40049409,ctypes.c_int(s))==-1
                assert ctypes.get_errno()==errno.EIO,ctypes.get_errno()
                assert not marker.exists()
                if mode=='pre':
                    assert os.pread(d,8192,0)==b'a'*8192
                    assert client.ioctl(d,0x40049409,ctypes.c_int(s))==0
                    assert os.pread(d,8192,0)==b'b'*8192
                    assert proc.poll() is None
                else:
                    try:os.pread(d,8192,0)
                    except OSError as e:assert e.errno in (errno.ENOTCONN,errno.EIO,errno.ENODEV)
                    else:raise AssertionError('disconnected mount served data')
                for fd in fds:os.close(fd)
                fds.clear()
                if os.path.ismount(mount):
                    subprocess.run(['umount',str(mount)],check=True,timeout=30)
                status=proc.wait(timeout=30)
                assert status == (0 if mode=='pre' else 1),status
                results.append({'mode':mode,'options':a.options,'ioctl_EIO':True,'sentinel_consumed':True,
                                'pre_rejected_and_retry_ok':mode=='pre',
                                'post_disconnected_before_reply':mode=='post',
                                'driver_status':status,'log':logpath.read_text()})
                print(mode,'notification failure handled',flush=True)
            finally:
                for fd in fds:os.close(fd)
                if os.path.ismount(mount):
                    subprocess.run(['umount',str(mount)],check=True,timeout=30)
                if proc.poll() is None:
                    proc.terminate();proc.wait(timeout=30)
                log.close()
    a.output.write_text(json.dumps(results,indent=2)+'\n')


if __name__=='__main__':main()
