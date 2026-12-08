"""Offline M4 auth vectors observed from the frozen reference.

Deterministic generated inputs for the parsers that decide authentication:
``SimpleCookie`` selection (``cwa_session``), the reader-session cookie
reader, the unverified CWA cookie payload decoder and the request/authority
validators. Every value is synthetic. The candidate consumes the same file in
``rust-runtime/crates/candidate/tests/auth_contract.rs``.

    python -m tools.parity.m4_vectors --record > tests/parity/fixtures/reference-m4-vectors.json
    python -m tools.parity.m4_vectors --check
"""
from __future__ import annotations

import argparse
import base64
import json
import random
import sys
import zlib
from pathlib import Path

from tools.parity.source import activate_reference, run_extractor

FIXTURE = Path(__file__).resolve().parents[2] / 'tests/parity/fixtures/reference-m4-vectors.json'
SEED = 20261208


def _cookie_strings(rng):
    fixed = [
        '', 'session=abc', 'session=abc; remember_token=def', 'a=b c=d', 'session="quoted"',
        'session="a\\"b"; x=1', 'session=abc"def', 'path=/; session=abc', 'session=abc; Path=/x',
        'session=abc; secure', 'session=abc; domain', 'session=abc; $Path="/"', '$Version=1; session=a',
        'session=abc; $Foo=1', 'session=a; expires=Wed, 09 Jun 2021 10:18:14 GMT; remember_token=b',
        'session=Wed, 09 Jun 2021 10:18:14 GMT', 'session=a; session=b', 'se/ssion=a', 'session=a=b',
        'session==a', 'session = a ; remember_token = b ', 'session=a;remember_token=b',
        'session="\\012"', 'session=a; Path="\\012"', 'session=a; $Path="\\012"', 'x', 'x=',
        'session=; remember_token=b', '=a', ';;session=a', 'session=a\xa0b', 'session\xa0=a',
        'session=[a]', 'sess[ion=a', 'session="unterminated', 'session=a\\b', '$=1; a=b; $=2',
        'a=b; Max-Age=5; HttpOnly; SameSite=Lax', 'a=b; version', 'remember_token=1|abc; session=.eJ',
    ]
    alphabet = list('ab s=;"\\$P,/:@<>[]{}()?.-_!#%&\'~`^|*+\xa0\xe9') + ['path', 'secure', 'domain',
                                                                    'session', 'remember_token', 'GMT']
    generated = []
    for _ in range(2500):
        size = rng.randint(1, 14)
        generated.append(''.join(rng.choice(alphabet) for _ in range(size)))
    names = ['session', 'remember_token', 'path', 'Path', '$Path', 'secure', 'HttpOnly', 'domain', 'expires',
             '$Version', '$', 'a/b', 'a=b', 'x', 'max-age', 'SameSite', 'k@y', '{k}', 'r[x']
    def value():
        kind = rng.randrange(6)
        if kind == 0:
            return '"' + ''.join(rng.choice('ab\\"; =\x7e0123') for _ in range(rng.randint(0, 6))) + '"'
        if kind == 1:
            return rng.choice(['Wed, 09 Jun 2021 10:18:14 GMT', 'Wed, 09-Jun-2021 10:18:14 GMT',
                               'Wed, 9 Jun 21 10:18:14 GMT', 'Wed, 09 Jun 2021 10:18:1 GMT'])
        if kind == 2:
            return ''
        return ''.join(rng.choice('ab=.[]!$/"\\ \xa0,') for _ in range(rng.randint(1, 6)))
    for _ in range(3000):
        parts = []
        for _ in range(rng.randint(1, 4)):
            part = rng.choice(names)
            if rng.random() < 0.85:
                part += rng.choice(['=', ' =', '= ', ' = ']) + value()
            parts.append(part)
        generated.append(''.join(p + rng.choice(['; ', ';', ' ', '', ' ;  ']) for p in parts))
    return fixed + generated


def _reader_cookie_strings(rng):
    fixed = [
        '', 'a=b', ' a = b ; c=d', 'a="b"', 'a=""', 'a="', 'a=b; a=c', 'bad name=b', 'a=b\x01',
        '\xa0a=b\x85', 'a', '=b', 'a=' + 'x' * 8192, 'a=' + 'x' * 8193, 'x' * 16385,
        '__Host-bt_session=tok; session=s', '.AspNetCore.Cookies=chunks-2; .AspNetCore.CookiesC1=x',
        'a=b;;;c=d;', 'a=\tb', 'a=b\x7f',
    ]
    alphabet = list('ab =;"\t \xa0\x85\x01é') + ['session', 'remember_token']
    return fixed + [''.join(rng.choice(alphabet) for _ in range(rng.randint(1, 12)))
                    for _ in range(800)]


def _b64(data, *, urlsafe=True, pad=False):
    text = (base64.urlsafe_b64encode if urlsafe else base64.standard_b64encode)(data).decode()
    return text if pad else text.rstrip('=')


def _payload_values(rng):
    def signed(obj, *, compress=False, raw=None, urlsafe=True, pad=False):
        data = raw if raw is not None else json.dumps(obj, separators=(',', ':')).encode()
        if compress:
            return '.' + _b64(zlib.compress(data), urlsafe=urlsafe, pad=pad) + '.sig.mac'
        return _b64(data, urlsafe=urlsafe, pad=pad) + '.sig.mac'

    big = json.dumps({'_user_id': '7', 'pad': 'x' * 70000}).encode()
    prefix, suffix = b'{"_user_id":"8","pad":"', b'"}'
    boundary = [prefix + b'x' * (size - len(prefix) - len(suffix)) + suffix for size in (65535, 65536, 65537)]
    values = [
        signed({'_user_id': '42'}), signed({'_user_id': 42}), signed({'user': '42'}), signed({'user': 9}),
        signed({'_user_id': True}), signed({'_user_id': 1.0}), signed({'_user_id': -5}), signed({'_user_id': '0'}),
        signed({'_user_id': '007'}), signed({'_user_id': '1' * 19}), signed({'_user_id': '1' * 20}),
        signed({'_user_id': 10 ** 19 - 1}), signed({'_user_id': 10 ** 19}), signed({'_user_id': 10 ** 25}),
        signed(['_user_id']), signed('42'), signed({'_user_id': None}), signed({'_user_id': ' 42'}),
        signed({'_user_id': '42', 'user': '43'}), signed({'_user_id': '\u0664\u0662'}),
        signed({'_user_id': '42'}, compress=True), signed({'user': '42'}, compress=True),
        signed(None, compress=True, raw=big), *(signed(None, compress=True, raw=raw) for raw in boundary),
        signed({'_user_id': '42'}, pad=True), signed({'_user_id': '42'}, urlsafe=False),
        '.' + _b64(zlib.compress(b'{"_user_id":"5"}')[:-3]) + '.x',
        '.' + _b64(zlib.compress(b'{"_user_id":"5"}') + b'trailing') + '.x',
        '.' + _b64(b'not zlib') + '.x', '.' + _b64(zlib.compress(b'')) + '.x', '.', '', '..x',
        _b64(b'{"_user_id":"42"}')[:-1] + '!' + _b64(b'{"_user_id":"42"}')[-1:] + '.s',
        '!!' + _b64(b'{"_user_id":"42"}') + '.s', _b64(b'{"_user_id":"42"}') + '=' + '.s',
        'ey=J' + _b64(b'{"_user_id":"42"}')[2:] + '.s', _b64(b'{"_user_id":"42"}') + 'A.s',
        _b64(b'\xff\xfe') + '.s', _b64(b'{"_user_id":"42"') + '.s', _b64('{"_user_id":"é4"}'.encode()) + '.s',
        'é' + _b64(b'{"_user_id":"42"}'), _b64(b'{"_user_id":"42"}\n') + '.s', _b64(b' {"user":"3"} ') + '.s',
        _b64(b'\xef\xbb\xbf{"user":"3"}') + '.s', _b64(b'{"user":"3","user":"4"}') + '.s',
    ]
    for _ in range(300):
        obj = {rng.choice(['_user_id', 'user', 'x']): rng.choice(['1', '12', 3, 0, '', 'a', 2 ** 62])}
        text = signed(obj, compress=rng.random() < 0.4, pad=rng.random() < 0.3)
        position = rng.randint(0, len(text))
        if rng.random() < 0.4:
            text = text[:position] + rng.choice('=!*-_+/.') + text[position:]
        values.append(text)
    return values


def extract():
    activate_reference()
    from http.cookies import CookieError, SimpleCookie
    import reader_session

    rng = random.Random(SEED)
    simple = []
    for raw in _cookie_strings(rng):
        cookie = SimpleCookie()
        try:
            cookie.load(raw)
        except CookieError:
            simple.append({'input': raw, 'error': True})
            continue
        simple.append({'input': raw, 'cookies': [[key, morsel.coded_value] for key, morsel in cookie.items()]})
    reader = []
    for raw in _reader_cookie_strings(rng):
        try:
            parsed = reader_session._parse_cookie_header(raw)
        except reader_session.BrokerRejected:
            reader.append({'input': raw, 'rejected': True})
            continue
        reader.append({'input': raw, 'cookies': [list(item) for item in parsed.items()]})
    payloads = [
        {'input': value,
         'session': reader_session._cwa_cookie_user('session', value),
         'remember_token': reader_session._cwa_cookie_user('remember_token', value)}
        for value in _payload_values(rng)
    ]
    return {'scope': 'frozen reference parser vectors; synthetic inputs only',
            'simple_cookie': simple, 'reader_cookie_header': reader, 'cwa_cookie_user': payloads}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--record', action='store_true')
    mode.add_argument('--check', action='store_true')
    mode.add_argument('--extract', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.extract:
        print(json.dumps(extract(), ensure_ascii=False, sort_keys=True))
        return
    observed = run_extractor('tools.parity.m4_vectors')
    if args.record:
        print(json.dumps(observed, ensure_ascii=False, indent=1, sort_keys=True))
        return
    if json.loads(FIXTURE.read_text(encoding='utf-8')) != observed:
        sys.exit('reference M4 vectors differ from the frozen fixture')
    print('reference M4 vectors match the frozen fixture')


if __name__ == '__main__':
    main()
