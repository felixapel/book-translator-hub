"""Repeatable local HTTP observations of the unmodified v2.5 reference.

No external target, credentials, provider, Docker, or existing data paths.
The fixture server accepts only synthetic requests from the launched engine.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
import argparse
import copy
import http.client
import io
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import secrets
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import xml.etree.ElementTree as ET
import zipfile

from tools.parity.source import reference_source

ROOT = Path(__file__).resolve().parents[2]
HEADERS = (
    "Content-Type", "Content-Disposition", "Cache-Control", "X-Accel-Buffering", "Retry-After", "Allow",
    "Access-Control-Allow-Origin", "Access-Control-Allow-Headers",
    "Access-Control-Allow-Methods", "Access-Control-Expose-Headers",
    "Access-Control-Allow-Credentials", "Vary",
)


def normalize_json(value, request_id, *, timing=False):
    if not isinstance(value, dict):
        return value
    value = dict(value)
    if 'request_id' in value:
        if value['request_id'] != request_id:
            raise AssertionError("body request ID differs from header")
        value['request_id'] = '<request-id>'
    if timing:
        for field in ('elapsed_ms', 'total_elapsed_ms'):
            if field not in value:
                continue
            elapsed = value[field]
            if isinstance(elapsed, bool) or not isinstance(elapsed, (int, float)) or not math.isfinite(elapsed) or elapsed < 0:
                raise AssertionError(f"invalid {field}")
            value[field] = '<nonnegative elapsed_ms>'
    return value


class ProviderTrace(list):
    """Thread-safe fixture activity measurements, independent of the engine."""

    def __init__(self, delay_seconds, stream_complete, response_mode, hold=False):
        super().__init__()
        self.delay_seconds = delay_seconds
        self.stream_complete = stream_complete
        self.response_mode = response_mode
        self.peak_inflight = 0
        self.active = 0
        self._lock = threading.Lock()
        self._activity = threading.Condition(self._lock)
        self.first_started = threading.Event()
        self.release = threading.Event()
        if not hold:
            self.release.set()

    def wait_active(self, count, timeout):
        with self._activity:
            return self._activity.wait_for(lambda: self.active == count, timeout=timeout)

    @contextmanager
    def record(self, request):
        with self._activity:
            self.append(request)
            self.active += 1
            self.peak_inflight = max(self.peak_inflight, self.active)
            self.first_started.set()
            self._activity.notify_all()
        try:
            if not self.release.wait(9):
                raise RuntimeError('disposable provider hold expired')
            if self.delay_seconds:
                time.sleep(self.delay_seconds)
            yield
        finally:
            with self._activity:
                self.active -= 1
                self._activity.notify_all()


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_POST(self):
        if self.path != '/v1/chat/completions':
            self.send_error(404)
            return
        length = int(self.headers['Content-Length'])
        if not 0 < length <= 100_000:
            self.send_error(400)
            return
        payload = json.loads(self.rfile.read(length))
        # Only retain request shape and count, not any input text or headers.
        stream = payload.get('stream', False)
        content = payload['messages'][-1]['content']
        try:
            envelope = json.loads(content)
        except (ValueError, TypeError):
            envelope = None
        segments = envelope.get('segments') if isinstance(envelope, dict) else None
        with self.server.calls.record({'model': payload['model'], 'stream': stream,
                                       'segment_count': len(segments) if segments else 1}):
            mode = self.server.calls.response_mode
            status = 200
            retry_after = None
            if mode in ('rate-limit', 'unavailable'):
                status = 429 if mode == 'rate-limit' else 503
                retry_after = '3' if mode == 'rate-limit' else None
                body = json.dumps({'error': 'synthetic provider response'}).encode()
                content_type = 'application/json'
            elif stream:
                chunks = [
                    {'choices': [{'delta': {'content': 'Texto'}, 'finish_reason': None}]},
                    {'choices': [{'delta': {'content': ' sintético.'}, 'finish_reason': None}]},
                    {'choices': [{'delta': {}, 'finish_reason': 'stop' if self.server.calls.stream_complete else 'length'}]},
                ]
                if mode == 'early-incomplete':
                    chunks = [{'choices': [{'delta': {}, 'finish_reason': 'length'}]}]
                elif mode == 'blank':
                    chunks = [
                        {'choices': [{'delta': {'content': '   '}, 'finish_reason': None}]},
                        {'choices': [{'delta': {}, 'finish_reason': 'stop'}]},
                    ]
                body = (''.join('data: ' + json.dumps(chunk) + '\n\n' for chunk in chunks)
                        + 'data: [DONE]\n\n').encode()
                if mode == 'invalid-json':
                    body = b'data: {\n\n'
                content_type = 'text/event-stream'
            else:
                translation = 'Texto sintético.'
                if segments:
                    translation = json.dumps({
                        'protocol': 'cwa-translate-segments/v1',
                        'translations': [
                            {'id': segment['id'], 'text': f'Texto sintético {i + 1}.'}
                            for i, segment in enumerate(segments)
                        ],
                    })
                body = json.dumps({'choices': [{'message': {'content': translation},
                                               'finish_reason': 'stop'}]}).encode()
                content_type = 'application/json'
        # Count fixture work until the response is prepared; once bytes
        # arrive at the engine it may admit the next request before this
        # handler thread is scheduled again.
        self.send_response(status)
        if retry_after is not None:
            self.send_header('Retry-After', retry_after)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def private_observations(observations):
    """Project only the new mandatory no-store policy on M3/M4 protected calls."""
    result = copy.deepcopy(observations)
    for step in result:
        for response in ([step["response"]] if "response" in step else step.get("responses", [])):
            response["headers"]["Cache-Control"] = "no-store"
    return result


def exchange(port, token, method, path, payload=None, *, origin=False, timing=False,
             raw_body=None, content_type=None, timeout=10):
    headers = {'X-BT-Token': token} if token else {}
    if origin:
        headers['Origin'] = 'https://reader.example.test' if origin is True else origin
    if raw_body is not None and payload is not None:
        raise ValueError('choose either JSON or raw fixture body')
    if payload is not None:
        headers['Content-Type'] = content_type or 'application/json'
    elif content_type is not None:
        headers['Content-Type'] = content_type
    body_to_send = raw_body if raw_body is not None else None if payload is None else json.dumps(payload)
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=timeout)
    try:
        connection.request(method, path, body=body_to_send,
                           headers=headers)
        response = connection.getresponse()
        body = response.read(2_097_153)
        if len(body) > 2_097_152:
            raise AssertionError('oversized fixture response')
        request_id = response.getheader('X-Request-ID')
        if str(uuid.UUID(request_id)) != request_id:
            raise AssertionError('invalid request ID')
        selected = {name: response.getheader(name) for name in HEADERS if response.getheader(name) is not None}
        # Allow is an unordered list of methods; every method remains compared.
        if 'Allow' in selected:
            selected['Allow'] = sorted(part.strip() for part in selected['Allow'].split(','))
        mime = response.getheader('Content-Type', '').split(';')[0]
        if mime == 'application/json':
            decoded = normalize_json(json.loads(body), request_id, timing=timing)
            if path == '/provider-policy' and response.status == 200:
                generation = decoded['generation']
                if uuid.UUID(generation).hex != generation:
                    raise AssertionError('invalid provider policy generation')
                decoded['generation'] = '<generation>'
            if path == '/stats' and response.status == 200:
                # Size is a physical SQLite file measurement, not a logical row count.
                size = decoded['db_size_mb']
                if isinstance(size, bool) or not isinstance(size, (int, float)) or not math.isfinite(size) or size < 0:
                    raise AssertionError('invalid database size metric')
                decoded['db_size_mb'] = '<nonnegative db_size_mb>'
            if path == '/health/deep' and response.status == 200:
                for backend in decoded['backends'].values():
                    latency = backend['latency_ms']
                    if backend['status'] == 'ok':
                        if isinstance(latency, bool) or not isinstance(latency, int) or latency < 0:
                            raise AssertionError('invalid provider health latency')
                        backend['latency_ms'] = '<nonnegative latency_ms>'
        elif mime == 'text/event-stream':
            # Parse the documented LF/LF frames, not arbitrary chunks. Preserve
            # frame order, optional event line and parsed JSON payload.
            if not body.endswith(b'\n\n'):
                raise AssertionError('incomplete SSE frame')
            decoded = []
            for frame in body[:-2].decode('utf-8').split('\n\n'):
                lines = frame.split('\n')
                event = None
                if len(lines) == 2 and lines[0].startswith('event: '):
                    event, lines = lines[0][7:], lines[1:]
                if len(lines) != 1 or not lines[0].startswith('data: '):
                    raise AssertionError('unexpected SSE framing')
                decoded.append({'event': event, 'data': normalize_json(
                    json.loads(lines[0][6:]), request_id, timing=timing)})
        elif mime == 'application/epub+zip':
            with zipfile.ZipFile(io.BytesIO(body)) as archive:
                package = ET.fromstring(archive.read('OEBPS/content.opf'))
                identifier = package.find('{http://www.idpf.org/2007/opf}metadata/{http://purl.org/dc/elements/1.1/}identifier').text
                if not identifier.startswith('urn:uuid:') or uuid.UUID(identifier[9:]).hex != identifier[9:]:
                    raise AssertionError('invalid EPUB identifier')
                decoded = []
                for info in archive.infolist():
                    member = archive.read(info).decode('utf-8')
                    entry = {'name': info.filename, 'compression': info.compress_type}
                    if info.filename == 'mimetype':
                        entry['content_utf8'] = member
                    else:
                        # Keep XML structure, attribute values, non-layout text
                        # and order, without pinning formatting or ZIP timestamps.
                        root = ET.fromstring(member)
                        def normalize_xml(element):
                            def normalized(value):
                                return value.replace(identifier[9:], '00000000000040008000000000000000')
                            return {
                                'tag': element.tag,
                                'attributes': {key: normalized(value) for key, value in element.attrib.items()},
                                'text': normalized(element.text) if element.text and element.text.strip() else None,
                                'tail': normalized(element.tail) if element.tail and element.tail.strip() else None,
                                'children': [normalize_xml(child) for child in element],
                            }
                        entry['xml'] = normalize_xml(root)
                    decoded.append(entry)
        else:
            decoded = body.decode('utf-8')
        return {'status': response.status, 'headers': selected, 'body': decoded}
    finally:
        connection.close()


@contextmanager
def launch(*, provider_delay=0.0, stream_complete=True, settings=None, response_mode='normal', auth_mode='token', worker_timeout=120, provider_hold=False):
    """One Gunicorn worker/eight threads as in the v2 runtime; no host env."""
    if not 0 <= provider_delay <= 0.5:
        raise ValueError('fixture delay must be between 0 and 0.5 seconds')
    if worker_timeout not in (2, 120):
        raise ValueError('unsupported disposable fixture worker timeout')
    if auth_mode not in {'token', 'reader_session'}:
        raise ValueError('unsupported fixture auth mode')
    if response_mode not in {'normal', 'rate-limit', 'unavailable', 'early-incomplete', 'blank', 'invalid-json'}:
        raise ValueError('unsupported synthetic provider mode')
    settings = {} if settings is None else dict(settings)
    allowed = {'BT_RATE_LIMIT_PER_MINUTE', 'BT_AUTH_RATE_LIMIT_PER_MINUTE',
               'BT_AUTH_MAX_INFLIGHT_PER_CLIENT', 'BT_MAX_UPSTREAM_INFLIGHT',
               'BT_UPSTREAM_QUEUE_TIMEOUT', 'BT_MAX_UPSTREAM_RESPONSE_BYTES'}
    if not settings.keys() <= allowed:
        raise ValueError('only selected documented numeric fixture settings are allowed')
    if any(not isinstance(value, str) or not math.isfinite(float(value)) or not 0 < float(value) <= 1048576
           for value in settings.values()):
        raise ValueError('fixture settings must be bounded positive numbers')
    if sys.version_info[:2] != (3, 11):
        raise RuntimeError('the frozen reference requires Python 3.11')
    with reference_source() as source_root, tempfile.TemporaryDirectory(prefix='bth-parity-') as directory:
        data = Path(directory) / 'private'
        data.mkdir(mode=0o700)
        with ThreadingHTTPServer(('127.0.0.1', 0), Provider) as provider:
            provider.calls = ProviderTrace(provider_delay, stream_complete, response_mode, hold=provider_hold)
            thread = threading.Thread(target=provider.serve_forever, daemon=True)
            thread.start()
            try:
                with socket.socket() as listener, tempfile.TemporaryFile() as log:
                    listener.bind(('127.0.0.1', 0))
                    listener.listen(2048)
                    port = listener.getsockname()[1]
                    token = secrets.token_urlsafe(32)
                    env = {
                        'PATH': os.defpath, 'LANG': 'C.UTF-8', 'HOME': directory,
                        'PYTHONPATH': str(source_root), 'PYTHONDONTWRITEBYTECODE': '1',
                        'BT_AUTH_MODE': 'token', 'BT_API_TOKEN': token,
                        'BT_CACHE_DIR': str(data), 'DB_PATH': str(data / 'translations.db'),
                        'LLM_PROVIDER': 'local', 'LLM_MODEL': 'synthetic-fixture',
                        'BT_LOCAL_URL': f'http://127.0.0.1:{provider.server_port}/v1/chat/completions',
                        'BT_ALLOWED_ORIGINS': 'https://reader.example.test',
                    }
                    if auth_mode == 'reader_session':
                        # A local synthetic account endpoint is configured only
                        # to exercise normal rejected session requests. No real
                        # proof or credentials are supplied to it.
                        env.update({
                            'BT_AUTH_MODE': 'reader_session', 'BT_READER_TYPE': 'kavita',
                            'BT_READER_VERSION': '0.9.1.4',
                            'BT_READER_AUTH_URL': f'http://127.0.0.1:{provider.server_port}/api/Account',
                            'BT_READER_CONNECTOR_ID': '01234567-89ab-4cde-8123-0123456789ab',
                            'BT_PUBLIC_ORIGIN': 'https://reader.example.test',
                            'BT_SESSION_KEY_PATH': str(data / 'reader_session_key'),
                        })
                    env.update(settings)
                    proc = subprocess.Popen(
                        [sys.executable, '-m', 'gunicorn', '--bind', f'fd://{listener.fileno()}',
                         '--workers', '1', '--threads', '8', '--timeout', str(worker_timeout),
                         '--worker-tmp-dir', '/dev/shm', '--chdir', str(source_root), 'server:app'],
                        env=env, cwd=directory, stdout=log, stderr=log,
                        pass_fds=(listener.fileno(),), start_new_session=True,
                    )
                    listener.close()
                    completed = False
                    try:
                        deadline = time.monotonic() + 15
                        while True:
                            if proc.poll() is not None or time.monotonic() > deadline:
                                raise RuntimeError('reference engine did not become ready')
                            try:
                                if exchange(port, None, 'GET', '/ping')['status'] == 200:
                                    break
                            except (OSError, http.client.HTTPException):
                                pass
                            time.sleep(0.05)
                        yield port, token, provider.calls, data, proc.pid
                        completed = True
                    finally:
                        proc.terminate()
                        try:
                            proc.wait(timeout=15)
                        except subprocess.TimeoutExpired:
                            # Kill only the spawned engine process group, including
                            # its worker, if graceful termination has failed.
                            os.killpg(proc.pid, signal.SIGKILL)
                            proc.wait()
                            raise RuntimeError('reference engine did not shut down cleanly')
                        if completed and proc.returncode != 0:
                            raise RuntimeError(f'reference engine exited with {proc.returncode}')
            finally:
                provider.calls.release.set()
                provider.shutdown()
                thread.join(timeout=5)


def observe():
    with launch() as (port, token, calls, data, _pid):
        def call(method, path, payload=None, **kwargs):
            return exchange(port, token, method, path, payload, **kwargs)

        same = {'text': '  Café 🌱  ', 'source_lang': 'English', 'target_lang': 'English'}
        fresh = {'text': 'Synthetic seed sentence.', 'source_lang': 'English',
                 'target_lang': 'Spanish', 'book_id': 'fixture-book', 'chapter_id': 'fixture-chapter'}
        observations = {
            'ping': exchange(port, None, 'GET', '/ping'),
            'health': call('GET', '/health'),
            'ready': call('GET', '/ready'),
            'deep_health': call('GET', '/health/deep'),
            'initial_metrics': call('GET', '/metrics'),
            'unauthenticated': exchange(port, None, 'GET', '/stats'),
            'preflight': call('OPTIONS', '/translate', origin=True),
            'same_language': call('POST', '/translate', same),
            'same_language_stream': call('POST', '/translate/stream', same),
            'empty': call('POST', '/translate', {'text': '  '}),
            'missing_text': call('POST', '/translate', {}),
            'policy': call('GET', '/provider-policy'),
            'unknown_route': call('GET', '/fixture-not-a-route'),
            'wrong_method': call('GET', '/translate'),
            'session_in_token_mode': call('POST', '/session'),
            'session_delete_in_token_mode': call('DELETE', '/session'),
            'epub': call('POST', '/export/epub', {
                'title': 'Synthetic café & chapter',
                'paragraphs': ['Primero & <segundo>.', 'Después 🌱.'],
                'target_lang': 'Spanish',
            }),
            'cold_local': call('POST', '/translate', fresh, timing=True),
            'warm_local': call('POST', '/translate', fresh),
            'warm_stream': call('POST', '/translate/stream', fresh),
            'cold_stream': call('POST', '/translate/stream',
                                {**fresh, 'text': 'Another synthetic seed.'}, timing=True),
            'same_language_batch': call('POST', '/translate/batch',
                                        {'paragraphs': ['First', 'Second'], 'source_lang': 'English',
                                         'target_lang': 'English'}),
            'cold_batch': call('POST', '/translate/batch', {
                'paragraphs': ['Synthetic alpha.', 'Synthetic beta.'],
                'source_lang': 'English', 'target_lang': 'Spanish',
            }, timing=True),
            'warm_batch': call('POST', '/translate/batch', {
                'paragraphs': ['Synthetic alpha.', 'Synthetic beta.'],
                'source_lang': 'English', 'target_lang': 'Spanish',
            }, timing=True),
            'glossary_put': call('POST', '/glossary', {
                'book_id': 'fixture-book', 'source': '  Straße ', 'target': 'calle',
            }),
            'glossary_list': call('GET', '/glossary?book_id=fixture-book'),
            'feedback_put': call('POST', '/feedback', {
                'book_id': 'fixture-book', 'para_key': 'fixture-paragraph', 'rating': 'up',
            }),
            'feedback_summary': call('GET', '/feedback/summary?book_id=fixture-book'),
            'glossary_delete': call('DELETE', '/glossary', {
                'book_id': 'fixture-book', 'source': 'STRASSE',
            }),
            'glossary_after_delete': call('GET', '/glossary?book_id=fixture-book'),
            'cleanup': call('POST', '/cache/cleanup', {'days': 3650}),
            'stats': call('GET', '/stats'),
        }
        for name in ('cold_local', 'cold_stream', 'warm_local', 'warm_stream'):
            if observations[name]['status'] != 200:
                raise AssertionError(f'{name} did not succeed')
        if observations['cold_local']['body']['translated'] != 'Texto sintético.':
            raise AssertionError('unexpected cold translation')
        if observations['warm_local']['body']['cached'] is not True:
            raise AssertionError('warm read was not cached')
        if observations['cold_stream']['body'][-1]['event'] != 'done':
            raise AssertionError('stream not completed')
        if len(calls) != 4:
            raise AssertionError('unexpected provider call count')
        observations['provider_calls'] = list(calls)
        with closing(sqlite3.connect(data / 'translations.db')) as conn:
            observations['storage'] = {
                'integrity': conn.execute('PRAGMA integrity_check').fetchone()[0],
                'schema_version': conn.execute('PRAGMA user_version').fetchone()[0],
                'translation_rows': conn.execute('SELECT count(*) FROM translations_v2').fetchone()[0],
                'glossary_rows': conn.execute('SELECT count(*) FROM glossary_v1').fetchone()[0],
                'feedback_rows': conn.execute('SELECT count(*) FROM feedback_v1').fetchone()[0],
            }
        return observations


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', type=Path, help='compare to a checked-in observation file')
    args = parser.parse_args()
    value = observe()
    if args.check:
        if json.loads(args.check.read_text()) != value:
            raise SystemExit('reference observations differ')
        print('reference observations match')
    else:
        print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))


if __name__ == '__main__':
    main()
