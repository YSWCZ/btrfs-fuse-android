#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Fixed-work 4 KiB file workloads at a chosen client process count.

Uses a disposable image, normal unmount/remount, and exhaustive final checks.
Timing includes client data checks; tmpfs measures software, not storage speed.
Optional callback preload and FUSE debug are diagnostic runs, not speed claims.
"""
import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
import hashlib
import json
import math
import multiprocessing
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import tempfile
import time


def filename(index):
    return f"f{index:06d}-" + "x" * 48


def init_worker(barrier):
    global gate
    gate = barrier


def ping():
    return os.getpid()


def work(action, root, indices, repeats, payload, expected, entries):
    root = Path(root)
    paths = [root / filename(i) for i in indices]
    latencies, syncs = [], []
    gate.wait(timeout=60)
    if action.startswith("scan"):
        for _ in indices:
            started = time.perf_counter_ns()
            if action == "scan_names":
                assert len(os.listdir(root)) == entries
            else:
                with os.scandir(root) as stream:
                    sizes = [entry.stat().st_size for entry in stream]
                assert len(sizes) == entries and all(s == 4096 for s in sizes)
            latencies.append(time.perf_counter_ns() - started)
    else:
        for _ in range(repeats):
            for path in paths:
                started = time.perf_counter_ns()
                if action == "create":
                    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                elif action.startswith("read"):
                    fd = os.open(path, os.O_RDONLY)
                else:
                    fd = os.open(path, os.O_RDWR)
                try:
                    if action.startswith("read"):
                        assert os.read(fd, 4097) == expected
                    else:
                        assert os.pwrite(fd, payload, 0) == len(payload)
                    if action == "write_fsync":
                        sync_start = time.perf_counter_ns()
                        os.fsync(fd)
                        syncs.append(time.perf_counter_ns() - sync_start)
                finally:
                    os.close(fd)
                latencies.append(time.perf_counter_ns() - started)
    return latencies, syncs


def percentiles(values):
    ordered = sorted(values)
    if not ordered:
        return {}
    return {f"p{q}_us": ordered[math.ceil(len(ordered) * q / 100) - 1] / 1000
            for q in (50, 95, 99)} | {"max_us": max(ordered) / 1000}


def host_state():
    result = {}
    for path in (Path('/proc/pressure/memory'), Path('/proc/meminfo')):
        try:
            result[str(path)] = path.read_text()
        except OSError:
            pass
    for pattern in ('/sys/devices/system/cpu/cpufreq/policy*',
                    '/sys/class/power_supply/battery', '/sys/class/thermal/thermal_zone*'):
        for path in Path('/').glob(pattern.lstrip('/')):
            if 'thermal_zone' in str(path):
                fields = ('type', 'temp')
            elif 'policy' in str(path):
                fields = ('related_cpus', 'scaling_cur_freq', 'scaling_max_freq')
            else:
                fields = ('capacity', 'status', 'temp')
            values = {}
            for field in fields:
                try:
                    values[field] = (path / field).read_text().strip()
                except OSError:
                    pass
            if values:
                result[str(path)] = values
    return result


def driver_state(proc):
    fields = Path(f'/proc/{proc.pid}/stat').read_text().rsplit(')', 1)[1].split()
    result = {'cpu_s': (int(fields[11]) + int(fields[12])) / os.sysconf('SC_CLK_TCK')}
    for line in Path(f'/proc/{proc.pid}/status').read_text().splitlines():
        if line.startswith(('VmRSS:', 'VmSwap:')):
            result[line.split(':')[0] + '_KiB'] = int(line.split()[1])
    return result


METRIC = struct.Struct('<24s37Q')


def snapshot(path):
    """Read only a stable even sequence, then allow queued RELEASEs to settle."""
    previous = None
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        first = path.read_bytes()
        magic, version, count, seq = struct.unpack_from('<4Q', first)
        assert magic == 0x46434250524F4631 and version == 1 and count == 15
        assert len(first) == 32 + count * METRIC.size
        second = path.read_bytes()
        if seq % 2 == 0 and first == second:
            if first == previous:
                return {row[0].rstrip(b'\0').decode(): list(row[1:])
                        for row in (METRIC.unpack_from(first, 32 + i * METRIC.size)
                                    for i in range(count))}
            previous = first
        else:
            previous = None
        time.sleep(0.02)
    raise TimeoutError('callback counters did not settle')


def difference(before, after):
    result = {}
    for name, row in after.items():
        delta = [x - y for x, y in zip(row, before[name])]
        if not delta[0]:
            continue
        count, errors, wall, cpu, size, *hist = delta
        target = math.ceil(count * .95)
        seen = 0
        for index, n in enumerate(hist):
            seen += n
            if seen >= target:
                break
        result[name] = {'count': count, 'errors': errors, 'wall_ms': wall / 1e6,
                        'thread_cpu_ms': cpu / 1e6, 'bytes': size,
                        'mean_us': wall / count / 1000,
                        'p95_upper_us': 2**index / 1000, 'histogram_ns_pow2': hist}
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bundle', type=Path, required=True)
    parser.add_argument('--driver', type=Path, required=True)
    parser.add_argument('--control-library', type=Path, required=True)
    parser.add_argument('--image-dir', type=Path, required=True)
    parser.add_argument('--label', required=True)
    parser.add_argument('--clients', type=int, choices=(1, 4, 8), required=True)
    parser.add_argument('--files', type=int, default=1536)
    parser.add_argument('--repeats', type=int, default=4)
    parser.add_argument('--scans', type=int, default=64)
    parser.add_argument('--sync-files', type=int, default=128)
    parser.add_argument('--memory', type=int, default=256)
    parser.add_argument('--image-mib', type=int, default=4096,
                        help='sparse image capacity; small volumes can amplify metadata reservation waits')
    parser.add_argument('--profile-library', type=Path)
    parser.add_argument('--wait-library', type=Path)
    parser.add_argument('--debug', action='store_true')
    parser.add_argument('--options', default='')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if min(args.files, args.repeats, args.scans, args.sync_files, args.memory) < 1:
        parser.error('workload sizes must be positive')
    if args.image_mib < 256:
        parser.error('image capacity must be at least 256 MiB')
    if args.files < args.clients or args.scans < args.clients:
        parser.error('files and scans must be at least the client count')
    if args.profile_library and args.debug:
        parser.error('collect callback timings and debug request counts separately')
    bundle = args.bundle.resolve()
    driver = args.driver.resolve()

    def command(executable, *argv):
        return [str(bundle / 'lib/ld-linux-aarch64.so.1'), '--inhibit-cache',
                '--library-path', str(bundle / 'lib'), str(executable), *map(str, argv)]

    result = {'label': args.label, 'clients': args.clients, 'files': args.files,
              'repeats': args.repeats, 'scans': args.scans, 'memory_MiB': args.memory,
              'image_MiB': args.image_mib,
              'options': args.options,
              'driver_sha256': hashlib.sha256(driver.read_bytes()).hexdigest(),
              'diagnostic': bool(args.profile_library or args.wait_library or args.debug),
              'harness_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
              'cpus': sorted(os.sched_getaffinity(0)), 'host_before': host_state(),
              'phases': {}}
    if args.profile_library:
        result['profiler_sha256'] = hashlib.sha256(args.profile_library.read_bytes()).hexdigest()
    if args.wait_library:
        result['wait_profiler_sha256'] = hashlib.sha256(args.wait_library.read_bytes()).hexdigest()
    with tempfile.TemporaryDirectory(prefix='btrfs-small-', dir=args.image_dir) as temp:
        root = Path(temp)
        image, mount = root / 'disk.img', root / 'mount'
        mount.mkdir()
        with image.open('xb') as file:
            file.truncate(args.image_mib * 2**20)
        subprocess.run(command(bundle / 'libexec/mkfs.btrfs', '--nodiscard', '-q', image),
                       check=True, stdout=subprocess.DEVNULL)
        proc, generation = None, 0
        logpath = root / 'driver.log'
        log = logpath.open('w+')
        def start():
            nonlocal proc, generation
            generation += 1
            stats_path = root / f'callbacks-{generation}'
            env = os.environ.copy()
            preloads = []
            if args.profile_library:
                preloads.append(str(args.profile_library.resolve()))
                env['LKLFUSE_PROFILE_STATS'] = str(stats_path)
            if args.wait_library:
                preloads.append(str(args.wait_library.resolve()))
                env['LKLFUSE_WAIT_TRACE'] = str(root / f'waits-{generation}')
            if preloads:
                env['LD_PRELOAD'] = ':'.join(preloads)
            proc = subprocess.Popen(command(driver, image, mount, '-s', '-f',
                                            *(['-d'] if args.debug else []), '-o',
                                            f'type=btrfs,mb={args.memory}' +
                                            (',' + args.options if args.options else '')),
                                    env=env, stdout=log, stderr=log)
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise RuntimeError(logpath.read_text())
                if os.path.ismount(mount):
                    mount.stat()
                    return stats_path
                time.sleep(.02)
            raise TimeoutError('mount startup timed out')

        def stop():
            nonlocal proc
            if proc is None:
                return
            if os.path.ismount(mount):
                subprocess.run(['umount', str(mount)], check=True, timeout=30)
            try:
                status = proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.terminate()
                proc.wait(timeout=30)
                raise
            proc = None
            assert status == 0, logpath.read_text()

        def manage(*argv):
            env = os.environ.copy()
            env['LD_PRELOAD'] = str(args.control_library.resolve())
            return subprocess.check_output(command(bundle / 'libexec/btrfs', *argv, mount),
                                           env=env, text=True)

        def sync_guest():
            started = time.monotonic()
            manage('filesystem', 'sync')
            return time.monotonic() - started

        data = os.urandom(4096)
        updated, synced = b'W' + data[1:], b'S' + data[1:]
        count_synced = min(args.files, args.sync_files)
        try:
            start()
            dataset, created = mount / 'dataset', mount / 'created'
            dataset.mkdir()
            created.mkdir()
            for i in range(args.files):
                (dataset / filename(i)).write_bytes(data)
            stop()
            stats_path = start()
            result['space_before'] = manage('filesystem', 'df', '-b')
            context = multiprocessing.get_context('fork')
            barrier = context.Barrier(args.clients + 1)
            with ProcessPoolExecutor(args.clients, mp_context=context,
                                     initializer=init_worker, initargs=(barrier,)) as pool:
                # Start worker processes before taking measured snapshots.
                futures = [pool.submit(ping) for _ in range(args.clients)]
                for future in futures:
                    future.result(timeout=30)
                phases = [
                    ('create', created, args.files, 1, data, data),
                    ('read_once', dataset, args.files, 1, data, data),
                    ('read_reopen', dataset, args.files, args.repeats, data, data),
                    ('overwrite', dataset, args.files, args.repeats, updated, data),
                    ('scan_names', dataset, args.scans, 1, updated, updated),
                    ('scan_stat', dataset, args.scans, 1, updated, updated),
                    ('write_fsync', dataset, count_synced, 1, synced, updated)]
                for action, directory, total, repeats, payload, expected in phases:
                    before_cb = snapshot(stats_path) if args.profile_library else None
                    log_begin = logpath.stat().st_size
                    before = driver_state(proc)
                    futures = [pool.submit(work, action, str(directory),
                                           list(range(client, total, args.clients)), repeats,
                                           payload, expected, args.files)
                               for client in range(args.clients)]
                    raw_started = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
                    started = time.monotonic()
                    barrier.wait(timeout=60)
                    batches = [future.result(timeout=120) for future in futures]
                    seconds = time.monotonic() - started
                    raw_ended = time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)
                    after = driver_state(proc)
                    latencies = [n for batch in batches for n in batch[0]]
                    syncs = [n for batch in batches for n in batch[1]]
                    phase = {'seconds': seconds, 'operations': len(latencies),
                             'interval_raw_ns': [raw_started, raw_ended],
                             'operations_s': len(latencies) / seconds,
                             'latency': percentiles(latencies), 'fsync': percentiles(syncs),
                             'driver_cpu_s': after['cpu_s'] - before['cpu_s'],
                             'driver_RSS_KiB': after['VmRSS_KiB'],
                             'driver_Swap_KiB': after['VmSwap_KiB']}
                    if args.profile_library:
                        phase['callbacks'] = difference(before_cb, snapshot(stats_path))
                    if args.debug:
                        time.sleep(.05)
                        messages = logpath.read_bytes()[log_begin:].decode(errors='replace')
                        phase['fuse_requests'] = dict(Counter(re.findall(
                            r'opcode: ([A-Z_]+) \(', messages)))
                    if action in ('create', 'overwrite', 'write_fsync'):
                        phase['guest_sync_after_s'] = sync_guest()
                    phase['host_after'] = host_state()
                    result['phases'][action] = phase
                    print(f'{args.label}: {action} {phase["operations_s"]:.0f} ops/s',
                          file=sys.stderr, flush=True)
            result['space_after'] = manage('filesystem', 'df', '-b')
            result['image_allocated_bytes'] = image.stat().st_blocks * 512
            stop()
            if args.wait_library:
                raw = (root / f'waits-{generation}').read_bytes()
                record = struct.Struct('<28Q')
                assert len(raw) % record.size == 0
                result['slow_semaphore_waits'] = [
                    {'start_raw_ns': row[0], 'end_raw_ns': row[1], 'tid': row[2],
                     'pc_offsets': list(row[4:4 + row[3]])}
                    for row in record.iter_unpack(raw)]
            start()
            assert set(os.listdir(dataset)) == {filename(i) for i in range(args.files)}
            assert set(os.listdir(created)) == {filename(i) for i in range(args.files)}
            for i in range(args.files):
                assert (created / filename(i)).read_bytes() == data
                assert (dataset / filename(i)).read_bytes() == (synced if i < count_synced else updated)
            stop()
            result['all_files_remount_verified'] = True
            result['host_after'] = host_state()
        finally:
            stop()
            log.flush()
            args.output.with_suffix('.log').write_text(logpath.read_text())
            log.close()
    args.output.write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps({'label': args.label, 'all_files_remount_verified': True}))


if __name__ == '__main__':
    main()
