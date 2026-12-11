#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0
"""Measure directory handles on a fresh temporary image and check their use.

Requires root and a runnable ARM64 bundle. Only the temporary mount is used.
RSS includes LKL; the held-minus-idle difference measures directory overhead.
"""
import argparse
import ctypes
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import time


class Dirent(ctypes.Structure):
    _fields_ = [("ino", ctypes.c_ulong), ("off", ctypes.c_long),
                ("reclen", ctypes.c_ushort), ("type", ctypes.c_ubyte),
                ("name", ctypes.c_char * 256)]


def check_interleaved(path, names):
    libc = ctypes.CDLL(None, use_errno=True)
    libc.opendir.argtypes = [ctypes.c_char_p]
    libc.opendir.restype = ctypes.c_void_p
    libc.readdir.argtypes = [ctypes.c_void_p]
    libc.readdir.restype = ctypes.POINTER(Dirent)
    libc.closedir.argtypes = [ctypes.c_void_p]
    left = libc.opendir(os.fsencode(path))
    assert left
    try:
        seen = []
        for _ in range(10):
            entry = libc.readdir(left)
            assert entry
            seen.append(entry.contents.name.decode())
        # Close and reuse another traversal's storage while left still has
        # unread entries and a live cookie in its independent batch.
        for _ in range(2):
            assert set(os.listdir(path)) == names
        while entry := libc.readdir(left):
            seen.append(entry.contents.name.decode())
        assert len(seen) == len(names) + 2
        assert set(seen) == names | {".", ".."}
    finally:
        assert libc.closedir(left) == 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--driver", type=Path, required=True)
    parser.add_argument("--label", required=True)
    parser.add_argument("--image-dir", type=Path, required=True)
    parser.add_argument("--handles", type=int, default=768)
    parser.add_argument("--iterations", type=int, default=4096)
    parser.add_argument("--log-file", type=Path)
    args = parser.parse_args()
    if not 1 <= args.handles <= 768 or args.iterations < 1:
        parser.error("--handles must be 1..768; --iterations must be positive")
    bundle = args.bundle.resolve()
    driver = args.driver.resolve()

    def command(exe, *argv):
        return [str(bundle / "lib/ld-linux-aarch64.so.1"), "--inhibit-cache",
                "--library-path", str(bundle / "lib"), str(exe), *map(str, argv)]

    def memory(proc):
        values = {}
        for line in Path(f"/proc/{proc.pid}/smaps_rollup").read_text().splitlines():
            fields = line.split()
            if fields[0] in ("Rss:", "Anonymous:", "Swap:"):
                values[fields[0][:-1] + "_KiB"] = int(fields[1])
        return values

    def cpu(proc):
        fields = Path(f"/proc/{proc.pid}/stat").read_text().rsplit(")", 1)[1].split()
        return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")

    result = {"label": args.label, "handles": args.handles,
              "iterations": args.iterations, "cpus": sorted(os.sched_getaffinity(0)),
              "driver_sha256": hashlib.sha256(driver.read_bytes()).hexdigest()}
    with tempfile.TemporaryDirectory(prefix="btrfs-dirs-", dir=args.image_dir) as temp:
        work = Path(temp)
        image = work / "test.img"
        mount = work / "mount"
        mount.mkdir()
        with image.open("xb") as file:
            file.truncate(512 * 1024 * 1024)
        subprocess.run(command(bundle / "libexec/mkfs.btrfs", "--nodiscard", "-q", image),
                       check=True, stdout=subprocess.DEVNULL)
        with (work / "driver.log").open("w+") as log:
            proc = subprocess.Popen(command(driver, image, mount, "-s", "-f", "-o",
                                            "type=btrfs,mb=256"), stdout=log, stderr=log)
            held = []
            try:
                deadline = time.monotonic() + 30
                while not os.path.ismount(mount):
                    if proc.poll() is not None:
                        log.seek(0)
                        raise RuntimeError(log.read())
                    if time.monotonic() >= deadline:
                        raise TimeoutError("mount startup timed out")
                    time.sleep(0.02)
                mount.stat()
                directory = mount / "directory"
                directory.mkdir()
                (directory / "child").write_bytes(b"directory regression")
                empty = mount / "empty"
                empty.mkdir()
                flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
                # Warm the path without reading directory contents.
                fd = os.open(directory, flags)
                os.close(fd)
                directory.stat()
                result["idle_memory"] = memory(proc)
                before_cpu, started = cpu(proc), time.monotonic()
                for _ in range(args.handles):
                    fd = os.open(directory, flags)
                    held.append(fd)
                    assert stat.S_ISDIR(os.fstat(fd).st_mode)
                result["hold_open_s"] = time.monotonic() - started
                result["hold_open_driver_cpu_s"] = cpu(proc) - before_cpu
                result["held_memory"] = memory(proc)
                result["held_extra_RSS_KiB"] = (
                    result["held_memory"]["Rss_KiB"] - result["idle_memory"]["Rss_KiB"])
                # Exercise fsync before getdents storage has ever been needed.
                os.fsync(held[0])
                directory.rename(mount / "moved")
                directory = mount / "moved"
                for fd in (held[0], held[-1]):
                    assert os.listdir(fd) == ["child"]
                    os.lseek(fd, 0, os.SEEK_SET)
                    assert os.listdir(fd) == ["child"]
                for fd in held:
                    os.close(fd)
                held.clear()
                directory.stat()
                before_cpu, started = cpu(proc), time.monotonic()
                for _ in range(args.iterations):
                    fd = os.open(directory, flags)
                    try:
                        assert stat.S_ISDIR(os.fstat(fd).st_mode)
                    finally:
                        os.close(fd)
                directory.stat()
                result["open_fstat_close_s"] = time.monotonic() - started
                result["open_fstat_close_driver_cpu_s"] = cpu(proc) - before_cpu
                before_cpu, started = cpu(proc), time.monotonic()
                for _ in range(512):
                    assert os.listdir(directory) == ["child"]
                    assert os.listdir(empty) == []
                result["list_1024x_s"] = time.monotonic() - started
                result["list_1024x_driver_cpu_s"] = cpu(proc) - before_cpu
                result["directory_fsync_rename_rewind_ok"] = True
                result["empty_and_repeated_list_ok"] = True
                paged = mount / "paged"
                paged.mkdir()
                names = {f"f{i:04d}-" + "x" * 110 for i in range(600)}
                for name in sorted(names):
                    (paged / name).touch()
                check_interleaved(paged, names)
                result["interleaved_paged_readdir_ok"] = True
            finally:
                for fd in held:
                    os.close(fd)
                if os.path.ismount(mount):
                    subprocess.run(["umount", str(mount)], check=True, timeout=30)
                if proc.poll() is None and not os.path.ismount(mount):
                    try:
                        status = proc.wait(timeout=30)
                    except subprocess.TimeoutExpired:
                        proc.terminate()
                        proc.wait(timeout=30)
                        raise
                    assert status == 0
                else:
                    assert proc.wait(timeout=30) == 0
                if args.log_file:
                    log.flush()
                    log.seek(0)
                    args.log_file.write_text(log.read())
        result["normal_unmount_ok"] = True
    print(json.dumps(result, sort_keys=True), flush=True)


if __name__ == "__main__":
    main()
