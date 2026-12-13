"""Shared M3 provider/translation scenarios for the reference and candidate.

The same scripted loopback provider serves the unmodified v2.5 reference
(`--record`) and the isolated Rust candidate (`--candidate BINARY`). Each
step records the normalized public response, every provider request body
(byte-exact after per-request opaque segment IDs are numbered), stored cache
rows and process metric deltas. Only synthetic text, keys and loopback
sockets are used; no external provider or deployment state is touched.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager, nullcontext
import copy
from datetime import datetime, timedelta, timezone
import hashlib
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

from tools.parity.reference import exchange, private_observations
from tools.parity.source import reference_source

FIXTURE = Path(__file__).resolve().parents[2] / 'tests/parity/fixtures/reference-m3-scenarios.json'
MODEL_KEYS = FIXTURE.with_name('model-bound-m3-keys.json')
TOKEN = 'synthetic-m3-token-0123456789abcdef'
SETTINGS = {
    'LLM_PROVIDER', 'LLM_MODEL', 'LLM_API_KEY', 'LLM_FALLBACK_PROVIDER', 'LLM_FALLBACK_MODEL',
    'LLM_FALLBACK_API_KEY', 'BT_TIMEOUT', 'BT_MAX_CONCURRENT', 'BT_BATCH_SIZE', 'BT_CONTEXT_WINDOW',
    'BT_BATCH_SOURCE_TOKEN_BUDGET', 'BT_MAX_TOKENS', 'BT_BATCH_MAX_TOKENS', 'BT_OUTPUT_TOKEN_FACTOR',
    'BT_OUTPUT_TOKEN_FLOOR', 'BT_GLOSSARY_MAX_TERMS_IN_PROMPT', 'BT_MAX_UPSTREAM_INFLIGHT',
    'BT_UPSTREAM_QUEUE_TIMEOUT', 'BT_REQUEST_MAX_ATTEMPTS', 'BT_REQUEST_MAX_INPUT_BYTES',
    'BT_REQUEST_MAX_OUTPUT_TOKENS', 'BT_REQUEST_DEADLINE_SECONDS', 'BT_MAX_UPSTREAM_RESPONSE_BYTES',
    'BT_MAX_BATCH_PARAGRAPHS',
}
# Segment IDs appear inside the JSON-encoded user message, so they are escaped.
SEGMENT_ID = re.compile(r'\\"id\\":\\"([0-9a-f]{32})\\"')
SEGMENT_PROTOCOL = 'cwa-translate-segments/v1'


def _matches(when, request):
    return all(request.get(key) == value if key != 'contains' else value in request['user']
               for key, value in when.items())


class Script:
    """Rule-scripted provider; each rule's responses are consumed in order."""

    def __init__(self, rules):
        self.rules = [{'when': rule.get('when', {}), 'responses': list(rule['responses']), 'used': 0}
                      for rule in rules]
        self.lock = threading.Lock()
        self.arrived = threading.Condition(self.lock)
        self.requests = []

    def choose(self, request):
        with self.lock:
            self.requests.append(request['record'])
            self.arrived.notify_all()
            for rule in self.rules:
                if _matches(rule['when'], request):
                    index = min(rule['used'], len(rule['responses']) - 1)
                    rule['used'] += 1
                    return rule['responses'][index]
        return {'reply': 'echo'}

    def wait_for(self, count, timeout=30):
        """Block until ``count`` requests arrived since the last drain."""
        with self.lock:
            if not self.arrived.wait_for(lambda: len(self.requests) >= count, timeout):
                raise AssertionError(f'provider saw {len(self.requests)} of {count} requests in {timeout}s')

    def drain(self):
        with self.lock:
            taken, self.requests = self.requests, []
        return sorted(taken, key=lambda r: json.dumps(r, sort_keys=True))


def _echo_content(request):
    if request['segments'] is None:
        return 'ES:' + request['user']
    return json.dumps({'protocol': SEGMENT_PROTOCOL, 'translations': [
        {'id': item['id'], 'text': 'ES:' + item['text']} for item in request['segments']]},
        ensure_ascii=False, separators=(',', ':'))


class Provider(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *_args):
        pass

    def _send(self, status, body, content_type='application/json', headers=None, length=None):
        self.send_response(status)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body) if length is None else length))
        self.send_header('Connection', 'close')
        self.close_connection = True
        try:
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            # The engine abandoned this attempt (deadline/cancellation).
            pass

    def do_POST(self):
        raw = self.rfile.read(int(self.headers['Content-Length']))
        payload = json.loads(raw)
        user = payload['messages'][-1]['content']
        segments = None
        try:
            envelope = json.loads(user)
            if isinstance(envelope, dict) and envelope.get('protocol') == SEGMENT_PROTOCOL:
                segments = envelope['segments']
        except ValueError:
            pass
        text = raw.decode('utf-8')
        ids = []
        for found in SEGMENT_ID.findall(text):
            if found not in ids:
                ids.append(found)
        for number, found in enumerate(ids):
            text = text.replace(found, f'<id-{number}>')
        record = {'path': self.path, 'body': text,
                  'content_type': self.headers.get('Content-Type'),
                  'authorization': 'present' if self.headers.get('Authorization') else None}
        request = {'model': payload['model'], 'stream': payload.get('stream', False), 'user': user,
                   'segments': segments, 'segment_count': len(segments) if segments else 0,
                   'record': record}
        spec = self.server.script.choose(request)
        if spec.get('delay'):
            time.sleep(spec['delay'])
        self._respond(spec, request)

    def _respond(self, spec, request):
        if 'status' in spec:
            self._send(spec['status'], spec.get('body', '{"error":"synthetic"}').encode(),
                       headers=spec.get('headers'))
            return
        if 'drop' in spec:
            # Declared body longer than what is sent, then close: truncated body.
            self._send(200, spec['drop'].encode(), length=len(spec['drop']) + 100)
            return
        if 'raw' in spec:
            self._send(200, spec['raw'].encode(), content_type=spec.get('content_type', 'application/json'))
            return
        if request['stream']:
            if 'raw_sse' in spec:
                body = spec['raw_sse']
            else:
                content = spec.get('content', _echo_content(request))
                deltas = spec.get('deltas', [content[:3], content[3:]] if content[3:] else [content])
                chunks = [{'choices': [{'delta': {'content': d}, 'finish_reason': None}]} for d in deltas]
                chunks.append({'choices': [{'delta': {}, 'finish_reason': spec.get('finish', 'stop')}]})
                body = ''.join('data: ' + json.dumps(c) + '\n\n' for c in chunks)
                if spec.get('done', True):
                    body += 'data: [DONE]\n\n'
            self._send(200, body.encode(), content_type='text/event-stream')
            return
        if spec.get('envelope') == 'invalid':
            content = 'Here is the translation.'
        elif spec.get('envelope') == 'indexed' and request['segments']:
            # Position-tagged replies make a cache position mix-up observable.
            content = json.dumps({'protocol': SEGMENT_PROTOCOL, 'translations': [
                {'id': item['id'], 'text': f'ES{index}:' + item['text']}
                for index, item in enumerate(request['segments'])]})
        elif spec.get('envelope') == 'reordered' and request['segments']:
            content = json.dumps({'protocol': SEGMENT_PROTOCOL, 'translations': [
                {'id': item['id'], 'text': 'ES:' + item['text']} for item in reversed(request['segments'])]})
        else:
            content = spec.get('content', _echo_content(request))
        body = json.dumps({'choices': [{'message': {'content': content},
                                        'finish_reason': spec.get('finish', 'stop')}]})
        self._send(200, body.encode())


def _environment(settings, provider_port):
    env = {'LLM_PROVIDER': 'local', 'LLM_MODEL': 'synthetic-primary',
           'BT_LOCAL_URL': f'http://127.0.0.1:{provider_port}/v1/chat/completions',
           'BT_API_TOKEN': TOKEN, 'BT_AUTH_MODE': 'token'}
    unknown = set(settings) - SETTINGS
    if unknown:
        raise ValueError(f'unsupported scenario settings: {sorted(unknown)}')
    env.update(settings)
    return env


@contextmanager
def _provider(rules):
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
def reference_engine(settings, provider_port, *, maintenance=None):
    if sys.version_info[:2] != (3, 11):
        raise RuntimeError('the frozen reference requires Python 3.11')
    source = reference_source() if maintenance is None else nullcontext(maintenance)
    with source as source_root, tempfile.TemporaryDirectory(prefix='bth-m3-ref-') as directory:
        data = Path(directory) / 'private'
        data.mkdir(mode=0o700)
        with socket.socket() as listener, tempfile.TemporaryFile() as log:
            listener.bind(('127.0.0.1', 0))
            listener.listen(2048)
            port = listener.getsockname()[1]
            env = {'PATH': os.defpath, 'LANG': 'C.UTF-8', 'HOME': directory,
                   'PYTHONPATH': str(source_root), 'PYTHONDONTWRITEBYTECODE': '1',
                   'BT_CACHE_DIR': str(data), 'DB_PATH': str(data / 'translations.db'),
                   **_environment(settings, provider_port)}
            process = subprocess.Popen(
                [sys.executable, '-m', 'gunicorn', '--bind', f'fd://{listener.fileno()}', '--workers', '1',
                 '--threads', '8', '--timeout', '120', '--worker-tmp-dir', '/dev/shm',
                 '--chdir', str(source_root), 'server:app'],
                env=env, cwd=directory, stdout=log, stderr=log, pass_fds=(listener.fileno(),),
                start_new_session=True)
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
                yield port, data / 'translations.db'
            finally:
                _stop(process, 'reference')


@contextmanager
def candidate_engine(binary, settings, provider_port):
    from tools.parity.candidate_smoke import Instance, fixture_port, live_fixture_group
    with tempfile.TemporaryDirectory(prefix='bth-m3-cand-') as directory:
        root = Path(directory) / 'root'
        root.mkdir(mode=0o700)
        port = fixture_port()
        env = {'PATH': os.defpath, 'HOME': directory, 'LANG': 'C.UTF-8',
               'BT_RUNTIME_ENGINE': 'rust-candidate', 'BT_CANDIDATE_STORAGE': 'isolated-m2',
               'BT_CANDIDATE_TRANSLATION': 'isolated-m3', 'BT_CANDIDATE_PORT': str(port),
               'BT_CANDIDATE_DATA_ROOT': str(root), **_environment(settings, provider_port)}
        with tempfile.TemporaryFile() as stderr:
            process = subprocess.Popen([str(binary), 'serve'], cwd=root, env=env, stdout=subprocess.PIPE,
                                       stderr=stderr, start_new_session=True)
            try:
                Instance(process, port, root).wait_ready()
                yield port, root / 'translations.db'
            except AssertionError:
                stderr.seek(0)
                raise AssertionError('candidate failed: ' + stderr.read()[-2000:].decode(errors='replace'))
            finally:
                _stop(process, 'candidate')
                process.stdout.close()
                if live_fixture_group(process.pid):
                    os.killpg(process.pid, signal.SIGKILL)
                    raise AssertionError('candidate left owned process group alive')


def _numbers_delta(after, before):
    if isinstance(after, dict):
        return {key: _numbers_delta(value, before.get(key, 0 if not isinstance(value, dict) else {}))
                for key, value in after.items()}
    return after - before


def _metrics(port):
    body = exchange(port, TOKEN, 'GET', '/metrics')['body']
    for derived in ('average_latency_ms', 'cache_hit_rate_pct'):
        body.pop(derived)
    return body


def _rows(database):
    with sqlite3.connect(f'file:{database}?mode=ro', uri=True) as db:
        return [list(row) for row in db.execute(
            'SELECT cache_key, tenant_hash, book_hash, chapter_hash, context_hash, source_lang, target_lang,'
            ' translated_text, provider, model, prompt_hash, protocol_version FROM translations_v2'
            ' ORDER BY cache_key')]


def _substitute(value, generation):
    if value == '<generation>':
        return generation
    if isinstance(value, dict):
        return {k: _substitute(v, generation) for k, v in value.items()}
    if isinstance(value, list):
        return [_substitute(v, generation) for v in value]
    return value


def _normalize(response):
    response = copy.deepcopy(response)
    body = response.get('body')
    if isinstance(body, dict) and 'version' in body and 'backends' in body:
        body['version'] = '<version>'
    return response


def _generation(port):
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=10)
    try:
        connection.request('GET', '/provider-policy', headers={'X-BT-Token': TOKEN})
        return json.loads(connection.getresponse().read())['generation']
    finally:
        connection.close()


def run_scenario(scenario, engine):
    """Execute one scenario against an engine factory and return observations."""
    observations = []
    with _provider(scenario.get('rules', [])) as provider:
        with engine(scenario.get('settings', {}), provider.server_port) as (port, database):
            generation = _generation(port)
            baseline = _metrics(port)
            provider.script.drain()

            def call(step):
                payload = _substitute(step.get('json'), generation)
                return _normalize(exchange(port, TOKEN, step.get('method', 'POST'), step['path'], payload, timing=True))

            for step in scenario['steps']:
                op = step.get('op', 'call')
                if op == 'call':
                    observations.append({'response': call(step), 'provider': provider.script.drain()})
                elif op == 'parallel':
                    results = [None] * len(step['calls'])

                    def worker(index, item):
                        # Start only once the provider holds the earlier
                        # calls, so the gate is occupied regardless of load.
                        if item.get('after_provider'):
                            provider.script.wait_for(item['after_provider'])
                        results[index] = call(item)
                    threads = [threading.Thread(target=worker, args=(i, item)) for i, item in enumerate(step['calls'])]
                    for thread in threads:
                        thread.start()
                    for thread in threads:
                        thread.join(timeout=60)
                    observations.append({'responses': results, 'provider': provider.script.drain()})
                elif op == 'metrics':
                    observations.append({'metrics': _numbers_delta(_metrics(port), baseline)})
                elif op == 'rows':
                    observations.append({'rows': _rows(database)})
                elif op == 'sleep':
                    time.sleep(step['seconds'])
                elif op == 'delete_row':
                    # Simulate one evicted member of a cached group.
                    with sqlite3.connect(database, timeout=5) as db:
                        deleted = db.execute('DELETE FROM translations_v2 WHERE translated_text = ?',
                                             (step['translated'],)).rowcount
                    observations.append({'deleted': deleted})
                elif op == 'age_row':
                    # Age only a synthetic fixture row, inside the service's
                    # private temporary DB, without waiting for wall-clock TTL.
                    created = (datetime.now(timezone.utc) - timedelta(days=step['days'])).isoformat()
                    with sqlite3.connect(database, timeout=5) as db:
                        aged = db.execute('UPDATE translations_v2 SET created_at = ? WHERE translated_text = ?',
                                          (created, step['translated'])).rowcount
                    observations.append({'aged': aged})
                else:
                    raise ValueError(f'unknown scenario op {op}')
    return observations


def _scenarios():
    T = lambda text, **extra: {'path': '/translate', 'json': {'text': text, 'source_lang': 'English',
                                                             'target_lang': 'Spanish', **extra}}
    S = lambda text, **extra: {'path': '/translate/stream', 'json': {'text': text, 'source_lang': 'English',
                                                                    'target_lang': 'Spanish', **extra}}
    B = lambda paragraphs, **extra: {'path': '/translate/batch', 'json': {
        'paragraphs': paragraphs, 'source_lang': 'English', 'target_lang': 'Spanish', **extra}}
    fallback = {'LLM_FALLBACK_PROVIDER': 'local', 'LLM_FALLBACK_MODEL': 'synthetic-fallback'}
    primary = {'model': 'synthetic-primary'}
    unavailable = {'status': 503}
    return [
        {'name': 'single-cold-warm-scope', 'steps': [
            T('Hello there.', book_id=' Book 1 ', chapter_id='ch-1'),
            T('Hello there.', book_id='Book 1', chapter_id='ch-1'),
            T('Hello there.', book_id='Book 2', chapter_id='ch-1'),
            T('  '), T(' Same ', target_lang='English'),
            {'op': 'rows'}, {'op': 'metrics'}]},
        {'name': 'single-glossary-and-policy', 'steps': [
            {'path': '/glossary', 'json': {'book_id': 'gb', 'source': 'Dragon', 'target': 'Dragón'}},
            {'path': '/glossary', 'json': {'book_id': 'gb', 'source': 'castle', 'target': 'castillo'}},
            T('The DRAGON sleeps.', book_id='gb'),
            T('Nothing matches.', book_id='gb'),
            T('The DRAGON sleeps.', book_id='gb', provider_policy={
                'primary': 'local', 'fallback': None, 'generation': '<generation>'}),
            T('The DRAGON sleeps.', provider_policy={
                'primary': 'local', 'fallback': None, 'generation': '0' * 32}),
            {'method': 'GET', 'path': '/provider-policy'},
            {'op': 'rows'}]},
        {'name': 'single-retry-fallback-and-cache-models', 'settings': fallback, 'rules': [
            {'when': {'model': 'synthetic-primary', 'contains': 'fail'}, 'responses': [unavailable]},
            {'when': {'model': 'synthetic-primary', 'contains': 'flaky'}, 'responses': [{'status': 500}, {'reply': 'echo'}]},
        ], 'steps': [
            T('Please fail over.'), T('Please fail over.'), T('A flaky one.'),
            {'method': 'GET', 'path': '/health/deep'}, {'op': 'rows'}, {'op': 'metrics'}]},
        {'name': 'single-rate-limit-not-retried', 'settings': fallback, 'rules': [
            {'when': primary, 'responses': [{'status': 429, 'headers': {'Retry-After': ' 45 '}}]},
        ], 'steps': [T('Rate limited.'), S('Rate limited stream.'), {'op': 'metrics'}]},
        {'name': 'single-invalid-responses-fallback', 'settings': fallback, 'rules': [
            {'when': {'model': 'synthetic-primary', 'contains': 'length'}, 'responses': [{'finish': 'length'}]},
            {'when': {'model': 'synthetic-primary', 'contains': 'garbage'}, 'responses': [{'raw': 'not json'}]},
            {'when': {'model': 'synthetic-primary', 'contains': 'empty'}, 'responses': [{'content': '   '}]},
            {'when': {'model': 'synthetic-primary', 'contains': 'truncated'}, 'responses': [{'drop': '{"choi'}]},
            {'when': {'model': 'synthetic-fallback', 'contains': 'twice'}, 'responses': [{'raw': '[]'}]},
        ], 'steps': [T('Cut at length.'), T('Return garbage.'), T('Return empty.'),
                     T('Response truncated.'), T('garbage twice'), {'op': 'metrics'}]},
        {'name': 'single-reasoning-blocks', 'rules': [
            {'when': {'contains': 'plain'}, 'responses': [{'content': ' <think>plan</think>\n Hola. '}]},
            {'when': {'contains': '<think>'}, 'responses': [{'content': '<think>kept</think> Hola.'}]},
            {'when': {'contains': 'unclosed'}, 'responses': [{'content': '<think>never closed'}]},
        ], 'steps': [T('A plain sentence.'), T('Source has <think> tag.'), T('An unclosed block.')]},
        # The remote fallback must never be called here. Its key embeds a
        # newline so both engines reject the header before DNS or connect:
        # a consent regression fails locally instead of reaching the network.
        {'name': 'remote-fallback-requires-consent', 'settings': {
            'LLM_FALLBACK_PROVIDER': 'openai', 'LLM_FALLBACK_MODEL': 'synthetic-remote',
            'LLM_FALLBACK_API_KEY': 'synthetic\nnot-a-key'}, 'rules': [
            {'when': {'contains': 'down'}, 'responses': [unavailable]},
            {'when': {'contains': 'limited'}, 'responses': [{'status': 429}]},
        ], 'steps': [
            {'method': 'GET', 'path': '/provider-policy'},
            T('Primary is down.'), T('Consented but limited.', allow_cloud_fallback=True),
            T('Consented and fine.', allow_cloud_fallback=True),
            T('Consented and fine.'),
            T('Primary down, consented.', allow_cloud_fallback=True),
            B(['Primary down batch.'], allow_cloud_fallback=True),
            {'op': 'rows'}, {'op': 'metrics'}]},
        {'name': 'stream-success-cache-and-filters', 'rules': [
            {'when': {'contains': 'think'}, 'responses': [{'deltas': [' <th', 'ink>x</think>', '\n', ' Ho', 'la']}]},
            {'when': {'contains': 'spaces'}, 'responses': [{'deltas': ['  ', ' ', 'Hola', ' mundo']}]},
            {'when': {'contains': 'eof'}, 'responses': [{'deltas': ['Fin'], 'done': False}]},
        ], 'steps': [
            S('Stream me.', book_id='sb'), S('Stream me.', book_id='sb'), T('Stream me.', book_id='sb'),
            S('Please think first.'), S('Leading spaces.'), S('Clean eof.'),
            S('  '), S('Same', target_lang='English'), {'op': 'rows'}, {'op': 'metrics'}]},
        {'name': 'stream-failures-and-fallback', 'settings': fallback, 'rules': [
            {'when': {'model': 'synthetic-primary', 'contains': 'before'}, 'responses': [unavailable]},
            {'when': {'model': 'synthetic-primary', 'contains': 'partial'}, 'responses': [
                {'deltas': ['Parcial'], 'finish': 'length'}]},
            {'when': {'model': 'synthetic-primary', 'contains': 'blank'}, 'responses': [{'deltas': ['  ']}]},
            {'when': {'contains': 'unfinished'}, 'responses': [{'deltas': ['x'], 'done': False, 'finish': None}]},
            {'when': {'contains': 'malformed'}, 'responses': [{'raw_sse': 'data: {"choices":[{"delta":7}]}\n\n'}]},
        ], 'steps': [S('Fail before output.'), S('Fail after partial output.'), S('Only blank output.'),
                     S('An unfinished stream.'), S('A malformed event.'), {'op': 'rows'}, {'op': 'metrics'}]},
        {'name': 'stream-content-then-eof-retry', 'rules': [
            {'when': {'contains': 'Stream closes early.'}, 'responses': [
                {'raw_sse': 'data: {"choices":[{"delta":{"content":"Partial"}}]}\n\n'},
                {'deltas': ['Complete'], 'finish': 'stop'}]},
        ], 'steps': [S('Stream closes early.'), {'op': 'rows'},
                     S('Stream closes early.'), {'op': 'rows'}, {'op': 'metrics'}]},
        {'name': 'stream-content-with-stop', 'rules': [
            {'when': {'contains': 'Combined stop.'}, 'responses': [
                {'raw_sse': 'data: {"choices":[{"delta":{"content":"Hola"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'}]},
        ], 'steps': [S('Combined stop.'), S('Combined stop.'), {'op': 'rows'}]},
        {'name': 'batch-groups-cache-and-partial-hits', 'settings': {
            'BT_BATCH_SIZE': '2', 'BT_REQUEST_MAX_ATTEMPTS': '25'}, 'steps': [
            B(['One.', '', 'Two.', ' Three. ', 'One.']),
            B(['One.', '', 'Two.', ' Three. ', 'One.']),
            B(['One.', 'Changed.', 'Two.']),
            B(['A', 'B'], target_lang='English'),
            {'op': 'rows'}, {'op': 'metrics'}]},
        {'name': 'batch-envelope-retry-and-paragraph-recovery', 'settings': {
            'BT_BATCH_SIZE': '3', 'BT_MAX_CONCURRENT': '1'}, 'rules': [
            {'when': {'segment_count': 3, 'contains': 'retry-group'}, 'responses': [
                {'envelope': 'invalid'}, {'reply': 'echo'}]},
            {'when': {'segment_count': 3, 'contains': 'recover-group'}, 'responses': [{'envelope': 'reordered'}]},
            {'when': {'segment_count': 0, 'contains': 'recover-group bad'}, 'responses': [unavailable]},
        ], 'steps': [
            B(['retry-group a', 'retry-group b', 'retry-group c']),
            B(['recover-group a', 'recover-group bad', 'recover-group c']),
            B(['recover-group a', 'recover-group bad', 'recover-group c']),
            {'op': 'rows'}, {'op': 'metrics'}]},
        {'name': 'batch-context-window-and-glossary', 'settings': {
            'BT_BATCH_SIZE': '2', 'BT_CONTEXT_WINDOW': '1', 'BT_MAX_CONCURRENT': '1',
            'BT_REQUEST_MAX_ATTEMPTS': '25'}, 'steps': [
            {'path': '/glossary', 'json': {'book_id': 'cb', 'source': 'Elf', 'target': 'Elfo'}},
            B(['Before.', 'The elf', 'walks.', 'After.', 'Alone.'], book_id='cb'),
            B(['Before.', 'The elf', 'walks.', 'After.', 'Alone.'], book_id='cb'),
            {'op': 'rows'}]},
        {'name': 'batch-token-budget-and-provider-failure', 'settings': {
            'BT_BATCH_SIZE': '5', 'BT_BATCH_SOURCE_TOKEN_BUDGET': '6', 'BT_MAX_CONCURRENT': '2'}, 'rules': [
            {'when': {'contains': 'broken'}, 'responses': [{'status': 429, 'headers': {'Retry-After': '7'}}]},
        ], 'steps': [
            B(['short one', 'short two', 'a much longer paragraph here', 'tiny', '漢字漢字漢字漢字漢字']),
            B(['fine a', 'fine b', 'broken c']),
            {'op': 'rows'}, {'op': 'metrics'}]},
        {'name': 'budget-attempts-and-output-caps', 'settings': {
            'BT_MAX_BATCH_PARAGRAPHS': '4', 'BT_BATCH_SIZE': '1', 'BT_REQUEST_MAX_ATTEMPTS': '4',
            'BT_MAX_CONCURRENT': '1', 'BT_OUTPUT_TOKEN_FACTOR': '1.5', 'BT_OUTPUT_TOKEN_FLOOR': '3',
            'BT_MAX_TOKENS': '40', **fallback}, 'rules': [
            {'when': {'contains': 'down'}, 'responses': [unavailable]},
        ], 'steps': [
            B(['down 1', 'down 2', 'down 3', 'down 4']),
            T('x' * 400), T('short'), {'op': 'metrics'}]},
        {'name': 'upstream-response-byte-cap', 'settings': {'BT_MAX_UPSTREAM_RESPONSE_BYTES': '90'}, 'rules': [
            {'when': {'contains': 'long'}, 'responses': [{'content': 'L' * 200}]},
            {'when': {'contains': 'stream'}, 'responses': [{'deltas': ['a' * 60, 'b' * 60]}]},
            # Every SSE line fits the cap; only the cumulative body exceeds it.
            {'when': {'contains': 'Many'}, 'responses': [{'deltas': ['c' * 10] * 10}]},
        ], 'steps': [T('Make it long.'), S('A long stream.'), S('Many small deltas.'), T('ok'),
                     {'op': 'metrics'}]},
        {'name': 'queue-and-deadline-admission', 'settings': {
            'BT_MAX_UPSTREAM_INFLIGHT': '1', 'BT_UPSTREAM_QUEUE_TIMEOUT': '0.3',
            'BT_REQUEST_DEADLINE_SECONDS': '1.2'}, 'rules': [
            {'when': {'contains': 'slow'}, 'responses': [{'delay': 0.8}]},
            {'when': {'contains': 'stuck'}, 'responses': [{'delay': 2.0}]},
        ], 'steps': [
            {'op': 'parallel', 'calls': [T('slow first'), {**T('queued second'), 'after_provider': 1}]},
            T('stuck forever'), S('stuck stream'), {'op': 'sleep', 'seconds': 1.0}, {'op': 'metrics'}]},
        {'name': 'deep-health-degraded-and-cached', 'settings': fallback, 'rules': [
            {'when': {'model': 'synthetic-fallback'}, 'responses': [unavailable]},
        ], 'steps': [
            {'method': 'GET', 'path': '/health/deep'}, {'method': 'GET', 'path': '/health/deep'},
            {'method': 'GET', 'path': '/stats'}, {'op': 'metrics'}]},
        {'name': 'cache-identity-edges', 'settings': {
            'BT_BATCH_SIZE': '2', 'BT_MAX_CONCURRENT': '1', 'BT_REQUEST_MAX_ATTEMPTS': '25'}, 'rules': [
            {'when': {'contains': 'Okay'}, 'responses': [{'envelope': 'indexed'}]},
        ], 'steps': [
            T('Hello there.', book_id='ce'),
            B(['  Hello there.  '], book_id='ce'),
            T('Hello there.', book_id='ce', tenant='attacker'),
            T('Hello there.', provider_policy={'primary': 'local', 'fallback': None, 'generation': 'abc'}),
            T('Solo.', book_id='ce'),
            B(['Solo.', 'Pair.'], book_id='ce'),
            {'method': 'GET', 'path': '/stats'},
            B(['Solo.', 'Pair.'], book_id='ce'),
            {'method': 'GET', 'path': '/stats'},
            T('A fresh write.', book_id='ce'),
            {'method': 'GET', 'path': '/stats'},
            B(['Okay.', 'Okay.'], book_id='ce'),
            B(['Okay.', 'Okay.'], book_id='ce'),
            B(['Part one.', 'Part two.'], book_id='ce'),
            {'op': 'delete_row', 'translated': 'ES:Part two.'},
            B(['Part one.', 'Part two.'], book_id='ce'),
            # The stats snapshot is reused for 5 s (an external delete is not
            # seen) until the next cache write invalidates it.
            {'method': 'GET', 'path': '/stats'},
            {'op': 'delete_row', 'translated': 'ES:A fresh write.'},
            {'op': 'delete_row', 'translated': 'ES:Hello there.'},
            {'method': 'GET', 'path': '/stats'},
            T('Another write.', book_id='ce'),
            {'method': 'GET', 'path': '/stats'},
            {'op': 'rows'}, {'op': 'metrics'}]},
        {'name': 'cache-cleanup-invalidates-stats', 'steps': [
            T('Old paragraph.'), T('Fresh paragraph.'),
            {'op': 'age_row', 'translated': 'ES:Old paragraph.', 'days': 2},
            {'method': 'GET', 'path': '/stats'},
            {'path': '/cache/cleanup', 'json': {'days': 1}},
            {'method': 'GET', 'path': '/stats'}, {'op': 'rows'}]},
        {'name': 'batch-mixed-recovery-markers-and-fallback', 'settings': {
            'BT_BATCH_SIZE': '2', 'BT_MAX_CONCURRENT': '1', 'BT_REQUEST_MAX_ATTEMPTS': '25', **fallback},
            'rules': [
            {'when': {'segment_count': 2, 'contains': 'broken-env'}, 'responses': [{'envelope': 'invalid'}]},
            {'when': {'model': 'synthetic-primary', 'contains': 'fails over'}, 'responses': [unavailable]},
        ], 'steps': [
            B(['healthy a', 'healthy b', 'broken-env a', 'broken-env b']),
            B(['@@SEG 99@@ start', 'middle @@END@@ "id": 1']),
            B(['Group fails over a', 'Group fails over b']),
            B(['Group fails over a', 'Group fails over b']),
            {'op': 'rows'}, {'op': 'metrics'}]},
        {'name': 'glossary-singleton-batch-and-stream-normalization', 'settings': {
            'BT_BATCH_SIZE': '1', 'BT_REQUEST_MAX_ATTEMPTS': '50'},
            'rules': [
            {'when': {'contains': 'Trailing'}, 'responses': [{'deltas': ['Hola', ' mundo ', ' \n']}]},
        ], 'steps': [
            B(['Hello Warp'], book_id='gs'),
            {'path': '/glossary', 'json': {'book_id': 'gs', 'source': 'Warp', 'target': 'Urdimbre'}},
            B(['Hello Warp'], book_id='gs'),
            S('Trailing spaces.'), T('Trailing spaces.'),
            {'op': 'rows'}]},
        {'name': 'deep-health-obeys-upstream-gate', 'settings': {
            'BT_MAX_UPSTREAM_INFLIGHT': '1', 'BT_UPSTREAM_QUEUE_TIMEOUT': '0.3'}, 'rules': [
            # 1.5 s keeps the latency far from the 1000/2500 ms bucket edges.
            {'when': {'contains': 'slow'}, 'responses': [{'delay': 1.5}]},
        ], 'steps': [
            {'op': 'parallel', 'calls': [T('slow first'), {'method': 'GET', 'path': '/health/deep', 'after_provider': 1}]},
            {'op': 'metrics'}]},
    ]


LATENCY_BUCKETS = ('up_to_250', 'up_to_500', 'up_to_1000', 'up_to_2500', 'up_to_5000', 'over_5000')


def _latency_tolerant(expected, actual):
    """Accept wall-clock latency buckets that only moved slower.

    Scheduler load can only add latency, so a loaded runner may push a request
    into a slower bucket. The total must match and, at every edge, no more
    requests may finish within it than were recorded; anything that ran
    faster than the frozen observation still fails. The tolerance is bounded:
    no request may move past 5 s (``over_5000``) unless it was recorded there,
    so a candidate that stalls translations still fails. Returns ``actual``
    with the recorded histogram when the shift is tolerated.
    """
    try:
        recorded = expected['metrics']['translation_latency_ms_buckets']
        observed = actual['metrics']['translation_latency_ms_buckets']
    except (KeyError, TypeError):
        return actual
    if recorded == observed or set(recorded) != set(LATENCY_BUCKETS) or set(observed) != set(LATENCY_BUCKETS):
        return actual
    recorded_within = observed_within = 0
    for bucket in LATENCY_BUCKETS:
        recorded_within += recorded[bucket]
        observed_within += observed[bucket]
        if observed_within > recorded_within:
            return actual
    if observed_within != recorded_within or observed['over_5000'] != recorded['over_5000']:
        return actual
    return {**actual, 'metrics': {**actual['metrics'], 'translation_latency_ms_buckets': recorded}}


def _compare(name, expected, actual):
    tolerated = [_latency_tolerant(e, a) for e, a in zip(expected, actual)] + actual[len(expected):]
    if expected != tolerated:
        for index, (e, a) in enumerate(zip(expected, tolerated)):
            if e != a:
                # Report the observation as measured, not with the histogram
                # substituted, so a latency shift is visible next to the real
                # difference.
                raise AssertionError(f'{name} step {index}:\nexpected {json.dumps(e, ensure_ascii=False)[:3000]}'
                                     f'\nactual   {json.dumps(actual[index], ensure_ascii=False)[:3000]}')
        raise AssertionError(f'{name}: observation count differs')


def model_bound_observations(scenario, keys):
    """Project only the cache identity change. Keep the v2.5.3 corpus immutable."""
    expected = copy.deepcopy(scenario['observations'])
    for step in expected:
        for row in step.get('rows', []):
            key, model = keys[row[0]]
            row[0] = key
            row[8] += '#' + hashlib.sha256(model.encode()).hexdigest()[:20]
            row[9] = model
        if 'rows' in step:
            step['rows'].sort()  # SELECT ... ORDER BY cache_key
    return expected


def record_model_keys(scenarios, maintenance):
    """Derive candidate keys from the corrected Python runtime, never from Rust."""
    keys = {}

    def engine(settings, port):
        return reference_engine(settings, port, maintenance=maintenance)

    for scenario in scenarios:
        if not any(step.get('rows') for step in scenario['observations']):
            continue
        observed = run_scenario(scenario, engine)
        for before, after in zip(scenario['observations'], observed, strict=True):
            for old in before.get('rows', []):
                new, = [row for row in after['rows']
                        if row[1:8] == old[1:8] and row[10:] == old[10:]]
                keys[old[0]] = [new[0], new[9]]
        _compare(scenario['name'], model_bound_observations(scenario, keys), observed)
    return keys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--record', action='store_true', help='observe the frozen reference and print the fixture')
    mode.add_argument('--check', action='store_true', help='re-observe the reference and compare to the fixture')
    mode.add_argument('--record-model-keys', type=Path, metavar='PYTHON_CHECKOUT',
                      help='run a trusted corrected maintenance checkout and print the model-key delta')
    mode.add_argument('--candidate', type=Path, help='replay the fixture against a candidate binary')
    parser.add_argument('--only', help='run one named scenario')
    parser.add_argument('--fixture', type=Path, default=FIXTURE, help='observation file to replay')
    args = parser.parse_args()
    if args.record:
        scenarios = [s for s in _scenarios() if not args.only or s['name'] == args.only]
        for scenario in scenarios:
            scenario['observations'] = run_scenario(scenario, reference_engine)
        print(json.dumps({'scope': 'shared loopback scripted-provider scenarios; elapsed/latency, request IDs, '
                                   'policy generation, DB size and health version normalized',
                          'scenarios': scenarios}, ensure_ascii=False, indent=1, sort_keys=True))
        return
    fixture = json.loads(args.fixture.read_text())
    if args.record_model_keys:
        keys = record_model_keys(fixture['scenarios'], args.record_model_keys.resolve(strict=True))
        print(json.dumps(keys, indent=2, sort_keys=True))
        return
    binary = args.candidate.resolve(strict=True) if args.candidate else None
    keys = json.loads(MODEL_KEYS.read_text()) if binary else None
    for scenario in fixture['scenarios']:
        if args.only and scenario['name'] != args.only:
            continue
        if binary is None:
            engine = reference_engine
        else:
            def engine(settings, provider_port):
                return candidate_engine(binary, settings, provider_port)
        actual = run_scenario(scenario, engine)
        expected = (private_observations(model_bound_observations(scenario, keys))
                    if binary else scenario['observations'])
        _compare(scenario['name'], expected, actual)
        print(f"{scenario['name']}: match")
    print('candidate M3 scenarios match the model-bound observations' if binary
          else 'reference M3 scenarios match the frozen observations')


if __name__ == '__main__':
    main()
