"""Offline M5 hub configuration vectors observed from the frozen reference.

Every case is a synthetic deployment environment fed to the frozen
``hub_runtime.HubConfig.from_environment`` and ``process_specs``. The result is
either the ``HubConfigError`` message (``error``), a failure the reference does
not catch (``internal_error``, a traceback and exit 1) or, on success, each
reader's ports and its API and proxy environments plus the nginx child
environment. The Rust ``bth-hub`` consumes the same file in
``rust-runtime/crates/candidate/tests/hub_contract.rs``; its reader
environments additionally carry ``BT_RUNTIME_ENGINE=rust``.

    python -m tools.parity.m5_hub --record > tests/parity/fixtures/reference-m5-hub.json
    python -m tools.parity.m5_hub --check
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from tools.parity.source import activate_reference, run_extractor

FIXTURE = Path(__file__).resolve().parents[2] / 'tests/parity/fixtures/reference-m5-hub.json'

CWA_UUID = '01234567-89ab-4cde-8123-0123456789ab'
KAVITA_UUID = '11234567-89ab-4cde-8123-0123456789ab'


def dual():
    """The deployment of tests/python/test_hub_runtime.py (synthetic values only)."""
    return {
        'BT_ENABLE_CWA': 'true',
        'BT_ENABLE_KAVITA': 'true',
        'BT_CWA_PUBLIC_ORIGIN': 'https://books.example.test',
        'BT_CWA_READER_UPSTREAM': 'http://calibre-web:8083',
        'BT_CWA_READER_VERSION': '4.0.6',
        'BT_CWA_AUTH_PROFILE': 'reader-session',
        'BT_CWA_READER_CONNECTOR_ID': CWA_UUID,
        'BT_CWA_PUBLISHED_PORT': '8385',
        'BT_KAVITA_PUBLIC_ORIGIN': 'https://kavita.example.test',
        'BT_KAVITA_READER_UPSTREAM': 'http://kavita:5000',
        'BT_KAVITA_READER_VERSION': '0.9.0.2',
        'BT_KAVITA_AUTH_PROFILE': 'reader-session',
        'BT_KAVITA_READER_CONNECTOR_ID': KAVITA_UUID,
        'BT_KAVITA_PUBLISHED_PORT': '8386',
        'LLM_PROVIDER': 'gemini',
        'LLM_MODEL': 'gemini-3.5-flash-lite',
        'LLM_API_KEY': 'shared-secret',
        'BT_KAVITA_LLM_PROVIDER': 'local',
        'BT_KAVITA_LLM_MODEL': 'gemma4-12b',
        'BT_KAVITA_LLM_API_KEY': '',
        'BT_KAVITA_LOCAL_URL': 'http://host.docker.internal:8000/v1/chat/completions',
        'BT_MAX_CONCURRENT': '2',
        'BT_MAX_UPSTREAM_INFLIGHT': '2',
        'BT_BATCH_SIZE': '10',
        'BT_BATCH_SOURCE_TOKEN_BUDGET': '450',
        'BT_CLIENT_PREFETCH_GAP_MS': '1000',
        'PATH': '/usr/local/bin:/usr/bin:/bin',
    }


def cwa_only():
    env = dual()
    env['BT_ENABLE_KAVITA'] = 'false'
    return env


def kavita_only():
    env = dual()
    env['BT_ENABLE_CWA'] = 'false'
    return env


def build_cases():
    cases = []
    names = set()

    def add(name, env=None, **changes):
        """A case: ``env`` (default: the dual deployment) with ``changes``; None deletes."""
        assert name not in names, name
        names.add(name)
        env = dict(dual() if env is None else env)
        for key, value in changes.items():
            if value is None:
                env.pop(key, None)
            else:
                env[key] = value
        cases.append({'name': name, 'environment': env})

    def put(name, key, value, env=None):
        add(name, env, **{key: value})

    # --- topology and booleans
    add('dual-baseline')
    add('cwa-only', cwa_only())
    add('kavita-only', kavita_only())
    add('no-reader-enabled', BT_ENABLE_CWA='false', BT_ENABLE_KAVITA='false')
    add('enable-flags-absent', BT_ENABLE_CWA=None, BT_ENABLE_KAVITA=None)
    for index, value in enumerate(['True', '1', 'yes', '', ' true', 'true ', 'TRUE', 'tru\u0435', 'false\n']):
        put(f'cwa-enable-invalid-{index}', 'BT_ENABLE_CWA', value)
        put(f'kavita-enable-invalid-{index}', 'BT_ENABLE_KAVITA', value)
    add('cwa-invalid-before-kavita-invalid', BT_ENABLE_CWA='x', BT_ENABLE_KAVITA='y')

    # --- environment projection and pass-through
    passthrough = {
        'HOME': '/home/app', 'LANG': 'C.UTF-8', 'LC_ALL': 'C.UTF-8', 'TZ': 'Etc/UTC',
        'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONPATH': '/app', 'BT_ALLOW_PRIVATE_LAN': 'true',
        'BT_API_TOKEN': 'synthetic-token', 'BT_AUTH_MAX_INFLIGHT_PER_CLIENT': '3',
        'BT_AUTH_RATE_LIMIT_PER_MINUTE': '30', 'BT_CACHE_HARDEN_EXISTING_DIR': 'true',
        'BT_CACHE_HIT_FLUSH_THRESHOLD': '9', 'BT_CACHE_MAX_ENTRIES': '100',
        'BT_CACHE_OPERATOR_GROUP_ACCESS': 'false', 'BT_CACHE_SCOPE_MAX_CHARS': '64',
        'BT_CACHE_TTL_DAYS': '7', 'BT_CONTEXT_WINDOW': '8192', 'BT_GLOSSARY_MAX_ENTRIES': '7',
        'BT_GLOSSARY_MAX_TENANT_ENTRIES': '7', 'BT_GLOSSARY_MAX_TERM_CHARS': '7',
        'BT_GLOSSARY_MAX_TERMS_IN_PROMPT': '7', 'BT_FEEDBACK_MAX_ENTRIES': '7',
        'BT_FEEDBACK_MAX_TENANT_ENTRIES': '7', 'BT_FEEDBACK_MAX_KEY_CHARS': '7',
        'BT_MAX_CONTENT_LENGTH': '1000', 'BT_MAX_PARAGRAPH_CHARS': '500', 'BT_MAX_TOKENS': '4096',
        'BT_MAX_UPSTREAM_RESPONSE_BYTES': '65536', 'BT_OUTPUT_TOKEN_FACTOR': '1.5',
        'BT_OUTPUT_TOKEN_FLOOR': '256', 'BT_RATE_LIMIT_MAX_CLIENTS': '50',
        'BT_RATE_LIMIT_PER_MINUTE': '60', 'BT_RATE_LIMIT_RETRY_AFTER': '5',
        'BT_REQUEST_DEADLINE_SECONDS': '120', 'BT_REQUEST_MAX_ATTEMPTS': '2',
        'BT_REQUEST_MAX_INPUT_BYTES': '2048', 'BT_REQUEST_MAX_OUTPUT_TOKENS': '1024',
        'BT_READER_AUTH_MAX_RESPONSE_BYTES': '131072', 'BT_READER_AUTH_TIMEOUT_SECONDS': '4',
        'BT_SESSION_MAX_ENTRIES': '2500', 'BT_SESSION_TTL_SECONDS': '60',
        'BT_SINGLEFLIGHT_MAX_ENTRIES': '10', 'BT_TIMEOUT': '30', 'BT_UPSTREAM_QUEUE_TIMEOUT': '5',
        'BT_LOCAL_URL': 'http://global-local.example.test/v1/chat/completions',
    }
    add('process-keys-pass-through', **passthrough)
    add('process-keys-empty-values', **{key: '' for key in passthrough if key != 'BT_REQUEST_DEADLINE_SECONDS'})
    add('unlisted-keys-dropped', SECRET_X='nope', BT_UNLISTED='1', BT_CWA_UNLISTED='2',
        HOSTNAME='box', PORT='1', DB_PATH='/x', BT_AUTH_MODE='forwarded', BT_TRUSTED_PROXIES='0.0.0.0/0',
        BT_CACHE_DIR='/x', BT_PUBLIC_ORIGIN='https://x', BT_SESSION_COOKIE_NAME='x',
        BT_RUNTIME_ENGINE='python', LOCAL_URL='http://ignored/v1/chat/completions')
    add('hub-managed-keys-cannot-be-overridden', **{
        'PORT': '9', 'DB_PATH': '/other', 'BT_READER_TYPE': 'kavita', 'BT_MAX_CONCURRENT': '2',
        'BT_PUBLIC_ORIGIN': 'https://elsewhere.example.test', 'BT_ALLOWED_ORIGINS': '*'})
    add('nginx-environment-filters-home-lang-tz', HOME='/h', LANG='C', LC_ALL='C', TZ='UTC',
        PYTHONPATH='/p', BT_API_TOKEN='t')
    add('nginx-environment-without-path', PATH=None, HOME='/h')
    add('empty-environment-values-for-nginx', HOME='', LANG='', TZ='')
    add('per-reader-override-of-non-provider-key-ignored', BT_CWA_BATCH_SIZE='1', BT_CWA_TIMEOUT='9')
    add('only-kavita-prefixed-llm-model', BT_KAVITA_LLM_MODEL='other-model')

    # --- allocation splits
    for total in ['1', '2', '3', '4', '5', '6', '7', '10', '99', '٣', '０３', '003']:
        put(f'concurrency-total-{total}', 'BT_MAX_CONCURRENT', total)
        put(f'inflight-total-{total}', 'BT_MAX_UPSTREAM_INFLIGHT', total)
        put(f'concurrency-total-{total}-cwa-only', 'BT_MAX_CONCURRENT', total, cwa_only())
        put(f'inflight-total-{total}-kavita-only', 'BT_MAX_UPSTREAM_INFLIGHT', total, kavita_only())
    for total in ['0', '-1', '+2', 'abc', '', ' 2', '2 ', '2.0', '1_0', '\u00b2', '２', '٣x', 'x٣', '1e1']:
        label = total.encode('unicode_escape').decode()
        put(f'concurrency-total-invalid-{label}', 'BT_MAX_CONCURRENT', total)
        put(f'inflight-total-invalid-{label}', 'BT_MAX_UPSTREAM_INFLIGHT', total)
        put(f'concurrency-total-invalid-{label}-single', 'BT_MAX_CONCURRENT', total, cwa_only())
    big = '123456789012345678901234567890123456789'
    put('concurrency-total-bignum-odd', 'BT_MAX_CONCURRENT', big)
    put('concurrency-total-bignum-even', 'BT_MAX_CONCURRENT', big[:-1] + '8')
    put('concurrency-total-bignum-single', 'BT_MAX_CONCURRENT', big, cwa_only())
    put('concurrency-total-bignum-carry', 'BT_MAX_CONCURRENT', '9' * 40)
    add('concurrency-override-bignum-sum', BT_MAX_CONCURRENT='1' + '0' * 30,
        BT_CWA_MAX_CONCURRENT='9' * 30, BT_KAVITA_MAX_CONCURRENT='9' * 30)
    add('concurrency-override-bignum-fits', BT_MAX_CONCURRENT='2' + '0' * 30,
        BT_CWA_MAX_CONCURRENT='1' + '0' * 30, BT_KAVITA_MAX_CONCURRENT='9' * 30)
    for label, changes in {
        'both-sum-equal': {'BT_MAX_CONCURRENT': '5', 'BT_CWA_MAX_CONCURRENT': '3', 'BT_KAVITA_MAX_CONCURRENT': '2'},
        'both-sum-below': {'BT_MAX_CONCURRENT': '9', 'BT_CWA_MAX_CONCURRENT': '3', 'BT_KAVITA_MAX_CONCURRENT': '2'},
        'both-sum-above': {'BT_MAX_CONCURRENT': '4', 'BT_CWA_MAX_CONCURRENT': '3', 'BT_KAVITA_MAX_CONCURRENT': '2'},
        'only-cwa': {'BT_CWA_MAX_CONCURRENT': '1'},
        'only-kavita': {'BT_KAVITA_MAX_CONCURRENT': '1'},
        'zero': {'BT_CWA_MAX_CONCURRENT': '0', 'BT_KAVITA_MAX_CONCURRENT': '1'},
        'invalid-kavita': {'BT_CWA_MAX_CONCURRENT': '1', 'BT_KAVITA_MAX_CONCURRENT': 'x'},
        'empty-both': {'BT_CWA_MAX_CONCURRENT': '', 'BT_KAVITA_MAX_CONCURRENT': ''},
        'unicode-digits': {'BT_CWA_MAX_CONCURRENT': '١', 'BT_KAVITA_MAX_CONCURRENT': '１'},
        'leading-zeros': {'BT_CWA_MAX_CONCURRENT': '001', 'BT_KAVITA_MAX_CONCURRENT': '01'},
        'override-without-total-below-default': {'BT_MAX_CONCURRENT': None, 'BT_CWA_MAX_CONCURRENT': '2', 'BT_KAVITA_MAX_CONCURRENT': '1'},
        'override-without-total-exact-default': {'BT_MAX_CONCURRENT': None, 'BT_CWA_MAX_CONCURRENT': '1', 'BT_KAVITA_MAX_CONCURRENT': '1'},
    }.items():
        add(f'concurrency-override-{label}', **changes)
        add(f'inflight-override-{label}', **{k.replace('CONCURRENT', 'UPSTREAM_INFLIGHT'): v
                                              for k, v in changes.items()})
    add('concurrency-override-single-reader', cwa_only(), BT_CWA_MAX_CONCURRENT='1')
    add('concurrency-override-single-reader-above-total', cwa_only(), BT_CWA_MAX_CONCURRENT='3')
    add('concurrency-override-of-disabled-reader-ignored', cwa_only(), BT_KAVITA_MAX_CONCURRENT='bad')
    add('concurrency-total-absent-uses-default', BT_MAX_CONCURRENT=None, BT_MAX_UPSTREAM_INFLIGHT=None)
    add('concurrency-total-absent-single', cwa_only(), BT_MAX_CONCURRENT=None, BT_MAX_UPSTREAM_INFLIGHT=None)
    add('allocation-error-order-concurrency-first', BT_MAX_CONCURRENT='x', BT_MAX_UPSTREAM_INFLIGHT='y')

    # --- bounded integers
    bounds = {
        'BT_BATCH_SIZE': (1, 50), 'BT_BATCH_SOURCE_TOKEN_BUDGET': (0, 1000000),
        'BT_BATCH_MAX_TOKENS': (1, 1000000), 'BT_CLIENT_PREFETCH_GAP_MS': (0, 10000),
        'BT_MAX_BATCH_PARAGRAPHS': (1, 1000),
    }
    for key, (low, high) in bounds.items():
        short = key[3:].lower()
        for label, value in [('min', str(low)), ('max', str(high)), ('below', str(low - 1)),
                             ('above', str(high + 1)), ('unicode', '٧'), ('fullwidth', '７'),
                             ('padded', '0007'), ('empty', ''), ('space', ' 7'), ('sign', '+7'),
                             ('float', '7.0'), ('text', 'seven'), ('underscore', '1_0')]:
            put(f'{short}-{label}', key, value)
        put(f'{short}-absent', key, None)
    add('batch-size-equals-max-paragraphs', BT_BATCH_SIZE='20', BT_MAX_BATCH_PARAGRAPHS='20')
    add('batch-size-above-max-paragraphs', BT_BATCH_SIZE='21', BT_MAX_BATCH_PARAGRAPHS='20')
    add('batch-size-default-above-max-paragraphs', BT_BATCH_SIZE=None, BT_MAX_BATCH_PARAGRAPHS='4')
    add('batch-defaults-with-small-max-default', BT_BATCH_SIZE=None, BT_MAX_BATCH_PARAGRAPHS=None)
    add('batch-range-error-precedes-comparison', BT_BATCH_SIZE='99', BT_MAX_BATCH_PARAGRAPHS='5')
    put('integer-digit-cap-not-hubconfigerror', 'BT_BATCH_SIZE', '9' * 4301)
    put('integer-digit-cap-leading-zeros', 'BT_BATCH_SIZE', '0' * 4300 + '7')
    put('integer-digit-cap-leading-zeros-over', 'BT_BATCH_SIZE', '0' * 4301 + '7')
    put('integer-digit-cap-exact-limit-range', 'BT_BATCH_SIZE', '1' * 4300)
    put('integer-digit-cap-unicode', 'BT_MAX_CONCURRENT', '٩' * 4301)
    put('integer-digit-cap-non-decimal-first', 'BT_BATCH_SIZE', '9' * 4301 + 'x')
    put('integer-digit-cap-published-port', 'BT_CWA_PUBLISHED_PORT', '1' * 4301)

    # --- origins (public origin: https, or http on loopback)
    public = [
        'https://books.example.test', 'https://books.example.test/', 'https://books.example.test:443',
        'https://books.example.test:443/', 'https://books.example.test:8443', 'https://BOOKS.Example.Test',
        'HTTPS://books.example.test', 'https://books.example.test:0', 'https://books.example.test:080',
        'https://books.example.test:0443', 'https://books.example.test:65535',
        'https://books.example.test:65536', 'https://books.example.test:99999999999999999999',
        'https://books.example.test:', 'https://books.example.test:abc', 'https://books.example.test:1:2',
        'https://books.example.test:-1', 'https://books.example.test:+1', 'https://books.example.test:\u0663',
        'https://books.example.test:80', 'http://books.example.test', 'http://books.example.test:80',
        'http://localhost', 'http://localhost/', 'http://LOCALHOST', 'http://localhost:80',
        'http://localhost:8080', 'http://localhost.example.test', 'http://127.0.0.1', 'http://127.0.0.1:80',
        'http://127.0.0.1:8080', 'http://127.0.0.2', 'http://127.255.255.254', 'http://128.0.0.1',
        'http://127.1', 'http://0.0.0.0', 'http://[::1]', 'http://[::1]:80', 'http://[::1]:8080',
        'http://[::ffff:127.0.0.1]', 'http://[::ffff:7f00:1]', 'http://[::ffff:10.0.0.1]', 'http://[::2]',
        'http://[::1%eth0]', 'http://[::1%25eth0]', 'http://[::1%]', 'http://[0:0:0:0:0:0:0:1]',
        'http://[::0001]', 'https://[2001:db8::1]', 'https://[2001:DB8::1]', 'https://[2001:db8::1]:443',
        'https://[2001:db8::1]:8443', 'https://[fe80::1%eth0]', 'https://[fe80::1%ETH0]',
        'https://[::1]', 'https://[v1.fe]', 'https://[vx.fe]', 'https://[v1.]', 'https://[1.2.3.4]',
        'https://[::1', 'https://::1]', 'https://[::1]]', 'https://[[::1]', 'https://x[::1]',
        'https://[::1]x', 'https://[::1]:', 'https://[::1]:443', 'https://[::1]:443:1', 'https://[]',
        'https://[', 'https://]', 'https://a@b.example.test', 'https://a:b@b.example.test',
        'https://@b.example.test', 'https://u@[::1]', 'https://[u]@b.example.test', 'https://[::1]@b',
        'https://b.example.test?x', 'https://b.example.test?', 'https://b.example.test#x',
        'https://b.example.test#', 'https://b.example.test/path', 'https://b.example.test//',
        'https://b.example.test/?', 'https://b.example.test/#', 'https://b.example.test/ ',
        'https://b.example.test;p', 'https://b.example.test\\', 'ftp://b.example.test', 'ws://b.example.test',
        'b.example.test', '//b.example.test', 'https:b.example.test', 'https:/b.example.test',
        'https:///b', 'https://', 'https:', ':', 'https', '', ' https://b.example.test',
        'https://b.example.test ', 'https://b .example.test', 'https://b\u00fccher.example.test',
        'https://b.example.test\t', 'https://b.example\x7f.test', 'https://\u2100.example.test',
        'https://b.example.test:\uff18\uff10', 'http+x://b.example.test', '1http://b.example.test',
        'https://b%2eexample.test', 'https://b.example.test:8443/', 'https://b_example.test',
        'https://xn--bcher-kva.example.test', 'https://1.2.3.4', 'https://01.2.3.4', 'https://256.1.1.1',
    ]
    for index, value in enumerate(public):
        put(f'cwa-public-origin-{index:03d}', 'BT_CWA_PUBLIC_ORIGIN', value)
    for index, value in enumerate(public[::3]):
        put(f'kavita-public-origin-{index:03d}', 'BT_KAVITA_PUBLIC_ORIGIN', value)
    put('public-origin-absent', 'BT_CWA_PUBLIC_ORIGIN', None)
    put('public-origin-http-loopback-cookie-name', 'BT_CWA_PUBLIC_ORIGIN', 'http://localhost:8080')
    put('public-origin-http-loopback-kavita-cookie-name', 'BT_KAVITA_PUBLIC_ORIGIN', 'http://127.0.0.1:8081')
    add('public-origins-equal-for-both-readers', BT_KAVITA_PUBLIC_ORIGIN='https://books.example.test')

    # --- upstream origins (http only; the reader's port is the default)
    upstream = [
        'http://calibre-web:8083', 'http://calibre-web', 'http://calibre-web/', 'http://CALIBRE-Web:8083',
        'http://calibre-web:80', 'http://calibre-web:9999', 'http://calibre-web:0', 'http://calibre-web:08083',
        'http://calibre-web:', 'http://calibre-web:abc', 'http://calibre-web:70000', 'https://calibre-web:8083',
        'https://calibre-web', 'http://calibre-web:5000', 'http://127.0.0.1:8083', 'http://127.0.0.1',
        'http://[::1]:8083', 'http://[::1]', 'http://[2001:DB8::1]', 'http://[2001:db8::1]:8083',
        'http://[2001:db8::1]:5000', 'http://[v1.x]', 'http://[::1%eth0]', 'http://[::1', 'http://u@calibre-web',
        'http://calibre-web/x', 'http://calibre-web?x', 'http://calibre-web#x', 'http://calibre-web:8083:1',
        'ftp://calibre-web', 'calibre-web:8083', '//calibre-web', 'http://', ' http://calibre-web',
        'http://calibre web', 'http://calibre-web\t', 'http://cal\u00efbre', 'http://\uff43alibre-web',
        'http://calibre-web:8083/', 'HTTP://calibre-web', 'http://localhost', 'http://calibre-web.internal.test:8083',
    ]
    for index, value in enumerate(upstream):
        put(f'cwa-upstream-{index:03d}', 'BT_CWA_READER_UPSTREAM', value)
        put(f'kavita-upstream-{index:03d}', 'BT_KAVITA_READER_UPSTREAM', value)
    put('cwa-upstream-absent', 'BT_CWA_READER_UPSTREAM', None)
    put('kavita-upstream-empty', 'BT_KAVITA_READER_UPSTREAM', '')

    # --- upstream aliases (CWA_URL/CWA_UPSTREAM, KAVITA_URL/KAVITA_UPSTREAM)
    for reader, port in (('CWA', 8083), ('KAVITA', 5000)):
        key = f'BT_{reader}_READER_UPSTREAM'
        host = f'alias-{reader.lower()}'
        add(f'alias-{reader.lower()}-url', **{key: None, f'{reader}_URL': f'http://{host}:{port}'})
        add(f'alias-{reader.lower()}-upstream', **{key: None, f'{reader}_UPSTREAM': f'http://{host}'})
        add(f'alias-{reader.lower()}-url-wins-over-upstream',
            **{key: None, f'{reader}_URL': 'http://first', f'{reader}_UPSTREAM': 'http://second'})
        add(f'alias-{reader.lower()}-empty-url-falls-through',
            **{key: None, f'{reader}_URL': '', f'{reader}_UPSTREAM': 'http://second'})
        add(f'alias-{reader.lower()}-both-empty', **{key: None, f'{reader}_URL': '', f'{reader}_UPSTREAM': ''})
        add(f'alias-{reader.lower()}-empty-url-only', **{key: None, f'{reader}_URL': ''})
        add(f'alias-{reader.lower()}-empty-upstream-only', **{key: None, f'{reader}_UPSTREAM': ''})
        add(f'alias-{reader.lower()}-invalid', **{key: None, f'{reader}_URL': 'https://tls-not-allowed'})
        add(f'alias-{reader.lower()}-ignored-when-explicit',
            **{f'{reader}_URL': 'https://tls-not-allowed', f'{reader}_UPSTREAM': 'x'})
        add(f'alias-{reader.lower()}-ignored-when-explicit-empty',
            **{key: '', f'{reader}_URL': f'http://{host}'})
    add('alias-other-reader-name-not-used-for-cwa', BT_CWA_READER_UPSTREAM=None, KAVITA_URL='http://k:5000')
    add('alias-other-reader-name-not-used-for-kavita', BT_KAVITA_READER_UPSTREAM=None, CWA_URL='http://c:8083')
    add('alias-both-readers', BT_CWA_READER_UPSTREAM=None, BT_KAVITA_READER_UPSTREAM=None,
        CWA_URL='http://c', KAVITA_URL='http://k')
    add('alias-ignored-for-disabled-reader', kavita_only(), BT_CWA_READER_UPSTREAM=None, CWA_URL='bad')

    # --- reader versions
    for index, value in enumerate(['4.0.6', '4.0', '4.0.6.1', '3.1.4', '3.1.5', '3.1', '4.x.1', '4.1.x', '4..1',
                                   '4.٣.٤', '4.0.6 ', ' 4.0.6', '', '5.0.0', '4.10.200', '4.0.6\n', '04.0.6',
                                   '4.0.06', 'v4.0.6', '4.0.6-rc1', '2.9.9', '4', '4.', '4.0.', 'x']):
        put(f'cwa-version-{index:02d}', 'BT_CWA_READER_VERSION', value)
    put('cwa-version-absent', 'BT_CWA_READER_VERSION', None)
    for index, value in enumerate(['0.9.0.2', '0.9.1.4', '0.9.0.3', '0.9.1', '0.9.0.2 ', '', '0.9.1.4.0',
                                   'kavita-0.9.0.2', '0.9.0.2\t', '0.9.0.\uff12', '4.0.6', 'latest']):
        put(f'kavita-version-{index:02d}', 'BT_KAVITA_READER_VERSION', value)
    put('kavita-version-absent', 'BT_KAVITA_READER_VERSION', None)
    put('cwa-version-not-checked-when-disabled', 'BT_CWA_READER_VERSION', 'bad', kavita_only())

    # --- auth profile
    for index, value in enumerate(['reader-session', 'authentik-forwarded', 'cwa-session', 'READER-SESSION',
                                   'reader_session', '', ' reader-session', 'forwarded']):
        put(f'cwa-auth-profile-{index}', 'BT_CWA_AUTH_PROFILE', value)
        put(f'kavita-auth-profile-{index}', 'BT_KAVITA_AUTH_PROFILE', value)
    put('cwa-auth-profile-absent', 'BT_CWA_AUTH_PROFILE', None)
    put('forwarded-profile-single-reader', 'BT_CWA_AUTH_PROFILE', 'authentik-forwarded', cwa_only())

    # --- connector ids
    ids = [
        CWA_UUID, CWA_UUID.upper(), CWA_UUID.replace('-', ''), '{' + CWA_UUID + '}', 'urn:uuid:' + CWA_UUID,
        'uuid:' + CWA_UUID, CWA_UUID[:-1], CWA_UUID + '0', CWA_UUID.replace('a', 'g', 1), ' ' + CWA_UUID,
        CWA_UUID + ' ', '', 'not-a-uuid', '00000000-0000-0000-0000-000000000000',
        'ffffffff-ffff-ffff-ffff-ffffffffffff', 'FFFFFFFF-FFFF-FFFF-FFFF-FFFFFFFFFFFF',
        '01234567-89ab-4cde-8123-0123456789a\u0663', '0123456-789ab-4cde-8123-0123456789ab',
        '01234567-89ab-4cde-8123-0123456789ab-', '-01234567-89ab-4cde-8123-0123456789ab',
        '01234567--89ab-4cde-8123-0123456789ab', '0123456789ab4cde81230123456789ab',
        '01234567-89ab-4cde-8123_0123456789ab', '0x234567-89ab-4cde-8123-0123456789ab',
        '+1234567-89ab-4cde-8123-0123456789ab', '01234567-89ab-4cde-8123-0123456789a\n',
    ]
    for index, value in enumerate(ids):
        put(f'cwa-connector-id-{index:02d}', 'BT_CWA_READER_CONNECTOR_ID', value)
    put('cwa-connector-id-absent', 'BT_CWA_READER_CONNECTOR_ID', None)
    put('kavita-connector-id-bad', 'BT_KAVITA_READER_CONNECTOR_ID', CWA_UUID.upper())
    put('kavita-connector-id-same-as-cwa-allowed', 'BT_KAVITA_READER_CONNECTOR_ID', CWA_UUID)

    # --- published ports
    for index, value in enumerate(['1', '65535', '65536', '0', '', '-1', '+1', '٨٣٨٥', '08385', '99999999999999999999',
                                   '8385.0', ' 8385', '8385 ', 'x', '００１']):
        put(f'cwa-published-port-{index:02d}', 'BT_CWA_PUBLISHED_PORT', value)
    put('cwa-published-port-absent', 'BT_CWA_PUBLISHED_PORT', None)
    put('kavita-published-port-absent', 'BT_KAVITA_PUBLISHED_PORT', None)
    put('published-ports-collide', 'BT_KAVITA_PUBLISHED_PORT', '8385')
    put('published-ports-collide-unicode', 'BT_KAVITA_PUBLISHED_PORT', '٨٣٨٥')
    put('published-ports-collide-leading-zero', 'BT_KAVITA_PUBLISHED_PORT', '08385')
    put('published-ports-kavita-too-large', 'BT_KAVITA_PUBLISHED_PORT', '65536')
    add('published-ports-single-reader-ignores-other', cwa_only(), BT_KAVITA_PUBLISHED_PORT='8385')
    add('published-ports-differing-by-one', BT_CWA_PUBLISHED_PORT='1', BT_KAVITA_PUBLISHED_PORT='2')

    # --- providers (single reader unless noted so every branch is reachable)
    def single(name, **changes):
        base = cwa_only()
        for key in ('BT_KAVITA_LLM_PROVIDER', 'BT_KAVITA_LLM_MODEL', 'BT_KAVITA_LLM_API_KEY', 'BT_KAVITA_LOCAL_URL'):
            base.pop(key, None)
        add(name, base, **changes)

    local_url = 'http://host.docker.internal:8000/v1/chat/completions'
    local = {'LLM_PROVIDER': 'local', 'LLM_MODEL': 'gemma', 'LLM_API_KEY': None}
    remote_providers = ['openai', 'anthropic', 'gemini', 'groq', 'together', 'minimax', 'deepseek', 'openrouter']
    for provider in remote_providers:
        single(f'provider-{provider}-with-key', LLM_PROVIDER=provider, LLM_API_KEY='k')
        single(f'provider-{provider}-without-key', LLM_PROVIDER=provider, LLM_API_KEY=None)
    single('provider-local-valid', **local, BT_LOCAL_URL=local_url)
    single('provider-openai-compatible-valid', LLM_PROVIDER='openai-compatible', LLM_API_KEY=None,
           LLM_CUSTOM_ENDPOINT='https://api.example.test/v1/chat/completions', LLM_CUSTOM_API_KEY='ck')
    for label, changes in {
        'unknown': {'LLM_PROVIDER': 'mystery'}, 'empty': {'LLM_PROVIDER': ''}, 'absent': {'LLM_PROVIDER': None},
        'case': {'LLM_PROVIDER': 'Gemini'}, 'space': {'LLM_PROVIDER': ' gemini'},
        'model-empty': {'LLM_MODEL': ''}, 'model-absent': {'LLM_MODEL': None}, 'model-space': {'LLM_MODEL': ' '},
        'key-whitespace': {'LLM_API_KEY': ' \t '}, 'key-nbsp': {'LLM_API_KEY': '\u00a0'},
        'key-ideographic-space': {'LLM_API_KEY': '\u3000'}, 'key-padded': {'LLM_API_KEY': ' k '},
        'key-absent': {'LLM_API_KEY': None}, 'key-empty': {'LLM_API_KEY': ''},
        'custom-endpoint-set': {'LLM_CUSTOM_ENDPOINT': 'https://x/v1/chat/completions'},
        'custom-key-set': {'LLM_CUSTOM_API_KEY': 'x'}, 'custom-key-whitespace': {'LLM_CUSTOM_API_KEY': '   '},
        'custom-endpoint-whitespace': {'LLM_CUSTOM_ENDPOINT': ' '},
        'unicode-key': {'LLM_API_KEY': '\u00e9\u4e2d'},
    }.items():
        single(f'provider-gemini-{label}', **changes)

    local_urls = [
        local_url, 'https://host.docker.internal:8000/v1/chat/completions', 'http://localhost/v1/chat/completions',
        'HTTP://HOST/v1/chat/completions', 'http://h/v1/chat/completions/', 'http://h/v1/chat/completions?',
        'http://h/v1/chat/completions?x=1', 'http://h/v1/chat/completions#', 'http://h/v1/chat/completions#x',
        'http://h/v1/chat/completions;p', 'http://h/v1/chat/completionsx', 'http://h/', 'http://h', 'http://h/v1',
        'http://h//v1/chat/completions', 'http://u@h/v1/chat/completions', 'http://u:p@h/v1/chat/completions',
        'http://@h/v1/chat/completions', 'http://h@/v1/chat/completions', 'http:///v1/chat/completions',
        'http://:8000/v1/chat/completions', 'http://h:abc/v1/chat/completions', 'http://h:99999/v1/chat/completions',
        'http://h:/v1/chat/completions', 'http://h:80:80/v1/chat/completions', 'http://h:0/v1/chat/completions',
        'http://[::1]:8000/v1/chat/completions', 'http://[::1/v1/chat/completions', 'http://::1]/v1/chat/completions',
        'http://[v1.x]/v1/chat/completions', 'http://[vz.x]/v1/chat/completions', 'http://[1.2.3.4]/v1/chat/completions',
        'http://[::1%eth0]/v1/chat/completions', 'http://[::1]x/v1/chat/completions', 'http://x[::1]/v1/chat/completions',
        'http://u@[::1]/v1/chat/completions', 'http://[x]@h/v1/chat/completions', 'http://[::1]@h:1/v1/chat/completions',
        'http://h[::1]/v1/chat/completions', ' http://h/v1/chat/completions', '\t\nhttp://h/v1/chat/completions',
        'http://h/v1/chat/completions ', 'http://h/v1/chat\n/completions', 'http://h\n/v1/chat/completions',
        'http://h\t:80/v1/chat/completions', 'ht\ntp://h/v1/chat/completions', 'http\r://h/v1/chat/completions',
        'http://h/v1/chat/completions\r\n', '\x01http://h/v1/chat/completions', '\x7fhttp://h/v1/chat/completions',
        'ftp://h/v1/chat/completions', '//h/v1/chat/completions', 'h/v1/chat/completions', 'http:/v1/chat/completions',
        'http:h/v1/chat/completions', '', 'not a url', ' ', 'http://', 'http://h/v1/chat/completions%20',
        'http://\uff48\uff1a8000/v1/chat/completions', 'http://h\uff0f/v1/chat/completions',
        'http://h\u2100/v1/chat/completions', 'http://h\ufe55/v1/chat/completions', 'http://\u00e9/v1/chat/completions',
        'http://\u00e9\uff03/v1/chat/completions', 'http://\u2047/v1/chat/completions', 'http://h:\u0663/v1/chat/completions',
        'http://h/v1/chat/completions\uff0f', 'http://h\u00e9:8000/v1/chat/completions', 'http://\u03a3/v1/chat/completions',
        'http+x://h/v1/chat/completions', '1http://h/v1/chat/completions', 'http://h:1/v1/chat/completions',
    ]
    for index, value in enumerate(local_urls):
        single(f'provider-local-url-{index:03d}', **local, BT_LOCAL_URL=value)
    single('provider-local-url-absent', **local, BT_LOCAL_URL=None)
    single('provider-local-global-local-url-alias-ignored', **local, BT_LOCAL_URL=None, LOCAL_URL=local_url)
    single('provider-local-with-api-key', **{**local, 'LLM_API_KEY': 'k'}, BT_LOCAL_URL=local_url)
    single('provider-local-with-whitespace-api-key', **{**local, 'LLM_API_KEY': '  '}, BT_LOCAL_URL=local_url)
    single('provider-local-with-custom-endpoint', **local, BT_LOCAL_URL=local_url, LLM_CUSTOM_ENDPOINT='x')
    single('provider-local-with-custom-key', **local, BT_LOCAL_URL=local_url, LLM_CUSTOM_API_KEY='x')
    single('provider-local-with-whitespace-custom-key', **local, BT_LOCAL_URL=local_url, LLM_CUSTOM_API_KEY=' \n')

    custom = {'LLM_PROVIDER': 'openai-compatible', 'LLM_API_KEY': None, 'LLM_CUSTOM_API_KEY': 'ck'}
    custom_urls = [
        'https://api.example.test/v1/chat/completions', 'http://api.example.test/v1/chat/completions',
        'HTTPS://API.EXAMPLE.TEST/v1/chat/completions', 'https://api.example.test:8443/v1/chat/completions',
        'https://api.example.test:abc/v1/chat/completions', 'https://u@api.example.test/v1/chat/completions',
        'https://api.example.test/v1/chat/completions?x', 'https://api.example.test/v1/chat/completions#x',
        'https://api.example.test/v1/chat/completions/', 'https://api.example.test/v1', 'https://api.example.test',
        'https:///v1/chat/completions', 'https://[::1/v1/chat/completions', 'https://[::1]/v1/chat/completions',
        'https://api.example.test\n/v1/chat/completions', ' https://api.example.test/v1/chat/completions', '',
        'ftp://api.example.test/v1/chat/completions', 'https://\uff41\uff1a1/v1/chat/completions',
        'https://api.example.test/v1/chat/completions#', 'https://api.example.test/v1/chat/completions?',
    ]
    for index, value in enumerate(custom_urls):
        single(f'provider-custom-endpoint-{index:02d}', **custom, LLM_CUSTOM_ENDPOINT=value)
    good = 'https://api.example.test/v1/chat/completions'
    single('provider-custom-endpoint-absent', **custom)
    single('provider-custom-with-api-key', **{**custom, 'LLM_API_KEY': 'k'}, LLM_CUSTOM_ENDPOINT=good)
    single('provider-custom-with-whitespace-api-key', **{**custom, 'LLM_API_KEY': ' '}, LLM_CUSTOM_ENDPOINT=good)
    single('provider-custom-without-custom-key', **{**custom, 'LLM_CUSTOM_API_KEY': None}, LLM_CUSTOM_ENDPOINT=good)
    single('provider-custom-whitespace-custom-key', **{**custom, 'LLM_CUSTOM_API_KEY': '   '}, LLM_CUSTOM_ENDPOINT=good)
    single('provider-custom-nbsp-custom-key', **{**custom, 'LLM_CUSTOM_API_KEY': '\u00a0'}, LLM_CUSTOM_ENDPOINT=good)

    # --- fallback role
    fallback_ok = {'LLM_FALLBACK_PROVIDER': 'openai', 'LLM_FALLBACK_MODEL': 'm', 'LLM_FALLBACK_API_KEY': 'fk'}
    single('fallback-absent')
    single('fallback-all-empty', LLM_FALLBACK_PROVIDER='', LLM_FALLBACK_MODEL='', LLM_FALLBACK_API_KEY='',
           LLM_FALLBACK_CUSTOM_ENDPOINT='', LLM_FALLBACK_CUSTOM_API_KEY='')
    single('fallback-whitespace-keys-only', LLM_FALLBACK_API_KEY='  ', LLM_FALLBACK_CUSTOM_API_KEY='\t')
    single('fallback-valid-remote', **fallback_ok)
    single('fallback-valid-local', LLM_FALLBACK_PROVIDER='local', LLM_FALLBACK_MODEL='m', BT_LOCAL_URL=local_url)
    single('fallback-local-bad-url', LLM_FALLBACK_PROVIDER='local', LLM_FALLBACK_MODEL='m', BT_LOCAL_URL='x')
    single('fallback-valid-custom', LLM_FALLBACK_PROVIDER='openai-compatible', LLM_FALLBACK_MODEL='m',
           LLM_FALLBACK_CUSTOM_ENDPOINT=good, LLM_FALLBACK_CUSTOM_API_KEY='ck')
    single('fallback-custom-bad-endpoint', LLM_FALLBACK_PROVIDER='openai-compatible', LLM_FALLBACK_MODEL='m',
           LLM_FALLBACK_CUSTOM_ENDPOINT='http://x/v1/chat/completions', LLM_FALLBACK_CUSTOM_API_KEY='ck')
    single('fallback-provider-only', LLM_FALLBACK_PROVIDER='openai')
    single('fallback-model-only', LLM_FALLBACK_MODEL='m')
    single('fallback-key-only', LLM_FALLBACK_API_KEY='k')
    single('fallback-custom-endpoint-only', LLM_FALLBACK_CUSTOM_ENDPOINT=good)
    single('fallback-custom-key-only', LLM_FALLBACK_CUSTOM_API_KEY='k')
    single('fallback-unknown-provider', LLM_FALLBACK_PROVIDER='nope', LLM_FALLBACK_MODEL='m', LLM_FALLBACK_API_KEY='k')
    single('fallback-remote-without-key', **{**fallback_ok, 'LLM_FALLBACK_API_KEY': ''})
    single('fallback-remote-with-custom-key', **fallback_ok, LLM_FALLBACK_CUSTOM_API_KEY='x')
    single('fallback-remote-with-custom-endpoint', **fallback_ok, LLM_FALLBACK_CUSTOM_ENDPOINT='x')
    single('fallback-primary-invalid-reported-first', LLM_PROVIDER='nope', LLM_FALLBACK_PROVIDER='nope')
    single('fallback-local-with-key', LLM_FALLBACK_PROVIDER='local', LLM_FALLBACK_MODEL='m',
           LLM_FALLBACK_API_KEY='k', BT_LOCAL_URL=local_url)

    # --- per-reader provider overrides in the dual deployment
    add('override-cwa-provider-present-empty', BT_CWA_LLM_PROVIDER='')
    add('override-cwa-api-key-present-empty', BT_CWA_LLM_API_KEY='')  # gitleaks:allow (synthetic fixture value)
    add('override-cwa-model', BT_CWA_LLM_MODEL='cwa-model')
    add('override-cwa-key', BT_CWA_LLM_API_KEY='cwa-secret')  # gitleaks:allow (synthetic fixture value)
    add('override-kavita-key-set-for-local', BT_KAVITA_LLM_API_KEY='k')  # gitleaks:allow (synthetic fixture value)
    add('override-kavita-local-url-bad', BT_KAVITA_LOCAL_URL='http://h/wrong')
    add('override-kavita-local-url-absent-falls-back-to-global',
        BT_KAVITA_LOCAL_URL=None, BT_LOCAL_URL=local_url)
    add('override-kavita-local-url-absent-no-global', BT_KAVITA_LOCAL_URL=None)
    add('override-cwa-local-url-with-global-provider-local', LLM_PROVIDER='local', LLM_API_KEY='',
        BT_CWA_LOCAL_URL=local_url, BT_KAVITA_LOCAL_URL=local_url)
    add('override-cwa-fallback-set', BT_CWA_LLM_FALLBACK_PROVIDER='openai', BT_CWA_LLM_FALLBACK_MODEL='m',
        BT_CWA_LLM_FALLBACK_API_KEY='fk')
    add('override-cwa-fallback-incomplete', BT_CWA_LLM_FALLBACK_PROVIDER='openai')
    add('override-cwa-custom', BT_CWA_LLM_PROVIDER='openai-compatible', BT_CWA_LLM_API_KEY='',
        BT_CWA_LLM_CUSTOM_ENDPOINT=good, BT_CWA_LLM_CUSTOM_API_KEY='ck')
    add('override-cwa-custom-inherits-shared-key', BT_CWA_LLM_PROVIDER='openai-compatible',
        BT_CWA_LLM_CUSTOM_ENDPOINT=good, BT_CWA_LLM_CUSTOM_API_KEY='ck')
    add('override-other-reader-keys-do-not-leak', BT_CWA_LLM_MODEL='cwa-only', BT_KAVITA_LLM_FALLBACK_MODEL='kv')
    add('override-for-disabled-reader-ignored', cwa_only(), BT_KAVITA_LLM_PROVIDER='nope')
    add('provider-error-names-failing-reader', BT_KAVITA_LLM_MODEL='')
    add('provider-error-cwa-before-kavita', LLM_API_KEY='', BT_KAVITA_LLM_PROVIDER='nope')

    # --- edge trusted proxies and the reader identity header
    edge = [
        '', '198.51.100.8/32, 192.0.2.8/32,192.0.2.8', '192.0.2.8', '192.0.2.8/32', '192.0.2.8,198.51.100.8',
        '198.51.100.8,192.0.2.8', ' 192.0.2.8', '192.0.2.8 ', '192.0.2.8, ', ',192.0.2.8', '192.0.2.8,,198.51.100.8',
        '192.0.2.0/24', '192.0.2.8/31', '192.0.2.8/033', '192.0.2.8/32/32', '192.0.2.8/', '/32', 'edge.example.test',
        '127.0.0.1\ninclude evil;', '2001:db8::8', '::1', '0.0.0.0', '0.0.0.0/32', '224.0.0.1', '239.255.255.255',
        '255.255.255.255', '127.0.0.1', '10.0.0.1%eth0', '192.0.2.08', '192.0.2.8\t', '192.0.2.8, 198.51.100.8',
        '\u0661\u0662\u0667.0.0.1', '192.0.2.8\u00a0', '1.1.1.1,' * 32 + '2.2.2.2', ','.join(f'10.0.0.{i}' for i in range(1, 33)),
        ','.join(f'10.0.0.{i}' for i in range(1, 34)), ','.join(['10.0.0.1'] * 40), '10.0.0.1,' * 2000,
        '10.0.0.1/32,10.0.0.1', '1.2.3.4,5.6.7.8,1.2.3.4', '192.0.2.8\x7f', '\x00',
        '0.0.0.1', '1.2.3', '1.2.3.4.5', '1.2.3.256', '+1.2.3.4', '٠.٠.٠.١', '192.0.2.8;',
    ]
    for index, value in enumerate(edge):
        put(f'edge-trust-{index:02d}', 'BT_EDGE_TRUSTED_PROXIES', value)
    put('edge-trust-single-reader', 'BT_EDGE_TRUSTED_PROXIES', '198.51.100.8', cwa_only())
    put('edge-trust-invalid-before-allocations', 'BT_EDGE_TRUSTED_PROXIES', 'x', None)
    add('edge-trust-error-precedes-allocation-error', BT_EDGE_TRUSTED_PROXIES='x', BT_MAX_CONCURRENT='x')
    add('allocation-error-without-edge', BT_MAX_CONCURRENT='x')
    for index, value in enumerate([
        'Remote-User', 'X-Remote-User', 'X', 'a' * 64, 'a' * 65, '', '-User', 'User-', 'User_Name', 'User Name',
        'User:', 'Us\u00e9r', 'User\n', '\nUser', 'User\x00', '1abc', 'x' * 63 + '-',
        'User-Agent', 'uSeR-aGeNt', 'Cookie', 'COOKIE', 'X-Forwarded-For', 'x-forwarded-host', 'X-Forwarded-Port',
        'X-Forwarded-Proto', 'X-Real-IP', 'Forwarded', 'Host', 'Authorization', 'Connection', 'Content-Length',
        'Transfer-Encoding', 'Upgrade', 'X-Authentik-Groups', 'X-Authentik-Uid', 'X-BT-Roles', 'X-Bt-Subject',
        'X-Forwarded-Server', 'Remote-Groups', '\uff38-User', 'X--User', '9', 'A-',
    ]):
        put(f'identity-header-{index:02d}', 'BT_CWA_IDENTITY_HEADER', value)
    put('identity-header-single-kavita', 'BT_CWA_IDENTITY_HEADER', 'Cookie', kavita_only())
    put('identity-header-custom-both-readers', 'BT_CWA_IDENTITY_HEADER', 'X-Reader-User')

    # --- request deadline (validated by process_specs, not by from_environment)
    deadlines = [
        '90', '150.25', '1e2', 'inf', 'nan', ' 90 ', '٩٠', '0', '-1', '1_0', '0x10', '1e400', '+5', '.5', '5.',
        '1.e1', 'Infinity', '-inf', '+inf', 'iNf', 'NaN', '-nan', '1,5', '', 'abc', '٠', '1e-400', '0.0', '-0.0',
        '1__0', '_1', '1_', '1e1_0', '\u00a090', '９０', '1e٣', '1E2', '1e+2', '1e-2', '0e5', '  ', '\t90\n',
        '90\x00', '9' * 400, '1' + '0' * 400, '١٢٣.٥', '1.5.2', '--1', '+-1', 'e5', '1e', '0.000001', '1e-320',
        '1_000.5', '1._5', '1_.5', '١_٠', 'infinit', '+infinity', '\u2212' + '1', '3\u00b2', '\x0c90', '90\x1f',
        '0b1', '0o7', '\u202f90', '90\u1680', '\u20290', '9\u200b0', '٩٠\x1f', '\x1f 90', ' \x1f90', '9٠', '1.0e+5_0', '5e0', '4.9e-324', '2e-324',
    ]
    for index, value in enumerate(deadlines):
        put(f'request-deadline-{index:02d}', 'BT_REQUEST_DEADLINE_SECONDS', value)
    put('request-deadline-absent-uses-default', 'BT_REQUEST_DEADLINE_SECONDS', None)
    put('request-deadline-invalid-single-reader', 'BT_REQUEST_DEADLINE_SECONDS', 'x', cwa_only())
    add('request-deadline-error-after-config-error', BT_REQUEST_DEADLINE_SECONDS='x', BT_BATCH_SIZE='0')

    # --- proxy-only values
    for index, value in enumerate(['2g', '', '512m', 'weird value', '0', '10G', 'x' * 100]):
        put(f'cwa-max-body-size-{index}', 'BT_CWA_MAX_BODY_SIZE', value)
    put('cwa-max-body-size-absent', 'BT_CWA_MAX_BODY_SIZE', None)
    for index, value in enumerate(['dev', '', '2.5.3', 'a b', '\u00e9']):
        put(f'ui-version-{index}', 'BT_UI_VERSION', value)
    put('ui-version-absent', 'BT_UI_VERSION', None)

    # --- required ASCII values
    for label, value in [('trailing-space', ' '), ('tab', '\t'), ('nul', '\x00'), ('del', '\x7f'),
                         ('latin1', '\u00e9'), ('newline', '\n')]:
        put(f'required-ascii-version-{label}', 'BT_CWA_READER_VERSION', '4.0.6' + value)
        put(f'required-ascii-profile-{label}', 'BT_KAVITA_AUTH_PROFILE', 'reader-session' + value)
        put(f'required-ascii-origin-{label}', 'BT_KAVITA_PUBLIC_ORIGIN', 'https://kavita.example.test' + value)
    put('required-interior-space-version', 'BT_CWA_READER_VERSION', '4.0 .6')
    return cases


def extract():
    activate_reference()
    import hub_runtime

    results = []
    for case in build_cases():
        environment = case['environment']
        try:
            config = hub_runtime.HubConfig.from_environment(environment)
            specs = hub_runtime.process_specs(config)
        except hub_runtime.HubConfigError as error:
            result = {'error': str(error)}
        except Exception as error:  # noqa: BLE001 - an uncaught reference failure is the observation
            result = {'internal_error': type(error).__name__}
        else:
            for reader, spec in zip(config.readers, specs):
                assert dict(spec.environment) == reader.environment
            result = {
                'readers': [
                    {'name': reader.name, 'api_port': reader.api_port, 'proxy_port': reader.proxy_port,
                     'published_port': reader.published_port, 'environment': dict(reader.environment),
                     'proxy_environment': dict(reader.proxy_environment)}
                    for reader in config.readers
                ],
                'nginx_environment': dict(specs[-1].environment),
            }
        results.append({**case, 'result': result})
    return {'scope': 'frozen reference hub configuration vectors; synthetic environments only',
            'cases': results}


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
    observed = run_extractor('tools.parity.m5_hub')
    if args.record:
        print(json.dumps(observed, ensure_ascii=False, indent=1, sort_keys=True))
        return
    recorded = FIXTURE.read_text(encoding='utf-8')
    if recorded != json.dumps(observed, ensure_ascii=False, indent=1, sort_keys=True) + '\n':
        sys.exit('reference M5 hub vectors differ from the frozen fixture')
    print('reference M5 hub vectors match the frozen fixture')


if __name__ == '__main__':
    main()
