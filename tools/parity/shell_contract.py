"""M1 reference port/config and ordinary process lifecycle observations.

Only the frozen pure shell port parser is evaluated, never the entrypoint.
Process observations use the disposable localhost reference launcher.
"""
from __future__ import annotations

import json
from contextlib import closing
import http.client
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import time

from gunicorn.config import Config

from tools.parity.reference import exchange, launch
from tools.parity.source import reference_source


def port_cases(root):
    source = (root / 'docker-entrypoint.sh').read_text()
    # The exact, hash-verified assignments and function contain no deployment
    # actions. Never source the full entrypoint or execute an installed image.
    lines = source.splitlines()
    assignments = [line for line in lines[:12]
                   if line.startswith(('PORT=', 'BT_PROXY_PORT=', 'API_PORT=', 'PROXY_PORT='))]
    if len(assignments) != 4:
        raise AssertionError('reference port parser moved')
    start = lines.index('validate_ports() {')
    end = lines.index('}', start)
    script = '\n'.join(['set -eu', *assignments, *lines[start:end+1],
                       'validate_ports', 'printf "%s\\n%s\\n" "$API_PORT" "$PROXY_PORT"'])
    variants = [
        ('defaults', {}), ('legacy-bt-port', {'BT_API_PORT': '9000'}),
        ('api-port', {'API_PORT': '9001', 'BT_API_PORT': '9000'}),
        ('port-precedence', {'PORT': '9002', 'API_PORT': '9001', 'BT_API_PORT': '9000'}),
        ('empty-port-fallback', {'PORT': '', 'API_PORT': '9001'}),
        ('minimum', {'PORT': '1'}), ('maximum', {'PORT': '65535'}),
        ('zero', {'PORT': '0'}), ('over-maximum', {'PORT': '65536'}),
        ('not-decimal', {'PORT': 'not-a-port'}), ('whitespace', {'PORT': ' 9000 '}),
        ('api-port-invalid', {'API_PORT': 'not-a-port'}),
        ('legacy-bt-port-invalid', {'BT_API_PORT': 'not-a-port'}),
    ]
    result = []
    for case, overrides in variants:
        completed = subprocess.run(['/bin/sh', '-c', script], cwd=root,
                                   env={'PATH': os.defpath, 'LANG': 'C.UTF-8', **overrides},
                                   capture_output=True, text=True, timeout=5)
        record = {'id': case, 'environment': overrides, 'exit_code': completed.returncode}
        if completed.returncode == 0:
            api, proxy = completed.stdout.splitlines()
            record.update(api_port=api, proxy_port=proxy)
        else:
            record['diagnostic'] = completed.stderr.strip()
        result.append(record)
    return result


def gunicorn_defaults():
    config = Config()
    keys = ('backlog', 'worker_connections', 'limit_request_line',
            'limit_request_fields', 'limit_request_field_size',
            'graceful_timeout', 'keepalive')
    return {key: config.settings[key].value for key in keys}


def transport_observations():
    """Ordinary documented HTTP parsing bounds of the disposable listener."""
    cases = []
    with launch() as (port, _token, calls, _data, _master):
        def sample(case, path='/ping', headers=None):
            connection = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
            try:
                connection.request('GET', path, headers=headers or {})
                response = connection.getresponse()
                response.read(16_384)
                cases.append({'id': case, 'status': response.status,
                              'content_type': response.getheader('Content-Type'),
                              'request_id_present': response.getheader('X-Request-ID') is not None})
            finally:
                connection.close()

        # Public health query with benign text at the documented line cap.
        line_overhead = len('GET /ping?note= HTTP/1.1')
        for size in (4094, 4095):
            sample(f'line-{size}', '/ping?note=' + 'a' * (size - line_overhead))
        for count in (98, 99):
            sample(f'fixture-headers-{count}', headers={f'X-Fixture-{i}': 'sample' for i in range(count)})
        for size in (32, 8190 - len("X-Fixture-Note") - 4, 8191 - len("X-Fixture-Note") - 4, 8191):
            sample(f'header-value-{size}', headers={'X-Fixture-Note': 'a' * size})
        if calls:
            raise AssertionError('ordinary transport boundary probes used provider')
    return cases


def worker_pid(master):
    # The caller supplies only the PID returned by our own isolated launcher.
    children = Path(f'/proc/{master}/task/{master}/children').read_text().split()
    if len(children) != 1:
        raise AssertionError('expected exactly one Gunicorn worker')
    worker = int(children[0])
    if os.getpgid(worker) != master:
        raise AssertionError('worker is outside the disposable process group')
    return worker


def restart_observation():
    with launch() as (port, token, calls, data, master):
        worker = worker_pid(master)
        payload = {'text': 'Synthetic restart sample.', 'source_lang': 'English',
                   'target_lang': 'Spanish'}
        cold = exchange(port, token, 'POST', '/translate', payload, timing=True)
        warm = exchange(port, token, 'POST', '/translate', payload, timing=True)
        if cold['status'] != 200 or warm['status'] != 200 or not warm['body']['cached']:
            raise AssertionError('reference cache setup failed')
        with closing(sqlite3.connect(data / 'translations.db')) as conn:
            before = conn.execute('SELECT SUM(hit_count) FROM translations_v2').fetchone()[0]
        # A graceful restart of the harness-owned worker exercises the normal
        # shutdown hook. Do not touch arbitrary PIDs or existing services.
        if worker_pid(master) != worker:
            raise AssertionError('worker unexpectedly changed before restart')
        os.kill(worker, signal.SIGTERM)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                replacement = worker_pid(master)
                if replacement != worker and exchange(port, None, 'GET', '/ping')['status'] == 200:
                    break
            except (AssertionError, OSError, http.client.HTTPException):
                pass
            time.sleep(0.05)
        else:
            raise AssertionError('reference master did not replace its worker')
        with closing(sqlite3.connect(data / 'translations.db')) as conn:
            after = conn.execute('SELECT SUM(hit_count) FROM translations_v2').fetchone()[0]
        reused = exchange(port, token, 'POST', '/translate', payload, timing=True)
        if before != 0 or after != 1 or reused['status'] != 200 or not reused['body']['cached'] or len(calls) != 1:
            raise AssertionError('graceful restart lost cache state or used provider')
        return {'master_survived': True, 'worker_replaced': True,
                'hit_count_before': before, 'hit_count_after': after,
                'cache_reused': True, 'provider_calls': len(calls)}


def watchdog_observation():
    """Shortened Gunicorn timeout for the disposable reference only."""
    with launch(worker_timeout=2) as (port, _token, calls, _data, master):
        worker = worker_pid(master)
        # This is a supervised-process lifecycle test: pause only our own
        # child, so its heartbeat stops, and observe the master replace it.
        # The production watchdog settings are not changed.
        if worker_pid(master) != worker:
            raise AssertionError('fixture worker changed before watchdog test')
        os.kill(worker, signal.SIGSTOP)
        try:
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline:
                try:
                    if worker_pid(master) != worker:
                        break
                except (AssertionError, OSError):
                    pass
                time.sleep(0.05)
            else:
                raise AssertionError('disposable fixture watchdog did not replace the stalled worker')
        finally:
            # On failure, resume only the original harness child, if it
            # still exists; launch() owns termination/reaping of its group.
            try:
                if worker_pid(master) == worker:
                    os.kill(worker, signal.SIGCONT)
            except (AssertionError, OSError):
                pass
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                if exchange(port, None, 'GET', '/ping')['status'] == 200:
                    break
            except (OSError, http.client.HTTPException):
                pass
            time.sleep(0.05)
        else:
            raise AssertionError('replacement fixture worker did not become ready')
        if calls:
            raise AssertionError('watchdog health check used a provider')
        return {'fixture_worker_timeout_seconds': 2, 'master_survived': True,
                'worker_replaced': True, 'ping_status': 200, 'provider_calls': 0}


def observe():
    from tools.parity.cohorts import handler_occupancy_once
    from tools.parity.candidate_smoke import keepalive_observation
    with reference_source() as root:
        ports = port_cases(root)
    with launch() as (port, _token, calls, _data, _master):
        keepalive = keepalive_observation(port)
        if calls:
            raise AssertionError('ordinary keepalive probe used provider')
    return {'scope': 'Pure entrypoint port parser, pinned Gunicorn defaults, disposable worker graceful restart and shortened watchdog; not container/host qualification.',
            'ports': ports, 'gunicorn_defaults': gunicorn_defaults(),
            'transport_bounds': transport_observations(),
            'normal_keepalive': keepalive,
            'controlled_handler_occupancy': handler_occupancy_once(),
            'graceful_worker_restart': restart_observation(), 'shortened_watchdog': watchdog_observation()}


if __name__ == '__main__':
    print(json.dumps(observe(), indent=2, sort_keys=True))
