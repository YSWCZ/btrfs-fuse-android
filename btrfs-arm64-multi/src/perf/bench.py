#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""Compare drivers on fresh temporary images, including fsync and remount checks.

Requires root, /dev/fuse, the original bundle and runnable ARM64 drivers.
The image directory selects the storage being measured; tmpfs is useful for
metadata overhead but does not measure persistent-storage write performance.
"""
import argparse
import ctypes
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time


parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--bundle", type=Path, required=True)
parser.add_argument("--driver", type=Path, required=True)
parser.add_argument("--label", required=True)
parser.add_argument("--image-dir", type=Path, required=True)
parser.add_argument("--work-dir", type=Path, default=Path("/dev"))
parser.add_argument("--mib", type=int, default=64)
parser.add_argument("--entries", type=int, default=1200)
parser.add_argument("--options", default="")
parser.add_argument("--memory", type=int, default=256, help="LKL memory in MiB")
parser.add_argument("--log-file", type=Path, help="save the driver's log after the test")
parser.add_argument("--readahead-kib", type=int,
                    help="set only this temporary mount's BDI read-ahead")
parser.add_argument("--control-library", type=Path,
                    help="also check cache coherence after a management reflink")
parser.add_argument("--legacy", action="store_true",
                    help="record known legacy directory failures without aborting")
args = parser.parse_args()
if args.mib < 1 or args.entries < 450:
    parser.error("--mib must be positive and --entries must be at least 450")
bundle = args.bundle.resolve()
driver = args.driver.resolve()
loader = bundle / "lib/ld-linux-aarch64.so.1"


def command(executable, *argv):
    return [str(loader), "--inhibit-cache", "--library-path", str(bundle / "lib"),
            str(executable), *map(str, argv)]


def checksum(path):
    digest = hashlib.sha256()
    with path.open("rb", buffering=0) as f:
        while chunk := f.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def driver_cpu_seconds(proc):
    fields = Path(f"/proc/{proc.pid}/stat").read_text().rsplit(")", 1)[1].split()
    return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")


class Dirent(ctypes.Structure):
    _fields_ = [("ino", ctypes.c_ulong), ("off", ctypes.c_long),
                ("reclen", ctypes.c_ushort), ("type", ctypes.c_ubyte),
                ("name", ctypes.c_char * 256)]


def check_cookies(path):
    libc = ctypes.CDLL(None, use_errno=True)
    libc.opendir.argtypes = [ctypes.c_char_p]
    libc.opendir.restype = ctypes.c_void_p
    libc.readdir.argtypes = [ctypes.c_void_p]
    libc.readdir.restype = ctypes.POINTER(Dirent)
    libc.telldir.argtypes = [ctypes.c_void_p]
    libc.telldir.restype = ctypes.c_long
    libc.seekdir.argtypes = [ctypes.c_void_p, ctypes.c_long]
    libc.closedir.argtypes = [ctypes.c_void_p]
    handle = libc.opendir(os.fsencode(path))
    assert handle
    try:
        for _ in range(350):
            assert libc.readdir(handle)
        cookie = libc.telldir(handle)
        expected = [libc.readdir(handle).contents.name for _ in range(100)]
        libc.seekdir(handle, cookie)
        actual = [libc.readdir(handle).contents.name for _ in range(100)]
        assert actual == expected, "seekdir lost or repeated entries"
        libc.seekdir(handle, 0)
        seen = []
        while entry := libc.readdir(handle):
            seen.append(entry.contents.name.decode())
        assert len(seen) == args.entries + 2
        assert len(set(seen)) == len(seen)
    finally:
        libc.closedir(handle)


with tempfile.TemporaryDirectory(prefix=".btrfs-perf-", dir=args.image_dir) as images, \
        tempfile.TemporaryDirectory(prefix="btrfs-perf-", dir=args.work_dir) as work:
    image = Path(images) / "test.img"
    mount = Path(work) / "mount"
    mount.mkdir()
    with image.open("xb") as f:
        f.truncate(max(512, args.mib * 3) * 1024 * 1024)
    subprocess.run(command(bundle / "libexec/mkfs.btrfs", "--nodiscard", "-q", image),
                   check=True, stdout=subprocess.DEVNULL)
    log = (Path(work) / "driver.log").open("w+")

    def start():
        options = f"type=btrfs,mb={args.memory}" + ("," + args.options if args.options else "")
        proc = subprocess.Popen(command(driver, image, mount, "-s", "-f", "-o", options),
                                stdout=log, stderr=log)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                log.seek(0)
                raise RuntimeError(log.read())
            if os.path.ismount(mount):
                # FUSE can be attached before the guest is ready.
                mount.stat()
                if args.readahead_kib is not None:
                    dev = mount.stat().st_dev
                    bdi = Path(f"/sys/class/bdi/{os.major(dev)}:{os.minor(dev)}")
                    (bdi / "read_ahead_kb").write_text(str(args.readahead_kib))
                return proc
            time.sleep(0.02)
        proc.terminate()
        proc.wait(timeout=30)
        raise TimeoutError("mount startup timed out")

    def stop(proc):
        subprocess.run(["umount", str(mount)], check=True, timeout=30)
        assert proc.wait(timeout=30) == 0

    results = {"label": args.label, "MiB": args.mib, "entries": args.entries,
               "memory_MiB": args.memory, "readahead_KiB": args.readahead_kib,
               "options": args.options}
    proc = start()
    try:
        dev = mount.stat().st_dev
        bdi = Path(f"/sys/class/bdi/{os.major(dev)}:{os.minor(dev)}/read_ahead_kb")
        if bdi.exists():
            results["actual_readahead_KiB"] = int(bdi.read_text())
        data = os.urandom(1024 * 1024)
        expected = hashlib.sha256()
        t = time.monotonic()
        with (mount / "payload").open("xb", buffering=0) as f:
            for _ in range(args.mib):
                assert f.write(data) == len(data)
            written = time.monotonic()
            os.fsync(f.fileno())
            synced = time.monotonic()
        results.update(write_s=written - t, write_fsync_s=synced - t,
                       durable_MiB_s=args.mib / (synced - t))
        for _ in range(args.mib):
            expected.update(data)
        t = time.monotonic()
        digest = checksum(mount / "payload")
        results["warm_read_MiB_s"] = args.mib / (time.monotonic() - t)
        assert digest == expected.hexdigest()
        cpu = driver_cpu_seconds(proc)
        t = time.monotonic()
        for _ in range(3):
            assert checksum(mount / "payload") == digest
        results["reopen_read_MiB_s"] = 3 * args.mib / (time.monotonic() - t)
        results["reopen_driver_cpu_s"] = driver_cpu_seconds(proc) - cpu
        # Cached data must be refreshed after writes, truncation and rename.
        cached = mount / "coherence"
        cached.write_bytes(b"old-data")
        assert cached.read_bytes() == b"old-data"
        assert cached.read_bytes() == b"old-data"
        cached.write_bytes(b"new-data")
        assert cached.read_bytes() == b"new-data"
        with cached.open("r+b") as f:
            f.truncate(3)
        assert cached.read_bytes() == b"new"
        replacement = mount / "replacement"
        replacement.write_bytes(b"replaced")
        replacement.replace(cached)
        assert cached.read_bytes() == b"replaced"
        results["reopen_cache_coherence_ok"] = True
        if args.control_library:
            client = ctypes.CDLL(str(args.control_library.resolve()), use_errno=True)
            client.ioctl.argtypes = [ctypes.c_int, ctypes.c_ulong]
            client.ioctl.restype = ctypes.c_int
            source = mount / "clone-source"
            source.write_bytes(b"b" * 8192)
            cached.write_bytes(b"a" * 8192)
            assert cached.read_bytes() == b"a" * 8192
            assert cached.read_bytes() == b"a" * 8192
            before_clone = cached.stat()
            with source.open("rb") as a, cached.open("r+b") as b:
                # FICLONE through the control socket, without O_TRUNC or
                # a FUSE write callback to invalidate the destination.
                ret = client.ioctl(b.fileno(), 0x40049409, ctypes.c_int(a.fileno()))
                if ret < 0:
                    raise OSError(ctypes.get_errno(), "management reflink failed")
            # Equal size/mtime defeats auto_cache's metadata heuristic.
            # Restore mtime to make the regression deterministic.
            os.utime(cached, ns=(before_clone.st_atime_ns, before_clone.st_mtime_ns))
            assert cached.read_bytes() == b"b" * 8192
            results["management_reflink_cache_coherence_ok"] = True
        directory = mount / "many"
        directory.mkdir()
        names = [f"f{i:05d}-" + "x" * 110 for i in range(args.entries)]
        t = time.monotonic()
        for name in names:
            (directory / name).touch()
        results["create_s"] = time.monotonic() - t
        t = time.monotonic()
        for _ in range(5):
            assert set(os.listdir(directory)) == set(names)
        results["list_5x_s"] = time.monotonic() - t
        t = time.monotonic()
        for _ in range(5):
            for name in names:
                assert (directory / name).stat().st_size == 0
        results["stat_5x_s"] = time.monotonic() - t
        cpu = driver_cpu_seconds(proc)
        t = time.monotonic()
        for _ in range(3):
            for name in names:
                with (directory / name).open("rb", buffering=0) as f:
                    assert f.read(1) == b""
        results["open_read_close_3x_s"] = time.monotonic() - t
        results["open_read_close_driver_cpu_s"] = driver_cpu_seconds(proc) - cpu
        # Small writable files exercise close-time FLUSH overhead, which the
        # read-only open benchmark deliberately avoids. Explicit fsync and
        # normal-unmount/remount checks follow the measured batch.
        small_data = os.urandom(4096)
        cpu = driver_cpu_seconds(proc)
        t = time.monotonic()
        for _ in range(3):
            for name in names:
                with (directory / name).open("r+b", buffering=0) as f:
                    assert f.write(small_data) == len(small_data)
        results["open_write_close_3x_s"] = time.monotonic() - t
        results["open_write_close_driver_cpu_s"] = driver_cpu_seconds(proc) - cpu
        for name in (names[0], names[-1]):
            assert (directory / name).read_bytes() == small_data
        fd = os.open(directory / names[0], os.O_RDWR)
        duplicate = os.dup(fd)
        os.close(fd)
        assert os.pwrite(duplicate, b"dup", 0) == 3
        os.fsync(duplicate)
        os.close(duplicate)
        assert (directory / names[0]).read_bytes() == b"dup" + small_data[3:]
        results["duplicate_close_write_ok"] = True
        try:
            check_cookies(directory)
            results["directory_cookies_ok"] = True
        except AssertionError:
            results["directory_cookies_ok"] = False
            if not args.legacy:
                raise
        # Check cache coherence for ordinary FUSE writes, append and rename.
        with (mount / "append").open("wb") as f:
            f.write(b"a")
        with (mount / "append").open("ab") as f:
            f.write(b"b")
        assert (mount / "append").read_bytes() == b"ab"
        (mount / "append").rename(mount / "renamed")
        assert not (mount / "append").exists()
        assert (mount / "renamed").stat().st_size == 2
    finally:
        stop(proc)
    proc = start()
    try:
        t = time.monotonic()
        assert checksum(mount / "payload") == digest
        results["remount_read_MiB_s"] = args.mib / (time.monotonic() - t)
        results["unsynced_metadata_survived_unmount"] = ((mount / "many").exists() and
            set(os.listdir(mount / "many")) == set(names))
        if not args.legacy:
            assert results["unsynced_metadata_survived_unmount"]
        assert (directory / names[0]).read_bytes() == b"dup" + small_data[3:]
        assert (directory / names[-1]).read_bytes() == small_data
        results["small_writes_survived_unmount"] = True
        results["remount_sha256_ok"] = True
    finally:
        stop(proc)
        if args.log_file:
            log.flush()
            log.seek(0)
            args.log_file.write_text(log.read())
        log.close()
    print(json.dumps(results, sort_keys=True), flush=True)
