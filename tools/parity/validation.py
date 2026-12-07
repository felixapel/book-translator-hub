"""Ordinary input validation from the frozen localhost HTTP reference."""
from __future__ import annotations

import hashlib
import json
from tools.parity.reference import exchange, launch


def cases():
    for path, field in (
        ('/translate', 'text'), ('/translate/stream', 'text'),
        ('/translate/batch', 'paragraphs'),
    ):
        prefix = path.rsplit('/', 1)[-1]
        valid = {field: ['Synthetic paragraph.'] if field == 'paragraphs' else 'Synthetic paragraph.'}
        yield f'{prefix}-non-object', 'POST', path, [], 400
        yield f'{prefix}-missing-field', 'POST', path, {}, 400
        yield f'{prefix}-invalid-field-type', 'POST', path, {field: 17}, 400
        yield f'{prefix}-source-language-type', 'POST', path, {**valid, 'source_lang': 17}, 400
        yield f'{prefix}-target-language-type', 'POST', path, {**valid, 'target_lang': 17}, 400
        yield f'{prefix}-unsupported-language', 'POST', path, {**valid, 'target_lang': 'Not a language'}, 400
        yield f'{prefix}-invalid-book', 'POST', path, {**valid, 'book_id': ''}, 400
        yield f'{prefix}-invalid-chapter', 'POST', path, {**valid, 'chapter_id': 17}, 400
        yield f'{prefix}-consent-type', 'POST', path, {**valid, 'allow_cloud_fallback': 'false'}, 400
        yield f'{prefix}-policy-shape', 'POST', path, {**valid, 'provider_policy': {}}, 400
        yield f'{prefix}-old-policy', 'POST', path, {
            **valid, 'provider_policy': {'primary': 'local', 'fallback': None, 'generation': '0' * 32},
        }, 409
    yield 'single-validation-order', 'POST', '/translate', {'target_lang': 'Not a language'}, 400
    yield 'single-language-before-scope', 'POST', '/translate', {
        'text': 'Synthetic paragraph.', 'target_lang': 'Not a language', 'book_id': '',
    }, 400
    yield 'batch-not-string', 'POST', '/translate/batch', {'paragraphs': [17]}, 400
    yield 'batch-limit', 'POST', '/translate/batch', {'paragraphs': ['x'] * 51}, 413
    yield 'batch-limit-before-entry-type', 'POST', '/translate/batch', {'paragraphs': [17] * 51}, 413
    yield 'export-empty', 'POST', '/export/epub', {'paragraphs': []}, 400
    yield 'export-title', 'POST', '/export/epub', {'paragraphs': ['x'], 'title': ''}, 400
    yield 'export-language', 'POST', '/export/epub', {'paragraphs': ['x'], 'source_lang': 'Not a language'}, 400
    yield 'export-not-string', 'POST', '/export/epub', {'paragraphs': [17]}, 400
    yield 'glossary-empty-book', 'GET', '/glossary?book_id=', None, 400
    yield 'glossary-missing-target', 'POST', '/glossary', {'source': 'word'}, 400
    yield 'glossary-empty-term', 'POST', '/glossary', {'source': '', 'target': 'palabra'}, 400
    yield 'glossary-missing-source', 'DELETE', '/glossary', {}, 400
    yield 'glossary-not-found', 'DELETE', '/glossary', {'source': 'absent'}, 404
    yield 'feedback-empty-book', 'GET', '/feedback/summary?book_id=', None, 400
    yield 'feedback-missing-rating', 'POST', '/feedback', {'para_key': 'sample'}, 400
    yield 'feedback-rating', 'POST', '/feedback', {'para_key': 'sample', 'rating': 'neutral'}, 400
    yield 'cleanup-zero-days', 'POST', '/cache/cleanup', {'days': 0}, 400
    yield 'cleanup-boolean-days', 'POST', '/cache/cleanup', {'days': True}, 400
    yield 'cleanup-too-many-days', 'POST', '/cache/cleanup', {'days': 3651}, 400


def size_cases():
    # The recipe is language-neutral and keeps large generated bodies out of JSON.
    for case_id, path, field, count in (
        ('single-character-limit', '/translate', 'text', 8001),
        ('stream-character-limit', '/translate/stream', 'text', 8001),
        ('body-limit', '/translate', 'text', 2097152),
        ('export-title-limit', '/export/epub', 'title', 201),
    ):
        base = {'paragraphs': ['synthetic']} if field == 'title' else {}
        yield case_id, path, base, field, 'x', count
    yield 'non-bmp-character-limit', '/translate', {}, 'text', '🌱', 8001


def observe():
    observations = []
    with launch() as (port, token, calls, _data, _pid):
        for case_id, method, path, payload, expected in cases():
            response = exchange(port, token, method, path, payload)
            if response['status'] != expected:
                raise AssertionError(f'{case_id}: expected {expected}, got {response["status"]}')
            observations.append({
                'id': case_id, 'method': method, 'path': path,
                'json': payload, 'response': response,
            })
        for case_id, path, base, field, char, count in size_cases():
            payload = {**base, field: char * count}
            response = exchange(port, token, 'POST', path, payload)
            if response['status'] != 413:
                raise AssertionError(f'{case_id}: expected 413, got {response["status"]}')
            observations.append({
                'id': case_id, 'method': 'POST', 'path': path,
                'json_recipe': {'base': base, 'repeat_field': field, 'char': char, 'count': count},
                'response': response,
            })
        for case_id, raw, content_type in (
            ('plain-text', b'not JSON', 'text/plain'),
            ('incomplete-json', b'{', 'application/json'),
            ('no-content-type', b'{"text":"Synthetic paragraph."}', None),
            ('empty-body', b'', 'application/json'),
        ):
            response = exchange(port, token, 'POST', '/translate/stream',
                                raw_body=raw, content_type=content_type)
            if response['status'] != 400:
                raise AssertionError(f'{case_id}: expected 400')
            observations.append({
                'id': case_id, 'method': 'POST', 'path': '/translate/stream',
                'raw_body_hex': raw.hex(), 'content_type': content_type, 'response': response,
            })
        # M1 common JSON contract: ordinary malformed bodies and exact
        # character/byte boundaries, against the disposable reference.
        for route, prefix, field in (('/translate', 'single', 'text'),
                                     ('/translate/batch', 'batch', 'paragraphs')):
            for label, raw in (('malformed-json', b'{'), ('invalid-utf8', (b'{"text":"\xff"}' if field == 'text'
                                                                         else b'{"paragraphs":["\xff"]}')),
                               ('unpaired-surrogate', (b'{"text":"\\ud800"}' if field == 'text'
                                                        else b'{"paragraphs":["\\ud800"]}'))):
                response = exchange(port, token, 'POST', route, raw_body=raw, content_type='application/json')
                if response['status'] != 400:
                    raise AssertionError(f'{prefix}-{label}: expected 400')
                observations.append({'id': f'm1-{prefix}-{label}', 'method': 'POST', 'path': route,
                                     'raw_body_hex': raw.hex(), 'content_type': 'application/json',
                                     'response': response})
        same = {'source_lang': 'English', 'target_lang': 'English'}
        for count, suffix, status in ((512, 'at-limit', 200), (513, 'over-limit', 400)):
            response = exchange(port, token, 'POST', '/translate', {**same, 'text': 'Synthetic input.', 'book_id': '🌱' * count})
            if response['status'] != status:
                raise AssertionError('scope boundary differs')
            observations.append({'id': 'm1-scope-' + suffix, 'method': 'POST', 'path': '/translate',
                                 'json_recipe': {'base': {**same, 'text': 'Synthetic input.'}, 'repeat_field': 'book_id', 'char': '🌱', 'count': count},
                                 'response': response})
        for count, suffix, status in ((8000, 'at-limit', 200), (8001, 'over-limit', 413)):
            paragraph = '🌱' * count
            response = exchange(port, token, 'POST', '/translate/batch', {**same, 'paragraphs': [paragraph]}, timing=True)
            if response['status'] != status:
                raise AssertionError('batch paragraph boundary differs')
            if status == 200:
                if response['body']['translations'] != [paragraph]:
                    raise AssertionError('batch boundary did not preserve input')
                response['body']['translations'] = [{'code_points': count, 'sha256_utf8': hashlib.sha256(paragraph.encode()).hexdigest()}]
            observations.append({'id': 'm1-batch-paragraph-' + suffix, 'method': 'POST', 'path': '/translate/batch',
                                 'json_recipe': {'base': same, 'repeat_paragraph': {'char': '🌱', 'count': count}}, 'response': response})
        base = {**same, 'text': 'Synthetic input.'}
        serialized = json.dumps(base, separators=(',', ':')).encode('ascii')
        for length, suffix, status in ((2097152, 'at-limit', 200), (2097153, 'over-limit', 413)):
            response = exchange(port, token, 'POST', '/translate', raw_body=serialized + b' ' * (length - len(serialized)), content_type='application/json')
            if response['status'] != status:
                raise AssertionError('JSON byte limit differs')
            observations.append({'id': 'm1-body-' + suffix, 'method': 'POST', 'path': '/translate',
                                 'raw_body_recipe': {'compact_ascii_json': base, 'trailing_spaces_to_bytes': length},
                                 'content_type': 'application/json', 'response': response})
        batch = {**same, 'paragraphs': ['Synthetic input.']}
        serialized = json.dumps(batch, separators=(',', ':')).encode('ascii')
        response = exchange(port, token, 'POST', '/translate/batch', raw_body=serialized + b' ' * (2097153 - len(serialized)), content_type='application/json')
        if response['status'] != 413:
            raise AssertionError('batch JSON byte limit differs')
        observations.append({'id': 'm1-batch-body-over-limit', 'method': 'POST', 'path': '/translate/batch',
                             'raw_body_recipe': {'compact_ascii_json': batch, 'trailing_spaces_to_bytes': 2097153},
                             'content_type': 'application/json', 'response': response})
        # The synthetic token is generated by launch(); record only the
        # credential classification, never the credential itself.
        for method, route, payload in (('GET', '/stats', None), ('GET', '/metrics', None),
                                       ('GET', '/provider-policy', None), ('POST', '/translate', base)):
            for label, credential in (('missing', None), ('nonmatching', 'not-the-fixture-token')):
                rejection = exchange(port, credential, method, route, payload)
                if rejection['status'] != 401:
                    raise AssertionError('ordinary credential rejection differs')
                observations.append({'id': f'm1-{route[1:]}-token-{label}', 'method': method,
                                     'path': route, 'json': payload, 'credential': label, 'response': rejection})
        # Ordinary missing-credential requests are rejected before the
        # shared handler parses their content. No authority or real token.
        for route, payload in (('/translate', {'text': 17}), ('/translate/batch', {'paragraphs': 17})):
            rejection = exchange(port, None, 'POST', route, payload)
            if rejection['status'] != 401:
                raise AssertionError('reference auth/validation order differs')
            observations.append({'id': 'm1-auth-before-invalid-' + route.rsplit('/', 1)[-1],
                                 'method': 'POST', 'path': route, 'json': payload,
                                 'credential': 'missing', 'response': rejection})
        # Verify exact acceptance at the code-point cap, including non-BMP.
        text = '🌱' * 8000
        response = exchange(port, token, 'POST', '/translate', {
            'text': text, 'source_lang': 'English', 'target_lang': 'English',
        })
        if response['status'] != 200 or response['body']['translated'] != text:
            raise AssertionError('exact accepted text boundary differs')
        response['body']['translated'] = {
            'code_points': len(text), 'sha256_utf8': hashlib.sha256(text.encode()).hexdigest(),
        }
        observations.append({'id': 'non-bmp-exact-limit', 'method': 'POST', 'path': '/translate',
                             'json_recipe': {'base': {'source_lang': 'English', 'target_lang': 'English'},
                                             'repeat_field': 'text', 'char': '🌱', 'count': 8000},
                             'response': response})
        for days in (1, 3650):
            response = exchange(port, token, 'POST', '/cache/cleanup', {'days': days})
            if response['status'] != 200:
                raise AssertionError('valid cleanup boundary rejected')
            observations.append({'id': f'cleanup-valid-{days}', 'method': 'POST', 'path': '/cache/cleanup',
                                 'json': {'days': days}, 'response': response})
        response = exchange(port, token, 'POST', '/translate/batch',
                            {'paragraphs': ['x'] * 50, 'source_lang': 'English', 'target_lang': 'English'},
                            timing=True)
        if response['status'] != 200 or response['body']['translations'] != ['x'] * 50:
            raise AssertionError('valid batch boundary rejected')
        observations.append({'id': 'batch-exact-limit', 'method': 'POST', 'path': '/translate/batch',
                             'json': {'paragraphs': ['x'] * 50, 'source_lang': 'English', 'target_lang': 'English'},
                             'response': response})
        if calls:
            raise AssertionError('ordinary rejected inputs reached the fixture provider')
    return {'cases': observations, 'provider_calls': 0}


if __name__ == '__main__':
    print(json.dumps(observe(), ensure_ascii=False, indent=2, sort_keys=True))
