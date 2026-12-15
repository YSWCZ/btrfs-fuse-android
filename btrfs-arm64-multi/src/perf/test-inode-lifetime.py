#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Check large-tree allocation, live inode identity, and node reclamation."""
import argparse
from contextlib import contextmanager
import hashlib
import importlib.util
import mmap
import os
from pathlib import Path
import time
import traceback

from release_common import Bundle, Image, sha256, sync_dir, write_json

spec = importlib.util.spec_from_file_location('observe_inodes', Path(__file__).with_name('observe-inodes.py'))
observer_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(observer_module)


@contextmanager
def report_failure(output, result):
    try:
        yield
    except BaseException as error:
        result.update(status='failed', error=repr(error), traceback=traceback.format_exc())
        write_json(output/'result.json', result)
        raise


def progress(output, result, phase, **details):
    result['progress'] = {'phase': phase, **details}
    write_json(output/'status.json', result)


def settled(observer, maximum=None):
    deadline = time.monotonic()+10
    while True:
        row = observer.snapshot()
        if row['consistent'] and (maximum is None or row['nodes'] <= maximum):
            return row
        if time.monotonic() >= deadline:
            raise AssertionError(f'node table did not settle: {row}, expected at most {maximum}')
        time.sleep(.05)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--bundle', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--files', type=int, default=8192)
    p.add_argument('--rounds', type=int, default=4)
    p.add_argument('--memory', type=int, default=128)
    p.add_argument('--options', default='')
    p.add_argument('--hold-lookups', action='store_true',
                   help='pin every host inode with O_PATH through the scan to force fd-table growth')
    a = p.parse_args()
    if a.files < 1024 or a.rounds < 2:
        p.error('files >= 1024 and rounds >= 2')
    b = Bundle(a.bundle)
    result = {'driver_sha256': sha256(b.driver), 'files_per_round': a.files,
              'rounds': [], 'memory_MiB': a.memory, 'options': a.options,
              'global_cache_drop': False, 'hold_lookup_references': a.hold_lookups,
              'status': 'running'}
    a.output.mkdir(parents=True, exist_ok=True)
    with report_failure(a.output, result), Image(b, Path('/dev'), a.output, size_mib=4096,
               memory_mib=a.memory, options=a.options) as disk:
        disk.start()
        observer = observer_module.InodeObserver(b.driver, disk.proc.pid)
        try:
            baseline = settled(observer)
            result['baseline'] = baseline
            m = disk.mount
            anchor = hashlib.shake_256(b'anchor').digest(65536)
            (m/'anchor').write_bytes(anchor)
            for cycle in range(a.rounds):
                started = time.monotonic()
                progress(a.output, result, 'creating', cycle=cycle)
                folder = m/f'cycle{cycle}'
                folder.mkdir()
                lookup_pins = []
                for i in range(a.files):
                    sub = folder/f'd{i//128:04d}'
                    sub.mkdir(exist_ok=True)
                    path = sub/f'f{i:06d}'
                    path.write_bytes(hashlib.shake_256(f'{cycle}-{i}'.encode()).digest(4096))
                    if a.hold_lookups:
                        lookup_pins.append(os.open(path, os.O_PATH | os.O_NOFOLLOW))
                progress(a.output, result, 'directory_sync', cycle=cycle, held=len(lookup_pins))
                before_sync = time.monotonic_ns()
                sync_dir(folder)
                sync_ns = time.monotonic_ns() - before_sync
                created = settled(observer)
                progress(a.output, result, 'scanning', cycle=cycle, created=created, verified_files=0)
                count = 0
                for sub in folder.iterdir():
                    for entry in os.scandir(sub):
                        assert entry.stat().st_size == 4096
                        i = int(entry.name[1:])
                        assert Path(entry.path).read_bytes() == hashlib.shake_256(f'{cycle}-{i}'.encode()).digest(4096)
                        count += 1
                        if count % 1024 == 0:
                            progress(a.output, result, 'scanning', cycle=cycle,
                                     created=created, verified_files=count)
                assert count == a.files
                held = []
                for i in range(32):
                    path = folder/f'd{i//128:04d}'/f'f{i:06d}'
                    f = path.open('r+b', buffering=0)
                    view = mmap.mmap(f.fileno(), 0)
                    expected = view[:]
                    os.link(path, path.with_name(f'alias{i}'))
                    held.append((f, view, expected))
                scanned = settled(observer)
                if a.hold_lookups:
                    assert scanned['nodes'] >= a.files, scanned
                    assert scanned['max_guest_fd'] >= a.files, scanned
                for pin in lookup_pins:
                    os.close(pin)
                progress(a.output, result, 'deleting', cycle=cycle, scanned=scanned)
                # A deleted inode must stay alive exactly while fd/mmap holds it.
                for sub in folder.iterdir():
                    for path in sub.iterdir(): path.unlink()
                    sub.rmdir()
                folder.rmdir()
                deleted_held = settled(observer, maximum=baseline['nodes']+36)
                for f, view, expected in held:
                    assert os.fstat(f.fileno()).st_nlink == 0
                    assert view[:] == expected
                    os.pwrite(f.fileno(), b'B'*64, 0)
                    assert view[:64] == b'B'*64
                    view[2048:2112] = b'C'*64
                    view.flush(); os.fsync(f.fileno())
                    assert os.pread(f.fileno(), 64, 0) == b'B'*64
                for f, view, _ in held: view.close(); f.close()
                reclaimed = settled(observer, maximum=baseline['nodes']+3)
                assert reclaimed['opens'] == 0
                assert reclaimed['zero_ref_nodes'] == 0
                assert (m/'anchor').read_bytes() == anchor
                b.cli('filesystem', 'sync', m)
                row = {'cycle': cycle, 'seconds': time.monotonic()-started,
                       'created': created, 'scanned': scanned, 'directory_sync_ns': sync_ns,
                       'deleted_with_32_live_mmaps': deleted_held, 'reclaimed': reclaimed}
                result['rounds'].append(row)
                progress(a.output, result, 'cycle_complete', cycle=cycle)
                print(row, flush=True)
        finally:
            observer.close()
        sync_dir(m)
        progress(a.output, result, 'readonly_remount')
        disk.stop(); disk.start(readonly=True)
        assert set(os.listdir(m)) == {'anchor'}
        assert (m/'anchor').read_bytes() == anchor
        disk.stop(); disk.offline()
        result.update(status='passed', checks=['all_created_data_verified',
            'unlink_and_hardlink_with_live_fd_mmap', 'nodes_return_to_baseline_each_round',
            'no_zero_reference_node_retention', 'readonly_remount_and_offline_data_checksums'])
        disk.success = True
    write_json(a.output/'result.json', result)


if __name__ == '__main__': main()
