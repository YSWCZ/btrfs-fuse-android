#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Read approximate inode-table snapshots from the frozen r10 test driver.

Never stops the process, writes its memory, or reclaims host caches. The exact
SHA-256 pins the private struct layout; other builds require an explicit update
after checking their DWARF. Concurrent dispatch can change a chain during the
read; report that sample as inconsistent rather than calling it a driver error.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import time

REVIEWED_SHA256 = {
    # r26 LINK reply, DWARF confirms unchanged 96-byte layout.
    '692ba9292491272624e766211d067e9ab8ea9edd8e1da61e754cc30f8ba428ca',
    # r25 atomic batch watermark, DWARF confirms unchanged 96-byte layout.
    'df8732e3c62915b5331ba605c490a6d34ec1e1ee4af6a72bbd5aaf6988b68934',
    # r24 directory sync, confirmed 96-byte inode and identical offsets.
    '4785f8504fb64ea2b4b08fa538199b9c1d1c397975b54a5c5501d5ef6ee37091',
    # r23 file flags, DWARF layout matches r22.
    '00b6185837e854c736175047b8845e5e7e8639bc5b2933439cae040fbb20d612',
    # r22 by-ID deletion, same DWARF offsets and 96-byte size as r21.
    '50ff6732861695e0c73a895b5110d4e25409a5bb07440cf0cfa65aea7cf83b8b',
    # r21 subvolume deletion, DWARF confirms the r20 layout.
    '4c30ff140ab6383b0b46708829a454b73ea3b10103c9bf5dbd73f9d76389a082',
    # r20 targeted subvolume creation, DWARF matches the r19 layout.
    '5cbf4a24bc5a884b98584fd22d12f2cc79b0c3c8d8047109193e05822fcd0f81',
    # r19 namespace handling, same 96-byte layout.
    '14a04974530ea42e623c80b8c0ce09e79ce25ba1c660607872ebf50626f3c483',
    # r18 guest read-ahead, DWARF confirms the r17 layout.
    '23b07345de1d07250bbe5730b97aea5e0557b8715115071b1cea493bf9de62a0',
    # r17 directory dispatch, confirmed 96-byte layout with the same offsets.
    '31671b1b3e49f2ba43f4e139e97d6bf48d5a41f113158af34f3903ee2d83d8fd',
    # r16 read-ahead default, DWARF matches the r15 layout.
    '19bcc976f0da8708afc57f467e0312f68268972f1292103740dc8ffdece0255e',
    # r15 appends open-list links at 80 and 88. The 72-byte prefix is unchanged.
    '6e0642a34aae819309ac9e13aa01cd2cf7e111da0e38c612ff37fd9e1d99d2eb',
    '5f4669820f42060fcadddcd23e9db4b85e50cf0f7d2c8beea9e8cfd2f34110f7',
    # r11 changes reported attributes/ioctls, not the reviewed inode layout.
    'c1c45e68c058aecb8e5d82429fde5f6517d40098d4b2db7a821645c7909dff09',
    # r12 startup fd-table reserve; DWARF confirms the same 72-byte layout.
    '801b5ccd92596e62c53c6c57c6fc1445f2c89722fbd4f451373b6080aa05acbe',
    '3f351dbd86fb2f1ea071cfba7e70ddb18b8cb158d65e7952a96832d32b166da4',
    # r13 adds management output containers; node layout remains 72 bytes.
    # r14 appends cache_epoch at offset 72, preserving the observed prefix.
    '6be0198eab299f633e0009d84cdfa8c540d8b80ad85051b1058797781ff4b818',
    '9c4c3bd29e76086df35442389c0a7b454c2c2165225f0d7777f5bf9ff5c04551',
}


class InodeObserver:
    def __init__(self, driver, pid):
        self.driver, self.pid = Path(driver).resolve(), pid
        assert hashlib.sha256(self.driver.read_bytes()).hexdigest() in REVIEWED_SHA256
        self.proc = Path(f'/proc/{pid}')
        assert os.fsencode(self.driver) in (self.proc/'cmdline').read_bytes().split(b'\0')
        self.start_time = self.identity()
        self.base = int(next(line.split('-')[0] for line in (self.proc/'maps').read_text().splitlines()
                             if str(self.driver) in line and line.split()[2] == '00000000'), 16)
        self.symbols = {v.split()[3]: (int(v.split()[0], 16), int(v.split()[1], 16))
                        for v in subprocess.check_output(['nm', '-anS', str(self.driver)], text=True).splitlines()
                        if len(v.split()) == 4 and v.split()[3] in ('ids', 'next_id')}
        assert self.symbols['ids'][1] == 4096*8 and self.symbols['next_id'][1] == 8
        self.fd = os.open(self.proc/'mem', os.O_RDONLY)

    def identity(self):
        return (self.proc/'stat').read_text().rsplit(')', 1)[1].split()[19]

    def read(self, address, size):
        data = os.pread(self.fd, size, address)
        if len(data) != size:
            raise ProcessLookupError('short process-memory read')
        return data

    def snapshot(self):
        if self.identity() != self.start_time:
            raise ProcessLookupError('process identity changed')
        address = self.base+self.symbols['ids'][0]
        heads = self.read(address, 4096*8)
        seen, ids, fds = set(), set(), set()
        row = {'pid': self.pid, 'utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
               'approximate': True, 'consistent': True, 'nodes': 0, 'lookups': 0,
               'opens': 0, 'zero_ref_nodes': 0, 'max_guest_fd': -1}
        try:
            for bucket, pointer in enumerate(struct.unpack('<4096Q', heads)):
                while pointer:
                    if pointer in seen or len(seen) > 2000000:
                        raise ValueError('chain changed during observation')
                    seen.add(pointer)
                    # Common struct inode prefix: six uint64, fd/mode, two links.
                    node = self.read(pointer, 72)
                    ino, dev, tree, guest_ino, lookups, opens, fd, mode, by_id, by_key = struct.unpack('<6QiI2Q', node)
                    if ino % 4096 != bucket or ino in ids or fd < 0 or fd in fds:
                        raise ValueError(f'node changed during observation: bucket={bucket}, id={ino}, fd={fd}, duplicate_id={ino in ids}, duplicate_fd={fd in fds}')
                    ids.add(ino); fds.add(fd)
                    row['nodes'] += 1
                    row['lookups'] += lookups
                    row['opens'] += opens
                    row['zero_ref_nodes'] += not (lookups or opens)
                    row['max_guest_fd'] = max(row['max_guest_fd'], fd)
                    pointer = by_id
            if self.read(address, 4096*8) != heads:
                raise ValueError('bucket heads changed during observation')
        except (ValueError, OSError) as e:
            row.update(consistent=False, observation_error=str(e))
        row['last_node_id'] = struct.unpack('<Q', self.read(self.base+self.symbols['next_id'][0], 8))[0]
        for line in (self.proc/'status').read_text().splitlines():
            if line.startswith(('VmRSS:', 'VmHWM:', 'VmSwap:')):
                row[line.split(':')[0]+'_KiB'] = int(line.split()[1])
        return row

    def close(self):
        os.close(self.fd)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--driver', type=Path, required=True)
    p.add_argument('--pid', type=int, required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--interval', type=float, default=30)
    a = p.parse_args()
    if a.interval <= 0:
        p.error('interval must be positive')
    observer = InodeObserver(a.driver, a.pid)
    a.output.parent.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    try:
        with a.output.open('x') as out:
            while True:
                try: row = observer.snapshot()
                except (FileNotFoundError, ProcessLookupError): break
                row['observer_elapsed_s'] = time.monotonic()-started
                out.write(json.dumps(row)+'\n'); out.flush()
                print(json.dumps(row), flush=True)
                time.sleep(a.interval)
    finally:
        observer.close()


if __name__ == '__main__': main()
