"""Seeded randomized differential checks: frozen Python vs Rust candidate.

Recorded parity vectors replay fixed inputs. This driver instead generates
structure-aware inputs from a fixed seed, runs the same inputs through the
frozen Python reference functions (imported in-process from the verified
archive tree; see ``tools.parity.source``) and through the Rust candidate's
pure functions (via the ``differential`` example binary), and reports every
mismatch. Run it with Python 3.11.15 from the reference lock, e.g.::

    python -m tools.parity.differential --seed 20261209 --n 2000

Functions compared (pure functions only):

* ``cwa_cookie_user``: ``reader_session._cwa_cookie_user`` vs
  ``cookies::cwa_cookie_user``.
* ``signed_cookie_payload``: ``reader_session._signed_cookie_payload`` vs
  ``cookies::signed_cookie_payload``.
* ``authority_identity``: ``reader_session._authority_identity`` vs
  ``persistence::authority_identity``. The Rust helper requires an already
  validated authority, so inputs outside that domain are expected to
  diverge (Rust rejects); both-sides-reject counts as agreement.
* ``python_float`` / ``python_int``: ``config::python_float`` /
  ``config::python_int`` vs the builtin ``float(text)`` / ``int(text, 10)``
  operations named in their docstrings (the core of
  ``reader_session._positive_float`` and ``envconfig`` parsing). A raised
  ``ValueError`` corresponds to the Rust ``None``.

Outcomes are canonicalized before comparison (floats by exact bits, JSON
payloads by a tagged encoding), so representation differences alone never
count as mismatches.
"""
from __future__ import annotations

import argparse
import base64
import json
import random
import struct
import subprocess
import sys
import zlib
from pathlib import Path

from tools.parity.source import ROOT, reference_source

FUNCTIONS = (
    'cwa_cookie_user',
    'signed_cookie_payload',
    'authority_identity',
    'python_float',
    'python_int',
)
DEFAULT_SEED = 20261209
DEFAULT_N = 300

_REFERENCE_MODULES = ('reader_session', 'deadline_http', 'btctl_core', 'proxy', 'proxy.header_contract')


def _float_canon(value):
    return 'f' + struct.pack('>d', value).hex()


def _json_canon(value):
    """Tagged, deterministic encoding of a decoded JSON value."""
    if value is None:
        return 'null'
    if isinstance(value, bool):
        return 'b:true' if value else 'b:false'
    if isinstance(value, int):
        return 'i' + str(value)
    if isinstance(value, float):
        return _float_canon(value)
    if isinstance(value, str):
        return 's' + json.dumps(value, ensure_ascii=True)
    if isinstance(value, list):
        return '[' + ','.join(_json_canon(item) for item in value) + ']'
    return '{' + ','.join(
        json.dumps(key, ensure_ascii=True) + ':' + _json_canon(value[key])
        for key in sorted(value)
    ) + '}'


def _string_canon(value):
    return 'null' if value is None else json.dumps(value, ensure_ascii=True)


def _import_reference(root):
    """Import ``reader_session`` from the materialised frozen tree only."""
    root = Path(root).resolve()
    for name in _REFERENCE_MODULES:
        module = sys.modules.get(name)
        if module is not None:
            loaded = getattr(module, '__file__', '') or ''
            if not str(Path(loaded).resolve()).startswith(str(root)):
                del sys.modules[name]
    sys.path.insert(0, str(root))
    try:
        import reader_session
    finally:
        sys.path.remove(str(root))
    loaded = Path(reader_session.__file__).resolve()
    if not str(loaded).startswith(str(root)):
        raise RuntimeError(f'reference import escaped the frozen tree: {loaded}')
    return {
        'cwa_cookie_user': reader_session._cwa_cookie_user,
        'signed_cookie_payload': reader_session._signed_cookie_payload,
        'authority_identity': reader_session._authority_identity,
    }


def _python_outcome(reference, function, case):
    if function == 'cwa_cookie_user':
        return _string_canon(reference[function](case['name'], case['value']))
    if function == 'signed_cookie_payload':
        result = reference[function](case)
        return 'null' if result is None else _json_canon(result)
    if function == 'authority_identity':
        try:
            return json.dumps(reference[function](case), ensure_ascii=True)
        except Exception:
            return 'error'
    if function == 'python_float':
        try:
            return _float_canon(float(case))
        except ValueError:
            return 'null'
    try:
        return 'i' + str(int(case, 10))
    except ValueError:
        return 'null'


# ---------------------------------------------------------------------------
# Structure-aware generators. Lists only: set/dict iteration order would
# depend on hash randomisation and break seed determinism.

_WHITESPACE = [
    ' ', ' ', '\t', '\n', '\r', '\x0b', '\x0c',
    '\x1c', '\x1d', '\x1e', '\x1f',
    '\x85', '\xa0', '\u1680', '\u2000', '\u2007', '\u2028', '\u3000',
]
_JUNK = ['\x00', '\x07', '\x1b', '\u200b', '\ufeff', '_', '.', 'e', 'x']
_DIGIT_BLOCKS = [
    '0123456789',
    '٠١٢٣٤٥٦٧٨٩',
    '०१२३४५६७८९',
    '０１２３４５６７８９',
    '𝟎𝟏𝟐𝟑𝟒𝟓𝟔𝟕𝟖𝟗',
]


def _digits(rng, count):
    chars = []
    for _ in range(count):
        block = _DIGIT_BLOCKS[0] if rng.random() < 0.7 else rng.choice(_DIGIT_BLOCKS)
        chars.append(block[rng.randrange(10)])
    return ''.join(chars)


def _insert_random(rng, text, alphabet, prob=0.35):
    if rng.random() >= prob:
        return text
    for _ in range(rng.randint(1, 2)):
        position = rng.randrange(len(text) + 1)
        text = text[:position] + rng.choice(alphabet) + text[position:]
    return text


def _pad_whitespace(rng, text, prob=0.4):
    if rng.random() >= prob:
        return text
    left = ''.join(rng.choice(_WHITESPACE) for _ in range(rng.randint(1, 3)))
    right = ''.join(rng.choice(_WHITESPACE) for _ in range(rng.randint(1, 3)))
    return left + text + right


def _gen_float_text(rng):
    roll = rng.random()
    if roll < 0.08:
        core = rng.choice(['inf', 'Infinity', 'INF', 'infinity', 'nan', 'NaN', 'NAN', 'iNf'])
    elif roll < 0.15:
        core = rng.choice(['', '.', 'e5', '1e', '1e+', '1.2.3', '0x10', '1,000', '1 000',
                           '12a', 'a12', '--1', '++1', '1..2', '1e1.5', '0b101', 'nan(1)'])
    else:
        mantissa = _digits(rng, rng.randint(1, 6))
        if rng.random() < 0.55:
            mantissa += '.' + _digits(rng, rng.randint(0, 5))
        elif rng.random() < 0.25:
            mantissa += '.'
        if rng.random() < 0.45:
            mantissa += rng.choice('eE') + rng.choice(['', '', '-', '+']) + _digits(rng, rng.randint(1, 3))
        core = mantissa
    text = rng.choice(['', '', '', '+', '-']) + core
    text = _insert_random(rng, text, ['_'], prob=0.3)
    text = _insert_random(rng, text, _JUNK, prob=0.04)
    return _pad_whitespace(rng, text)


def _gen_int_text(rng):
    if rng.random() < 0.06:
        return rng.choice(['', '+', '-', ' ', '  ', 'abc', '12a', '0x10', '1.0', '1e3', '--5', '1 2'])
    roll = rng.random()
    count = rng.randint(1, 19) if roll < 0.65 else rng.randint(20, 38) if roll < 0.85 else rng.randint(39, 60)
    text = rng.choice(['', '', '+', '-']) + _digits(rng, count)
    text = _insert_random(rng, text, ['_'], prob=0.3)
    text = _insert_random(rng, text, _JUNK, prob=0.04)
    return _pad_whitespace(rng, text)


_HOST_NAMES = [
    'example.com', 'EXAMPLE.COM', 'ExAmPlE.example', 'reader.example.test',
    'münchen.example', 'MÜNCHEN.EXAMPLE', 'bücher.example', 'my_host.example',
    'example.com.', 'a.b.c.d.example', 'localhost', 'xn--mnchen-3ya.example',
    'ΟΣ.example', 'ΣΣ.example', 'straße.example', 'STRASSE.example', 'İ.example',
]
_HOST_RARE = ['℀ost.example', 'exam ple.com', 'ho\x01st.example', 'ｅxample.com', '']
_IPV4 = ['127.0.0.1', '010.000.0.1', '192.168.001.001', '999.1.1.1', '1.2.3',
         '1.2.3.4.5', '0.0.0.0', '255.255.255.255', '01.2.3.4']
_IPV6 = [
    '[::1]', '[2001:DB8::1]', '[2001:0db8:0000:0000:0000:ff00:0042:8329]',
    '[::ffff:1.2.3.4]', '[::FFFF:0102:0304]', '[fe80::1%25eth0]',
    '[fe80::1%ETH0]', '[fe80::1%25ETH0]', '[::]', '[1::2::3]',
    '[abc]', '[]', '[::1', '::1]', '[v1.fe80::a+en]',
]
_PORTS = ['', ':80', ':443', ':8080', ':0', ':080', ':00080', ':65535',
          ':65536', ':99999', ':-1', ':abc', ':', ':8o', ':80x']
_PATHS = ['/api/Account', '/ajax/emailstat', '/', '/a/b', '/a%20b', '/üñï-path',
          '/p;params=1', '/a', '/%2e%2e/x', '//double', '/.', '', '/a b', '/a\x01b']


def _gen_authority_url(rng):
    roll = rng.random()
    if roll < 0.55:
        host = rng.choice(_HOST_NAMES)
    elif roll < 0.75:
        host = rng.choice(_IPV4)
    elif roll < 0.93:
        host = rng.choice(_IPV6)
    else:
        host = rng.choice(_HOST_RARE)
    scheme = rng.choice(['http', 'https', 'http', 'https', 'HTTP', 'Http', 'HTTPS', 'ftp', 'ws', ''])
    userinfo = rng.choice(['user@', 'user:pass@', '@', ':pass@']) if rng.random() < 0.10 else ''
    port = rng.choice(_PORTS)
    path = rng.choice(_PATHS)
    query = '?x=1' if rng.random() < 0.07 else ''
    fragment = '#frag' if rng.random() < 0.05 else ''
    form = rng.random()
    if form < 0.04:
        url = f'{scheme}:{host}{port}{path}'
    elif form < 0.08:
        url = f'//{userinfo}{host}{port}{path}'
    else:
        url = f'{scheme}://{userinfo}{host}{port}{path}{query}{fragment}'
    if rng.random() < 0.03:
        url = rng.choice([' ', '\t', '\n', '\x1c']) + url
    return url


def _user_id_value(rng):
    roll = rng.random()
    if roll < 0.30:
        return rng.randrange(1, 1_000_000)
    if roll < 0.45:
        first = rng.choice('123456789')
        return first + ''.join(rng.choice('0123456789') for _ in range(rng.randint(0, 18)))
    if roll < 0.55:
        return rng.choice(['0', '0123', '', '12345678901234567890', 'abc', '12a3',
                           ' 123', '123 ', '١٢٣', '123\n', '-5', '9999999999999999999'])
    if roll < 0.65:
        digits = rng.randint(19, 30)
        return rng.randrange(10 ** (digits - 1), 10 ** digits)
    if roll < 0.75:
        return rng.choice([1.5, 100.0, 0.0, -3.25])
    if roll < 0.85:
        return rng.choice([True, False, None, [1, 2], {'n': 1}])
    return rng.randrange(10 ** 18, 10 ** 19)


_EXOTIC_PAYLOADS = [
    b'{"x": NaN}', b'{"x": Infinity}', b'{"x": -Infinity}', b'{"x": 1e400}',
    b'{"x": 123456789012345678901234567890}', b'{"x": "\\ud800"}',
    b'\xef\xbb\xbf{"x": 1}', b'{"x": 1, "x": 2}', b'{"x": }', b'not json',
    b'\xff\xfe{}', b'', b'[1, 2, 3]', b'"just a string"', b'42', b'true',
    b'null', b'{"x": [1, {"y": [true, null, 1.5]}]}', b'{"x": 1.5e-10}',
    b'{"x": 100.0}', b'{"x":1} trailing',
]


def _payload_bytes(rng, *, bias_user):
    if bias_user and rng.random() < 0.06:
        return rng.choice([
            b'{"_user_id": 123, "x": NaN}',
            b'{"user": 456, "x": Infinity}',
            b'{"_user_id": 123, "x": 1e400}',
        ])
    user_prob = 0.75 if bias_user else 0.35
    if rng.random() < user_prob:
        payload = {rng.choice(['_user_id', 'user']): _user_id_value(rng)}
        if rng.random() < 0.3:
            payload[rng.choice(['x', 'iat', 'exp'])] = rng.choice([123, 'abc', [1, 2], {'n': 1}])
        return json.dumps(payload).encode('utf-8')
    roll = rng.random()
    if roll < 0.55:
        return rng.choice(_EXOTIC_PAYLOADS)
    if roll < 0.7:
        return json.dumps(rng.choice([
            {'x': rng.randrange(-1000, 1000)}, [rng.randrange(10), 's', None],
            'plain', rng.randrange(10 ** 20, 10 ** 30), 1.25,
        ])).encode('utf-8')
    return bytes(rng.randrange(256) for _ in range(rng.randint(1, 16)))


def _mutate_segment(rng, segment):
    for _ in range(rng.randint(0, 2)):
        op = rng.random()
        if op < 0.3:
            segment = segment.rstrip('=')
        elif op < 0.45:
            segment += '=' * rng.randint(1, 3)
        elif op < 0.7 and segment:
            position = rng.randrange(len(segment))
            segment = segment[:position] + rng.choice('!@$%^&*()-_+/') + segment[position + 1:]
        elif op < 0.85 and segment:
            segment = segment[:rng.randrange(len(segment))]
        elif segment:
            position = rng.randrange(len(segment))
            segment = segment[:position] + segment[position + 1:]
    return segment


def _gen_cookie_value(rng, *, bias_user=False):
    if rng.random() < 0.04:
        return rng.choice(['', '.', '..', 'abc', '====', 'YQ', 'YQ==', 'YQ==YQ==',
                           'éé', 'a.b.c', '.YQ', 'YQ.', '....', 'e30.sig'])
    compressed = rng.random() < 0.22
    raw = _payload_bytes(rng, bias_user=bias_user)
    if compressed:
        data = zlib.compress(raw)
        damage = rng.random()
        if damage < 0.15:
            data = data[:rng.randrange(2, len(data))] if len(data) > 2 else data
        elif damage < 0.25:
            data = data[:-1] + bytes([data[-1] ^ 0xFF]) if data else data
    else:
        data = raw
    encode = base64.urlsafe_b64encode if rng.random() < 0.85 else base64.b64encode
    segment = _mutate_segment(rng, encode(data).decode('ascii'))
    value = ('.' if compressed else '') + segment
    if rng.random() < 0.35:
        suffix = encode(zlib.compress(b'timestamp')).decode('ascii') if rng.random() < 0.5 else 'sig'
        value += '.' + suffix
        if rng.random() < 0.3:
            value += '.extra'
    return value


def generate_cases(seed, n_per_function):
    """Deterministic case lists per function for one seed and count."""
    rng = random.Random(seed)
    cases = {function: [] for function in FUNCTIONS}
    for _ in range(n_per_function):
        cases['cwa_cookie_user'].append({
            'name': rng.choice(['session', 'session', 'session', 'remember_token',
                                'user', 'Session', 'SESSION', '']),
            'value': _gen_cookie_value(rng, bias_user=True),
        })
    for _ in range(n_per_function):
        cases['signed_cookie_payload'].append(_gen_cookie_value(rng))
    for _ in range(n_per_function):
        cases['authority_identity'].append(_gen_authority_url(rng))
    for _ in range(n_per_function):
        cases['python_float'].append(_gen_float_text(rng))
    for _ in range(n_per_function):
        cases['python_int'].append(_gen_int_text(rng))
    return cases


class RustDriver:
    """Persistent ``differential`` example process, one line per request."""

    def __init__(self, binary):
        self._process = subprocess.Popen(
            [str(Path(binary).resolve(strict=True))],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            text=True, encoding='utf-8',
        )

    def close(self):
        if self._process.poll() is None:
            self._process.stdin.close()
            self._process.wait(timeout=30)
        self._process.stdout.close()

    def outcome(self, function, case):
        request = json.dumps({'fn': function, 'input': case},
                             ensure_ascii=True, separators=(',', ':'))
        self._process.stdin.write(request + '\n')
        self._process.stdin.flush()
        line = self._process.stdout.readline()
        if not line:
            raise RuntimeError('differential binary ended early')
        reply = json.loads(line)
        if 'error' in reply:
            return 'error'
        value = reply['ok']
        if function == 'signed_cookie_payload':
            return 'null' if value is None else _json_canon(value)
        if function == 'python_float':
            return 'null' if value is None else 'f' + value
        if function == 'python_int':
            return 'null' if value is None else 'i' + str(value)
        return _string_canon(value)


def find_mismatches(seed, n_per_function, binary):
    """Run generated cases on both sides; return (mismatches, total)."""
    cases = generate_cases(seed, n_per_function)
    flat = [(function, case) for function in FUNCTIONS for case in cases[function]]
    mismatches = []
    driver = RustDriver(binary)
    try:
        with reference_source() as root:
            reference = _import_reference(root)
            for function, case in flat:
                python = _python_outcome(reference, function, case)
                rust = driver.outcome(function, case)
                if python != rust:
                    mismatches.append({'fn': function, 'input': case,
                                       'python': python, 'rust': rust})
    finally:
        driver.close()
    return mismatches, len(flat)


def _shrunk_case_text(function, case):
    if function == 'cwa_cookie_user':
        return case['value']
    return case


def _with_shrunk_text(function, case, text):
    if function == 'cwa_cookie_user':
        return {'name': case['name'], 'value': text}
    return text


def shrink_mismatches(mismatches, binary):
    """Greedily delete characters while both outcomes stay byte-identical.

    Preserving the exact outcome pair keeps each minimal input inside the
    divergence class of its generated input instead of collapsing every
    authority rejection to the empty string.
    """
    driver = RustDriver(binary)
    shrunk = []
    try:
        with reference_source() as root:
            reference = _import_reference(root)

            def same_pair(function, case, pair):
                return (_python_outcome(reference, function, case),
                        driver.outcome(function, case)) == pair

            for record in mismatches:
                function = record['fn']
                case = record['input']
                pair = (record['python'], record['rust'])
                text = _shrunk_case_text(function, case)
                for _ in range(4):
                    changed = False
                    index = 0
                    while index < len(text):
                        trial = text[:index] + text[index + 1:]
                        if same_pair(function, _with_shrunk_text(function, case, trial), pair):
                            text = trial
                            changed = True
                        else:
                            index += 1
                    if not changed:
                        break
                minimal = _with_shrunk_text(function, case, text)
                shrunk.append({'fn': function, 'input': minimal,
                               'python': _python_outcome(reference, function, minimal),
                               'rust': driver.outcome(function, minimal)})
    finally:
        driver.close()
    return shrunk


def ensure_binary(requested=None):
    """Locate the differential example, building it with cargo if needed."""
    if requested:
        return Path(requested).resolve(strict=True)
    runtime = ROOT / 'rust-runtime'
    for profile in ('debug', 'release'):
        candidate = runtime / 'target' / profile / 'examples' / 'differential'
        if candidate.is_file():
            return candidate
    subprocess.run(['cargo', 'build', '--locked', '--example', 'differential'],
                   cwd=runtime, check=True, timeout=900)
    return runtime / 'target' / 'debug' / 'examples' / 'differential'


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--seed', type=int, default=DEFAULT_SEED)
    parser.add_argument('--n', type=int, default=DEFAULT_N,
                        help='generated inputs per function (default %(default)s)')
    parser.add_argument('--binary', help='path to the differential example binary')
    parser.add_argument('--no-shrink', action='store_true',
                        help='report generated inputs instead of char-deletion minima')
    args = parser.parse_args(argv)
    binary = ensure_binary(args.binary)
    mismatches, total = find_mismatches(args.seed, args.n, binary)
    if not args.no_shrink and mismatches:
        mismatches = shrink_mismatches(mismatches, binary)
    counts = {function: 0 for function in FUNCTIONS}
    for record in mismatches:
        counts[record['fn']] += 1
    print(f'seed={args.seed} n_per_function={args.n} total={total} '
          f'mismatches={len(mismatches)} by_function={json.dumps(counts, sort_keys=True)}')
    for record in mismatches:
        print(json.dumps(record, ensure_ascii=True, sort_keys=True))
    return 1 if mismatches else 0


if __name__ == '__main__':
    sys.exit(main())
