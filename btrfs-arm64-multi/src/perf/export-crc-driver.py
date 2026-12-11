#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""Export one writable field from the exact SDK checked by build.sh.

This offset is private to the archived ARM64 SDK; do not use on other builds.
The helper does not modify the name or instructions. The runtime HWCAP check
changes the name before kernel startup only when hardware CRC32C is available.
"""
from pathlib import Path
import struct
import subprocess
import sys


def export(objcopy, path):
    data = Path(path).read_bytes()
    header = struct.unpack_from('<16sHHIQQQIHHHHHH', data)
    if header[0][:6] != b'\x7fELF\x02\x01' or header[1:3] != (1, 183):
        raise ValueError('expected little-endian ARM64 ELF relocatable object')
    sections = [struct.unpack_from('<IIQQQQIIQQ', data, header[6]+i*header[11])
                for i in range(header[12])]
    names_section = sections[header[13]]
    names = data[names_section[4]:names_section[4]+names_section[5]]
    matches = []
    for section in sections:
        name = names[section[0]:].split(b'\0', 1)[0]
        if name == b'.data.rel.local':
            matches.append(section)
    if len(matches) != 1:
        raise ValueError('missing or ambiguous crypto algorithm section')
    section = matches[0]
    offset = 0x25ea0
    expected = b'crc32c-generic'.ljust(64, b'\0')
    if (section[1] != 1 or section[2] & 3 != 3 or
            section[5] < offset + 64 or
            data[section[4]+offset:section[4]+offset+64] != expected):
        raise ValueError('pinned CRC32C driver-name field mismatch')
    subprocess.run([objcopy, '--add-symbol',
                    'lklfuse_crc_driver_name=.data.rel.local:0x25ea0,global,object',
                    str(path)], check=True)


if __name__ == '__main__':
    if len(sys.argv) != 3:
        raise SystemExit('usage: export-crc-driver.py OBJCOPY LKL_CRC_OBJECT')
    export(sys.argv[1], sys.argv[2])
