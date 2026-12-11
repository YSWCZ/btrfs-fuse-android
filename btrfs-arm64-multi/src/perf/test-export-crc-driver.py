#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""Check that a changed SDK field cannot silently produce a driver-label alias."""
import importlib.util
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    'export_crc_driver', Path(__file__).with_name('export-crc-driver.py'))
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def fixture():
    # Minimal ELF64 relocatable with section-name and writable data sections.
    field = 0x25ea0
    names = b'\0.shstrtab\0.data.rel.local\0'
    headers_end = 64 + 3*64
    section_offset = headers_end + len(names)
    data = bytearray(section_offset + field + 64)
    ident = b'\x7fELF\x02\x01\x01' + bytes(9)
    struct.pack_into('<16sHHIQQQIHHHHHH', data, 0, ident, 1, 183, 1,
                     0, 0, 64, 0, 64, 0, 0, 64, 3, 1)
    struct.pack_into('<IIQQQQIIQQ', data, 128, 1, 3, 0, 0,
                     headers_end, len(names), 0, 0, 1, 0)
    struct.pack_into('<IIQQQQIIQQ', data, 192, 11, 1, 3, 0,
                     section_offset, field+64, 0, 0, 8, 0)
    data[headers_end:headers_end+len(names)] = names
    data[section_offset+field:section_offset+field+64] = b'crc32c-generic'.ljust(64, b'\0')
    return data


class ExportTest(unittest.TestCase):
    def check_data(self, data, valid):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td)/'lkl.o'
            path.write_bytes(data)
            with patch.object(module.subprocess, 'run') as run:
                if valid:
                    module.export('objcopy', path)
                    run.assert_called_once()
                    self.assertIn('lklfuse_crc_driver_name=.data.rel.local:0x25ea0,global,object',
                                  run.call_args.args[0])
                else:
                    with self.assertRaises((ValueError, struct.error, IndexError)):
                        module.export('objcopy', path)
                    run.assert_not_called()
            self.assertEqual(path.read_bytes(), data)

    def test_valid(self):
        self.check_data(fixture(), True)

    def test_field_changed(self):
        data = fixture()
        data[-64] = ord('x')
        self.check_data(data, False)

    def test_nonwritable(self):
        data = fixture()
        struct.pack_into('<Q', data, 192+8, 2)
        self.check_data(data, False)

    def test_wrong_arch(self):
        data = fixture()
        struct.pack_into('<H', data, 18, 62)
        self.check_data(data, False)

    def test_truncated(self):
        self.check_data(fixture()[:-1], False)


if __name__ == '__main__':
    unittest.main()
