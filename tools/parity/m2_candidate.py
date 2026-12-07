"""Opt-in, disposable non-root M2 service contract; no provider or live data."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import http.client
import io
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import tempfile
import uuid
import xml.etree.ElementTree as ET
import zipfile

from candidate_smoke import Instance, exchange, fixture_port, live_fixture_group

FIXTURES = Path(__file__).resolve().parents[2] / 'tests/parity/fixtures'


@contextmanager
def launch(binary, root, token, *, api_rate=None):
    port = fixture_port()
    env = {'PATH': os.defpath, 'HOME': str(root), 'LANG': 'C.UTF-8',
           'BT_RUNTIME_ENGINE': 'rust-candidate', 'BT_CANDIDATE_STORAGE': 'isolated-m2',
           'BT_CANDIDATE_PORT': str(port), 'BT_CANDIDATE_DATA_ROOT': str(root),
           'BT_API_TOKEN': token}
    if api_rate is not None:
        env['BT_RATE_LIMIT_PER_MINUTE'] = str(api_rate)
    with tempfile.TemporaryFile() as stderr:
        process = subprocess.Popen([str(binary), 'serve'], cwd=root, env=env,
                                   stdout=subprocess.PIPE, stderr=stderr, start_new_session=True)
        completed = False
        try:
            instance = Instance(process, port, root)
            instance.wait_ready()
            yield instance
            completed = True
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=35)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
                    raise AssertionError('M2 candidate exceeded shutdown deadline')
            process.stdout.close()
            if live_fixture_group(process.pid):
                os.killpg(process.pid, signal.SIGKILL)
                raise AssertionError('M2 candidate left owned process group alive')
            if completed and process.returncode != 0:
                raise AssertionError(f'M2 shutdown exited {process.returncode}')


def compare(port, token, method, path, payload, expected, **kwargs):
    status, body, headers = exchange(port, method, path, token, payload, **kwargs)
    if isinstance(body, dict) and 'request_id' in body:
        body['request_id'] = '<request-id>'
    actual = {'status': status, 'body': body,
              'headers': {k: {h.lower(): v for h, v in headers.items()}.get(k.lower())
                          for k in expected['headers']}}
    if actual != expected:
        raise AssertionError(f'{method} {path}: {actual!r} != {expected!r}')


def epub(port, token, payload):
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=15)
    try:
        connection.request('POST', '/export/epub', json.dumps(payload),
                           {'Content-Type': 'application/json', 'X-BT-Token': token})
        response = connection.getresponse()
        body = response.read(4_194_305)
        assert len(body) <= 4_194_304
        if response.status != 200:
            return response.status, json.loads(body).get('error'), None
        headers = {h: response.getheader(h) for h in ('Cache-Control', 'Content-Disposition', 'Content-Type')}
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            assert archive.testzip() is None
            infos = archive.infolist()
            assert infos[0].filename == 'mimetype' and infos[0].compress_type == 0 and not infos[0].extra
            package = ET.fromstring(archive.read('OEBPS/content.opf'))
            identifier = package.find('{http://www.idpf.org/2007/opf}metadata/{http://purl.org/dc/elements/1.1/}identifier').text
            assert identifier.startswith('urn:uuid:') and uuid.UUID(identifier[9:]).hex == identifier[9:]
            def normalized(value):
                return value.replace(identifier[9:], '00000000000040008000000000000000')
            def xml(element):
                return {'tag': element.tag, 'attributes': {k: normalized(v) for k,v in element.attrib.items()},
                        'text': normalized(element.text) if element.text and element.text.strip() else None,
                        'tail': normalized(element.tail) if element.tail and element.tail.strip() else None,
                        'children': [xml(child) for child in element]}
            members = []
            for info in infos:
                member = archive.read(info).decode('utf-8')
                entry = {'name': info.filename, 'compression': info.compress_type}
                if info.filename == 'mimetype':
                    entry['content_utf8'] = member
                else:
                    entry['xml'] = xml(ET.fromstring(member))
                members.append(entry)
        return 200, None, {'status': 200, 'headers': headers, 'body': members}
    finally:
        connection.close()


def observe(binary):
    reference = json.loads((FIXTURES / 'reference-http.json').read_text())
    validation = json.loads((FIXTURES / 'reference-validation.json').read_text())
    exports = json.loads((FIXTURES / 'reference-m2-export.json').read_text())
    token = 'synthetic-m2-one'
    with tempfile.TemporaryDirectory(prefix='bth-m2-service-') as directory:
        roots = [Path(directory) / name for name in ('one', 'two')]
        for root in roots:
            root.mkdir(mode=0o700)
        with launch(binary, roots[0], token) as first, launch(binary, roots[1], 'synthetic-m2-two') as second:
            def call(name, method, path, data=None):
                compare(first.port, token, method, path, data, reference[name])
            book = 'fixture-book'
            glossary = '/glossary?book_id=' + book
            summary = '/feedback/summary?book_id=' + book
            call('glossary_put', 'POST', '/glossary', {'book_id': book, 'source': '  Straße ', 'target': 'calle'})
            call('glossary_list', 'GET', glossary)
            duplicate_env = {'PATH': os.defpath, 'HOME': str(roots[0]), 'LANG': 'C.UTF-8',
                             'BT_RUNTIME_ENGINE': 'rust-candidate', 'BT_CANDIDATE_STORAGE': 'isolated-m2',
                             'BT_CANDIDATE_PORT': str(fixture_port()), 'BT_CANDIDATE_DATA_ROOT': str(roots[0]),
                             'BT_API_TOKEN': token}
            duplicate = subprocess.run([str(binary), 'serve'], cwd=roots[0], env=duplicate_env,
                                       capture_output=True, timeout=5)
            assert duplicate.returncode != 0 and b'root already owned' in duplicate.stderr
            call('feedback_put', 'POST', '/feedback', {'book_id': book, 'para_key': 'fixture-paragraph', 'rating': 'up'})
            call('feedback_summary', 'GET', summary)
            compare(second.port, 'synthetic-m2-two', 'GET', glossary, None, reference['glossary_after_delete'])
            status, body, _ = exchange(second.port, 'GET', summary, 'synthetic-m2-two')
            assert status == 200 and body['summary']['total'] == 0
            assert epub(first.port, token, {'title': 'Synthetic café & chapter',
                       'paragraphs': ['Primero & <segundo>.', 'Después 🌱.'], 'target_lang': 'Spanish'})[2] == reference['epub']
            for case in validation['cases']:
                if case['path'].split('?')[0] not in ('/glossary','/feedback','/feedback/summary','/cache/cleanup','/export/epub'):
                    continue
                payload = case.get('json')
                if case['id'] == 'export-title-limit':
                    payload = {'title': 'x' * 201, 'paragraphs': ['x']}
                compare(first.port, token, case['method'], case['path'], payload, case['response'])
            for case in exports['wire_limits']:
                paragraphs = ['x' * case['first_length']] * case['paragraph_count']
                paragraphs[-1] = 'x' * case['last_length']
                actual = epub(first.port, token, {'title': 'Synthetic export', 'paragraphs': paragraphs})
                assert actual[:2] == (case['status'], case['error']), case['id']
            for case in exports['unicode_validation']:
                actual = epub(first.port, token, json.loads(case['json_text']))
                assert actual[:2] == (case['status'], case['error']), case['id']
            for case in exports['supplemental_json']:
                compare(first.port, token, case['method'],case['path'],case['json'],case['response'])
            compare(first.port, token, 'POST','/export/epub',None,exports['non_json'],
                    raw_body='not json', content_type='text/plain')
            compare(first.port, None, 'POST','/export/epub',{'paragraphs':['ok'],'title':'T'},exports['unauthenticated'])
            call('cleanup', 'POST', '/cache/cleanup', {'days': 3650})
        # A full orderly stop/reopen uses exactly the same owned private root.
        with launch(binary, roots[0], token) as first:
            call('glossary_list', 'GET', glossary)
            call('feedback_summary', 'GET', summary)
            call('glossary_delete', 'DELETE', '/glossary', {'book_id': book, 'source': 'STRASSE'})
            call('glossary_after_delete', 'GET', glossary)
        rate_root = Path(directory) / 'rate'
        rate_root.mkdir(mode=0o700)
        with launch(binary, rate_root, token, api_rate=1) as limited:
            payload = {'paragraphs':['ok'],'title':'T'}
            assert epub(limited.port, token, payload)[0] == 200
            compare(limited.port, token,'POST','/export/epub',payload,exports['rate_limited'])
        for root in roots:
            assert (root / 'candidate-m2.marker').is_file()
            with sqlite3.connect(f'file:{root}/translations.db?mode=ro', uri=True) as db:
                assert db.execute('PRAGMA integrity_check').fetchone() == ('ok',)
            assert (root / 'translations.db').stat().st_mode & 0o777 == 0o600
    print('M2 token-mode service: frozen metadata, cleanup, EPUB, validation/limits, two private readers and restart passed')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--binary', required=True, type=Path)
    observe(parser.parse_args().binary.resolve(strict=True))
