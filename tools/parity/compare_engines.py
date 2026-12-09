"""Docker-free local comparison of the frozen Python reference and the Rust candidate.

Both engines are launched the way the M3 parity scenarios launch them
(``tools.parity.m3_scenarios``): the reference as Gunicorn with one worker and
eight threads from the archived ``ddcaa33`` tree, the candidate as
``bth-candidate serve`` with the isolated-m2/isolated-m3 opt-ins. Both talk to
the same scripted loopback provider with a fixed per-call delay, so cache-miss
latency has the same provider floor on both sides and cache-hit latency shows
engine overhead. Upstream/provider concurrency settings are raised to 32 for
both engines (documented in the output) so the default two-inflight gate does
not hide engine behaviour; every other setting stays at its default.

Each repeat is a fresh engine process. The tool reports cold start to ready,
idle and sampled-peak RSS from /proc (master plus children, as in
``benchmark.py``), per-request p50/p95/p99 latency and wall-clock throughput
for ``/translate/batch`` at fixed concurrency levels for cache misses (unique
paragraphs) and hits (the same paragraphs again, verified by an unchanged
provider call count), plus on-disk runtime size: the Rust release binary size
and the installed site-packages footprint of the pinned Python runtime
requirements. The Python figure is a dependency-tree size, not an image size.

Loopback sockets and synthetic text/credentials only; no Docker, no external
provider, no deployment state. Standard library only.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import platform
import re
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time

from tools.parity.benchmark import rss_kib
from tools.parity.m3_scenarios import TOKEN, Provider, Script, _environment, _stop
from tools.parity.reference import exchange
from tools.parity.source import REVISION, ROOT, reference_source

SETTINGS = {'BT_MAX_UPSTREAM_INFLIGHT': '32', 'BT_MAX_CONCURRENT': '32'}
# Default admission allows 300 requests/minute per client; keep one launch
# comfortably below that so admission never shapes the measurement.
MAX_REQUESTS_PER_LAUNCH = 250


# --- Pure logic (unit-tested) ------------------------------------------------

def percentile(values, pct):
    """Nearest-rank percentile: the value at rank ceil(pct/100 * n)."""
    if not values:
        raise ValueError('percentile of an empty sample')
    if not 0 <= pct <= 100:
        raise ValueError('pct must be between 0 and 100')
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100 * len(ordered)))
    return ordered[rank - 1]


def summarize_latencies(latencies_ms, wall_seconds):
    if not latencies_ms:
        raise ValueError('no latencies to summarize')
    if wall_seconds <= 0:
        raise ValueError('wall_seconds must be positive')
    return {
        'count': len(latencies_ms),
        'p50_ms': round(percentile(latencies_ms, 50), 3),
        'p95_ms': round(percentile(latencies_ms, 95), 3),
        'p99_ms': round(percentile(latencies_ms, 99), 3),
        'requests_per_second': round(len(latencies_ms) / wall_seconds, 2),
    }


def aggregate(values):
    """Median and spread (min/max) across repeats."""
    if not values:
        raise ValueError('cannot aggregate an empty sample')
    return {
        'median': round(statistics.median(values), 3),
        'min': round(min(values), 3),
        'max': round(max(values), 3),
        'n': len(values),
    }


def parse_mem_total_kib(meminfo_text):
    for line in meminfo_text.splitlines():
        if line.startswith('MemTotal:'):
            return int(line.split()[1])
    raise ValueError('MemTotal not found in meminfo')


def parse_cpu_model(cpuinfo_text):
    for line in cpuinfo_text.splitlines():
        if line.startswith('model name'):
            return line.split(':', 1)[1].strip()
    return 'unknown'


def parse_vmrss_kib(status_text):
    for line in status_text.splitlines():
        if line.startswith('VmRSS:'):
            return int(line.split()[1])
    raise ValueError('VmRSS not found in status')


def pinned_requirement_names(requirements_text):
    return re.findall(r'^([A-Za-z0-9_.-]+)==', requirements_text, re.M)


def _directory_size_kib(path):
    total = 0
    for entry in path.rglob('*'):
        if entry.is_file() and not entry.is_symlink():
            total += entry.stat().st_size
    return round(total / 1024, 1)


def distribution_sizes_kib(site_packages, names):
    """Installed KiB per distribution name under a site-packages directory."""
    site_packages = Path(site_packages)
    sizes = {}
    for name in names:
        normalized = re.sub(r'[-_.]+', '_', name).lower()
        candidates = [site_packages / normalized,
                      site_packages / normalized.replace('_', '-')]
        candidates += list(site_packages.glob(f'{normalized}-*.dist-info'))
        candidates += list(site_packages.glob(f'{normalized.replace("_", "-")}-*.dist-info'))
        total = 0.0
        seen = set()
        for candidate in candidates:
            if candidate.is_dir() and candidate.resolve() not in seen:
                seen.add(candidate.resolve())
                total += _directory_size_kib(candidate)
        sizes[name] = round(total, 1)
    return sizes


def validate_config(repeats, delay_seconds, levels, paragraphs):
    if not 1 <= repeats <= 5:
        raise ValueError('repeats must be between 1 and 5')
    if not 0 < delay_seconds <= 0.5:
        raise ValueError('provider delay must be in (0, 0.5] seconds')
    if not levels or len(set(levels)) != len(levels) or any(not 1 <= level <= 32 for level in levels):
        raise ValueError('concurrency levels must be unique values in 1..32')
    if not 1 <= paragraphs <= 10:
        raise ValueError('paragraphs per batch must be between 1 and 10')
    if 2 * sum(levels) > MAX_REQUESTS_PER_LAUNCH:
        raise ValueError('workload exceeds the per-launch admission budget; '
                         'lower levels or paragraphs')


def machine_fingerprint():
    cpu_model = parse_cpu_model(Path('/proc/cpuinfo').read_text())
    mem_total_kib = parse_mem_total_kib(Path('/proc/meminfo').read_text())
    revision = dirty = None
    if (ROOT / '.git').exists():
        revision = subprocess.check_output(
            ['git', '-C', str(ROOT), 'rev-parse', 'HEAD'], text=True, timeout=10).strip()
        dirty = bool(subprocess.check_output(
            ['git', '-C', str(ROOT), 'status', '--porcelain'], timeout=10))
    return {
        'cpu_model': cpu_model,
        'logical_cpus': os.cpu_count(),
        'mem_total_kib': mem_total_kib,
        'kernel': platform.release(),
        'architecture': platform.machine(),
        'harness_revision': revision,
        'harness_dirty': dirty,
        'reference_revision': REVISION,
        'python': platform.python_version(),
    }


# --- Engine launch (mirrors tools/parity/m3_scenarios.py) --------------------

@contextmanager
def _provider(delay_seconds):
    from http.server import ThreadingHTTPServer
    rules = [{'responses': [{'reply': 'echo', 'delay': delay_seconds}]}]
    with ThreadingHTTPServer(('127.0.0.1', 0), Provider) as server:
        server.daemon_threads = True
        server.script = Script(rules)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(timeout=5)


def _provider_calls(server):
    with server.script.lock:
        return len(server.script.requests)


@contextmanager
def _reference_engine(provider_port):
    if sys.version_info[:2] != (3, 11):
        raise RuntimeError('the frozen reference requires Python 3.11')
    with reference_source() as source_root, \
            tempfile.TemporaryDirectory(prefix='bth-cmp-ref-') as directory:
        data = Path(directory) / 'private'
        data.mkdir(mode=0o700)
        with socket.socket() as listener, tempfile.TemporaryFile() as log:
            listener.bind(('127.0.0.1', 0))
            listener.listen(2048)
            port = listener.getsockname()[1]
            env = {'PATH': os.defpath, 'LANG': 'C.UTF-8', 'HOME': directory,
                   'PYTHONPATH': str(source_root), 'PYTHONDONTWRITEBYTECODE': '1',
                   'BT_CACHE_DIR': str(data), 'DB_PATH': str(data / 'translations.db'),
                   **_environment(SETTINGS, provider_port)}
            started = time.monotonic()
            process = subprocess.Popen(
                [sys.executable, '-m', 'gunicorn', '--bind', f'fd://{listener.fileno()}',
                 '--workers', '1', '--threads', '8', '--timeout', '120',
                 '--worker-tmp-dir', '/dev/shm', '--chdir', str(source_root), 'server:app'],
                env=env, cwd=directory, stdout=log, stderr=log,
                pass_fds=(listener.fileno(),), start_new_session=True)
            listener.close()
            try:
                deadline = time.monotonic() + 20
                while True:
                    if process.poll() is not None or time.monotonic() > deadline:
                        log.seek(0)
                        raise RuntimeError('reference engine did not become ready: '
                                           + log.read()[-2000:].decode(errors='replace'))
                    try:
                        if exchange(port, None, 'GET', '/ping')['status'] == 200:
                            break
                    except (OSError, http.client.HTTPException):
                        time.sleep(0.05)
                yield port, process.pid, (time.monotonic() - started) * 1000
            finally:
                _stop(process, 'reference')


@contextmanager
def _candidate_engine(binary, provider_port):
    from tools.parity.candidate_smoke import Instance, fixture_port
    with tempfile.TemporaryDirectory(prefix='bth-cmp-cand-') as directory:
        root = Path(directory) / 'root'
        root.mkdir(mode=0o700)
        port = fixture_port()
        env = {'PATH': os.defpath, 'HOME': directory, 'LANG': 'C.UTF-8',
               'BT_RUNTIME_ENGINE': 'rust-candidate', 'BT_CANDIDATE_STORAGE': 'isolated-m2',
               'BT_CANDIDATE_TRANSLATION': 'isolated-m3', 'BT_CANDIDATE_PORT': str(port),
               'BT_CANDIDATE_DATA_ROOT': str(root), **_environment(SETTINGS, provider_port)}
        with tempfile.TemporaryFile() as stderr:
            started = time.monotonic()
            process = subprocess.Popen([str(binary), 'serve'], cwd=root, env=env,
                                       stdout=subprocess.PIPE, stderr=stderr,
                                       start_new_session=True)
            try:
                Instance(process, port, root).wait_ready()
                yield port, process.pid, (time.monotonic() - started) * 1000
            except Exception:
                if process.poll() is None:
                    stderr.seek(0)
                    raise AssertionError('candidate failed: '
                                         + stderr.read()[-2000:].decode(errors='replace'))
                raise
            finally:
                _stop(process, 'candidate')
                process.stdout.close()


# --- Measurement --------------------------------------------------------------

def _batch_once(port, paragraphs):
    started = time.monotonic()
    response = exchange(port, TOKEN, 'POST', '/translate/batch', {
        'paragraphs': paragraphs, 'source_lang': 'English', 'target_lang': 'Spanish',
    }, timing=True)
    elapsed_ms = (time.monotonic() - started) * 1000
    if response['status'] != 200:
        raise AssertionError(f"batch failed: {response['status']} {response['body']!r}")
    return elapsed_ms


def _measure_launch(engine, provider, *, label, repeat_index, levels, paragraphs):
    """One fresh engine process: startup, idle/peak RSS, miss+hit cohorts."""
    with engine() as (port, pid, startup_ms):
        idle_rss = rss_kib(pid)
        peak_rss = idle_rss
        cohorts = {}
        for level in levels:
            batches = [[f'cmp {label} r{repeat_index} c{level} i{i} p{j} synthetic.'
                        for j in range(paragraphs)] for i in range(level)]
            for phase in ('miss', 'hit'):
                before = _provider_calls(provider)
                started = time.monotonic()
                with ThreadPoolExecutor(max_workers=level) as pool:
                    latencies = list(pool.map(lambda texts: _batch_once(port, texts), batches))
                wall = time.monotonic() - started
                calls = _provider_calls(provider) - before
                expected_calls = level if phase == 'miss' else 0
                if calls != expected_calls:
                    raise AssertionError(
                        f'{label} {phase} c{level}: {calls} provider calls, expected {expected_calls}')
                peak_rss = max(peak_rss, rss_kib(pid))
                cohorts[f'{phase}@{level}'] = summarize_latencies(latencies, wall)
        return {
            'startup_ms': round(startup_ms, 3),
            'idle_rss_kib': idle_rss,
            'peak_rss_kib': peak_rss,
            'cohorts': cohorts,
        }


def _aggregate_engine(runs, levels):
    cohorts = {}
    for level in levels:
        for phase in ('miss', 'hit'):
            key = f'{phase}@{level}'
            cohorts[key] = {
                metric: aggregate([run['cohorts'][key][metric] for run in runs])
                for metric in ('p50_ms', 'p95_ms', 'p99_ms', 'requests_per_second')
            }
            cohorts[key]['count'] = runs[0]['cohorts'][key]['count']
    return {
        'startup_ms': aggregate([run['startup_ms'] for run in runs]),
        'idle_rss_kib': aggregate([run['idle_rss_kib'] for run in runs]),
        'peak_rss_kib': aggregate([run['peak_rss_kib'] for run in runs]),
        'cohorts': cohorts,
        'runs': runs,
    }


# --- Reporting -----------------------------------------------------------------

def _cell(summary):
    return f"{summary['median']:g} ({summary['min']:g}-{summary['max']:g})"


def markdown_table(result):
    reference = result['engines']['python-reference']
    candidate = result['engines']['rust-candidate']
    lines = [
        '| Metric | Python reference | Rust candidate |',
        '|---|---|---|',
        f"| Cold start to ready, ms median (min-max) | {_cell(reference['startup_ms'])} | {_cell(candidate['startup_ms'])} |",
        f"| Idle RSS, KiB median (min-max) | {_cell(reference['idle_rss_kib'])} | {_cell(candidate['idle_rss_kib'])} |",
        f"| Peak sampled RSS, KiB median (min-max) | {_cell(reference['peak_rss_kib'])} | {_cell(candidate['peak_rss_kib'])} |",
        f"| On-disk runtime size | site-packages deps {result['python_site_packages']['total_kib']:g} KiB "
        f"(not an image size) | binary {result['rust_binary']['size_kib']:g} KiB |",
    ]
    for level in result['config']['levels']:
        for phase, label in (('miss', 'cache miss'), ('hit', 'cache hit')):
            key = f'{phase}@{level}'
            for metric in ('p50_ms', 'p95_ms', 'p99_ms'):
                lines.append(
                    f"| /translate/batch {label} {metric} @ concurrency {level} | "
                    f"{_cell(reference['cohorts'][key][metric])} | "
                    f"{_cell(candidate['cohorts'][key][metric])} |")
            lines.append(
                f"| /translate/batch {label} requests/s @ concurrency {level} | "
                f"{_cell(reference['cohorts'][key]['requests_per_second'])} | "
                f"{_cell(candidate['cohorts'][key]['requests_per_second'])} |")
    return '\n'.join(lines)


def python_dependency_sizes():
    import sysconfig
    site_packages = Path(sysconfig.get_paths()['purelib'])
    names = pinned_requirement_names((ROOT / 'requirements' / 'requirements.txt').read_text())
    sizes = distribution_sizes_kib(site_packages, names)
    return {
        'site_packages': str(site_packages),
        'packages': sizes,
        'total_kib': round(sum(sizes.values()), 1),
        'note': 'installed size of the pinned runtime requirements in this venv; '
                'not a container image size',
    }


def measure(binary, repeats=3, delay_seconds=0.02, levels=(1, 8, 32), paragraphs=4):
    validate_config(repeats, delay_seconds, list(levels), paragraphs)
    binary = Path(binary).resolve(strict=True)
    engines = {}
    with _provider(delay_seconds) as provider:
        provider_port = provider.server_port
        runs = [
            _measure_launch(lambda: _reference_engine(provider_port), provider,
                            label='python', repeat_index=index,
                            levels=list(levels), paragraphs=paragraphs)
            for index in range(repeats)
        ]
        engines['python-reference'] = _aggregate_engine(runs, list(levels))
        runs = [
            _measure_launch(lambda: _candidate_engine(binary, provider_port), provider,
                            label='rust', repeat_index=index,
                            levels=list(levels), paragraphs=paragraphs)
            for index in range(repeats)
        ]
        engines['rust-candidate'] = _aggregate_engine(runs, list(levels))
    binary_bytes = binary.read_bytes()
    return {
        'measured_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        'machine': machine_fingerprint(),
        'config': {
            'repeats': repeats,
            'provider_delay_seconds': delay_seconds,
            'levels': list(levels),
            'paragraphs_per_batch': paragraphs,
            'engine_settings': SETTINGS,
            'provider': 'scripted loopback echo provider (m3_scenarios.Provider), '
                        'one segment call per batch of <=5 paragraphs',
        },
        'engines': engines,
        'rust_binary': {
            'path': str(binary),
            'size_bytes': len(binary_bytes),
            'size_kib': round(len(binary_bytes) / 1024, 1),
            'sha256': hashlib.sha256(binary_bytes).hexdigest(),
        },
        'python_site_packages': python_dependency_sizes(),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', required=True, help='Rust candidate release binary')
    parser.add_argument('--repeats', type=int, default=3)
    parser.add_argument('--delay', type=float, default=0.02)
    parser.add_argument('--levels', default='1,8,32', help='comma-separated concurrency levels')
    parser.add_argument('--paragraphs', type=int, default=4)
    parser.add_argument('--output', type=Path, help='write the JSON result here')
    args = parser.parse_args()
    levels = tuple(int(item) for item in args.levels.split(',') if item.strip())
    result = measure(args.binary, repeats=args.repeats, delay_seconds=args.delay,
                     levels=levels, paragraphs=args.paragraphs)
    print(markdown_table(result))
    if args.output:
        args.output.write_text(json.dumps(result, indent=2, sort_keys=True) + '\n')
    else:
        print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == '__main__':
    main()
