#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Final-package recovery, space, backup and device acceptance on owned images."""
import argparse
import ctypes
import fcntl
import errno
import hashlib
import json
import os
from pathlib import Path
import selectors
import shutil
import stat
import stat
import subprocess
import sys
import time
import traceback

from release_common import Bundle, Image, MIB, host_state, sha256, sync_dir, write_json


def manifest(root):
    result, inodes = {}, {}
    for path in sorted(root.rglob('*')):
        s = path.lstat()
        rel = path.relative_to(root).as_posix()
        entry = {'mode': stat.S_IMODE(s.st_mode)}
        if stat.S_ISREG(s.st_mode):
            entry.update(type='file', size=s.st_size, sha256=sha256(path))
            inodes.setdefault(s.st_ino, []).append(rel)
        elif stat.S_ISDIR(s.st_mode):
            entry.update(type='directory')
        elif stat.S_ISLNK(s.st_mode):
            entry.update(type='symlink', target=os.readlink(path))
        else:
            raise AssertionError(f'unexpected object {path}')
        entry['xattrs'] = {name: os.getxattr(path, name, follow_symlinks=False).hex()
                           for name in os.listxattr(path, follow_symlinks=False)
                           if name.startswith('user.')}
        result[rel] = entry
    return {'entries': result,
            'hardlink_groups': sorted(sorted(v) for v in inodes.values() if len(v)>1)}


def crash_test(b, image_dir, output, options, cycles):
    result = {'cycles': []}
    with Image(b, image_dir, output, options=options) as disk:
        disk.start()
        m = disk.mount
        b.cli('subvolume', 'create', m/'work')
        anchor = os.urandom(2*MIB)
        with (m/'work/anchor').open('xb', buffering=0) as f:
            assert f.write(anchor) == len(anchor)
            os.fsync(f.fileno())
        sync_dir(m/'work')
        b.cli('subvolume', 'snapshot', '-r', m/'work', m/'baseline')
        b.cli('filesystem', 'sync', m)
        durable = {'work/anchor': hashlib.sha256(anchor).hexdigest(),
                   'baseline/anchor': hashlib.sha256(anchor).hexdigest()}
        code = '''import os,sys
from pathlib import Path
p=Path(sys.argv[1]); data=os.urandom(128*1024)
try:
 for n in range(100000):
  tmp=p/('tmp'+str(n%8)); target=p/('noise'+str(n%8))
  with tmp.open('wb',buffering=0) as f:
   assert f.write(data)==len(data)
   if n%7==0: os.fsync(f.fileno())
  tmp.replace(target)
  if n==3: print('ready',flush=True)
except OSError: pass
'''
        (m/'noise').mkdir()
        for cycle in range(cycles):
            parent = m/f'confirmed{cycle}'
            parent.mkdir()
            for i in range(3):
                data = os.urandom((i+1)*64*1024)
                path = parent/f'file{i}'
                with path.open('xb', buffering=0) as f:
                    assert f.write(data) == len(data)
                    os.fsync(f.fileno())
                durable[path.relative_to(m).as_posix()] = hashlib.sha256(data).hexdigest()
            # Namespace and data acknowledged before killing the driver.
            sync_dir(parent)
            sync_dir(m)
            writer = None
            active = cycle%2 == 1
            try:
                if active:
                    writer = subprocess.Popen([sys.executable, '-B', '-c', code, str(m/'noise')],
                                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                              text=True)
                    with selectors.DefaultSelector() as selector:
                        selector.register(writer.stdout, selectors.EVENT_READ)
                        if not selector.select(timeout=20):
                            raise TimeoutError('crash writer made no progress')
                        assert writer.stdout.readline().strip() == 'ready'
                    time.sleep(.03*(1+cycle%3))
                disk.crash()
            finally:
                if writer is not None:
                    try:
                        writer.communicate(timeout=20)
                    except subprocess.TimeoutExpired:
                        writer.kill()
                        writer.communicate(timeout=10)
            disk.start()
            for name, digest in durable.items():
                assert sha256(m/name) == digest, name
            b.cli('filesystem', 'sync', m)
            disk.stop()
            disk.offline()
            result['cycles'].append({'cycle': cycle, 'dirty_writer': active,
                                     'acknowledged_files_verified': len(durable),
                                     'recovery_and_offline_data_checksums': True})
            print('crash cycle passed: ' + str(cycle), flush=True)
            disk.start()
        disk.stop()
        result['checks'] = ['fsync_acknowledged_data_and_namespace_survived_SIGKILL',
                            'snapshot_anchor_unchanged', 'every_recovery_offline_checked']
        disk.success = True
    return result


def space_test(b, image_dir, output, options):
    result = {}
    with Image(b, image_dir, output, options=options, memory_mib=128) as disk:
        disk.start()
        m = disk.mount
        anchor = os.urandom(2*MIB)
        with (m/'anchor').open('xb', buffering=0) as f:
            assert f.write(anchor) == len(anchor)
            os.fsync(f.fileno())
        sync_dir(m)
        filler = m/'filler'
        total = 0
        data = os.urandom(MIB)
        try:
            with filler.open('xb', buffering=0) as f:
                for _ in range(320):
                    n = f.write(data)
                    assert n is not None and n > 0
                    total += n
                    os.fsync(f.fileno())
                raise AssertionError('no ENOSPC after exceeding image capacity')
        except OSError as e:
            assert e.errno == errno.ENOSPC, e
            result.update(enospc_errno=e.errno, bytes_written_before_enospc=total)
        disk.guard()
        assert (m/'anchor').read_bytes() == anchor
        filler.unlink()
        b.cli('filesystem', 'sync', m)
        recovery = os.urandom(4*MIB)
        with (m/'recovery').open('xb', buffering=0) as f:
            assert f.write(recovery) == len(recovery)
            os.fsync(f.fileno())
        sync_dir(m)
        assert (m/'recovery').read_bytes() == recovery
        disk.stop()
        disk.start(readonly=True)
        assert (m/'anchor').read_bytes() == anchor
        assert (m/'recovery').read_bytes() == recovery
        disk.stop()
        disk.offline()
        result['checks'] = ['guest_ENOSPC_at_128_MiB_LKL_memory', 'anchor_preserved',
                            'delete_sync_and_write_recovery', 'remount_and_offline_checksums']
        disk.success = True
    return result


def backup_test(b, image_dir, output, options):
    output = Path(output)
    result = {}
    with Image(b, image_dir, output/'source', options=options) as source, \
            Image(b, image_dir, output/'destination', options=options) as dest:
        source.start()
        dest.start()
        m, d = source.mount, dest.mount
        work = m/'work'
        b.cli('subvolume', 'create', work)
        (work/'nested').mkdir()
        for i in range(96):
            (work/'nested'/f'file{i}').write_bytes(os.urandom(4096+i))
        (work/'large').write_bytes(os.urandom(8*MIB))
        with (work/'sparse').open('xb', buffering=0) as f:
            f.seek(8*MIB-4096)
            f.write(b'z'*4096)
        os.link(work/'large', work/'hardlink')
        (work/'symlink').symlink_to('nested/file1')
        os.chmod(work/'nested/file1', 0o640)
        os.setxattr(work/'nested/file1', 'user.backup', b'full')
        base, nxt = m/'base', m/'next'
        b.cli('subvolume', 'snapshot', '-r', work, base)
        full, inc = source.root/'full.stream', source.root/'incremental.stream'
        b.cli('send', '-f', full, base)
        b.cli('receive', '-f', full, d)
        base_manifest = manifest(base)
        assert manifest(d/'base') == base_manifest, 'full receive metadata/content'
        with (work/'large').open('r+b', buffering=0) as f:
            f.seek(4*MIB)
            f.write(os.urandom(128*1024))
            os.fsync(f.fileno())
        (work/'nested/file0').unlink()
        (work/'nested/file2').rename(work/'renamed')
        with (work/'nested/file3').open('r+b', buffering=0) as f:
            f.truncate(731)
        (work/'created').write_bytes(b'incremental\n'*300)
        os.setxattr(work/'nested/file1', 'user.backup', b'incremental')
        os.chmod(work/'nested/file1', 0o600)
        os.link(work/'created', work/'new-hardlink')
        (work/'symlink').unlink()
        (work/'symlink').symlink_to('created')
        b.cli('subvolume', 'snapshot', '-r', work, nxt)
        b.cli('send', '-p', base, '-f', inc, nxt)
        b.cli('receive', '-f', inc, d)
        next_manifest = manifest(nxt)
        assert manifest(d/'next') == next_manifest, 'incremental receive metadata/content'
        assert manifest(d/'base') == base_manifest, 'parent changed after incremental receive'
        result.update(full_stream_bytes=full.stat().st_size,
                      incremental_stream_bytes=inc.stat().st_size,
                      full_stream_sha256=sha256(full), incremental_stream_sha256=sha256(inc))
        write_json(output/'base-manifest.json', base_manifest)
        write_json(output/'next-manifest.json', next_manifest)
        for disk in (source, dest):
            b.cli('filesystem', 'sync', disk.mount)
            disk.stop()
            disk.start(readonly=True)
            assert manifest(disk.mount/'base') == base_manifest
            assert manifest(disk.mount/'next') == next_manifest
            disk.stop()
            disk.offline()
            disk.success = True
        result['checks'] = ['full_send_receive', 'incremental_send_receive',
                            'file_contents_modes_xattrs_symlinks_hardlinks',
                            'parent_snapshot_preserved', 'both_remounts_and_offline_checksums']
    return result


def background_test(b, image_dir, output, options):
    # Adopt and reap only daemons forked by this test, so cleanup is observable.
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
        raise OSError(ctypes.get_errno(), 'set child subreaper')
    with Image(b, image_dir, output, options=options) as disk:
        m = disk.mount
        opts = 'type=btrfs,mb=256' + (','+options if options else '')
        wrapper = [shutil.which('sh'), str(b.path/'lklfuse')]
        bad = subprocess.run([*wrapper, str(disk.root/'does-not-exist'), str(m), '-s',
                              '-o', opts], stdout=disk.log, stderr=disk.log, timeout=45)
        assert bad.returncode != 0 and not os.path.ismount(m)
        pid = None
        try:
            good = subprocess.run([*wrapper, str(disk.image), str(m), '-s', '-o', opts],
                                  stdout=disk.log, stderr=disk.log, timeout=45)
            assert good.returncode == 0 and os.path.ismount(m)
            for item in Path('/proc').iterdir():
                if not item.name.isdigit():
                    continue
                try:
                    args = (item/'cmdline').read_bytes().split(b'\0')
                    status = (item/'status').read_text().splitlines()
                    parent = int(next(v.split()[1] for v in status if v.startswith('PPid:')))
                    if parent == os.getpid() and os.fsencode(disk.image) in args:
                        assert pid is None, 'multiple adopted test drivers'
                        pid = int(item.name)
                except (FileNotFoundError, ProcessLookupError):
                    continue
            assert pid is not None, 'background child not found'
            payload = os.urandom(MIB)
            (m/'payload').write_bytes(payload)
            # Execute the delivered btrfs wrapper as well as the driver wrapper.
            shown = subprocess.run([shutil.which('sh'), str(b.path/'btrfs'),
                                    'filesystem', 'show', str(m)], check=True, timeout=45,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            assert 'devid' in shown.stdout
            b.cli('filesystem', 'sync', m)
            subprocess.run(['umount', str(m)], check=True, timeout=60)
            deadline = time.monotonic()+60
            while time.monotonic() < deadline:
                got, status = os.waitpid(pid, os.WNOHANG)
                if got == pid:
                    pid = None
                    assert os.waitstatus_to_exitcode(status) == 0
                    break
                time.sleep(.05)
            assert pid is None, 'background daemon did not exit'
            disk.start(readonly=True)
            assert (m/'payload').read_bytes() == payload
            disk.stop()
            disk.offline()
            disk.success = True
        finally:
            if pid is not None:
                os.kill(pid, 9)
                os.waitpid(pid, 0)
    return {'checks': ['failed_start_returns_error_without_mount',
                       'background_returns_only_after_ready', 'delivered_shell_wrappers',
                       'sync_unmount_daemon_exit_remount_and_offline_check']}


def device_test(b, image_dir, output, options):
    loops = []
    with Image(b, image_dir, output, options=options, size_mib=512) as disk:
        try:
            second = disk.root/'second.img'
            with second.open('xb') as f:
                f.truncate(512*MIB)
            for image in (disk.image, second):
                # Android may expose loop-control while a free loop's device
                # node is absent in this mount namespace. Allocate only the
                # kernel-selected free index and create an owned private node
                # with the exact sysfs major/minor (not the index as minor).
                for attempt in range(16):
                    with open('/dev/loop-control', 'rb', buffering=0) as control:
                        index = fcntl.ioctl(control.fileno(), 0x4c82)
                    major, minor = map(int, Path(f'/sys/class/block/loop{index}/dev').read_text().split(':'))
                    name = str(disk.root/f'loop-{index}-{attempt}')
                    os.mknod(name, stat.S_IFBLK | 0o600, os.makedev(major, minor))
                    setup = subprocess.run(['losetup', name, str(image)], timeout=15,
                                           text=True, capture_output=True)
                    if setup.returncode == 0:
                        break
                    Path(name).unlink()
                else:
                    raise RuntimeError(f'cannot allocate a private test loop: {setup.stderr}')
                loop = Path(name)
                loops.append(loop)
                assert loop.is_block_device()
                backing = Path(f'/sys/class/block/loop{index}/loop/backing_file')
                assert Path(backing.read_text().strip()).resolve() == image.resolve()
            disk.backend = loops[0]
            disk.start()
            m = disk.mount
            b.cli('device', 'add', '-K', loops[1], m)
            b.cli('subvolume', 'create', m/'work')
            h = hashlib.sha256()
            with (m/'work/data').open('xb', buffering=0) as f:
                for _ in range(272):
                    data = os.urandom(MIB)
                    assert f.write(data) == len(data)
                    h.update(data)
                os.fsync(f.fileno())
            digest = h.hexdigest()
            b.cli('subvolume', 'snapshot', '-r', m/'work', m/'snapshot')
            b.cli('filesystem', 'sync', m)
            before = b.cli('filesystem', 'show', m)
            assert 'Total devices 2' in before
            disk.stop()
            disk.start(extra=(f'--device={loops[1]}',))
            assert sha256(m/'snapshot/data') == digest
            b.cli('device', 'remove', loops[1], m, timeout=180)
            after = b.cli('filesystem', 'show', m)
            assert 'Total devices 1' in after
            assert sha256(m/'work/data') == digest
            disk.stop()
            disk.start(readonly=True)
            assert sha256(m/'snapshot/data') == digest
            assert sha256(m/'work/data') == digest
            disk.stop()
            disk.offline()
            result = {'checks': ['two_devices_online_add', '272_MiB_data_and_snapshot',
                                  'assemble_two_members_and_verify', 'online_remove',
                                  'single_member_remount_and_offline_checksums'],
                      'data_sha256': digest, 'before': before, 'after': after}
            disk.success = True
        finally:
            disk.stop()
            for loop in reversed(loops):
                subprocess.run(['losetup', '--detach', str(loop)], check=True, timeout=30)
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--bundle', type=Path, required=True)
    p.add_argument('--image-dir', type=Path, default=Path('/dev'))
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--options', default='')
    p.add_argument('--crash-cycles', type=int, default=6)
    p.add_argument('--phase', choices=('all', 'crash', 'space', 'backup', 'background', 'device'),
                   default='all')
    a = p.parse_args()
    if a.crash_cycles < 2:
        p.error('at least two crash cycles are required')
    a.output.mkdir(parents=True, exist_ok=True)
    b = Bundle(a.bundle)
    result = {'driver_sha256': sha256(b.driver), 'options': a.options,
              'host_before': host_state(), 'status': 'running', 'phases': {}}
    phases = {'crash': crash_test, 'space': space_test, 'backup': backup_test,
              'background': background_test, 'device': device_test}
    started = time.monotonic()
    try:
        for name, run in phases.items():
            if a.phase not in ('all', name):
                continue
            args = (a.crash_cycles,) if name == 'crash' else ()
            result['phases'][name] = run(b, a.image_dir, a.output/name, a.options, *args)
            write_json(a.output/'result.json', result)
            print('acceptance phase passed: '+name, flush=True)
        result['status'] = 'passed'
    except BaseException:
        result.update(status='failed', error=traceback.format_exc())
        raise
    finally:
        result.update(host_after=host_state(), elapsed_s=time.monotonic()-started)
        write_json(a.output/'result.json', result)


if __name__ == '__main__':
    main()
