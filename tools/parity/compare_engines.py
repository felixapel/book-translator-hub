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

Each repeat is a fresh engine process, with engine order counterbalanced
between paired repeats. Cohorts contain at least 32 requests by default,
and every response must contain the expected synthetic translations.
The tool reports cold start to ready,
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
import signal
import socket
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata

from tools.parity.benchmark import rss_kib
from tools.parity.m3_scenarios import TOKEN, Provider, Script, _environment, _stop
from tools.parity.reference import exchange
from tools.parity.provenance import git_metadata
from tools.parity.source import REVISION, ROOT, reference_source

SETTINGS = {'BT_MAX_UPSTREAM_INFLIGHT': '32', 'BT_MAX_CONCURRENT': '32'}
# Default admission allows 300 requests/minute per client; keep one launch
# comfortably below that so admission never shapes the measurement.
MAX_REQUESTS_PER_LAUNCH = 250
DEFAULT_COHORT_SAMPLES = 32
RSS_SAMPLE_INTERVAL_SECONDS = 0.025
READY_POLL_INTERVAL_SECONDS = 0.005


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


def _path_size_bytes(path):
    if path.is_file() and not path.is_symlink():
        return path.stat().st_size
    return sum(entry.stat().st_size for entry in path.rglob('*')
               if entry.is_file() and not entry.is_symlink()
               and '__pycache__' not in entry.parts and entry.suffix != '.pyc')


def distribution_sizes_bytes(site_packages, names):
    """Logical file bytes under matching package/module and metadata paths."""
    site_packages = Path(site_packages)
    sizes = {}
    for name in names:
        normalized = re.sub(r'[-_.]+', '_', name).lower()
        candidates = [site_packages / normalized,
                      site_packages / normalized.replace('_', '-'),
                      site_packages / f'{normalized}.py']
        candidates += list(site_packages.glob(f'{normalized}-*.dist-info'))
        candidates += list(site_packages.glob(f'{normalized.replace("_", "-")}-*.dist-info'))
        total = 0
        seen = set()
        for candidate in candidates:
            if candidate.exists() and not candidate.is_symlink() and candidate.resolve() not in seen:
                seen.add(candidate.resolve())
                total += _path_size_bytes(candidate)
        sizes[name] = total
    return sizes


def distribution_sizes_kib(site_packages, names):
    return {name: round(size / 1024, 1)
            for name, size in distribution_sizes_bytes(site_packages, names).items()}


def cohort_count(level, samples):
    """Round a minimum sample count up to complete concurrency waves."""
    return ((samples + level - 1) // level) * level


def validate_config(repeats, delay_seconds, levels, paragraphs, *, samples=DEFAULT_COHORT_SAMPLES):
    if not 1 <= repeats <= 5:
        raise ValueError('repeats must be between 1 and 5')
    if not 0 < delay_seconds <= 0.5:
        raise ValueError('provider delay must be in (0, 0.5] seconds')
    if not levels or len(set(levels)) != len(levels) or any(type(level) is not int or not 1 <= level <= 32 for level in levels):
        raise ValueError('concurrency levels must be unique values in 1..32')
    if not 1 <= paragraphs <= 5:
        raise ValueError('paragraphs per batch must be between 1 and 5 (one provider group)')
    if not 1 <= samples <= MAX_REQUESTS_PER_LAUNCH:
        raise ValueError('minimum cohort samples must be between 1 and 250')
    if 2 * sum(cohort_count(level, samples) for level in levels) > MAX_REQUESTS_PER_LAUNCH:
        raise ValueError('workload exceeds the per-launch admission budget; '
                         'lower levels or samples')


def machine_fingerprint():
    cpu_model = parse_cpu_model(Path('/proc/cpuinfo').read_text())
    mem_total_kib = parse_mem_total_kib(Path('/proc/meminfo').read_text())
    revision, dirty = git_metadata(ROOT)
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
        'unicode': unicodedata.unidata_version,
        'sqlite': sqlite3.sqlite_version,
    }


def harness_sha256(root=ROOT):
    """Hash the local harness and its frozen reference inputs, even when dirty."""
    root = Path(root)
    paths = sorted((root / 'tools/parity').glob('*.py'))
    paths += [root / 'requirements/requirements.txt',
              root / 'tests/parity/fixtures/reference-source.json']
    return {path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in paths}


# --- Engine launch (mirrors tools/parity/m3_scenarios.py) --------------------

def _wait_http_ready(process, port, log, label):
    """Measure the same public HTTP readiness event for both engines."""
    deadline = time.monotonic() + 20
    while process.poll() is None and time.monotonic() < deadline:
        try:
            if exchange(port, None, 'GET', '/ping')['status'] == 200:
                return
        except (OSError, http.client.HTTPException):
            pass
        time.sleep(READY_POLL_INTERVAL_SECONDS)
    log.seek(0)
    raise RuntimeError(f'{label} engine did not become ready: '
                       + log.read()[-2000:].decode(errors='replace'))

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
                _wait_http_ready(process, port, log, 'reference')
                yield port, process.pid, (time.monotonic() - started) * 1000
            finally:
                _stop(process, 'reference')


@contextmanager
def _candidate_engine(binary, provider_port):
    from tools.parity.candidate_smoke import Instance, fixture_port, live_fixture_group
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
                _wait_http_ready(process, port, stderr, 'candidate')
                startup_ms = (time.monotonic() - started) * 1000
                Instance(process, port, root).wait_ready()
                yield port, process.pid, startup_ms
            except Exception as exc:
                if process.poll() is None:
                    stderr.seek(0)
                    diagnostic = stderr.read()[-2000:].decode(errors='replace')
                    if diagnostic:
                        exc.add_note('candidate stderr: ' + diagnostic)
                raise
            finally:
                try:
                    _stop(process, 'candidate')
                finally:
                    process.stdout.close()
                    if live_fixture_group(process.pid):
                        os.killpg(process.pid, signal.SIGKILL)
                        raise AssertionError('candidate left owned process group alive')


# --- Measurement --------------------------------------------------------------

def _batch_once(port, paragraphs):
    started = time.monotonic()
    response = exchange(port, TOKEN, 'POST', '/translate/batch', {
        'paragraphs': paragraphs, 'source_lang': 'English', 'target_lang': 'Spanish',
    }, timing=True)
    elapsed_ms = (time.monotonic() - started) * 1000
    if response['status'] != 200:
        raise AssertionError(f"batch failed: {response['status']} {response['body']!r}")
    expected = ['ES:' + text for text in paragraphs]
    body = response['body']
    if not isinstance(body, dict) or body.get('translations') != expected:
        raise AssertionError(f'benchmark batch returned unexpected translations: {body!r}')
    return elapsed_ms


@contextmanager
def sample_rss(pid, interval_seconds=RSS_SAMPLE_INTERVAL_SECONDS):
    """Sample asynchronously at a fixed interval until the measured work ends."""
    samples = []
    errors = []
    stop = threading.Event()

    def worker():
        while not stop.wait(interval_seconds):
            try:
                samples.append(rss_kib(pid))
            except Exception as exc:
                errors.append(exc)
                return

    thread = threading.Thread(target=worker, name='benchmark-rss')
    thread.start()
    try:
        yield samples
    finally:
        stop.set()
        thread.join()
    if errors:
        raise RuntimeError('could not sample engine RSS') from errors[0]


def _measure_launch(engine, provider, *, label, repeat_index, levels, paragraphs, samples):
    """One fresh engine process: startup, idle/peak RSS, miss+hit cohorts."""
    with engine() as (port, pid, startup_ms):
        idle_rss = rss_kib(pid)
        peak_rss = idle_rss
        cohorts = {}
        active_rss = []
        for level in levels:
            count = cohort_count(level, samples)
            batches = [[f'cmp {label} r{repeat_index} c{level} i{i} p{j} synthetic.'
                        for j in range(paragraphs)] for i in range(count)]
            for phase in ('miss', 'hit'):
                before = _provider_calls(provider)
                with sample_rss(pid) as cohort_rss:
                    started = time.monotonic()
                    with ThreadPoolExecutor(max_workers=level) as pool:
                        latencies = list(pool.map(lambda texts: _batch_once(port, texts), batches))
                    wall = time.monotonic() - started
                calls = _provider_calls(provider) - before
                expected_calls = count if phase == 'miss' else 0
                if calls != expected_calls:
                    raise AssertionError(
                        f'{label} {phase} c{level}: {calls} provider calls, expected {expected_calls}')
                peak_rss = max(peak_rss, rss_kib(pid))
                cohorts[f'{phase}@{level}'] = summarize_latencies(latencies, wall)
                cohorts[f'{phase}@{level}']['active_rss_samples'] = len(cohort_rss)
                active_rss.extend(cohort_rss)
        return {
            'engine': label,
            'repeat_index': repeat_index,
            'startup_ms': round(startup_ms, 3),
            'idle_rss_kib': idle_rss,
            'peak_rss_kib': max(peak_rss, *active_rss) if active_rss else peak_rss,
            'rss_sample_count': 1 + len(cohorts) + len(active_rss),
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
            if any(run['cohorts'][key]['count'] != cohorts[key]['count'] for run in runs):
                raise ValueError(f'inconsistent cohort count: {key}')
            cohorts[key]['active_rss_samples'] = [run['cohorts'][key]['active_rss_samples'] for run in runs]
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
        f"| Python dependency files (not comparable to the binary) | site-packages deps {result['python_site_packages']['total_kib']:g} KiB "
        f"(excludes interpreter, stdlib and application) | — |",
        f"| Rust executable file (not image size) | — | binary {result['rust_binary']['size_kib']:g} KiB |",
    ]
    for level in result['config']['levels']:
        for phase, label in (('miss', 'cache miss'), ('hit', 'cache hit')):
            key = f'{phase}@{level}'
            if all('count' in engine['cohorts'][key] for engine in (reference, candidate)):
                counts = [engine['cohorts'][key]['count'] for engine in (reference, candidate)]
                lines.append(f"| /translate/batch {label} observations per repeat @ concurrency {level} | "
                             f"{counts[0]} | {counts[1]} |")
            for metric in ('p50_ms', 'p95_ms', 'p99_ms'):
                lines.append(
                    f"| /translate/batch {label} {metric} @ concurrency {level} | "
                    f"{_cell(reference['cohorts'][key][metric])} | "
                    f"{_cell(candidate['cohorts'][key][metric])} |")
            lines.append(
                f"| /translate/batch {label} requests/s @ concurrency {level} | "
                f"{_cell(reference['cohorts'][key]['requests_per_second'])} | "
                f"{_cell(candidate['cohorts'][key]['requests_per_second'])} |")
    lines += ['', f"Python: {reference['startup_ms']['n']} repeats; Rust: {candidate['startup_ms']['n']} repeats."]
    if any(0 < cohort.get('count', 0) < 100
           for engine in (reference, candidate) for cohort in engine['cohorts'].values()):
        lines += ['For cohorts with fewer than 100 observations per repeat, nearest-rank p99 is the maximum.']
    if any(0 in cohort.get('active_rss_samples', [])
           for engine in (reference, candidate) for cohort in engine['cohorts'].values()):
        lines += ['', 'Some fast cohorts had no in-window RSS sample; their boundary samples are not continuous peaks.']
    return '\n'.join(lines)


def python_dependency_sizes():
    from importlib.metadata import PackageNotFoundError, version
    import sysconfig
    site_packages = Path(sysconfig.get_paths()['purelib'])
    requirements = (ROOT / 'requirements' / 'requirements.txt').read_text()
    pins = dict(re.findall(r'^([A-Za-z0-9_.-]+)==([^\s]+)', requirements, re.M))
    sizes = distribution_sizes_bytes(site_packages, pins)
    versions = {}
    for name in pins:
        try:
            versions[name] = version(name)
        except PackageNotFoundError:
            versions[name] = None
    return {
        'site_packages': str(site_packages),
        'packages': {name: round(size / 1024, 1) for name, size in sizes.items()},
        'package_bytes': sizes,
        'pinned_versions': pins,
        'installed_versions': versions,
        'missing_packages': [name for name in pins if versions[name] is None or not sizes[name]],
        'total_bytes': sum(sizes.values()),
        'total_kib': round(sum(sizes.values()) / 1024, 1),
        'note': 'logical size of matching pinned dependency files in purelib, excluding bytecode, '
                'symlinks, scripts, interpreter, stdlib and application; not an image size or '
                'direct comparison to a complete binary',
    }


def measure(binary, repeats=3, delay_seconds=0.02, levels=(1, 8, 32), paragraphs=4,
            samples=DEFAULT_COHORT_SAMPLES):
    levels = tuple(levels)
    validate_config(repeats, delay_seconds, levels, paragraphs, samples=samples)
    binary = Path(binary).resolve(strict=True)
    started_at = datetime.now(timezone.utc).isoformat(timespec='seconds')
    source_hashes = harness_sha256()
    machine = machine_fingerprint()
    dependency_sizes = python_dependency_sizes()
    binary_bytes = binary.read_bytes()
    engines = {}
    with _provider(delay_seconds) as provider:
        provider_port = provider.server_port
        launchers = (
            ('python-reference', 'python', lambda: _reference_engine(provider_port)),
            ('rust-candidate', 'rust', lambda: _candidate_engine(binary, provider_port)),
        )
        runs = {name: [] for name, _, _ in launchers}
        for index in range(repeats):
            # Alternate which engine starts first to reduce time/order bias,
            # while measuring only one engine at a time.
            for name, label, launcher in (launchers if index % 2 == 0 else reversed(launchers)):
                runs[name].append(_measure_launch(
                    launcher, provider, label=label, repeat_index=index,
                    levels=levels, paragraphs=paragraphs, samples=samples))
        engines = {name: _aggregate_engine(results, list(levels))
                   for name, results in runs.items()}
    if source_hashes != harness_sha256() or binary_bytes != binary.read_bytes():
        raise RuntimeError('benchmark harness or candidate binary changed during measurement')
    return {
        'measured_started_at': started_at,
        'measured_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        'machine': machine,
        'harness_sha256': source_hashes,
        'config': {
            'repeats': repeats,
            'provider_delay_seconds': delay_seconds,
            'levels': list(levels),
            'paragraphs_per_batch': paragraphs,
            'minimum_cohort_samples': samples,
            'repeat_order': 'alternating paired repeats, Python first on even repeats (zero-based)',
            'rss_sample_interval_seconds': RSS_SAMPLE_INTERVAL_SECONDS,
            'ready_poll_interval_seconds': READY_POLL_INTERVAL_SECONDS,
            'startup_definition': 'process spawn to first successful HTTP GET /ping, both engines',
            'rss_definition': 'sum of VmRSS for engine PID and direct children at readiness, '
                              'during work and after cohorts; shared pages may be counted twice; '
                              'sampled, not continuous peak or cgroup peak',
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
        'python_site_packages': dependency_sizes,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', required=True, help='Rust candidate release binary')
    parser.add_argument('--repeats', type=int, default=3)
    parser.add_argument('--delay', type=float, default=0.02)
    parser.add_argument('--levels', default='1,8,32', help='comma-separated concurrency levels')
    parser.add_argument('--paragraphs', type=int, default=4, help='paragraphs per batch (1–5)')
    parser.add_argument('--samples', type=int, default=DEFAULT_COHORT_SAMPLES,
                        help='minimum requests per cohort, rounded up to a multiple of concurrency')
    parser.add_argument('--output', type=Path, help='write the JSON result here')
    args = parser.parse_args()
    levels = tuple(int(item) for item in args.levels.split(',') if item.strip())
    result = measure(args.binary, repeats=args.repeats, delay_seconds=args.delay,
                     levels=levels, paragraphs=args.paragraphs, samples=args.samples)
    print(markdown_table(result))
    if args.output:
        args.output.write_text(json.dumps(result, indent=2, sort_keys=True) + '\n')
    else:
        print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == '__main__':
    main()
