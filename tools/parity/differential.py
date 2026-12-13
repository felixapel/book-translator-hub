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
  ``persistence::authority_identity``, both pure ``urlsplit`` views;
  both-sides-reject counts as agreement.
* ``python_float`` / ``python_int``: ``config::python_float`` /
  ``config::python_int`` vs the builtin ``float(text)`` / ``int(text, 10)``
  operations named in their docstrings (the core of
  ``reader_session._positive_float`` and ``envconfig`` parsing). A raised
  ``ValueError`` corresponds to the Rust ``None``.
* ``simple_cookie``: ``cookies::simple_cookie`` vs a fresh
  ``http.cookies.SimpleCookie().load(raw)``; the outcome is the
  insertion-ordered ``(name, morsel.coded_value)`` pairs the
  reference observes, and a raised ``CookieError`` is ``error``.
* ``reader_cookie_header``: ``cookies::reader_cookie_header`` vs
  ``reader_session._parse_cookie_header`` (a raised
  ``BrokerRejected`` is ``error``).
* ``cwa_selected_cookies``: ``cookies::selected_simple_cookies``
  with the default configured names ``session,remember_token``
  (the ``auth`` ``BT_CWA_AUTH_COOKIE_NAMES`` default), rendered as
  the ``("; ".join, "\\0".join)`` pair ``auth._selected_cookies``
  returns (invoked unbound on a stub carrying only those names).
* ``reader_selected_cookies``: ``cookies::ordered_cookie_header``
  over ``reader_cookie_header`` for the reader-session name sets
  in ``reader_session._credentials``: the CWA ordered header
  (``session``, ``remember_token``) and the Kavita base header
  (``.AspNetCore.Cookies``), each ``null`` when absent. The
  prior-plugin-cookie pop and the chunk-set validation in
  ``_credentials`` are outside this pure selection, so the harness
  reimplements only the ordered-join lines of ``_credentials``
  instead of calling it: ``_credentials`` returns just its own
  ``reader_type`` credential (one header, not the pair compared
  here) and interleaves the prior-cookie pop, Authorization/Bearer
  handling and Kavita chunk-set validation, none of which the Rust
  example's ``ordered_cookie_header`` call implements; invoking it
  would compare a wider contract than the pure selection.
* ``cookie_name_ok``: ``cookies::cookie_name_ok`` vs
  ``proxy.header_contract.COOKIE_NAME_RE.fullmatch``.
* URL, origin and proxy-trust validation (accept/reject, exact error
  message and normalized value): ``auth._validate_http_url`` /
  ``reader_session._validate_auth_url`` / ``reader_session._clean_origin``
  / ``server._validate_cors_origin`` / ``server._configured_cors_origins``
  / ``server._configured_public_origin`` / ``translator`` provider
  endpoints / ``proxy.render_config`` base URL and header name /
  ``proxy.edge_trust`` / ``proxy.header_contract`` / ``hub_runtime._origin``
  against the candidate's ``AuthSettings``/``BrokerSettings``/``Config``
  parsing, ``config::cors_origin``, ``provider_from_config``,
  ``proxy_config`` and ``hub`` validators. ``translator`` DNS resolution
  for custom endpoints is stubbed to one synthetic public address (no
  network); ``server`` trusted-proxy validation is the exact
  ``ipaddress.ip_network(item, strict=False)`` call its import applies.
  ``cors_origin``/``trusted_proxies`` reject in Rust with the bare setting
  name (the candidate's M1 convention), so only their accept/reject
  decision and normalized value are compared; every other rejection
  compares the exact message.

Outcomes are canonicalized before comparison (floats by exact bits, JSON
payloads by a tagged encoding), so representation differences alone never
count as mismatches.

Generators emit a substantial single-defect share per function: an
exactly-valid shape with exactly one aspect mutated (path, port,
mask/prefix, host character, scheme, IPv6 zone, query/fragment marker,
cookie separator, ...), so a one-clause regression in the candidate still
diverges at the pinned seed and N. Cookie payloads also carry raw JSON
with duplicated lookup keys (``_user_id``/``user``), which ``json.dumps``
of a dict cannot emit.
"""
from __future__ import annotations

import argparse
import base64
from http.cookies import CookieError, SimpleCookie
import ipaddress
import json
import os
import random
import struct
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path

from tools.parity.source import ROOT, reference_source

FUNCTIONS = (
    'cwa_cookie_user',
    'signed_cookie_payload',
    'authority_identity',
    'python_float',
    'python_int',
    'simple_cookie',
    'reader_cookie_header',
    'cwa_selected_cookies',
    'reader_selected_cookies',
    'cookie_name_ok',
    'cwa_auth_url',
    'reader_auth_url',
    'public_origin_reader',
    'public_origin_server',
    'cors_origin',
    'cors_origins',
    'trusted_proxies',
    'custom_endpoint',
    'local_url',
    'edge_trusted_proxies',
    'identity_header',
    'identity_header_proxy',
    'reader_upstream_base',
    'hub_origin',
)
DEFAULT_SEED = 20261209
DEFAULT_N = 300

_REFERENCE_MODULES = (
    'reader_session', 'deadline_http', 'btctl_core', 'auth', 'translator',
    'server', 'hub_runtime', 'proxy', 'proxy.header_contract',
    'proxy.edge_trust', 'proxy.render_config',
    # Transitive frozen imports of the modules above: server imports
    # cache, epub_export, feedback, glossary and work_budget;
    # auth/translator import singleflight and (transitively) envconfig;
    # feedback/glossary import cache and envconfig. Listing them keeps
    # the eviction below from leaving a stale copy of any of them bound
    # to an earlier extraction.
    'cache', 'envconfig', 'epub_export', 'feedback', 'glossary',
    'singleflight', 'work_budget',
)

# Default configured names: auth BT_CWA_AUTH_COOKIE_NAMES and the
# reader_session._credentials CWA list; the Kavita base is its
# _KAVITA_COOKIE constant.
_CWA_COOKIE_NAMES = ('session', 'remember_token')
_KAVITA_COOKIE_NAME = '.AspNetCore.Cookies'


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


def _under_root(path, root):
    return bool(path) and Path(path).resolve().is_relative_to(root)


def _import_reference(root):
    """Import the reference modules from the materialised frozen tree only.

    ``server`` computes settings at import time, so the environment is
    pinned to synthetic values (token mode, a scratch cache directory)
    for the import and restored afterwards. ``translator`` custom-endpoint
    DNS is stubbed to one synthetic public address: the resolver is the
    environment, not the validation logic under comparison.
    """
    root = Path(root).resolve()
    # Evict unconditionally, namespace package included: gating eviction
    # on __file__ lets a module seeded in sys.modules with a doctored
    # __file__ under the frozen root survive and shadow the archive.
    for name in _REFERENCE_MODULES:
        sys.modules.pop(name, None)
    sys.modules.pop('proxy', None)
    saved = {}
    for name in ('BT_API_TOKEN', 'BT_CACHE_DIR', 'BT_TRUSTED_PROXIES',
                 'BT_ALLOWED_ORIGINS', 'BT_PUBLIC_ORIGIN', 'BT_AUTH_MODE',
                 'BT_CANDIDATE_AUTH'):
        saved[name] = os.environ.pop(name, None)
    os.environ['BT_API_TOKEN'] = 'synthetic-differential-token'
    os.environ['BT_CACHE_DIR'] = tempfile.mkdtemp(prefix='bth-differential-cache-')
    sys.path.insert(0, str(root))
    try:
        import auth
        import hub_runtime
        import reader_session
        from proxy.header_contract import COOKIE_NAME_RE
        import server
        import translator
        from proxy import edge_trust, header_contract, render_config
    finally:
        sys.path.remove(str(root))
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
    # _selected_cookies reads only self._cookie_names from the instance;
    # a bare instance carrying the default names runs the exact
    # reference selection without constructing a full authenticator.
    authenticator = auth.RequestAuthenticator.__new__(auth.RequestAuthenticator)
    authenticator._cookie_names = _CWA_COOKIE_NAMES
    translator._bounded_getaddrinfo = (
        lambda hostname, port, budget=None: [(2, 1, 6, '', ('93.184.216.34', port or 443))]
    )
    reference = {
        'cwa_cookie_user': reader_session._cwa_cookie_user,
        'signed_cookie_payload': reader_session._signed_cookie_payload,
        'authority_identity': reader_session._authority_identity,
        'parse_cookie_header': reader_session._parse_cookie_header,
        'broker_rejected': reader_session.BrokerRejected,
        'auth_rejected': auth.AuthRejected,
        'selected_cookies': authenticator._selected_cookies,
        'cookie_name_re': COOKIE_NAME_RE,
        'cwa_validate_http_url': auth._validate_http_url,
        'reader_validate_auth_url': reader_session._validate_auth_url,
        'clean_origin': reader_session._clean_origin,
        'cors_validate': server._validate_cors_origin,
        'cors_configure': server._configured_cors_origins,
        'public_configure': server._configured_public_origin,
        'custom_validate': translator._validate_custom_endpoint,
        'provider_spec': translator._provider_spec,
        'translator_module': translator,
        'hub_origin': hub_runtime._origin,
        'render_base_url': render_config._validated_base_url,
        'render_header_name': render_config._validated_header_name,
        'edge_trusted': edge_trust.parse_edge_trusted_proxies,
        'identity_header_validate': header_contract.validate_reader_identity_header,
    }
    # Every loaded frozen module must resolve inside the verified archive
    # tree, and every reference callable must be the very object its
    # freshly imported module defines: a stale in-process import from
    # another checkout must fail loudly instead of silently comparing
    # against the wrong reference. The compiled COOKIE_NAME_RE pattern
    # is a re.Pattern instance: it carries no __module__ naming
    # proxy.header_contract (the type lives in re), which is why the old
    # callable loop silently skipped it; attribute identity on the
    # asserted module covers it instead. The namespace package proxy has
    # no __file__ (and its __path__ is recomputed from sys.path, which no
    # longer holds the frozen root here), so it is covered through its
    # asserted submodules.
    for name in _REFERENCE_MODULES:
        module = sys.modules.get(name)
        if module is None:
            continue
        loaded = getattr(module, '__file__', None)
        if loaded is None:
            continue
        if not _under_root(loaded, root):
            raise RuntimeError(f'reference module escaped the frozen tree: {name}')
    if reference['translator_module'] is not sys.modules.get('translator'):
        raise RuntimeError('reference translator module identity mismatch')
    identity_checks = {
        'cwa_cookie_user': ('reader_session', '_cwa_cookie_user'),
        'signed_cookie_payload': ('reader_session', '_signed_cookie_payload'),
        'authority_identity': ('reader_session', '_authority_identity'),
        'parse_cookie_header': ('reader_session', '_parse_cookie_header'),
        'broker_rejected': ('reader_session', 'BrokerRejected'),
        'auth_rejected': ('auth', 'AuthRejected'),
        'selected_cookies': ('auth', 'RequestAuthenticator._selected_cookies'),
        'cookie_name_re': ('proxy.header_contract', 'COOKIE_NAME_RE'),
        'cwa_validate_http_url': ('auth', '_validate_http_url'),
        'reader_validate_auth_url': ('reader_session', '_validate_auth_url'),
        'clean_origin': ('reader_session', '_clean_origin'),
        'cors_validate': ('server', '_validate_cors_origin'),
        'cors_configure': ('server', '_configured_cors_origins'),
        'public_configure': ('server', '_configured_public_origin'),
        'custom_validate': ('translator', '_validate_custom_endpoint'),
        'provider_spec': ('translator', '_provider_spec'),
        'hub_origin': ('hub_runtime', '_origin'),
        'render_base_url': ('proxy.render_config', '_validated_base_url'),
        'render_header_name': ('proxy.render_config', '_validated_header_name'),
        'edge_trusted': ('proxy.edge_trust', 'parse_edge_trusted_proxies'),
        'identity_header_validate': (
            'proxy.header_contract', 'validate_reader_identity_header'),
    }
    for ref_name, (module_name, attr) in identity_checks.items():
        expected = sys.modules.get(module_name)
        for part in attr.split('.'):
            expected = getattr(expected, part)
        # selected_cookies is a bound method; compare its underlying
        # function, not the per-instance method object.
        actual = getattr(reference[ref_name], '__func__', reference[ref_name])
        if actual is not expected:
            raise RuntimeError(f'reference callable identity mismatch: {ref_name}')
    return reference


def _err_canon(exc):
    return 'err:' + str(exc)


def _ok_canon(value):
    return json.dumps(value, ensure_ascii=True)


def _python_outcome(reference, function, case):
    if function == 'cwa_cookie_user':
        return _string_canon(reference[function](case['name'], case['value']))
    if function == 'signed_cookie_payload':
        result = reference[function](case)
        return 'null' if result is None else _json_canon(result)
    if function == 'authority_identity':
        # _authority_identity is a bare urlsplit view: rejection is exactly
        # the ValueError urlsplit/.port raises. Anything else is a harness
        # or reference crash and must fail the run, not read as agreement.
        try:
            return json.dumps(reference[function](case), ensure_ascii=True)
        except ValueError:
            return 'error'
    if function == 'simple_cookie':
        parsed = SimpleCookie()
        try:
            parsed.load(case)
        except CookieError:
            return 'error'
        return _string_canon([[name, morsel.coded_value]
                               for name, morsel in parsed.items()])
    if function == 'reader_cookie_header':
        try:
            parsed = reference['parse_cookie_header'](case)
        except reference['broker_rejected']:
            return 'error'
        return _string_canon([[name, value] for name, value in parsed.items()])
    if function == 'cwa_selected_cookies':
        try:
            header, canonical = reference['selected_cookies']({'Cookie': case})
        except reference['auth_rejected']:
            return 'error'
        return _string_canon([header, canonical])
    if function == 'reader_selected_cookies':
        try:
            parsed = reference['parse_cookie_header'](case)
        except reference['broker_rejected']:
            return 'error'
        cwa = '; '.join(f'{name}={parsed[name]}'
                        for name in _CWA_COOKIE_NAMES if name in parsed) or None
        kavita = (f'{_KAVITA_COOKIE_NAME}={parsed[_KAVITA_COOKIE_NAME]}'
                  if _KAVITA_COOKIE_NAME in parsed else None)
        return _string_canon([cwa, kavita])
    if function == 'cookie_name_ok':
        return _string_canon(reference['cookie_name_re'].fullmatch(case) is not None)
    if function == 'python_float':
        try:
            return _float_canon(float(case))
        except ValueError:
            return 'null'
    if function == 'python_int':
        try:
            return 'i' + str(int(case, 10))
        except ValueError:
            return 'null'
    if function == 'cwa_auth_url':
        try:
            return _ok_canon(reference['cwa_validate_http_url'](case))
        except Exception as exc:
            return _err_canon(exc)
    if function == 'reader_auth_url':
        try:
            return _ok_canon(reference['reader_validate_auth_url'](case['type'], case['url']))
        except Exception as exc:
            return _err_canon(exc)
    if function == 'public_origin_reader':
        try:
            normalized, secure = reference['clean_origin'](case)
            return _ok_canon([normalized, secure])
        except Exception as exc:
            return _err_canon(exc)
    if function == 'public_origin_server':
        try:
            return _ok_canon(reference['public_configure'](case))
        except Exception as exc:
            return _err_canon(exc)
    if function == 'cors_origin':
        # _validate_cors_origin rejects only with ValueError (the
        # urlsplit/.port ValueError is re-raised as one).
        try:
            return _ok_canon(reference['cors_validate'](case))
        except ValueError:
            return 'error'
    if function == 'cors_origins':
        try:
            return _ok_canon(sorted(reference['cors_configure'](case)))
        except ValueError:
            return 'error'
    if function == 'trusted_proxies':
        # The exact validation server.py applies at import to each item;
        # ip_network rejects only with ValueError subclasses.
        try:
            items = {item.strip() for item in case.split(',') if item.strip()}
            for item in items:
                ipaddress.ip_network(item, strict=False)
            return _ok_canon(sorted(items))
        except ValueError:
            return 'error'
    if function == 'custom_endpoint':
        try:
            return _ok_canon(reference['custom_validate'](case))
        except Exception as exc:
            return _err_canon(exc)
    if function == 'local_url':
        translator = reference['translator_module']
        translator.PROVIDER_ENDPOINTS['local'] = (case, 'openai')
        try:
            return _ok_canon(reference['provider_spec']('local').endpoint)
        except Exception as exc:
            return _err_canon(exc)
    if function == 'edge_trusted_proxies':
        try:
            return _ok_canon(list(reference['edge_trusted'](case)))
        except Exception as exc:
            return _err_canon(exc)
    if function == 'identity_header':
        try:
            return _ok_canon(reference['identity_header_validate'](case))
        except Exception as exc:
            return _err_canon(exc)
    if function == 'identity_header_proxy':
        try:
            return _ok_canon(reference['render_header_name'](
                {'BT_CWA_IDENTITY_HEADER': case}, 'BT_CWA_IDENTITY_HEADER'))
        except Exception as exc:
            return _err_canon(exc)
    if function == 'reader_upstream_base':
        try:
            url, scheme, netloc = reference['render_base_url'](
                {'BT_PUBLIC_ORIGIN': case}, 'BT_PUBLIC_ORIGIN')
            return _ok_canon([url, scheme, netloc])
        except Exception as exc:
            return _err_canon(exc)
    if function == 'hub_origin':
        try:
            return _ok_canon(reference['hub_origin'](
                {'BT_PUBLIC_ORIGIN': case['url']}, 'BT_PUBLIC_ORIGIN',
                upstream_port=8083 if case['up'] else None))
        except Exception as exc:
            return _err_canon(exc)
    raise RuntimeError(f'unknown differential function: {function}')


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


_HOST_POOL = [
    'example.com', 'EXAMPLE.com', 'books.example.test', 'calibre-web', 'kavita',
    'localhost', 'LOCALHOST', 'a.b.c.example', 'münchen.example', 'MÜNCHEN.example',
    'bücher.example', 'xn--bcher-kva.example', 'my_host.example', 'host_name',
    'example.com.', 'a..b', '-bad.example', 'bad-.example', 'a_b.example',
    '127.1', '2130706433', '0x7f000001', '0177.0.0.1', '127.000.0.1', '1.2.3.4.5',
    '999.1.1.1', '256.0.0.1', '1.2.3', '℀ost.example', '℁ost.example',
    'ｅxample.com', '／.example', 'a＠b.example', 'ho st.example', 'ho\x01st.example',
    'İ.example', 'ΣΣ.example', 'straße.example', '%65xample.com', 'exam%ple.com',
    'a^b.example', 'a|b.example', 'a;b.example', 'a<b.example', '', '-',
    'a' * 70 + '.example', 'host.example..', '.example.com', 'example.c\u200bom',
]
_IPV4_POOL = [
    '127.0.0.1', '127.0.0.2', '10.0.0.1', '192.168.1.1', '172.16.0.5', '0.0.0.0',
    '255.255.255.255', '8.8.8.8', '93.184.216.34', '192.0.2.1', '198.51.100.1',
    '203.0.113.1', '100.64.0.1', '169.254.1.1', '224.0.0.1', '192.0.0.9',
    '192.0.0.1', '198.18.0.1', '240.0.0.1', '010.0.0.1', '01.2.3.4', '1.2.3.04',
    '127.0.0.1.', '0x7f.0.0.1',
]
_IPV6_POOL = [
    '[::1]', '[0:0:0:0:0:0:0:1]', '[::]', '[2001:DB8::7]', '[2001:db8::1]',
    '[2606:4700:4700::1111]', '[fe80::1]', '[fe80::1%25eth0]', '[fe80::1%eth0]',
    '[fe80::1%25ETH0]', '[::ffff:127.0.0.1]', '[::ffff:8.8.8.8]',
    '[::ffff:7f00:1]', '[::ffff:0a00:1]', '[1::2::3]', '[1:2:3:4:5:6:7:8:9]',
    '[:::]', '[v1.fe80::a+en]', '[vF.fe80::a+en]', '[v1.x]', '[127.0.0.1]',
    '[abc]', '[]', '[::ffff:0102:0304]', '[2001:0db8:0000:0000:0000:ff00:0042:8329]',
]
_PORT_POOL = ['', ':0', ':00', ':00080', ':80', ':443', ':8083', ':5000', ':65535',
             ':65536', ':99999', ':123456', ':+80', ':-1', ':8o', ':80x', ':',
             ':80:90', ':٤٤٣', ': 80']
_SCHEME_POOL = ['http', 'https', 'http', 'https', 'HTTP', 'Http', 'HtTp', 'HTTPS',
               'ftp', 'ws', '', 'http+x', 'h ttp']
_USERINFO_POOL = ['', '', '', '', 'user@', 'user:pass@', '@', ':pass@', 'u:p@q@']
_WHITESPACE_ENDS = ['', '', '', ' ', '\t', '\n', '\r', '\x1c', '\xa0', '\x00', '\x7f']


def _gen_host(rng):
    roll = rng.random()
    if roll < 0.45:
        return rng.choice(_HOST_POOL)
    if roll < 0.70:
        return rng.choice(_IPV4_POOL)
    return rng.choice(_IPV6_POOL)


def _gen_url_like(rng, paths, *, path_bias=0.6):
    scheme = rng.choice(_SCHEME_POOL)
    userinfo = rng.choice(_USERINFO_POOL)
    host = _gen_host(rng)
    port = rng.choice(_PORT_POOL)
    path = paths[0] if rng.random() < path_bias else rng.choice(paths[1:])
    query = rng.choice(['', '', '', '', '?x=1', '?'])
    fragment = rng.choice(['', '', '', '', '#f', '#'])
    form = rng.random()
    if form < 0.05:
        url = f'{scheme}:{host}{port}{path}'
    elif form < 0.09:
        url = f'//{userinfo}{host}{port}{path}'
    else:
        url = f'{scheme}://{userinfo}{host}{port}{path}{query}{fragment}'
    if rng.random() < 0.05 and len(url) > 2:
        at = rng.randrange(len(url))
        url = url[:at] + rng.choice(['\t', '\r', '\n']) + url[at:]
    return rng.choice(_WHITESPACE_ENDS) + url + rng.choice(_WHITESPACE_ENDS)


# Spellings the origin validators accept verbatim (scheme://host[:port],
# no path/query/fragment/userinfo): IDN and trailing-dot hosts, IPv4 and
# bracketed-IPv6 hosts, explicit default ports. _gen_origin_like draws
# from this pool a substantial fraction of the time so the pinned gate
# exercises accepted origins, not only rejections (public_origin_reader
# accepts only the ASCII https-or-loopback subset).
_VALID_ORIGINS = [
    'https://example.com', 'https://books.example.test', 'https://calibre-web',
    'https://example.com.', 'https://EXAMPLE.COM', 'https://münchen.example',
    'https://xn--mnchen-3ya.example', 'https://8.8.8.8', 'https://93.184.216.34:8443',
    'https://127.0.0.1:8083', 'http://127.0.0.1:8083', 'http://localhost:5000',
    'https://[2001:db8::1]', 'https://[2606:4700:4700::1111]:8443',
    'https://[::1]:8083', 'http://[::1]:8083', 'https://a.b.c.example',
    'https://sub.example.co.uk:443', 'http://example.com', 'https://example.com:443',
]


def _gen_origin_like(rng):
    if rng.random() < 0.55:
        return rng.choice(_VALID_ORIGINS)
    return _gen_url_like(
        rng, ['', '', '/', '//', '/path', '/%', '/ü'], path_bias=0.85)


def _gen_cwa_auth_url(rng):
    if rng.random() < 0.45:
        scheme = rng.choice(['https', 'https', 'http'])
        host = rng.choice(['example.com', 'calibre-web', '127.0.0.1',
                           'münchen.example', '[2001:db8::1]', 'books.example.test'])
        port = rng.choice(['', '', ':8083', ':443'])
        return f'{scheme}://{host}{port}/ajax/emailstat'
    return _gen_url_like(
        rng,
        ['/ajax/emailstat', '/ajax/emailstat/', '/AJAX/emailstat',
         '/ajax/%65mailstat', '/ping', '', '/', '//ajax/emailstat',
         '/ajax/emailstat;x', '/ajax/emailstat\\', '/./ajax/emailstat'],
    )


def _gen_reader_auth_case(rng):
    reader_type = 'kavita' if rng.random() < 0.35 else 'cwa'
    exact = '/api/Account' if reader_type == 'kavita' else '/ajax/emailstat'
    if rng.random() < 0.45:
        scheme = rng.choice(['https', 'https', 'http'])
        host = rng.choice(['example.com', 'kavita', '127.0.0.1',
                           'münchen.example', '[2001:db8::1]', 'books.example.test'])
        port = rng.choice(['', '', ':5000', ':8083', ':443'])
        return {'type': reader_type, 'url': f'{scheme}://{host}{port}{exact}'}
    other = '/ajax/emailstat' if reader_type == 'kavita' else '/api/Account'
    url = _gen_url_like(
        rng, [exact, other, exact + '/', exact.lower(), '/api/account', '', '/'])
    return {'type': reader_type, 'url': url}


def _gen_provider_url(rng, *, https_bias):
    if rng.random() < 0.45:
        # Exactly-valid shapes: custom endpoints (https_bias) take https
        # with a public literal or a (stubbed-DNS) name; local endpoints
        # also take http and loopback hosts. Path is always exact.
        if https_bias:
            scheme = 'https'
            host = rng.choice(['example.com', '8.8.8.8', '93.184.216.34',
                               '[2606:4700:4700::1111]', 'münchen.example',
                               'books.example.test'])
        else:
            scheme = rng.choice(['http', 'https'])
            host = rng.choice(['127.0.0.1', 'localhost', 'example.com',
                               '[::1]', '8.8.8.8'])
        port = rng.choice(['', '', ':8443', ':1234'])
        return f'{scheme}://{host}{port}/v1/chat/completions'
    schemes = ['https'] * 8 + ['http'] * 2 if https_bias else ['http', 'https']
    scheme = rng.choice(schemes + ['HTTP', 'ftp'])
    host = _gen_host(rng)
    port = rng.choice(_PORT_POOL)
    userinfo = rng.choice(_USERINFO_POOL)
    path = rng.choice(['/v1/chat/completions'] * 6 + [
        '/v1/chat/completions/', '/v1/chat/completion', '', '/',
        '/v1/chat/completions?x=1', '/v1/chat/completions#f'])
    query = '' if '?' in path else rng.choice(['', '', '', '?x=1'])
    fragment = '' if '#' in path else rng.choice(['', '', '', '#f'])
    if '?' in path or '#' in path:
        query = fragment = ''
        url = f'{scheme}://{userinfo}{host}{port}{path}'
    else:
        url = f'{scheme}://{userinfo}{host}{port}{path}{query}{fragment}'
    if rng.random() < 0.05 and len(url) > 2:
        at = rng.randrange(len(url))
        url = url[:at] + rng.choice(['\t', '\r', '\n']) + url[at:]
    return rng.choice(_WHITESPACE_ENDS) + url + rng.choice(_WHITESPACE_ENDS)


_VALID_PROXY_ITEMS = [
    '127.0.0.1', '10.0.0.1', '8.8.8.8', '192.168.0.0/24', '10.0.0.0/8',
    '::1', '2001:db8::1', '2001:db8::/32', 'fe80::1', '0.0.0.0/0',
]
_VALID_EDGE_ITEMS = [
    '127.0.0.1', '10.0.0.1', '192.168.1.1', '8.8.8.8', '127.0.0.1/32', '10.0.0.1/32',
]


def _gen_trusted_proxies(rng):
    if rng.random() < 0.35:
        items = [rng.choice(_VALID_PROXY_ITEMS) for _ in range(rng.randint(1, 3))]
        return rng.choice([',', ', ']).join(items)
    if rng.random() < 0.08:
        return ''
    items = []
    for _ in range(rng.randint(1, 3)):
        roll = rng.random()
        if roll < 0.45:
            item = rng.choice(_IPV4_POOL)
        elif roll < 0.70:
            item = rng.choice(_IPV6_POOL)[1:-1] if rng.random() < 0.5 else rng.choice(
                ['::1', '2001:db8::1', 'fe80::1', 'fe80::1%eth0', '::ffff:10.0.0.1'])
        elif roll < 0.85:
            item = rng.choice(['2130706433', '999.1.1.1', 'host', '1.2.3.4.5', ''])
        else:
            item = rng.choice(_HOST_POOL)
        if rng.random() < 0.6:
            item += '/' + rng.choice(
                ['32', '24', '0', '128', '129', '255.255.255.0', '0.0.0.255',
                 '032', '033', '-1', 'abc', '', '3a'])
        items.append(item)
    text = rng.choice([',', ',', ', ']).join(items)
    if rng.random() < 0.05:
        text = text + ','
    return text


def _gen_edge_trusted_proxies(rng):
    if rng.random() < 0.35:
        items = [rng.choice(_VALID_EDGE_ITEMS) for _ in range(rng.randint(1, 3))]
        return ', '.join(items)
    if rng.random() < 0.03:
        return ', '.join(f'10.0.0.{n}' for n in range(1, 34))
    if rng.random() < 0.05:
        return ''
    items = []
    for _ in range(rng.randint(1, 3)):
        item = rng.choice([
            rng.choice(_IPV4_POOL), '127.0.0.1', '10.0.0.1', '8.8.8.8',
            '::1', '2001:db8::1', 'host', '', '010.0.0.1'])
        if rng.random() < 0.5:
            item += '/' + rng.choice(['32', '24', '0', '128', 'abc', ''])
        items.append(item)
    text = rng.choice([',', ', ']).join(items)
    if rng.random() < 0.05:
        text = ' ' + text
    return text


_HEADER_POOL = [
    'Remote-User', 'X-Custom-1', 'a', '9abc', 'A' * 64, 'A' * 65, '', '-abc',
    'abc-', 'a_b', 'a b', 'a/b', 'éabc', 'host', 'HOST', 'Authorization',
    'x-forwarded-for', 'X-BT-Subject', 'cookie', 'a..b', 'a:b', ' x', 'x ',
    'a\tb', 'a\x7fb', 'user-agent', 'X-Authentik-Uid', 'transfer-encoding',
]


# Names validate_reader_identity_header (and, through it, the proxy
# header-name validator) accepts: bounded ASCII token, not proxy-managed.
_VALID_HEADER_NAMES = [
    'Remote-User', 'X-Custom-1', 'X-Auth', 'X-Reader-Id', 'a', 'abc',
    'X9-Test', 'X-Custom-Header-2',
]


def _gen_header(rng):
    if rng.random() < 0.45:
        return rng.choice(_VALID_HEADER_NAMES)
    if rng.random() < 0.75:
        return rng.choice(_HEADER_POOL)
    first = rng.choice('abcXYZ09-_ é')
    rest = ''.join(rng.choice('abXY09-_ .:é\t') for _ in range(rng.randint(0, 8)))
    return first + rest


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


def _json_escape_key(rng, key):
    """JSON string literal for ``key``, sometimes with \\uXXXX escapes.

    ``json.loads`` decodes plain and escaped spellings to the same key,
    so both must match a dict lookup (and ``CookiePayload::get``).
    """
    style = rng.random()
    if style < 0.45:
        return json.dumps(key, ensure_ascii=True)
    parts = []
    escaped_any = False
    for index, char in enumerate(key):
        if style < 0.65:
            use_escape = index == 0
        elif style < 0.85:
            use_escape = True
        else:
            use_escape = rng.random() < 0.5
        if use_escape:
            escaped_any = True
            parts.append('\\u%04X' % ord(char) if rng.random() < 0.5
                         else '\\u%04x' % ord(char))
        else:
            parts.append(char)
    if not escaped_any:
        parts[0] = '\\u%04x' % ord(key[0])
    return '"' + ''.join(parts) + '"'


def _gen_duplicate_key_payload(rng, key):
    """Raw JSON with ``key`` twice: different values/types, varied order.

    ``json.dumps`` of a dict cannot emit duplicate keys, so build the
    text directly. A decoy entry may sit before, between or after the
    pair, and either spelling may use ``\\uXXXX`` escapes. Python keeps
    the last value; a first-wins lookup diverges as soon as the values
    differ in the looked-up outcome.
    """
    valid = rng.randrange(1, 1_000_000)
    other_valid = valid + rng.randrange(1, 100_000)
    invalids = ['bad', '', '12a', '١٢٣', '0', 1.5, 100.0, True, None, [1, 2], {'n': 1}, -5]
    style = rng.random()
    if style < 0.35:
        first, last = rng.choice(invalids), valid
    elif style < 0.70:
        first, last = valid, rng.choice(invalids)
    else:
        first, last = valid, other_valid
    entries = [(key, first), (key, last)]
    if rng.random() < 0.45:
        decoy = (rng.choice(['x', 'iat', 'exp']), rng.choice([1, 'abc', None, [1]]))
        entries.insert(rng.randrange(3), decoy)
    joiner = rng.choice([', ', ',', ', '])
    text = '{' + joiner.join(
        f'{_json_escape_key(rng, entry_key)}: '
        f'{json.dumps(entry_value, ensure_ascii=True)}'
        for entry_key, entry_value in entries) + '}'
    return text.encode('utf-8')


def _payload_bytes(rng, *, bias_user):
    if bias_user and rng.random() < 0.30:
        # Duplicated name-matched keys with differing values/types: the
        # only shape that exposes a first-wins CookiePayload::get.
        return _gen_duplicate_key_payload(rng, rng.choice(['_user_id', 'user']))
    if not bias_user and rng.random() < 0.10:
        return _gen_duplicate_key_payload(
            rng, rng.choice(['_user_id', 'user', 'x']))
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


_COOKIE_REAL_NAMES = [
    'session', 'session', 'session', 'remember_token', 'remember_token',
    '.AspNetCore.Cookies', '.AspNetCore.CookiesC1', '.AspNetCore.CookiesC2',
    '.AspNetCore.CookiesC16', '__Host-bt-session', 'bt-session', 'sid', 'a', 'x',
]
_COOKIE_RESERVED_NAMES = [
    'path', 'Path', 'PATH', 'pAtH', 'expires', 'Expires', 'EXPIRES',
    'max-age', 'Max-Age', 'MAX-AGE', 'domain', 'Domain', 'secure', 'Secure',
    'httponly', 'HttpOnly', 'HTTPONLY', 'version', 'Version', 'comment',
    'samesite', 'SameSite',
]
_COOKIE_DOLLAR_NAMES = ['$Version', '$Path', '$Domain', '$', '$x', '$secure', '$Expires']
_COOKIE_ILLEGAL_NAMES = [
    'bad name', 'a/b', 'a,b', 'a"b', 'a\\b', 'sess[ion', 'k@y', '{k}', 'r[x',
    'a:b', 'a|b', 'a~b', 'a`b', 'a?b', 'a(b)', 'a<b>', 'é', 'a\xa0b', 'a\tb',
    'a\x01b', 'a\x7fb', '', ' session', 'session ', 'séssion', 'a=b', 'a;b',
]
_COOKIE_NAME_FUZZ = list('abAB09_.-') + ['é', '\xa0', '\x85', '\x01', '\x7f',
                                         '"', '\\', '/', '@', ':', '|', '\u0100',
                                         '\u2003', '\u3000', '\u2028', '\x1c']
_COOKIE_VALUE_FUZZ = list('abAB09_.-') + [
    '[', ']', '!', '#', '%', '&', "'", '*', '+', '^', '`', '~', '<', '>', '@',
    ',', ':', '/', '$', '|', '(', ')', '?', '}', '{', '=', '"', '\\', ' ',
    '\xa0', 'é', '\x85', '\x01', '\x7f', '\u0100', '\u2003', '\u3000', '\x1c',
]
_COOKIE_EQUALS = ['=', '=', '=', ' =', '= ', ' = ', '\t=\t', '  =  ', '\xa0=\xa0',
                  '\u2003=\u2003']
_COOKIE_SEPARATORS = ['; ', ';', '; ', ' ; ', ' ;', ',', ', ', ' ', '\t', ';;', '; ,', '']
_COOKIE_EXPIRES = [
    'Wed, 09 Jun 2021 10:18:14 GMT', 'Wed, 09 Jun 2021 10:18:14 GMT',
    'Wed, 9 Jun 2021 10:18:14 GMT', 'Wed, 09-Jun-2021 10:18:14 GMT',
    'Wed, 09 Jun 21 10:18:14 GMT', 'Wed, 09 Jun 2021 10:18:1 GMT',
    'Xyz, 99 FooBar 2021 99:99:99 GMT', 'Wed,09 Jun  2021 10:18:14  GMT',
]


def _gen_cookie_name(rng):
    roll = rng.random()
    if roll < 0.42:
        return rng.choice(_COOKIE_REAL_NAMES)
    if roll < 0.58:
        return rng.choice(_COOKIE_RESERVED_NAMES)
    if roll < 0.66:
        return rng.choice(_COOKIE_DOLLAR_NAMES)
    if roll < 0.74:
        return rng.choice(['a' * count for count in (63, 64, 65, 127, 128, 129)])
    if roll < 0.88:
        return rng.choice(_COOKIE_ILLEGAL_NAMES)
    return ''.join(rng.choice(_COOKIE_NAME_FUZZ) for _ in range(rng.randint(1, 8)))


def _gen_cookie_header_value(rng):
    roll = rng.random()
    if roll < 0.20:
        pieces = []
        for _ in range(rng.randint(0, 5)):
            pieces.append(rng.choice([
                'a', 'b', '\\\\', '\\"', '\\n', '\\t', '\\r', '\\a', '\\x41',
                '\\012', '\\000', '\\001', '\\040', '\\177', '\\377', '\\400',
                '\\04', '\\0', '\\99', ';', ',', '=', ' ', '\xa0', 'é',
                '\x01', '\x7f', '"', '\\', '\n', '\r',
            ]))
        quoted = '"' + ''.join(pieces)
        if rng.random() < 0.82:
            quoted += '"'
        if rng.random() < 0.12:
            quoted += rng.choice(['x', ' ', '"', '=y'])
        return quoted
    if roll < 0.28:
        return rng.choice(_COOKIE_EXPIRES)
    if roll < 0.36:
        return ''
    if roll < 0.40:
        return rng.choice(['x', 'ab', 'a=b', '==a', '.eJxyz.sig', 'éé', 'a\xa0b'])
    return ''.join(rng.choice(_COOKIE_VALUE_FUZZ) for _ in range(rng.randint(0, 8)))


def _gen_cookie_part(rng):
    part = _gen_cookie_name(rng)
    if rng.random() < 0.85:
        part += rng.choice(_COOKIE_EQUALS) + _gen_cookie_header_value(rng)
    elif rng.random() < 0.3:
        part += rng.choice([' ', '\t', ''])
    return part


def _gen_structured_cookie_header(rng):
    parts = [_gen_cookie_part(rng) for _ in range(rng.randint(1, 5))]
    header = parts[0]
    for part in parts[1:]:
        header += rng.choice(_COOKIE_SEPARATORS) + part
    if rng.random() < 0.08:
        header = rng.choice([' ', '\t', ';', ',']) + header
    if rng.random() < 0.08:
        header += rng.choice([' ', '\t', ';', ','])
    return header


def _gen_boundary_cookie_header(rng):
    roll = rng.random()
    if roll < 0.35:
        size = rng.choice([8184, 8190, 8191, 8192, 8193, 8194])
        return 'session=' + 'x' * (size - len('session='))
    if roll < 0.55:
        name = rng.choice(_COOKIE_REAL_NAMES)
        size = rng.choice([8192, 16384, 16385])
        unit = f'{name}=x; '
        header = unit * (size // len(unit))
        return (header + unit)[:size]
    if roll < 0.75:
        count = rng.choice([127, 128, 129, 130])
        return ('a' * count + '=b; session=c') if rng.random() < 0.5 else 'a' * count
    if roll < 0.9:
        size = rng.choice([8191, 8192, 8193])
        return 'a=' + 'x' * size + '; session=y'
    return 'session="' + 'x' * rng.choice([8180, 8192]) + '"; remember_token=y'


def _gen_cookie_header(rng):
    roll = rng.random()
    if roll < 0.55:
        return _gen_structured_cookie_header(rng)
    if roll < 0.72:
        tokens = list('ab s=;"\\$P,/:@<>[]{}()?.-_!#%&\'~`^|*+\xa0é\t') + [
            'session', 'remember_token', 'path', 'Path', 'secure', 'expires',
            'GMT', '\\012', 'Wed,', '$Version', '.AspNetCore.Cookies',
        ]
        return ''.join(rng.choice(tokens) for _ in range(rng.randint(1, 18)))
    if roll < 0.87:
        header = _gen_structured_cookie_header(rng)
        alphabet = list('=;"\\, \t\xa0é\x01\x7f\x1c\n') + ['\u2003', '\u3000'] + ['session', 'path', '012']
        for _ in range(rng.randint(1, 3)):
            if not header:
                break
            op = rng.random()
            position = rng.randrange(len(header) + 1)
            if op < 0.45:
                header = header[:position] + rng.choice(alphabet) + header[position:]
            elif op < 0.8 and position < len(header):
                header = header[:position] + header[position + 1:]
            elif position < len(header):
                header = header[:position] + rng.choice(alphabet) + header[position + 1:]
        return header
    if roll < 0.95:
        name = rng.choice(_COOKIE_REAL_NAMES + _COOKIE_RESERVED_NAMES)
        return f'{name}={_gen_cookie_header_value(rng)}'
    return _gen_boundary_cookie_header(rng)


# Accepted-shape headers for the selected-cookie functions: co-occurring
# session + remember_token parts (so the "; " separator and the "\0"
# canonical join are actually exercised) in varied order, with
# duplicates, empty values and decoy names. Values stay inside the
# token/quoted shapes both parsers accept; _gen_cookie_header keeps
# covering the malformed shapes.
_SELECTED_COOKIE_VALUES = ['a', 'b1', 'x-y_z.123', 'tok123', '"quoted"', '']
_SELECTED_COOKIE_DECOYS = ['other=x1', 'sid=abc', 'bt-session=prior', 'theme=dark']


def _gen_selected_cookie_header(rng):
    if rng.random() < 0.06:
        # Empty/whitespace-only headers reject the selection on both
        # sides; keep the branch exercised at the pinned N.
        return rng.choice(['', ' ', '  ', '\t', ' \t '])

    def value():
        return rng.choice(_SELECTED_COOKIE_VALUES)

    roll = rng.random()
    if roll < 0.55:
        parts = [f'session={value()}', f'remember_token={value()}']
    elif roll < 0.80:
        name = rng.choice(['session', 'remember_token', _KAVITA_COOKIE_NAME])
        parts = [f'{name}={value()}']
    else:
        parts = [f'session={value()}', f'remember_token={value()}',
                 f'{_KAVITA_COOKIE_NAME}={value()}']
    if rng.random() < 0.35:
        parts.append(rng.choice(_SELECTED_COOKIE_DECOYS))
    if rng.random() < 0.25:
        parts.append(f'{rng.choice(["session", "remember_token"])}={value()}')
    rng.shuffle(parts)
    return '; '.join(parts)


def _gen_blended_cookie_header(rng):
    if rng.random() < 0.65:
        return _gen_selected_cookie_header(rng)
    return _gen_cookie_header(rng)


# ---------------------------------------------------------------------------
# Single-defect generators: an exactly-valid shape with exactly one aspect
# mutated. A regression confined to one validation clause (endpoint path,
# prefix range, separator, zone spelling, ...) still diverges because the
# remaining aspects stay valid, unlike the free-form generators above
# where a second defect would mask it.

_SINGLE_DEFECT_SHARE = 0.45


def _mutate_host_char(rng, host):
    if host.startswith('['):
        bracketed = host.endswith(']')
        inner = host[1:-1] if bracketed else host[1:]
        if not inner:
            return host + rng.choice('ab01')
        positions = [i for i, char in enumerate(inner) if char != '%']
        position = rng.choice(positions) if positions else rng.randrange(len(inner))
        replacement = rng.choice('0123456789abcdefABCDEF:.')
        inner = inner[:position] + replacement + inner[position + 1:]
        return f'[{inner}]' if bracketed else f'[{inner}'
    if not host:
        return rng.choice(['a', '1', '-'])
    if rng.random() < 0.20:
        return host[:-1] if host.endswith('.') else host + '.'
    position = rng.randrange(len(host))
    replacement = rng.choice('abcdefghijklmnopqrstuvwxyz0123456789-_')
    return host[:position] + replacement + host[position + 1:]


def _assemble_url(parts):
    return (f"{parts['scheme']}://{parts['userinfo']}{parts['host']}"
            f"{parts['port']}{parts['path']}{parts['query']}{parts['fragment']}")


def _mutate_url_parts(rng, parts, *, path_variants, aspects):
    aspect = rng.choice(aspects)
    if aspect == 'scheme':
        pool = [s for s in ['http', 'https', 'HTTP', 'Http', 'HTTPS', 'ftp', 'ws', '']
                if s != parts['scheme']]
        parts['scheme'] = rng.choice(pool or ['http'])
    elif aspect == 'host':
        parts['host'] = _mutate_host_char(rng, parts['host'])
    elif aspect == 'port':
        parts['port'] = rng.choice(_PORT_POOL)
    elif aspect == 'path':
        parts['path'] = rng.choice(path_variants)
    elif aspect == 'query':
        parts['query'] = rng.choice(['?', '?x=1', '?='])
    elif aspect == 'fragment':
        parts['fragment'] = rng.choice(['#', '#f'])
    elif aspect == 'userinfo':
        parts['userinfo'] = rng.choice(['user@', 'user:pass@', '@', ':pass@'])
    elif aspect == 'zone':
        host = parts['host']
        if host.startswith('[') and host.endswith(']'):
            inner = host[1:-1]
            if '%25' in inner:
                parts['host'] = '[' + inner.replace('%25', '%', 1) + ']'
            elif '%' in inner:
                name, zone = inner.split('%', 1)
                if rng.random() < 0.5:
                    parts['host'] = f'[{name}%25{zone}]'
                else:
                    parts['host'] = f'[{name}%{zone.swapcase()}]'
            else:
                parts['host'] = f'[{inner}%25eth0]'
        else:
            parts['scheme'] = rng.choice(['HTTP', 'ftp'])
    return parts


def _gen_url_single_defect(rng, *, schemes, hosts, ports, path, path_variants, aspects):
    parts = {
        'scheme': rng.choice(schemes),
        'userinfo': '',
        'host': rng.choice(hosts),
        'port': rng.choice(ports),
        'path': path,
        'query': '',
        'fragment': '',
    }
    return _assemble_url(_mutate_url_parts(
        rng, parts, path_variants=path_variants, aspects=aspects))


def _sd_authority_identity(rng):
    return _gen_url_single_defect(
        rng,
        schemes=['http', 'https'],
        hosts=['example.com', 'EXAMPLE.COM', '127.0.0.1', 'münchen.example',
               '[::1]', '[2001:db8::1]', '[fe80::1%25eth0]', '[::ffff:1.2.3.4]',
               'xn--mnchen-3ya.example'],
        ports=['', '', ':8080', ':443'],
        path='/p',
        path_variants=['/p', '/a b', '/', '', '/üñï-path'],
        aspects=['scheme', 'host', 'host', 'port', 'path', 'query', 'fragment',
                 'userinfo', 'zone'])


def _gen_origin_single_defect(rng, *, schemes=('https', 'https', 'http')):
    return _gen_url_single_defect(
        rng,
        schemes=list(schemes),
        hosts=['example.com', 'books.example.test', 'calibre-web', '127.0.0.1',
               'localhost', 'münchen.example', '8.8.8.8', '[2001:db8::1]', '[::1]'],
        ports=['', '', ':443', ':8083', ':5000'],
        path='',
        path_variants=['/', '/x', '//'],
        aspects=['scheme', 'host', 'host', 'port', 'port', 'path', 'query',
                 'fragment', 'userinfo', 'zone'])


def _sd_cwa_auth_url(rng):
    return _gen_url_single_defect(
        rng,
        schemes=['https', 'https', 'http'],
        hosts=['example.com', 'calibre-web', '127.0.0.1', 'münchen.example',
               '[2001:db8::1]', 'books.example.test'],
        ports=['', '', ':8083', ':443'],
        path='/ajax/emailstat',
        path_variants=['/ajax/emailstat/', '/ajax/emailstatx', '/AJAX/emailstat',
                       '/ajax/%65mailstat', '', '/', '/ajax/emailstat;x'],
        aspects=['scheme', 'host', 'port', 'path', 'path', 'query', 'fragment',
                 'userinfo', 'zone'])


def _sd_reader_auth_url(rng):
    reader_type = 'kavita' if rng.random() < 0.35 else 'cwa'
    exact = '/api/Account' if reader_type == 'kavita' else '/ajax/emailstat'
    other = '/ajax/emailstat' if reader_type == 'kavita' else '/api/Account'
    url = _gen_url_single_defect(
        rng,
        schemes=['https', 'https', 'http'],
        hosts=['example.com', 'kavita' if reader_type == 'kavita' else 'calibre-web',
               '127.0.0.1', 'münchen.example', '[2001:db8::1]', 'books.example.test'],
        ports=['', '', ':5000', ':8083', ':443'],
        path=exact,
        path_variants=[exact + '/', exact.lower(), other, '', '/'],
        aspects=['scheme', 'host', 'port', 'path', 'path', 'query', 'fragment',
                 'userinfo', 'zone'])
    return {'type': reader_type, 'url': url}


_ENDPOINT_PATH_VARIANTS = ['/v1/chat/completions/', '/v1/chat/completion',
                           '/v1/chat/completions/x', '', '/',
                           '/V1/chat/completions']


def _sd_custom_endpoint(rng):
    return _gen_url_single_defect(
        rng,
        schemes=['https'],
        hosts=['example.com', '8.8.8.8', '93.184.216.34', '[2606:4700:4700::1111]',
               'münchen.example', 'books.example.test'],
        ports=['', '', ':8443', ':1234'],
        path='/v1/chat/completions',
        path_variants=_ENDPOINT_PATH_VARIANTS,
        aspects=['path', 'path', 'path', 'scheme', 'host', 'port', 'port',
                 'query', 'fragment', 'userinfo'])


def _sd_local_url(rng):
    return _gen_url_single_defect(
        rng,
        schemes=['http', 'https'],
        hosts=['127.0.0.1', 'localhost', 'example.com', '[::1]', '8.8.8.8'],
        ports=['', '', ':8443', ':1234'],
        path='/v1/chat/completions',
        path_variants=_ENDPOINT_PATH_VARIANTS,
        aspects=['path', 'path', 'path', 'scheme', 'host', 'port', 'port',
                 'query', 'fragment', 'userinfo'])


def _sd_cors_origins(rng):
    roll = rng.random()
    if roll < 0.15:
        return rng.choice(_VALID_ORIGINS) + ','
    if roll < 0.40:
        pair = [rng.choice(_VALID_ORIGINS), rng.choice(_VALID_ORIGINS)]
        return rng.choice([',', ', ']).join(pair)
    return _gen_origin_single_defect(rng)


def _sd_hub_origin(rng):
    return {'url': _gen_origin_single_defect(rng),
            'up': 1 if rng.random() < 0.35 else 0}


def _ascii_digits(rng, count):
    return ''.join(rng.choice('0123456789') for _ in range(count))


def _sd_number_text(rng, *, integer):
    if integer:
        core = rng.choice(['', '+', '-']) + _ascii_digits(rng, rng.randint(1, 12))
    else:
        mantissa = _ascii_digits(rng, rng.randint(1, 6))
        if rng.random() < 0.6:
            mantissa += '.' + _ascii_digits(rng, rng.randint(1, 4))
        if rng.random() < 0.4:
            mantissa += (rng.choice('eE') + rng.choice(['', '-', '+'])
                         + _ascii_digits(rng, rng.randint(1, 3)))
        core = rng.choice(['', '+', '-']) + mantissa
    aspect = rng.random()
    if aspect < 0.35:
        # Separator padding: bare float()/int() reject U+001C..U+001F, so
        # trimming them too (a one-range regression) diverges here.
        pad = rng.choice(['\x1c', '\x1c', '\x1d', '\x1e', '\x1f'])
        side = rng.random()
        if side < 0.4:
            return pad + core
        if side < 0.8:
            return core + pad
        return pad + core + pad
    if aspect < 0.50:
        pad = rng.choice([' ', '\t', '\xa0', '\u2003'])
        return pad + core + (pad if rng.random() < 0.5 else '')
    if aspect < 0.70:
        # Underscore aspect: between digits valid, at an edge invalid.
        position = rng.randrange(len(core) + 1)
        return core[:position] + '_' + core[position:]
    if aspect < 0.85:
        position = rng.randrange(len(core) + 1)
        return core[:position] + rng.choice(['x', '\x00', '.', 'e']) + core[position:]
    # Sign aspect: flip or duplicate the leading sign.
    if core.startswith(('+', '-')):
        if rng.random() < 0.5:
            return rng.choice(['+', '-', '']) + core[1:]
        return core[0] + core
    return rng.choice(['+', '-', '++', '--']) + core


def _sd_python_float(rng):
    return _sd_number_text(rng, integer=False)


def _sd_python_int(rng):
    return _sd_number_text(rng, integer=True)


def _sd_trusted_proxies(rng):
    items = [rng.choice(_VALID_PROXY_ITEMS) for _ in range(rng.randint(1, 3))]
    index = rng.randrange(len(items))
    address, separator, mask = items[index].partition('/')
    is_v6 = ':' in address
    maximum = 128 if is_v6 else 32
    aspect = rng.random()
    if aspect < 0.45:
        # Prefix aspect: mostly overflow (a clamp-to-max regression
        # accepts these), sometimes in-range or a dotted mask.
        overflow = [str(maximum + 1), str(maximum + 8), '999', '0' + str(maximum + 1)]
        choices = overflow + overflow + [str(rng.randrange(0, maximum + 1)),
                                         '0', str(maximum)]
        if not is_v6:
            choices += ['255.255.255.0', '0.0.0.255', '255.0.255.0']
        items[index] = address + '/' + rng.choice(choices)
    elif aspect < 0.65:
        # Host-digit aspect: change one digit of the address.
        digit_positions = [i for i, char in enumerate(address) if char.isdigit()]
        if digit_positions:
            position = rng.choice(digit_positions)
            mutated = (address[:position] + rng.choice('0123456789')
                       + address[position + 1:])
            items[index] = mutated + (separator + mask if separator else '')
    elif aspect < 0.80:
        # Mask-presence aspect: drop or add the mask.
        if separator:
            items[index] = address
        else:
            items[index] = address + ('/128' if is_v6 else '/32')
    else:
        # Malformed-mask spellings of the one item.
        items[index] = address + rng.choice(['/', '/abc', '/-1', '/3a'])
    return rng.choice([',', ', ']).join(items)


def _sd_edge_trusted_proxies(rng):
    items = [rng.choice(_VALID_EDGE_ITEMS) for _ in range(rng.randint(1, 3))]
    index = rng.randrange(len(items))
    address = items[index].partition('/')[0]
    aspect = rng.random()
    if aspect < 0.45:
        items[index] = address + '/' + rng.choice(['32', '33', '24', '0', '128', 'abc', ''])
    elif aspect < 0.70:
        digit_positions = [i for i, char in enumerate(address) if char.isdigit()]
        if digit_positions:
            position = rng.choice(digit_positions)
            items[index] = (address[:position] + rng.choice('0123456789')
                            + address[position + 1:])
    elif aspect < 0.85:
        items[index] = address
    else:
        items.insert(index, rng.choice(_VALID_EDGE_ITEMS))
    return ', '.join(items)


def _sd_header(rng):
    name = rng.choice(_VALID_HEADER_NAMES)
    aspect = rng.random()
    if aspect < 0.40:
        position = rng.randrange(len(name))
        return name[:position] + rng.choice(' _/:\t.-9é') + name[position + 1:]
    if aspect < 0.60:
        position = rng.randrange(len(name) + 1)
        return name[:position] + rng.choice('aA9-_ ') + name[position:]
    if aspect < 0.75:
        return name.swapcase()
    if aspect < 0.90:
        return 'A' * rng.choice([63, 64, 65])
    return name[:-1] if len(name) > 1 else name + 'x'


def _sd_cookie_name(rng):
    name = rng.choice(['session', 'remember_token', '.AspNetCore.Cookies',
                       'a' * 64, 'a' * 128, 'x', 'session-id_1', 'a.b', 'A' * 63])
    aspect = rng.random()
    if aspect < 0.35:
        position = rng.randrange(len(name) + 1)
        illegal = rng.choice([' ', '/', ',', '"', '=', ';', 'é', '\x7f', '\xa0', ':'])
        return name[:position] + illegal + name[position:]
    if aspect < 0.55:
        position = rng.randrange(len(name))
        illegal = rng.choice([' ', '/', 'é', '\x01', '"'])
        return name[:position] + illegal + name[position + 1:]
    if aspect < 0.80:
        return 'a' * rng.choice([0, 1, 63, 64, 65, 127, 128, 129])
    return name[:-1] if name else 'a'


def _join_cookie_parts(parts, separators):
    header = parts[0]
    for separator, part in zip(separators, parts[1:]):
        header += separator + part
    return header


def _sd_cookie_header(rng):
    parts = [
        f"session={rng.choice(['a', 'tok123', 'x-y_z.123'])}",
        f"remember_token={rng.choice(['b1', 'tok456', ''])}",
    ]
    if rng.random() < 0.4:
        parts.append(rng.choice(_SELECTED_COOKIE_DECOYS))
    rng.shuffle(parts)
    separators = ['; '] * (len(parts) - 1)
    aspect = rng.random()
    if aspect < 0.40 and separators:
        # Separator aspect: split semantics differ per separator.
        separators[rng.randrange(len(separators))] = rng.choice(
            [',', ';', ' ; ', ' ', '', ',', ', '])
    elif aspect < 0.60:
        index = rng.randrange(len(parts))
        name, _, value = parts[index].partition('=')
        position = rng.randrange(len(name))
        parts[index] = (name[:position] + rng.choice('aA09_-.')
                        + name[position + 1:] + '=' + value)
    elif aspect < 0.75:
        index = rng.randrange(len(parts))
        name, _, value = parts[index].partition('=')
        parts[index] = name + rng.choice([' = ', '= ', ' =', '\t=\t']) + value
    elif aspect < 0.90:
        parts.append(parts[rng.randrange(len(parts))])
        separators.append('; ')
    else:
        index = rng.randrange(len(parts))
        name, _, value = parts[index].partition('=')
        parts[index] = f'{name}="{value}"'
    return _join_cookie_parts(parts, separators)


def _sd_selected_cookie_header(rng):
    aspect = rng.random()
    if aspect < 0.18:
        # Empty/whitespace-only aspect: the selection rejects on both sides.
        return rng.choice(['', ' ', '  ', '\t', ' \t '])
    parts = [
        f"session={rng.choice(_SELECTED_COOKIE_VALUES)}",
        f"remember_token={rng.choice(_SELECTED_COOKIE_VALUES)}",
    ]
    if rng.random() < 0.3:
        parts.append(rng.choice(_SELECTED_COOKIE_DECOYS))
    rng.shuffle(parts)
    separators = ['; '] * (len(parts) - 1)
    if aspect < 0.55:
        separators[rng.randrange(len(separators))] = rng.choice(
            [',', ';', ' ; ', ' ', '', ', '])
    elif aspect < 0.75:
        index = rng.randrange(len(parts))
        name, _, value = parts[index].partition('=')
        if name:
            position = rng.randrange(len(name))
            parts[index] = (name[:position] + rng.choice('aA09')
                            + name[position + 1:] + '=' + value)
    elif aspect < 0.90:
        parts.append(f"{rng.choice(['session', 'remember_token'])}="
                     f"{rng.choice(_SELECTED_COOKIE_VALUES)}")
        separators.append('; ')
    return _join_cookie_parts(parts, separators)


def _encode_cookie_payload(rng, raw):
    if rng.random() < 0.30:
        return '.' + base64.urlsafe_b64encode(zlib.compress(raw)).decode('ascii')
    return base64.urlsafe_b64encode(raw).decode('ascii')


def _sd_cwa_cookie_user(rng):
    name = rng.choice(['session', 'remember_token'])
    key = '_user_id' if name == 'session' else 'user'
    value = rng.randrange(1, 1_000_000)
    aspect = rng.choice([
        'valid', 'valid', 'duplicate', 'duplicate', 'duplicate',
        'escaped_key', 'wrong_key', 'value_type', 'decoy', 'name_case',
        'exotic_decoy'])
    if aspect == 'duplicate':
        raw = _gen_duplicate_key_payload(rng, key)
    elif aspect == 'escaped_key':
        spelled = _json_escape_key(rng, key)
        if '\\u' not in spelled:
            spelled = '"\\u%04x%s"' % (ord(key[0]), key[1:])
        raw = ('{' + spelled + ': ' + json.dumps(value) + '}').encode('utf-8')
    elif aspect == 'wrong_key':
        other = 'user' if key == '_user_id' else '_user_id'
        raw = json.dumps({other: value}).encode('utf-8')
    elif aspect == 'value_type':
        typed = rng.choice([str(value), float(value), True, None, [value]])
        raw = json.dumps({key: typed}, ensure_ascii=True).encode('utf-8')
    elif aspect == 'decoy':
        raw = json.dumps(
            {key: value, 'x': rng.choice([1, 'abc', [1, 2]])}).encode('utf-8')
    elif aspect == 'exotic_decoy':
        raw = ('{"%s": %d, "x": %s}' % (
            key, value, rng.choice(['NaN', 'Infinity', '1e400']))).encode('utf-8')
    elif aspect == 'name_case':
        name = name.upper() if rng.random() < 0.5 else name.capitalize()
        raw = json.dumps({key: value}).encode('utf-8')
    else:
        raw = json.dumps({key: value}).encode('utf-8')
    encoded = _encode_cookie_payload(rng, raw)
    if rng.random() < 0.15:
        suffix = base64.urlsafe_b64encode(zlib.compress(b'timestamp')).decode('ascii')
        encoded += '.' + suffix
    return {'name': name, 'value': encoded}


def _sd_signed_cookie_payload(rng):
    aspect = rng.choice(['valid', 'valid', 'duplicate', 'escaped_key',
                         'exotic', 'nested', 'truncate', 'strip_padding'])
    if aspect == 'duplicate':
        raw = _gen_duplicate_key_payload(
            rng, rng.choice(['_user_id', 'user', 'x', 'iat']))
    elif aspect == 'escaped_key':
        key = rng.choice(['_user_id', 'user', 'x'])
        raw = ('{"\\u%04x%s": %s}' % (
            ord(key[0]), key[1:],
            json.dumps(rng.choice([1, 's', None])))).encode('utf-8')
    elif aspect == 'exotic':
        raw = rng.choice(_EXOTIC_PAYLOADS)
    elif aspect == 'nested':
        raw = json.dumps({'x': [1, {'y': [True, None, 1.5]}]}).encode('utf-8')
    else:
        payload = {rng.choice(['_user_id', 'user', 'x']): rng.choice(
            [1, 'abc', 1.5, True, None, [1, 2], {'n': 1}])}
        raw = json.dumps(payload).encode('utf-8')
    encoded = _encode_cookie_payload(rng, raw)
    if aspect == 'strip_padding':
        encoded = encoded.rstrip('=')
    elif aspect == 'truncate':
        encoded = encoded[:-1] if len(encoded) > 2 else encoded
    elif rng.random() < 0.15:
        encoded += '.sig'
    return encoded


_SINGLE_DEFECT_GENERATORS = {
    'cwa_cookie_user': _sd_cwa_cookie_user,
    'signed_cookie_payload': _sd_signed_cookie_payload,
    'authority_identity': _sd_authority_identity,
    'python_float': _sd_python_float,
    'python_int': _sd_python_int,
    'simple_cookie': _sd_cookie_header,
    'reader_cookie_header': _sd_cookie_header,
    'cwa_selected_cookies': _sd_selected_cookie_header,
    'reader_selected_cookies': _sd_selected_cookie_header,
    'cookie_name_ok': _sd_cookie_name,
    'cwa_auth_url': _sd_cwa_auth_url,
    'reader_auth_url': _sd_reader_auth_url,
    'public_origin_reader': _gen_origin_single_defect,
    'public_origin_server': _gen_origin_single_defect,
    'cors_origin': _gen_origin_single_defect,
    'cors_origins': _sd_cors_origins,
    'trusted_proxies': _sd_trusted_proxies,
    'custom_endpoint': _sd_custom_endpoint,
    'local_url': _sd_local_url,
    'edge_trusted_proxies': _sd_edge_trusted_proxies,
    'identity_header': _sd_header,
    'identity_header_proxy': _sd_header,
    'reader_upstream_base': _gen_origin_single_defect,
    'hub_origin': _sd_hub_origin,
}


def _gen_case(rng, function, general):
    if rng.random() < _SINGLE_DEFECT_SHARE:
        return _SINGLE_DEFECT_GENERATORS[function](rng)
    return general(rng)


def generate_cases(seed, n_per_function):
    """Deterministic case lists per function for one seed and count."""
    rng = random.Random(seed)
    cases = {function: [] for function in FUNCTIONS}
    for _ in range(n_per_function):
        if rng.random() < _SINGLE_DEFECT_SHARE:
            cases['cwa_cookie_user'].append(_sd_cwa_cookie_user(rng))
        elif rng.random() < 0.40:
            # Exactly-valid signed payloads under the matching cookie
            # name (session -> _user_id, remember_token -> user).
            name = rng.choice(['session', 'remember_token'])
            key = '_user_id' if name == 'session' else 'user'
            raw = json.dumps({key: rng.randrange(1, 1_000_000)}).encode('utf-8')
            if rng.random() < 0.30:
                raw = zlib.compress(raw)
                value = '.' + base64.urlsafe_b64encode(raw).decode('ascii')
            else:
                value = base64.urlsafe_b64encode(raw).decode('ascii')
            cases['cwa_cookie_user'].append({'name': name, 'value': value})
        else:
            cases['cwa_cookie_user'].append({
                'name': rng.choice(['session', 'session', 'session', 'remember_token',
                                    'user', 'Session', 'SESSION', '']),
                'value': _gen_cookie_value(rng, bias_user=True),
            })
    for _ in range(n_per_function):
        cases['signed_cookie_payload'].append(
            _gen_case(rng, 'signed_cookie_payload', _gen_cookie_value))
    for _ in range(n_per_function):
        cases['authority_identity'].append(
            _gen_case(rng, 'authority_identity', _gen_authority_url))
    for _ in range(n_per_function):
        cases['python_float'].append(_gen_case(rng, 'python_float', _gen_float_text))
    for _ in range(n_per_function):
        cases['python_int'].append(_gen_case(rng, 'python_int', _gen_int_text))
    for _ in range(n_per_function):
        cases['simple_cookie'].append(
            _gen_case(rng, 'simple_cookie', _gen_cookie_header))
    for _ in range(n_per_function):
        cases['reader_cookie_header'].append(
            _gen_case(rng, 'reader_cookie_header', _gen_cookie_header))
    for _ in range(n_per_function):
        cases['cwa_selected_cookies'].append(
            _gen_case(rng, 'cwa_selected_cookies', _gen_blended_cookie_header))
    for _ in range(n_per_function):
        cases['reader_selected_cookies'].append(
            _gen_case(rng, 'reader_selected_cookies', _gen_blended_cookie_header))
    for _ in range(n_per_function):
        cases['cookie_name_ok'].append(
            _gen_case(rng, 'cookie_name_ok', _gen_cookie_name))
        cases['cwa_auth_url'].append(
            _gen_case(rng, 'cwa_auth_url', _gen_cwa_auth_url))
    for _ in range(n_per_function):
        cases['reader_auth_url'].append(
            _gen_case(rng, 'reader_auth_url', _gen_reader_auth_case))
    for _ in range(n_per_function):
        cases['public_origin_reader'].append(
            _gen_case(rng, 'public_origin_reader', _gen_origin_like))
    for _ in range(n_per_function):
        cases['public_origin_server'].append(
            _gen_case(rng, 'public_origin_server', _gen_origin_like))
    for _ in range(n_per_function):
        cases['cors_origin'].append(
            _gen_case(rng, 'cors_origin', _gen_origin_like))
    for _ in range(n_per_function):
        if rng.random() < _SINGLE_DEFECT_SHARE:
            cases['cors_origins'].append(_sd_cors_origins(rng))
            continue
        roll = rng.random()
        if roll < 0.05:
            cases['cors_origins'].append('*')
        else:
            joiner = rng.choice([',', ',', ','])
            text = joiner.join(_gen_origin_like(rng) for _ in range(rng.randint(1, 3)))
            if roll < 0.08:
                text += ','
            cases['cors_origins'].append(text)
    for _ in range(n_per_function):
        cases['trusted_proxies'].append(
            _gen_case(rng, 'trusted_proxies', _gen_trusted_proxies))
    for _ in range(n_per_function):
        cases['custom_endpoint'].append(_gen_case(
            rng, 'custom_endpoint',
            lambda r: _gen_provider_url(r, https_bias=True)))
    for _ in range(n_per_function):
        cases['local_url'].append(_gen_case(
            rng, 'local_url',
            lambda r: _gen_provider_url(r, https_bias=False)))
    for _ in range(n_per_function):
        cases['edge_trusted_proxies'].append(
            _gen_case(rng, 'edge_trusted_proxies', _gen_edge_trusted_proxies))
    for _ in range(n_per_function):
        cases['identity_header'].append(
            _gen_case(rng, 'identity_header', _gen_header))
    for _ in range(n_per_function):
        cases['identity_header_proxy'].append(
            _gen_case(rng, 'identity_header_proxy', _gen_header))
    for _ in range(n_per_function):
        cases['reader_upstream_base'].append(
            _gen_case(rng, 'reader_upstream_base', _gen_origin_like))
    for _ in range(n_per_function):
        if rng.random() < _SINGLE_DEFECT_SHARE:
            cases['hub_origin'].append(_sd_hub_origin(rng))
        else:
            cases['hub_origin'].append(
                {'url': _gen_origin_like(rng),
                 'up': 1 if rng.random() < 0.35 else 0})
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
        if 'err' in reply:
            return 'err:' + reply['err']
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
    if isinstance(case, dict):
        return case['url']
    return case


def _with_shrunk_text(function, case, text):
    if function == 'cwa_cookie_user':
        return {'name': case['name'], 'value': text}
    if isinstance(case, dict):
        shrunk = dict(case)
        shrunk['url'] = text
        return shrunk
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
    """Build the differential example from the current tree and return it.

    Always run cargo (a no-op when nothing changed) so a stale binary from
    an earlier checkout can never be compared.
    """
    if requested:
        return Path(requested).resolve(strict=True)
    runtime = ROOT / 'rust-runtime'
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
