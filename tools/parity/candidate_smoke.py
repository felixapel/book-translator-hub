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


def exchange(port, method, path, token=None, payload=None, origin=None):
    headers = {}
    if token:
        headers['X-BT-Token'] = token
    if origin:
        headers['Origin'] = origin
    if payload is not None:
        headers['Content-Type'] = 'application/json'
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
    try:
        connection.request(method, path, body=None if payload is None else json.dumps(payload), headers=headers)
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

    def wait_ready(self):
        deadline = time.monotonic() + 15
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


@contextmanager
def launch(binary, token):
    with tempfile.TemporaryDirectory(prefix='bth-rust-candidate-') as directory, tempfile.TemporaryFile() as stderr:
        root = Path(directory).resolve()
        port = fixture_port()
        env = {
            'PATH': os.defpath, 'LANG': 'C.UTF-8', 'HOME': directory,
            'BT_RUNTIME_ENGINE': 'rust-candidate', 'BT_API_TOKEN': token,
            'BT_CANDIDATE_PORT': str(port), 'BT_CANDIDATE_DATA_ROOT': str(root),
            'BT_ALLOWED_ORIGINS': 'https://reader.example.test',
            'BT_UNKNOWN_PRIVATE_SETTING': 'synthetic-unused-setting',
        }
        process = subprocess.Popen([str(binary), 'serve'], cwd=root, env=env,
                                   stdout=subprocess.PIPE, stderr=stderr,
                                   start_new_session=True)
        instance = Instance(process, port, root)
        completed = False
        try:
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
            try:
                os.killpg(process.pid, 0)
            except ProcessLookupError:
                pass
            else:
                os.killpg(process.pid, signal.SIGKILL)
                raise AssertionError('candidate left an owned process group behind')
            if completed and process.returncode != 0:
                raise AssertionError(f'candidate shutdown exited {process.returncode}')
            if list(root.iterdir()):
                raise AssertionError('M1 candidate wrote unexpected persistent data')


def observe(binary):
    if os.geteuid() == 0:
        raise RuntimeError('candidate smoke must run as a non-root user')
    binary = Path(binary).resolve(strict=True)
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
            'scope': 'local candidate only; no physical/remote CI qualification'}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', required=True)
    args = parser.parse_args()
    print(json.dumps(observe(args.binary), indent=2, sort_keys=True))
