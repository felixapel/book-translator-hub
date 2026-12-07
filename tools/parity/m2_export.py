"""Frozen synthetic EPUB encoding and ordinary export limits."""
from __future__ import annotations

import json
import sys
from tools.parity.source import activate_reference, run_extractor
from tools.parity.reference import launch, exchange


def observe():
    pure = run_extractor('tools.parity.m2_export', prefix='bth-m2-export-')
    cases = []
    recipes = [('count-at-limit', 500, 1), ('count-over-limit', 501, 1),
               ('paragraph-at-limit', 1, 8000), ('paragraph-over-limit', 1, 8001),
               ('total-at-limit', 131, 8000), ('total-over-limit', 132, 8000)]
    # Total limit is one Mi characters. The at-limit recipe fills the last
    # paragraph exactly; all data is synthetic ASCII and the body stays bounded.
    with launch() as (port, token, calls, _root, _pid):
        for label, count, length in recipes:
            paragraphs = ['x' * length] * count
            if label == 'total-at-limit':
                paragraphs = ['x' * 8000] * 131 + ['x' * (1048576 - 131 * 8000)]
            elif label == 'total-over-limit':
                paragraphs = ['x' * 8000] * 131 + ['x' * (1048576 - 131 * 8000 + 1)]
            result = exchange(port, token, 'POST', '/export/epub', {'title': 'Synthetic export', 'paragraphs': paragraphs})
            cases.append({'id': label, 'paragraph_count': len(paragraphs), 'first_length': len(paragraphs[0]),
                          'last_length': len(paragraphs[-1]), 'status': result['status'],
                          'error': result['body'].get('error') if result['status'] >= 400 else None})
        precedence = []
        for name, payload in (
            ('paragraph-unicode', {'paragraphs': ['\ud800']}),
            ('title-unicode', {'paragraphs': ['x'], 'title': '\ud800'}),
            ('title-size-before-unicode', {'paragraphs': ['x'], 'title': 'x'*200+'\ud800'}),
            ('paragraph-size-before-title-unicode', {'paragraphs': ['x'*8001], 'title': '\ud800'}),
        ):
            result = exchange(port, token, 'POST', '/export/epub', payload)
            precedence.append({'id': name, 'json_text': json.dumps(payload), 'status': result['status'], 'error': result['body']['error']})
        supplemental = []
        for label, method, path, payload in (
            ('export-missing-paragraphs', 'POST', '/export/epub', {'title':'T'}),
            ('export-non-array', 'POST', '/export/epub', {'paragraphs':'nope','title':'T'}),
            ('export-blank-title', 'POST', '/export/epub', {'paragraphs':['ok'],'title':'  '}),
            ('export-book-type', 'POST', '/export/epub', {'paragraphs':['ok'],'title':'T','book_id':7}),
            ('feedback-key-type', 'POST', '/feedback', {'book_id':'acceptance-book','para_key':7,'rating':1}),
            ('feedback-key-length', 'POST', '/feedback', {'book_id':'acceptance-book','para_key':'a'*129,'rating':1}),
            ('feedback-key-control', 'POST', '/feedback', {'book_id':'acceptance-book','para_key':'first\nsecond','rating':1}),
            ('feedback-up', 'POST', '/feedback', {'book_id':'acceptance-book','para_key':'first','rating':'up'}),
            ('feedback-revote-down', 'POST', '/feedback', {'book_id':'acceptance-book','para_key':'first','rating':'down'}),
            ('feedback-summary', 'GET', '/feedback/summary?book_id=acceptance-book', None),
            ('feedback-other-book', 'GET', '/feedback/summary?book_id=other-book', None),
            ('glossary-put', 'POST', '/glossary', {'book_id':'acceptance-book','source':'Text','target':'Texto'}),
            ('glossary-other-book', 'GET', '/glossary?book_id=other-book', None),
        ):
            supplemental.append({'id':label,'method':method,'path':path,'json':payload,
                                 'response':exchange(port,token,method,path,payload)})
        non_json = exchange(port,token,'POST','/export/epub',raw_body='not json',content_type='text/plain')
        unauthenticated = exchange(port,None,'POST','/export/epub',{'paragraphs':['ok'],'title':'T'})
        if calls:
            raise AssertionError('export used provider')
    with launch(settings={'BT_RATE_LIMIT_PER_MINUTE':'1'}) as (port, token, calls, _root, _pid):
        payload = {'paragraphs':['ok'],'title':'T'}
        if exchange(port, token, 'POST', '/export/epub', payload)['status'] != 200:
            raise AssertionError('ordinary accepted export failed')
        rate_limited = exchange(port, token, 'POST', '/export/epub', payload)
        if calls:
            raise AssertionError('export used provider')
    return {**pure, 'wire_limits': cases, 'unicode_validation': precedence,
            'supplemental_json': supplemental, 'non_json': non_json,
            'unauthenticated': unauthenticated, 'rate_limited': rate_limited}


def extract():
    activate_reference()
    import io
    import zipfile
    import xml.etree.ElementTree as ET
    from epub_export import build_epub, epub_filename, LANGUAGE_CODES
    identifier = '12345678123442348234123456789abc'
    cases = []
    for label, title, paragraphs, lang in (
        ('escaped', '  Café & <chapter>  ', [' Primero & <segundo>. ', ' ', 'Después 🌱.'], 'Spanish'),
        ('xml-controls', 'A\x01 & B', ['one\x00two', 'three\uffff', '\x02'], 'Chinese (Traditional)'),
        ('unknown-language-offline', ' Synthetic ', ['one'], 'unknown'),
        ('empty-title', ' \x01 ', ['one'], 'English'),
        ('empty-paragraphs', 'Synthetic', [' ', '\x00'], 'English'),
    ):
        try:
            result = build_epub(title, paragraphs, target_lang=lang, identifier=identifier)
        except ValueError as exc:
            output = {'accepted': False, 'error': str(exc)}
        else:
            members = []
            with zipfile.ZipFile(io.BytesIO(result)) as archive:
                for info in archive.infolist():
                    content = archive.read(info).decode('utf-8')
                    if info.filename != 'mimetype':
                        ET.fromstring(content)
                    members.append({'name': info.filename, 'compression': info.compress_type, 'content_utf8': content})
            output = {'accepted': True, 'filename': epub_filename(title), 'members': members}
        cases.append({'id': label, 'title': title, 'paragraphs': paragraphs, 'language': lang,
                      'identifier': identifier, 'result': output})
    return {'language_codes': LANGUAGE_CODES, 'cases': cases}


if __name__ == '__main__':
    print(json.dumps(extract() if sys.argv[1:] == ['--extract'] else observe(), ensure_ascii=True, indent=2, sort_keys=True))
