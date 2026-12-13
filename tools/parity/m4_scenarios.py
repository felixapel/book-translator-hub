"""Shared M4 authentication scenarios against a scripted loopback authority.

Each scenario runs the frozen Python reference (Gunicorn, one worker and
eight threads) and, with ``--candidate``, the Rust candidate, against the same
scripted CWA/Kavita identity authority. Observations: status, JSON bodies,
selected response headers (issued session tokens validated, then
normalized), every authority probe's credential, forwarding and user-agent
headers, tenant-scoped glossary rows (both engines use identical synthetic
key files, so tenant hashes compare byte for byte) and outcome metrics.

Requests may bind 127.0.0.2 as their source to act as an untrusted peer.
Only synthetic credentials and loopback sockets are used. The reference adds
``Accept-Encoding`` and ``Connection: keep-alive`` to probes; the candidate
does not (documented transport adaptation), so those names are not compared.

    python -m tools.parity.m4_scenarios --record > tests/parity/fixtures/reference-m4-scenarios.json
    python -m tools.parity.m4_scenarios --check
    python3 -m tools.parity.m4_scenarios --candidate rust-runtime/target/release/bth-candidate
"""
from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid

from tools.parity.reference import normalize_json, private_observations
from tools.parity.source import reference_source

FIXTURE = Path(__file__).resolve().parents[2] / 'tests/parity/fixtures/reference-m4-scenarios.json'
TOKEN = 'synthetic-m4-token'
# Reader/CWA subjects include the authority URL, port included, so both
# engines must see the same authority address for tenant hashes to compare.
AUTHORITY_PORT = 47391
CONNECTOR = '0f8fad5b-d9cb-469f-a165-70867728950e'
PUBLIC = 'https://reader.example.test'
KEYS = {'cwa_tenant_key': bytes(range(32)), 'reader_session_key': bytes(range(32, 64)),
        'tenant_key': bytes(range(64, 96))}
MARKER = ('candidate-m2.marker', b'bth-candidate-m2-synthetic-v1\n')
RECORDED = ('host', 'accept', 'cookie', 'authorization', 'x-forwarded-for', 'user-agent')
# Documented transport adaptations (no Accept-Encoding, no keep-alive).
IGNORED = {'accept-encoding', 'connection'}
RESPONSE_HEADERS = ('Set-Cookie', 'Cache-Control', 'Pragma', 'Retry-After', 'Access-Control-Allow-Origin',
                    'Access-Control-Allow-Credentials', 'Vary')
TOKEN_RE = re.compile(r'^([^=;]+)=([A-Za-z0-9_-]{43})(;.*)$')


def flask_cookie(payload, signature='sig-ok'):
    """A synthetic Flask-style session/remember cookie; never a real one."""
    data = base64.urlsafe_b64encode(json.dumps(payload, separators=(',', ':')).encode()).decode().rstrip('=')
    return f'{data}.{signature}.mac'


class Authority(BaseHTTPRequestHandler):
    """Scripted identity authority; records every probe."""
    protocol_version = 'HTTP/1.1'

    def log_message(self, *_args):
        pass

    def handle(self):
        # Engines abandon slow probes at their deadline; that is expected.
        try:
            super().handle()
        except (ConnectionResetError, BrokenPipeError):
            pass

    def do_GET(self):  # noqa: N802 - stdlib handler name
        headers = {name.lower(): value for name, value in self.headers.items()}
        # Every field value is kept, so a repeated credential header differs.
        record = {'path': self.path, **{name: self.headers.get_all(name) for name in RECORDED},
                  'other': sorted(set(headers) - set(RECORDED) - IGNORED)}
        script = self.server.script
        with script.lock:
            script.requests.append(record)
        credential = (headers.get('cookie') or '') + '|' + (headers.get('authorization') or '')
        response = {'status': 401, 'json': {'error': 'unauthorized'}}
        for rule in script.rules:
            when = rule.get('when', {})
            if all(part in credential for part in when.get('contains', [])) and not any(
                    part in credential for part in when.get('absent', [])) and when.get('path', self.path) == self.path:
                response = rule['response']
                break
        if response.get('delay'):
            time.sleep(response['delay'])
        body = response['body'].encode() if 'body' in response else json.dumps(response.get('json')).encode()
        self.send_response(response['status'])
        self.send_header('Content-Type', response.get('content_type', 'application/json'))
        for name, value in response.get('headers', {}).items():
            self.send_header(name, value)
        if response.get('drip'):
            self.send_header('Transfer-Encoding', 'chunked')
            self.end_headers()
            for byte in body:
                self.wfile.write(b'1\r\n' + bytes([byte]) + b'\r\n')
                self.wfile.flush()
                time.sleep(response['drip'])
            self.wfile.write(b'0\r\n\r\n')
            return
        if 'Content-Length' not in response.get('headers', {}):
            self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class Script:
    def __init__(self, rules):
        self.rules = rules
        self.requests = []
        self.lock = threading.Lock()

    def drain(self, ordered=True):
        # Sequential steps keep the probe order (it selects the tenant);
        # only concurrent steps are compared as a multiset.
        with self.lock:
            requests, self.requests = self.requests, []
        return requests if ordered else sorted(requests, key=lambda r: json.dumps(r, sort_keys=True))


@contextmanager
def _authority(rules):
    with ThreadingHTTPServer(('127.0.0.1', AUTHORITY_PORT), Authority) as server:
        server.daemon_threads = True
        server.script = Script(rules)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(timeout=5)


def _settings(settings, authority_port):
    replaced = {key: value.replace('<authority>', f'127.0.0.1:{authority_port}') for key, value in settings.items()}
    return {'LLM_PROVIDER': 'local', 'LLM_MODEL': 'synthetic-unused',
            'BT_LOCAL_URL': 'http://127.0.0.1:9/v1/chat/completions', **replaced}


def _seed(directory, *, marker):
    for name, key in KEYS.items():
        path = directory / name
        path.write_bytes(key)
        path.chmod(0o600)
    if marker:
        (directory / MARKER[0]).write_bytes(MARKER[1])
        (directory / MARKER[0]).chmod(0o600)


def _wait_ready(port, process, log):
    deadline = time.monotonic() + 20
    while True:
        if process.poll() is not None or time.monotonic() > deadline:
            log.seek(0)
            raise RuntimeError('engine did not become ready: ' + log.read()[-2000:].decode(errors='replace'))
        try:
            if _raw(port, 'GET', '/ping')[0] == 200:
                return
        except (OSError, http.client.HTTPException):
            time.sleep(0.05)


def _stop(process, label):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=35)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            raise AssertionError(f'{label} exceeded shutdown deadline')


@contextmanager
def reference_engine(settings, authority_port):
    if sys.version_info[:2] != (3, 11):
        raise RuntimeError('the frozen reference requires Python 3.11')
    with reference_source() as source_root, tempfile.TemporaryDirectory(prefix='bth-m4-ref-') as directory:
        data = Path(directory) / 'private'
        data.mkdir(mode=0o700)
        _seed(data, marker=False)
        with socket.socket() as listener, tempfile.TemporaryFile() as log:
            listener.bind(('127.0.0.1', 0))
            listener.listen(2048)
            port = listener.getsockname()[1]
            env = {'PATH': os.defpath, 'LANG': 'C.UTF-8', 'HOME': directory,
                   'PYTHONPATH': str(source_root), 'PYTHONDONTWRITEBYTECODE': '1',
                   'BT_CACHE_DIR': str(data), 'DB_PATH': str(data / 'translations.db'),
                   'BT_SESSION_KEY_PATH': str(data / 'reader_session_key'),
                   **_settings(settings, authority_port)}
            process = subprocess.Popen(
                [sys.executable, '-m', 'gunicorn', '--bind', f'fd://{listener.fileno()}', '--workers', '1',
                 '--threads', '8', '--timeout', '120', '--worker-tmp-dir', '/dev/shm',
                 '--chdir', str(source_root), 'server:app'],
                env=env, cwd=directory, stdout=log, stderr=log, pass_fds=(listener.fileno(),),
                start_new_session=True)
            listener.close()
            try:
                _wait_ready(port, process, log)
                yield port, data
            finally:
                _stop(process, 'reference')


@contextmanager
def candidate_engine(binary, settings, authority_port):
    from tools.parity.candidate_smoke import fixture_port, live_fixture_group
    with tempfile.TemporaryDirectory(prefix='bth-m4-cand-') as directory:
        root = Path(directory) / 'root'
        root.mkdir(mode=0o700)
        _seed(root, marker=True)
        port = fixture_port()
        env = {'PATH': os.defpath, 'HOME': directory, 'LANG': 'C.UTF-8',
               'BT_RUNTIME_ENGINE': 'rust-candidate', 'BT_CANDIDATE_STORAGE': 'isolated-m2',
               'BT_CANDIDATE_TRANSLATION': 'isolated-m3', 'BT_CANDIDATE_AUTH': 'isolated-m4',
               'BT_CANDIDATE_PORT': str(port), 'BT_CANDIDATE_DATA_ROOT': str(root),
               **_settings(settings, authority_port)}
        with tempfile.TemporaryFile() as log:
            process = subprocess.Popen([str(binary), 'serve'], cwd=root, env=env, stdout=subprocess.DEVNULL,
                                       stderr=log, start_new_session=True)
            try:
                _wait_ready(port, process, log)
                yield port, root
            finally:
                _stop(process, 'candidate')
                if live_fixture_group(process.pid):
                    os.killpg(process.pid, signal.SIGKILL)
                    raise AssertionError('candidate left owned process group alive')


def _raw(port, method, path, headers=(), body=None, source='127.0.0.1'):
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=20, source_address=(source, 0))
    try:
        connection.putrequest(method, path, skip_accept_encoding=True)
        data = None
        if body is not None:
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            connection.putheader('Content-Type', 'application/json')
            connection.putheader('Content-Length', str(len(data)))
        for name, value in headers:
            connection.putheader(name, value)
        connection.endheaders(data)
        response = connection.getresponse()
        return response.status, response.getheaders(), response.read(2_097_152)
    finally:
        connection.close()


def _observe(status, headers, raw, secrets, save):
    selected = {}
    for name in RESPONSE_HEADERS:
        values = [value for key, value in headers if key.lower() == name.lower()]
        if values:
            selected[name] = values if len(values) > 1 else values[0]
    request_id = next(value for key, value in headers if key.lower() == 'x-request-id')
    if str(uuid.UUID(request_id)) != request_id:
        raise AssertionError('invalid request ID')
    cookie = selected.get('Set-Cookie')
    if isinstance(cookie, str):
        match = TOKEN_RE.match(cookie)
        if match:
            if save:
                secrets[save] = match.group(2)
            selected['Set-Cookie'] = f'{match.group(1)}=<token>{match.group(3)}'
    content_type = next((value for key, value in headers if key.lower() == 'content-type'), '')
    body = raw.decode('latin-1')
    if content_type.split(';')[0] == 'application/json':
        body = normalize_json(json.loads(raw), request_id)
    return {'status': status, 'headers': selected, 'body': body}


def _substitute(value, secrets):
    if isinstance(value, str):
        for name, secret in secrets.items():
            value = value.replace(f'<{name}>', secret)
        return value
    if isinstance(value, list):
        return [_substitute(item, secrets) for item in value]
    if isinstance(value, dict):
        return {key: _substitute(item, secrets) for key, item in value.items()}
    return value


def _glossary(data):
    database = data / 'translations.db'
    if not database.exists():
        return []
    with sqlite3.connect(f'file:{database}?mode=ro', uri=True) as db:
        try:
            return [list(row) for row in db.execute(
                'SELECT tenant_hash, book_hash, source_norm, target_text FROM glossary_v1 ORDER BY 1, 2, 3')]
        except sqlite3.OperationalError as error:
            # Only a store that never created the table is empty.
            if 'no such table' not in str(error):
                raise
            return []


def run_scenario(scenario, engine, *, candidate=False):
    observations = []
    secrets = {}
    with _authority(scenario.get('rules', [])) as authority:
        with engine(scenario.get('settings', {}), authority.server_port) as (port, data):
            def call(step):
                headers = [tuple(pair) for pair in _substitute(step.get('headers', []), secrets)]
                status, response_headers, raw = _raw(port, step.get('method', 'GET'), step['path'], headers,
                                                     step.get('json', step.get('raw')),
                                                     step.get('source', '127.0.0.1'))
                return _observe(status, response_headers, raw, secrets, step.get('save'))

            def outcomes(headers=None, source=None):
                step = {'path': '/metrics', 'headers': headers or scenario.get('operator', [['X-BT-Token', TOKEN]]),
                        'source': source or scenario.get('operator_source', '127.0.0.9')}
                if (candidate and scenario['settings']['BT_AUTH_MODE'] in ('cwa_session', 'reader_session', 'forwarded')
                        and not any(name.lower() == 'x-bt-token' for name, _ in step['headers'])):
                    step['headers'] = [*step['headers'], ['X-BT-Token', TOKEN]]
                result = call(step)
                if result['status'] != 200:
                    raise AssertionError(f"{scenario['name']}: metrics unavailable: {result}")
                return result['body']['outcomes']

            # Reader-session scenarios have no credential before their first
            # exchange; a fresh engine starts from zero counters.
            baseline = outcomes() if scenario.get('operator', True) is not None else {}
            authority.script.drain()
            for step in scenario['steps']:
                op = step.get('op', 'call')
                if op == 'call':
                    observations.append({'response': call(step), 'authority': authority.script.drain()})
                elif op == 'parallel':
                    results = [None] * len(step['calls'])

                    def worker(index, item):
                        if item.get('after'):
                            time.sleep(item['after'])
                        results[index] = call(item)
                    threads = [threading.Thread(target=worker, args=(i, item)) for i, item in enumerate(step['calls'])]
                    for thread in threads:
                        thread.start()
                    for thread in threads:
                        thread.join(timeout=60)
                    observations.append({'responses': results, 'authority': authority.script.drain(ordered=False)})
                elif op == 'outcomes':
                    current = outcomes(step.get('headers'), step.get('source'))
                    observations.append({'outcomes': {k: v - baseline.get(k, 0) for k, v in current.items()
                                                      if v - baseline.get(k, 0)}})
                    authority.script.drain()
                elif op == 'glossary':
                    observations.append({'glossary': _glossary(data)})
                elif op == 'file_token':
                    secrets['file-token'] = (data / 'cleanup_token').read_text(encoding='utf-8').strip()
                    observations.append({'file_token_mode': oct((data / 'cleanup_token').stat().st_mode & 0o777)})
                elif op == 'sleep':
                    time.sleep(step['seconds'])
                else:
                    raise ValueError(f'unknown scenario op {op}')
    return observations


def _scenarios():
    T = [['X-BT-Token', TOKEN]]
    O = [['Origin', PUBLIC]]
    term = lambda source: {'book_id': 'book-1', 'source': source, 'target': f'{source}-t'}
    G = lambda headers, source='127.0.0.1', **extra: {'path': '/glossary?book_id=book-1', 'headers': headers,
                                                      'source': source, **extra}
    P = lambda headers, word, source='127.0.0.1', **extra: {'method': 'POST', 'path': '/glossary', 'headers': headers,
                                                             'json': term(word), 'source': source, **extra}
    session = flask_cookie({'_user_id': '7', '_fresh': True})
    rotated = flask_cookie({'_user_id': '7', '_fresh': False}, 'sig-ok2')
    remember = flask_cookie({'user': '8'})
    rejected = flask_cookie({'_user_id': '9'}, 'sig-bad')
    accept = lambda *parts, **response: {'when': {'contains': list(parts)},
                                         'response': {'status': 200, 'json': [], **response}}
    kavita = lambda *parts, **json_body: {'when': {'contains': list(parts)},
                                          'response': {'status': 200, 'json': {'id': 5, 'kavitaVersion': '0.9.1.4',
                                                                               **json_body}}}
    cwa_settings = {'BT_AUTH_MODE': 'cwa_session', 'BT_CWA_AUTH_URL': 'http://<authority>/ajax/emailstat',
                    'BT_PUBLIC_ORIGIN': PUBLIC, 'BT_ALLOWED_ORIGINS': PUBLIC, 'BT_API_TOKEN': TOKEN}
    cwa_op = [['Cookie', f'session={session}'], ['User-Agent', 'synthetic-browser/1']]
    reader_cwa = {'BT_AUTH_MODE': 'reader_session', 'BT_READER_TYPE': 'cwa', 'BT_READER_VERSION': '4.0.6',
                  'BT_READER_AUTH_URL': 'http://<authority>/ajax/emailstat', 'BT_READER_CONNECTOR_ID': CONNECTOR,
                  'BT_PUBLIC_ORIGIN': PUBLIC, 'BT_ALLOWED_ORIGINS': PUBLIC, 'BT_API_TOKEN': TOKEN}
    ua = ['User-Agent', 'synthetic-browser/1']
    return [
        {'name': 'token-mode-boundaries', 'settings': {'BT_AUTH_MODE': 'token', 'BT_API_TOKEN': TOKEN},
         'steps': [
             G([]), G([['X-BT-Token', 'wrong']]), G([['X-BT-Token', TOKEN], ['X-BT-Token', TOKEN]]),
             G([['x-bt-token', TOKEN]]), P(T, 'Alpha'), G(T),
             {'method': 'POST', 'path': '/session', 'headers': T},
             {'method': 'POST', 'path': '/session'}, {'method': 'DELETE', 'path': '/session', 'headers': T},
             {'method': 'POST', 'path': '/cache/cleanup', 'headers': T, 'json': {'days': 30}},
             {'method': 'POST', 'path': '/translate', 'headers': T,
              'json': {'text': '', 'source_lang': 'English', 'target_lang': 'Spanish'}},
             {'op': 'glossary'}, {'op': 'outcomes'}]},
        {'name': 'disabled-mode-anonymous-tenant-and-file-credential',
         'settings': {'BT_AUTH_MODE': 'Disabled', 'BT_ALLOW_INSECURE_AUTH': 'yes', 'BT_RATE_LIMIT_PER_MINUTE': '3'},
         'operator': [],
         'steps': [
             P([], 'Alpha'), G([], source='127.0.0.2'), G([]), G([]),
             G([], source='127.0.0.2'),
             {'method': 'POST', 'path': '/cache/cleanup', 'json': {'days': 30}, 'source': '127.0.0.2'},
             {'op': 'file_token'},
             {'method': 'POST', 'path': '/cache/cleanup', 'headers': [['X-BT-Token', 'wrong']], 'json': {'days': 5},
              'source': '127.0.0.3'},
             {'method': 'POST', 'path': '/cache/cleanup', 'headers': [['X-BT-Token', '<file-token>']],
              'json': {'days': 5}, 'source': '127.0.0.3'},
             {'op': 'glossary'}, {'op': 'outcomes'}]},
        {'name': 'forwarded-identity-edge',
         'settings': {'BT_AUTH_MODE': 'forwarded', 'BT_IDENTITY_TRUSTED_PROXIES': '127.0.0.1',
                      'BT_PUBLIC_ORIGIN': PUBLIC, 'BT_ALLOWED_ORIGINS': PUBLIC},
         'operator': [['X-BT-Subject', 'operator']], 'operator_source': '127.0.0.1',
         'steps': [
             P([['X-BT-Subject', 'alice'], *O], 'Alpha'), G([['X-BT-Subject', 'alice']]),
             G([['X-BT-Subject', 'bob'], ['X-BT-Roles', 'reader, admin:x']]),
             G([['X-BT-Subject', 'alice']], source='127.0.0.2'),
             G([['X-BT-Subject', 'alice'], ['Cookie', 'a=b']]), G([['X-BT-Subject', ' alice']]),
             G([['X-BT-Subject', 'alice\xa0']]), G([]), G([['X-BT-Subject', 'a\xe9']]),
             G([['X-BT-Subject', 'alice'], ['X-BT-Roles', 'bad role']]),
             G([['X-BT-Subject', 'alice'], ['X-BT-Roles', ','.join(['r'] * 33)]]),
             G([['X-BT-Subject', 'alice'], ['X-BT-Subject', 'bob']]), P([['X-BT-Subject', 'a\xe9'], *O], 'Beta'),
             P([['X-BT-Subject', 'alice']], 'Gamma'), P([['X-BT-Subject', 'alice'], ['Origin', PUBLIC + '/']], 'Gamma'),
             G([['X-BT-Subject', 'alice'], *O]),
             {'method': 'OPTIONS', 'path': '/glossary', 'headers': O},
             {'method': 'POST', 'path': '/translate', 'headers': [['X-BT-Subject', 'alice'], *O],
              'json': {'text': 'Hello', 'source_lang': 'English', 'target_lang': 'Spanish'}},
             {'op': 'glossary'}, {'op': 'outcomes'}]},
        {'name': 'forwarded-custom-headers-and-exact-peers',
         'settings': {'BT_AUTH_MODE': 'forwarded', 'BT_IDENTITY_TRUSTED_PROXIES': '127.0.0.2/32, ::1/128',
                      'BT_FORWARDED_SUBJECT_HEADER': 'X-Auth-User', 'BT_FORWARDED_ROLES_HEADER': '',
                      'BT_PUBLIC_ORIGIN': PUBLIC},
         'operator': [['X-Auth-User', 'operator']], 'operator_source': '127.0.0.2',
         'steps': [
             G([['X-Auth-User', 'carol'], ['X-BT-Roles', 'not a role']], source='127.0.0.2'),
             G([['X-BT-Subject', 'carol']], source='127.0.0.2'), G([['X-Auth-User', 'carol']]),
             {'op': 'outcomes'}]},
        {'name': 'cwa-session-stable-tenants-and-probe-selection',
         'settings': cwa_settings, 'operator': T + cwa_op,
         'rules': [accept('sig-ok'), {'when': {'contains': ['opaque-ok']}, 'response': {'status': 200, 'json': [{}]}}],
         'steps': [
             P([['Cookie', f'session={session}'], ua, *O], 'Alpha'),
             G([['Cookie', f'session={rotated}'], ua]),
             G([['Cookie', f'session={session}'], ua]),
             G([['Cookie', f'session={rejected}; remember_token={remember}'], ua]),
             G([['Cookie', f'session={rejected}; remember_token=opaque-ok'], ua]),
             G([['Cookie', f'session={rejected}; remember_token={rejected}'], ua]),
             G([['Cookie', 'session="quoted-opaque-ok"'], ua]),
             G([['Cookie', f'other=x; session={session}'], ['Cookie', 'theme=dark']]),
             G([['Cookie', 'theme=dark'], ua]), G([['Cookie', f'path=/; session={session}'], ua]),
             G([['Cookie', f'session={session}'], ua], source='127.0.0.2'),
             G([['Cookie', f'session={session}'], ua, ['X-Forwarded-For', '10.0.0.9']]),
             G([['Cookie', f'session={session}'], ['User-Agent', '']]),
             G([['Cookie', f'session={session}']]),
             P([['Cookie', f'session={session}'], ua], 'Beta'),
             P([['Cookie', f'session={session}'], ua, ['Origin', 'https://evil.example.test']], 'Beta'),
             {'method': 'OPTIONS', 'path': '/glossary', 'headers': O},
             {'method': 'POST', 'path': '/translate', 'headers': [['Cookie', f'session={session}'], ua, *O],
              'json': {'text': 'Hello', 'source_lang': 'English', 'target_lang': 'Spanish'}},
             {'op': 'glossary'}, {'op': 'outcomes'}]},
        {'name': 'cwa-session-authority-failures-and-cache',
         'settings': {**cwa_settings, 'BT_CWA_AUTH_TIMEOUT_SECONDS': '0.6', 'BT_CWA_AUTH_CACHE_TTL_SECONDS': '0.8',
                      'BT_CWA_AUTH_MAX_RESPONSE_BYTES': '64', 'BT_CWA_AUTH_COOKIE_NAMES': 'session,remember_token,sid'},
         'operator': T + cwa_op,
         'rules': [
             accept('sig-ok'), {'when': {'contains': ['c500']}, 'response': {'status': 500, 'json': {}}},
             {'when': {'contains': ['c302']}, 'response': {'status': 302, 'json': {}, 'headers': {'Location': '/login'}}},
             {'when': {'contains': ['c404']}, 'response': {'status': 404, 'json': {}}},
             {'when': {'contains': ['chtml']}, 'response': {'status': 200, 'body': '[]', 'content_type': 'text/html'}},
             {'when': {'contains': ['cobj']}, 'response': {'status': 200, 'json': {'tasks': []}}},
             {'when': {'contains': ['cbad']}, 'response': {'status': 200, 'body': '[{]'}},
             {'when': {'contains': ['cbig']}, 'response': {'status': 200, 'json': [{'pad': 'x' * 80}]}},
             {'when': {'contains': ['clen']}, 'response': {'status': 200, 'json': [], 'headers': {'Content-Length': '2x'}}},
             {'when': {'contains': ['cslow']}, 'response': {'status': 200, 'json': [], 'delay': 1.2}},
             {'when': {'contains': ['cdrip']}, 'response': {'status': 200, 'json': [{'a': 'b'}, {'c': 'd'}], 'drip': 0.1}},
             {'when': {'contains': ['cflight']}, 'response': {'status': 200, 'json': [], 'delay': 0.3}},
         ],
         'steps': [
             *(G([['Cookie', f'sid={name}'], ua]) for name in
               ('c500', 'c302', 'c404', 'chtml', 'cobj', 'cbad', 'cbig', 'clen', 'cslow', 'cdrip')),
             G([['Cookie', f'session={session}'], ua]), G([['Cookie', f'session={session}'], ua]),
             {'op': 'sleep', 'seconds': 1.0}, G([['Cookie', f'session={session}'], ua]),
             {'op': 'parallel', 'calls': [G([['Cookie', 'sid=cflight'], ua], after=0.05 * i) for i in range(3)]},
             {'op': 'outcomes'}]},
        {'name': 'cwa-session-proxy-binding',
         'settings': {**cwa_settings, 'BT_TRUSTED_PROXIES': '127.0.0.1/32,10.0.0.0/8'},
         'operator': T + cwa_op + [['X-Forwarded-For', '198.51.100.7']], 'operator_source': '127.0.0.1',
         'rules': [accept('sig-ok')],
         'steps': [
             G([['Cookie', f'session={session}'], ua, ['X-Forwarded-For', '198.51.100.7']]),
             G([['Cookie', f'session={session}'], ua]),
             G([['Cookie', f'session={session}'], ua, ['X-Forwarded-For', '198.51.100.7, 10.0.0.1']]),
             G([['Cookie', f'session={session}'], ua, ['X-Forwarded-For', ' 198.51.100.7']]),
             G([['Cookie', f'session={session}'], ua, ['X-Forwarded-For', '198.51.100.7']], source='127.0.0.2'),
             G([['Cookie', f'session={session}'], ua, ['X-Forwarded-For', '2001:db8::7']]),
             {'op': 'outcomes'}]},
        {'name': 'reader-session-cwa-exchange-lifecycle',
         'settings': {**reader_cwa, 'BT_SESSION_TTL_SECONDS': '2'}, 'operator': None,
         'operator_source': '127.0.0.1',
         'rules': [accept('sig-ok'), {'when': {'contains': ['opaque-ok']}, 'response': {'status': 200, 'json': [{}]}}],
         'steps': [
             {'method': 'POST', 'path': '/session', 'headers': [*O, ['Cookie', f'session={session}'], ua], 'save': 'one'},
             P([['Cookie', '__Host-bt-session=<one>'], ua, *O], 'Alpha'),
             G([['Cookie', '__Host-bt-session=<one>'], ua]),
             G([['Cookie', '__Host-bt-session=<one>'], ['User-Agent', 'other-browser']]),
             G([['Cookie', '__Host-bt-session=<one>'], ua], source='127.0.0.2'),
             G([['Cookie', '__Host-bt-session=<one>; extra=1'], ua]),
             G([['Cookie', '__Host-bt-session=<one>'], ua, ['Authorization', 'Bearer x']]),
             {'method': 'POST', 'path': '/session', 'save': 'two',
              'headers': [*O, ['Cookie', f'session={rotated}; __Host-bt-session=<one>; theme=dark'], ua]},
             G([['Cookie', '__Host-bt-session=<one>'], ua]), G([['Cookie', '__Host-bt-session=<two>'], ua]),
             {'method': 'POST', 'path': '/session', 'headers': [*O, ['Cookie', 'remember_token=opaque-ok'], ua],
              'save': 'three'},
             G([['Cookie', '__Host-bt-session=<three>'], ua]),
             {'method': 'POST', 'path': '/session', 'headers': [*O, ['Cookie', f'session={rejected}'], ua]},
             {'method': 'POST', 'path': '/session', 'headers': [['Cookie', f'session={session}'], ua]},
             {'method': 'POST', 'path': '/session', 'headers': [*O, ['Cookie', f'session={session}'], ua,
                                                                ['Sec-Fetch-Site', 'cross-site']]},
             {'method': 'POST', 'path': '/session', 'headers': [*O, ['Cookie', f'session={session}'], ua],
              'json': {'x': 1}},
             {'method': 'POST', 'path': '/session', 'headers': [*O, ['Cookie', f'session={session}'], ua,
                                                                ['Authorization', 'Bearer abc']]},
             {'method': 'POST', 'path': '/session', 'headers': [*O, ['Cookie', 'theme=dark'], ua]},
             {'method': 'DELETE', 'path': '/session', 'headers': [*O, ['Cookie', '__Host-bt-session=<two>'], ua]},
             G([['Cookie', '__Host-bt-session=<two>'], ua]),
             {'method': 'DELETE', 'path': '/session', 'headers': [*O]},
             {'method': 'POST', 'path': '/translate', 'headers': [['Cookie', '__Host-bt-session=<three>'], ua, *O],
              'json': {'text': 'Hello', 'source_lang': 'English', 'target_lang': 'Spanish'}},
             {'op': 'outcomes', 'headers': [['Cookie', '__Host-bt-session=<three>'], ua]},
             {'op': 'sleep', 'seconds': 2.2}, G([['Cookie', '__Host-bt-session=<three>'], ua]),
             {'op': 'glossary'}]},
        {'name': 'reader-session-kavita-credentials',
         'settings': {**reader_cwa, 'BT_READER_TYPE': 'kavita', 'BT_READER_VERSION': '0.9.1.4',
                      'BT_READER_AUTH_URL': 'http://<authority>/api/Account'},
         'operator': None, 'operator_source': '127.0.0.1',
         'rules': [kavita('Bearer jwt-ok'), kavita('chunk-a', 'chunk-b'), kavita('Bearer old-version', kavitaVersion='0.9.0.2'),
                   kavita('Bearer zero-id', id=0), kavita('Bearer bool-id', id=True), kavita('Bearer float-id', id=5.0),
                   kavita('oidc-ok')],
         'steps': [
             {'method': 'POST', 'path': '/session', 'headers': [*O, ['Authorization', 'Bearer jwt-ok'], ua,
                                                                ['Cookie', 'theme=dark']], 'save': 'jwt'},
             P([['Cookie', '__Host-bt-session=<jwt>'], ua, *O], 'Alpha'),
             {'method': 'POST', 'path': '/session', 'save': 'oidc',
              'headers': [*O, ['Cookie', '.AspNetCore.CookiesC2=chunk-b; .AspNetCore.Cookies=chunks-2; '
                                         '.AspNetCore.CookiesC1=chunk-a'], ua]},
             G([['Cookie', '__Host-bt-session=<oidc>'], ua]),
             {'method': 'POST', 'path': '/session', 'headers': [*O, ['Cookie', '.AspNetCore.Cookies=oidc-ok'], ua]},
             *({'method': 'POST', 'path': '/session', 'headers': [*O, ['Authorization', value], ua]} for value in
               ('Bearer old-version', 'Bearer zero-id', 'Bearer bool-id', 'Bearer float-id', 'Bearer  two',
                'Basic jwt-ok', 'Bearer ')),
             {'method': 'POST', 'path': '/session', 'headers': [*O, ['Authorization', 'Bearer jwt-ok'], ua,
                                                                ['Cookie', '.AspNetCore.Cookies=oidc-ok']]},
             {'method': 'POST', 'path': '/session', 'headers': [*O, ['Cookie', '.AspNetCore.Cookies=chunks-2; '
                                                                               '.AspNetCore.CookiesC1=chunk-a'], ua]},
             {'method': 'POST', 'path': '/session', 'headers': [*O, ['Cookie', '.AspNetCore.Cookies=chunks-17'], ua]},
             {'method': 'POST', 'path': '/session', 'headers': [*O, ['Cookie', '.AspNetCore.Cookies=oidc-ok; '
                                                                               '.AspNetCore.CookiesC1=x'], ua]},
             {'op': 'glossary'}, {'op': 'outcomes', 'headers': [['Cookie', '__Host-bt-session=<jwt>'], ua]}]},
        {'name': 'proxy-trust-admission-keys',
         'settings': {'BT_AUTH_MODE': 'token', 'BT_API_TOKEN': TOKEN, 'BT_TRUSTED_PROXIES': '127.0.0.1/32',
                      'BT_AUTH_RATE_LIMIT_PER_MINUTE': '2'},
         'steps': [
             *(G([['X-BT-Token', 'wrong'], ['X-Forwarded-For', f'203.0.113.9, 10.0.0.{n % 2}']]) for n in range(5)),
             *(G([['X-BT-Token', 'wrong'], ['X-Forwarded-For', f'10.0.1.{n}']], source='127.0.0.2') for n in range(3)),
             G([['X-BT-Token', 'wrong'], ['X-Forwarded-For', ' ']]),
             G([['X-BT-Token', 'wrong'], ['X-Forwarded-For', '']]),
             {'op': 'outcomes'}]},
        {'name': 'legacy-trust-proxy-any-peer',
         'settings': {'BT_AUTH_MODE': 'token', 'BT_API_TOKEN': TOKEN, 'BT_TRUST_PROXY': 'true',
                      'BT_AUTH_RATE_LIMIT_PER_MINUTE': '1'},
         'steps': [
             *(G([['X-BT-Token', 'wrong'], ['X-Forwarded-For', f'10.0.2.{n}']], source='127.0.0.2') for n in range(2)),
             G([['X-BT-Token', 'wrong']], source='127.0.0.2'), G([['X-BT-Token', 'wrong']], source='127.0.0.2'),
             {'op': 'outcomes', 'source': '127.0.0.10'}]},
        {'name': 'trusted-proxy-host-alias',
         'settings': {'BT_AUTH_MODE': 'token', 'BT_API_TOKEN': TOKEN, 'BT_TRUSTED_PROXY_HOST': 'localhost',
                      'BT_TRUST_PROXY': 'true', 'BT_AUTH_RATE_LIMIT_PER_MINUTE': '1'},
         'steps': [
             *(G([['X-BT-Token', 'wrong'], ['X-Forwarded-For', f'10.0.3.{n}']]) for n in range(2)),
             *(G([['X-BT-Token', 'wrong'], ['X-Forwarded-For', f'10.0.4.{n}']], source='127.0.0.2') for n in range(2)),
             {'op': 'outcomes', 'source': '127.0.0.10'}]},
        {'name': 'auth-inflight-admission',
         'settings': {**cwa_settings, 'BT_AUTH_MAX_INFLIGHT_PER_CLIENT': '1',
                      'BT_CWA_AUTH_COOKIE_NAMES': 'session,remember_token,sid'}, 'operator': T + cwa_op,
         'operator_source': '127.0.0.9',
         'rules': [accept('sig-ok'), {'when': {'contains': ['slowa']}, 'response': {'status': 200, 'json': [], 'delay': 0.6}},
                   {'when': {'contains': ['slowb']}, 'response': {'status': 200, 'json': [], 'delay': 0.6}}],
         'steps': [
             {'op': 'parallel', 'calls': [G([['Cookie', 'sid=slowa'], ua]),
                                          G([['Cookie', 'sid=slowb'], ua], after=0.2),
                                          G([['Cookie', 'sid=slowb'], ua], source='127.0.0.2', after=0.2)]},
             {'op': 'outcomes'}]},
    ]


def _compare(name, expected, actual):
    if expected != actual:
        for index, (left, right) in enumerate(zip(expected, actual)):
            if left != right:
                raise AssertionError(f'{name} step {index}:\nexpected {json.dumps(left, sort_keys=True)}\n'
                                     f'actual   {json.dumps(right, sort_keys=True)}')
        raise AssertionError(f'{name}: observation count {len(expected)} != {len(actual)}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--record', action='store_true', help='observe the frozen reference and print the fixture')
    mode.add_argument('--check', action='store_true', help='re-observe the reference and compare to the fixture')
    mode.add_argument('--candidate', type=Path, help='replay the fixture against a candidate binary')
    parser.add_argument('--only', help='run one named scenario')
    parser.add_argument('--fixture', type=Path, default=FIXTURE)
    args = parser.parse_args()
    if args.record:
        scenarios = [s for s in _scenarios() if not args.only or s['name'] == args.only]
        for scenario in scenarios:
            scenario['observations'] = run_scenario(scenario, reference_engine)
        print(json.dumps({'scope': 'shared loopback scripted-authority M4 scenarios; request IDs and issued '
                                   'session tokens validated then normalized',
                          'scenarios': scenarios}, ensure_ascii=False, indent=1, sort_keys=True))
        return
    fixture = json.loads(args.fixture.read_text(encoding='utf-8'))
    binary = args.candidate.resolve(strict=True) if args.candidate else None
    for scenario in fixture['scenarios']:
        if args.only and scenario['name'] != args.only:
            continue
        if binary is None:
            engine = reference_engine
        else:
            def engine(settings, authority_port):
                if settings.get('BT_AUTH_MODE') == 'forwarded':
                    settings = {**settings, 'BT_API_TOKEN': TOKEN}
                return candidate_engine(binary, settings, authority_port)
        expected = private_observations(scenario['observations']) if binary else scenario['observations']
        _compare(scenario['name'], expected, run_scenario(scenario, engine, candidate=bool(binary)))
        print(f"{scenario['name']}: match")
    print(('candidate' if binary else 'reference') + ' M4 scenarios match the frozen observations')


if __name__ == '__main__':
    main()
