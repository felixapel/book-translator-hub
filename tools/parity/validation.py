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
