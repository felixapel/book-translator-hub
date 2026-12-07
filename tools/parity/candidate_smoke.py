"""Non-root, out-of-process M1 candidate smoke; no Docker or provider access."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import http.client
import json
import os
from pathlib import Path
import select
import signal
import socket
import subprocess
import tempfile
import time
import uuid


def fixture_port():
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        return listener.getsockname()[1]


def transport_bounds(port):
    """Compare the frozen ordinary HTTP/1 input bounds (not raw framing)."""
    cases = []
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
    line_overhead = len('GET /ping?note= HTTP/1.1')
    for size in (4094, 4095):
        sample(f'line-{size}', '/ping?note=' + 'a' * (size - line_overhead))
    for count in (98, 99):
        sample(f'fixture-headers-{count}', headers={f'X-Fixture-{i}': 'sample' for i in range(count)})
    for size in (32, 8190 - len("X-Fixture-Note") - 4, 8191 - len("X-Fixture-Note") - 4, 8191):
        sample(f'header-value-{size}', headers={'X-Fixture-Note': 'a' * size})
    return cases


def keepalive_observation(port):
    """Ordinary sequential HTTP/1 reuse and a bounded idle close."""
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
    try:
        connection.request('GET', '/ping')
        first = connection.getresponse()
        first.read()
        initial = connection.sock
        if first.status != 200 or initial is None:
            raise AssertionError('fixture did not keep its first HTTP connection')
        connection.request('GET', '/ping')
        second = connection.getresponse()
        second.read()
        if second.status != 200 or connection.sock is not initial:
            raise AssertionError('fixture did not reuse its active connection')
        started = time.monotonic()
        initial.settimeout(5)
        if initial.recv(1) != b'':
            raise AssertionError('idle fixture connection did not close')
        elapsed = time.monotonic() - started
        if not 1.5 <= elapsed <= 5:
            raise AssertionError('idle connection close is outside the bounded reference interval')
        return {'sequential_reuse': True, 'idle_close_within_1_5_to_5_seconds': True}
    finally:
        connection.close()


def exchange(port, method, path, token=None, payload=None, origin=None, *, raw_body=None, content_type=None):
    headers = {}
    if token:
        headers['X-BT-Token'] = token
    if origin:
        headers['Origin'] = origin
    if payload is not None and raw_body is not None:
        raise ValueError('choose JSON or raw fixture body')
    if payload is not None:
        headers['Content-Type'] = content_type or 'application/json'
    elif content_type is not None:
        headers['Content-Type'] = content_type
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
    try:
        connection.request(method, path, body=raw_body if raw_body is not None else None if payload is None else json.dumps(payload), headers=headers)
        response = connection.getresponse()
        raw = response.read(1_048_577)
        if len(raw) > 1_048_576:
            raise AssertionError('candidate smoke response exceeded fixture cap')
        request_id = response.getheader('X-Request-ID')
        if str(uuid.UUID(request_id)) != request_id:
            raise AssertionError('candidate response has invalid request ID')
        body = json.loads(raw) if raw else ''
        if isinstance(body, dict) and 'request_id' in body and body['request_id'] != request_id:
            raise AssertionError('candidate body/header request IDs differ')
        return response.status, body, dict(response.getheaders())
    finally:
        connection.close()


class Instance:
    def __init__(self, process, port, root):
        self.process, self.port, self.root = process, port, root
        self.pending = b''

    def wait_ready(self, timeout=15):
        deadline = time.monotonic() + timeout
        expected = f'candidate-ready {self.port} rust-candidate-0.1.0'.encode()
        while time.monotonic() < deadline:
            if b'\n' in self.pending:
                line, self.pending = self.pending.split(b'\n', 1)
                if line == expected:
                    return
                raise AssertionError('unexpected candidate control output')
            if self.process.poll() is not None:
                raise AssertionError(f'candidate boot exited with {self.process.returncode}')
            ready, _, _ = select.select([self.process.stdout], [], [], 0.1)
            if ready:
                self.pending += os.read(self.process.stdout.fileno(), 4096)
                if len(self.pending) > 4096:
                    raise AssertionError('candidate control output exceeded fixture cap')
        raise AssertionError('candidate did not report readiness')

    def worker(self):
        master = self.process.pid
        children = Path(f'/proc/{master}/task/{master}/children').read_text().split()
        if len(children) != 1:
            raise AssertionError('candidate did not have exactly one owned worker')
        worker = int(children[0])
        if os.getpgid(worker) != master:
            raise AssertionError('candidate worker is outside fixture group')
        return worker


def live_fixture_member(pid, master):
    """Check the exact owned session/group, excluding reaped/zombie members."""
    try:
        # /proc stat after the closing comm delimiter begins with state,
        # ppid, pgrp, session. Never inspect another process's environment.
        fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
        return fields[0] not in ('Z', 'X') and int(fields[2]) == master and int(fields[3]) == master
    except (FileNotFoundError, ProcessLookupError, PermissionError, ValueError, IndexError):
        return False


def live_fixture_group(master):
    return any(live_fixture_member(int(path.name), master)
               for path in Path('/proc').iterdir() if path.name.isdecimal())


def observe_startup(binary):
    """Exercise the actual CLI with frozen, ordinary token-mode config cases."""
    fixture = Path(__file__).resolve().parents[2] / 'tests/parity/fixtures/reference-configuration.json'
    cases = {case['id']: case for case in json.loads(fixture.read_text())['cases']}
    selected = ('defaults', 'm1-BT_RATE_LIMIT_PER_MINUTE-minimum', 'origin-list',
                'missing-operator-token', 'BT_RATE_LIMIT_PER_MINUTE-invalid-number', 'origin-list-malformed')
    token = 'synthetic-startup-fixture'
    with tempfile.TemporaryDirectory(prefix='bth-rust-startup-') as directory, socket.socket() as reserved:
        root = Path(directory).resolve()
        reserved.bind(('127.0.0.1', 0))
        reserved.listen()
        base = {'PATH': os.defpath, 'HOME': directory, 'LANG': 'C.UTF-8',
                'BT_RUNTIME_ENGINE': 'rust-candidate', 'BT_API_TOKEN': token,
                'BT_CANDIDATE_DATA_ROOT': str(root), 'BT_CANDIDATE_PORT': str(reserved.getsockname()[1])}

        def run(command, env):
            result = subprocess.run([str(binary), command], cwd=root, env=env,
                                    capture_output=True, text=True, timeout=5)
            if token in result.stdout or token in result.stderr:
                raise AssertionError('candidate startup disclosed its synthetic token')
            return result

        for case_id in selected:
            case = cases[case_id]
            env = base.copy()
            for name, value in case['environment_overrides'].items():
                if value is None:
                    env.pop(name, None)
                else:
                    env[name] = value
            expected = case['result']
            result = run('validate-config', env)
            if expected['accepted']:
                if result.returncode or result.stderr:
                    raise AssertionError(f'{case_id}: candidate configuration rejected')
                actual = json.loads(result.stdout)
                fields = ('auth_mode', 'allowed_origins', 'public_origin', 'trust_proxy',
                          'trusted_proxies', 'trusted_proxy_host', 'stream_total_deadline_seconds')
                if set(actual) != {*fields, 'numeric'}:
                    raise AssertionError(f'{case_id}: candidate configuration projection shape differs')
                for key in fields:
                    if actual[key] != expected[key]:
                        raise AssertionError(f'{case_id}: candidate configuration differs: {key}')
                numeric_fields = {
                    'BT_MAX_CONTENT_LENGTH', 'BT_MAX_PARAGRAPH_CHARS', 'BT_MAX_BATCH_PARAGRAPHS',
                    'BT_CACHE_SCOPE_MAX_CHARS', 'BT_BATCH_SIZE', 'BT_REQUEST_MAX_ATTEMPTS',
                    'BT_AUTH_MAX_INFLIGHT_PER_CLIENT', 'BT_AUTH_RATE_LIMIT_PER_MINUTE',
                    'BT_RATE_LIMIT_PER_MINUTE', 'BT_RATE_LIMIT_MAX_CLIENTS', 'BT_RATE_LIMIT_RETRY_AFTER',
                    'BT_MAX_UPSTREAM_INFLIGHT', 'BT_UPSTREAM_QUEUE_TIMEOUT', 'BT_REQUEST_DEADLINE_SECONDS',
                }
                if set(actual['numeric']) != numeric_fields:
                    raise AssertionError(f'{case_id}: candidate numeric configuration projection shape differs')
                for name, value in actual['numeric'].items():
                    if value != expected['numeric'][name]:
                        raise AssertionError(f'{case_id}: candidate configuration differs: {name}')
            else:
                setting, = case['environment_overrides']
                for rejected in (result, run('serve', env)):
                    if rejected.returncode != 78 or rejected.stdout or setting not in rejected.stderr:
                        raise AssertionError(f'{case_id}: candidate did not fail closed at startup')
        if list(root.iterdir()):
            raise AssertionError('candidate startup validation wrote persistent data')
    return {'frozen_cli_cases': len(selected), 'validates_without_binding': True,
            'invalid_config_fails_closed': True, 'credential_diagnostic_private': True}


@contextmanager
def launch(binary, token, *, expected_exit=0, ready=True, port=None,
           allowed_origin='https://reader.example.test', api_rate=None):
    with tempfile.TemporaryDirectory(prefix='bth-rust-candidate-') as directory, tempfile.TemporaryFile() as stderr:
        root = Path(directory).resolve()
        port = fixture_port() if port is None else port
        env = {
            'PATH': os.defpath, 'LANG': 'C.UTF-8', 'HOME': directory,
            'BT_RUNTIME_ENGINE': 'rust-candidate', 'BT_API_TOKEN': token,
            'BT_CANDIDATE_PORT': str(port), 'BT_CANDIDATE_DATA_ROOT': str(root),
            'BT_ALLOWED_ORIGINS': allowed_origin,
            'BT_UNKNOWN_PRIVATE_SETTING': 'synthetic-unused-setting',
        }
        if api_rate is not None:
            env['BT_RATE_LIMIT_PER_MINUTE'] = str(api_rate)
        process = subprocess.Popen([str(binary), 'serve'], cwd=root, env=env,
                                   stdout=subprocess.PIPE, stderr=stderr,
                                   start_new_session=True)
        instance = Instance(process, port, root)
        completed = False
        try:
            if ready:
                instance.wait_ready()
            yield instance
            completed = True
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=35)
                except subprocess.TimeoutExpired:
                    # Only this fixture owns the new process group.
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
                    raise AssertionError('candidate exceeded bounded shutdown')
            process.stdout.close()
            # The group was created solely by this fixture. A remaining
            # member after master exit is a failed lifecycle contract.
            if live_fixture_group(process.pid):
                os.killpg(process.pid, signal.SIGKILL)
                raise AssertionError('candidate left an owned process group behind')
            if completed and process.returncode != expected_exit:
                raise AssertionError(f'candidate shutdown exited {process.returncode}')
            if list(root.iterdir()):
                raise AssertionError('M1 candidate wrote unexpected persistent data')


def observe_reader_policy_isolation(binary):
    """Two owned readers retain distinct ordinary configured policy values."""
    token_one, token_two = 'synthetic-policy-one', 'synthetic-policy-two'
    origin_one, origin_two = 'https://one.example.test', 'https://two.example.test'
    payload = {'text': 'Synthetic input.', 'source_lang': 'English', 'target_lang': 'English'}
    with launch(binary, token_one, allowed_origin=origin_one, api_rate=1) as first, \
         launch(binary, token_two, allowed_origin=origin_two, api_rate=2) as second:
        for instance, own, neighbor in ((first, origin_one, origin_two), (second, origin_two, origin_one)):
            allowed = exchange(instance.port, 'OPTIONS', '/translate', origin=own)
            denied = exchange(instance.port, 'OPTIONS', '/translate', origin=neighbor)
            allowed_headers = {name.lower(): value for name, value in allowed[2].items()}
            denied_headers = {name.lower(): value for name, value in denied[2].items()}
            if (allowed[0] != 200 or allowed_headers.get('access-control-allow-origin') != own
                    or denied[0] != 200 or 'access-control-allow-origin' in denied_headers):
                raise AssertionError('candidate reader origin policy is not isolated')
        for instance, token, capacity in ((first, token_one, 1), (second, token_two, 2)):
            for _ in range(capacity):
                if exchange(instance.port, 'POST', '/translate', token, payload)[0] != 501:
                    raise AssertionError('candidate reader did not retain its own API budget')
            rejected = exchange(instance.port, 'POST', '/translate', token, payload)
            if rejected[0] != 429 or rejected[1]['scope'] != 'api_admission':
                raise AssertionError('candidate reader API budget did not remain bounded')
    return {'distinct_origins': True, 'independent_api_limits': [1, 2]}


def observe(binary):
    if os.geteuid() == 0:
        raise RuntimeError('candidate smoke must run as a non-root user')
    binary = Path(binary).resolve(strict=True)
    startup = observe_startup(binary)
    with tempfile.TemporaryDirectory(prefix='bth-rust-opt-in-') as directory:
        rejected = subprocess.run([str(binary), 'serve'], cwd=directory,
                                  env={'PATH': os.defpath, 'HOME': directory},
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=5)
        if rejected.returncode != 78 or rejected.stdout:
            raise AssertionError('candidate started without explicit opt-in')
    reference = json.loads((Path(__file__).resolve().parents[2] / 'tests/parity/fixtures/reference-http.json').read_text())

    def compare_wire(actual, expected, candidate_version=False):
        status, body, headers = actual
        headers = {name.lower(): value for name, value in headers.items()}
        if isinstance(body, dict) and 'request_id' in body:
            body['request_id'] = '<request-id>'
        if candidate_version:
            expected = {**expected, 'body': {**expected['body'], 'version': 'rust-candidate-0.1.0'}}
        if status != expected['status'] or body != expected['body']:
            raise AssertionError('candidate wire response differs from selected reference')
        for name, value in expected['headers'].items():
            actual_value = headers.get(name.lower())
            if name == 'Allow' and actual_value is not None:
                actual_value = sorted(part.strip() for part in actual_value.split(','))
            if value != actual_value:
                raise AssertionError(f'candidate wire header differs: {name}')
    # No real account credentials, provider, or production storage.
    with launch(binary, 'synthetic-reader-one') as first, launch(binary, 'synthetic-reader-two') as second:
        shell = json.loads((Path(__file__).resolve().parents[2] / 'tests/parity/fixtures/reference-m1-shell.json').read_text())
        if transport_bounds(first.port) != shell['transport_bounds']:
            raise AssertionError('ordinary candidate HTTP input bounds differ from frozen reference')
        if keepalive_observation(first.port) != shell['normal_keepalive']:
            raise AssertionError('ordinary candidate keepalive differs from frozen reference')
        for instance in (first, second):
            for path in ('/ping', '/health', '/ready'):
                compare_wire(exchange(instance.port, 'GET', path), reference[path[1:]], path != '/ping')
            compare_wire(exchange(instance.port, 'GET', '/stats'), reference['unauthenticated'])
            compare_wire(exchange(instance.port, 'OPTIONS', '/translate', origin='https://reader.example.test'), reference['preflight'])
            worker_env = Path(f'/proc/{instance.worker()}/environ').read_bytes().split(b'\0')
            if any(item.startswith(b'BT_UNKNOWN_PRIVATE_SETTING=') for item in worker_env):
                raise AssertionError('candidate worker inherited unqualified ambient environment')
        for instance, own, other in ((first, 'synthetic-reader-one', 'synthetic-reader-two'),
                                     (second, 'synthetic-reader-two', 'synthetic-reader-one')):
            if exchange(instance.port, 'GET', '/stats', own)[0] != 501:
                raise AssertionError('unimplemented candidate operation did not fail closed')
            if exchange(instance.port, 'GET', '/stats', other)[0] != 401:
                raise AssertionError('candidate reader credential scope differs')
        # Verify the normal restart boundary, not a simulated production fault.
        worker = first.worker()
        second_worker = second.worker()
        if first.worker() != worker:
            raise AssertionError('fixture worker changed before lifecycle check')
        os.kill(worker, signal.SIGTERM)
        first.wait_ready()
        if first.worker() == worker or second.worker() != second_worker:
            raise AssertionError('candidate per-reader restart boundary differs')
        if exchange(first.port, 'GET', '/health')[0] != 200 or exchange(second.port, 'GET', '/health')[0] != 200:
            raise AssertionError('candidate health failed after owned worker restart')
        if exchange(first.port, 'POST', '/translate', 'synthetic-reader-one', {})[:2] != (400, {"error": "Missing or invalid 'text' field"}):
            raise AssertionError('candidate JSON validation differs')
    return {'candidate': 'rust-candidate-0.1.0', 'nonroot': True, 'readers': 2,
            'public_health': True, 'credential_isolation': True, 'worker_restart_isolated': True,
            'clean_shutdown': True, 'persistent_writes': 0,
            'startup': startup,
            'reader_policy_isolation': observe_reader_policy_isolation(binary),
            'scope': 'local candidate only; no physical/remote CI qualification'}


def observe_lifecycle(binary, watchdog=False):
    if os.geteuid() == 0:
        raise RuntimeError('candidate lifecycle smoke must run as a non-root user')
    binary = Path(binary).resolve(strict=True)
    result = {}
    # A normal bind conflict on an already-owned fixture socket. The
    # candidate must fail boot without ever contacting another service.
    with socket.socket() as reserved:
        reserved.bind(('127.0.0.1', 0))
        reserved.listen()
        with launch(binary, 'synthetic-boot-token', expected_exit=78, ready=False,
                    port=reserved.getsockname()[1]) as candidate:
            if candidate.process.wait(timeout=15) != 78 or candidate.process.stdout.read(4097):
                raise AssertionError('candidate boot failure did not fail closed')
    result['boot_bind_failure'] = True

    with launch(binary, 'synthetic-isolation-neighbor') as neighbor:
        neighbor_worker = neighbor.worker()
        with launch(binary, 'synthetic-crash-token') as candidate:
            first = candidate.worker()
            if not live_fixture_member(first, candidate.process.pid):
                raise AssertionError('candidate fixture worker disappeared')
            os.kill(first, signal.SIGKILL)
            candidate.wait_ready()
            if candidate.worker() == first or exchange(candidate.port, 'GET', '/ping')[0] != 200:
                raise AssertionError('candidate abnormal worker exit did not restart')
        result['abnormal_worker_restart'] = True
        with launch(binary, 'synthetic-exhaustion-token', expected_exit=78) as candidate:
            for attempt in range(3):
                worker = candidate.worker()
                if not live_fixture_member(worker, candidate.process.pid):
                    raise AssertionError('owned worker disappeared before test stop')
                os.kill(worker, signal.SIGTERM)
                if attempt < 2:
                    candidate.wait_ready()
                    if candidate.worker() == worker:
                        raise AssertionError('candidate failed to replace owned worker')
            if candidate.process.wait(timeout=15) != 78:
                raise AssertionError('candidate rapid restart exhaustion did not stop supervisor')
        result['rapid_restart_exhaustion'] = True
        with launch(binary, 'synthetic-parent-loss-token', expected_exit=-signal.SIGKILL) as candidate:
            worker = candidate.worker()
            os.kill(candidate.process.pid, signal.SIGKILL)
            candidate.process.wait(timeout=5)
            deadline = time.monotonic() + 5
            while live_fixture_member(worker, candidate.process.pid) and time.monotonic() < deadline:
                time.sleep(0.05)
            if live_fixture_member(worker, candidate.process.pid):
                raise AssertionError('candidate worker survived its supervisor')
        result['parent_loss_no_live_worker'] = True
        if watchdog:
            with launch(binary, 'synthetic-watchdog-token') as candidate:
                worker = candidate.worker()
                if not live_fixture_member(worker, candidate.process.pid):
                    raise AssertionError('owned watchdog worker disappeared')
                start = time.monotonic()
                os.kill(worker, signal.SIGSTOP)
                try:
                    if exchange(neighbor.port, 'GET', '/ping')[0] != 200:
                        raise AssertionError('neighbor failed during owned worker stall')
                    # The actual candidate uses the 120s minimum. No test
                    # override of the runtime watchdog is permitted.
                    candidate.wait_ready(timeout=140)
                    elapsed = time.monotonic() - start
                    if not 118 <= elapsed <= 140 or candidate.worker() == worker:
                        raise AssertionError('candidate real watchdog timing differs')
                    if exchange(candidate.port, 'GET', '/ping')[0] != 200:
                        raise AssertionError('candidate watchdog replacement not ready')
                    result['actual_watchdog_replacement'] = True
                    result['watchdog_elapsed_seconds'] = round(elapsed, 3)
                finally:
                    if live_fixture_member(worker, candidate.process.pid):
                        os.kill(worker, signal.SIGCONT)
        if neighbor.worker() != neighbor_worker or exchange(neighbor.port, 'GET', '/health')[0] != 200:
            raise AssertionError('candidate lifecycle tests disturbed the other reader')
    result['independent_reader_survived'] = True
    result['scope'] = 'owned local non-root processes; abnormal termination is not an injected runtime panic or cache-flush test'
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', required=True)
    parser.add_argument('--lifecycle', action='store_true')
    parser.add_argument('--watchdog', action='store_true')
    args = parser.parse_args()
    result = observe(args.binary)
    if args.lifecycle or args.watchdog:
        result['lifecycle'] = observe_lifecycle(args.binary, watchdog=args.watchdog)
    print(json.dumps(result, indent=2, sort_keys=True))
