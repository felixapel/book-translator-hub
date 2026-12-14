"""Differential cases for the Nginx/browser-config renderer (M4).

Each case is a synthetic environment, optional ``resolv.conf``/``hosts``/
``/proc/net/route`` contents, a template variant, optional pre-existing
outputs and an argument vector. The frozen reference ``proxy/render_config.py``
(``main``, in-process, with the system-file constants patched) records the
exit status, the exact stderr, and every file in the output directory with its
exact bytes and mode. ``rust-runtime/crates/candidate/tests/proxy_contract.rs``
replays every case through the library entry point with fixture system files.

``--candidate BINARY`` runs the real ``bth-proxy-config`` binary for the cases
whose outcome does not depend on ``/etc/resolv.conf``, ``/etc/hosts`` or
``/proc/net/route`` (flagged ``binary`` at record time: the reference result
must be identical with the case's own files, with none, and with a probe set).
The remaining cases are replayed only by the library test because the binary
has no production override for the fixed system paths. A crash case (an
exception the reference does not catch, exit 1 with a traceback) compares the
exit status only.

    python -m tools.parity.m4_proxy --record > tests/parity/fixtures/reference-m4-proxy.json
    python -m tools.parity.m4_proxy --check
    python3 -m tools.parity.m4_proxy --candidate rust-runtime/target/debug/bth-proxy-config
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from unittest import mock

from tools.parity.source import activate_reference, run_extractor

FIXTURE = Path(__file__).resolve().parents[2] / 'tests/parity/fixtures/reference-m4-proxy.json'
TEST_FILE = 'tests/python/test_proxy_config.py'
PLACEHOLDERS = [
    '${BT_EDGE_REAL_IP_DIRECTIVES}', '${BT_PROXY_NAMESPACE}', '${BT_BROWSER_CONFIG_PATH}',
    '${BT_READER_UPSTREAM_ROUTING}', '${BT_READER_UPSTREAM}', '${BT_API_UPSTREAM}', '${BT_PROXY_PORT}',
    '${BT_UI_VERSION}', '${BT_CWA_IDENTITY_HEADER}', '${BT_PUBLIC_SCHEME}', '${BT_PUBLIC_HOST}',
    '${BT_SESSION_COOKIE_NAME}', '${BT_API_COOKIE_SOURCE}', '${BT_CWA_MAX_BODY_SIZE}',
]
COMPLETE = '\n'.join(PLACEHOLDERS)
BASE = {
    'CWA_UPSTREAM': 'http://calibre-web:8083',
    'BT_API_UPSTREAM': 'http://book-translator-api:8390',
    'BT_PROXY_PORT': '8080',
    'BT_UI_VERSION': '2.1.4',
    'BT_PUBLIC_ORIGIN': 'https://books.example.test:8443',
    'BT_CWA_MAX_BODY_SIZE': '2g',
    'BT_CWA_IDENTITY_HEADER': 'Remote-User',
    'BT_BROWSER_AUTH_MODE': 'cwa_session',
    'BT_BROWSER_CREDENTIALS': 'same-origin',
    'BT_BATCH_SIZE': '5',
    'BT_CLIENT_PREFETCH_GAP_MS': '0',
}
IP_UPSTREAMS = {'CWA_UPSTREAM': 'http://192.0.2.50:8083', 'BT_API_UPSTREAM': 'http://192.0.2.51:8390'}
KAVITA = {
    'BT_READER_TYPE': 'kavita', 'BT_READER_UPSTREAM': 'http://kavita:5000', 'CWA_UPSTREAM': None,
    'BT_READER_VERSION': '0.9.0.2', 'BT_READER_CONTRACT_VERSION': 'kavita-0.9.0.2-epub-v1',
    'BT_BROWSER_AUTH_MODE': 'reader_session', 'BT_BROWSER_CREDENTIALS': 'same-origin',
}
DNS = {'resolv': 'nameserver 127.0.0.11\n'}
ROUTES = ('Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT\n'
          'eth0\t00000000\t010019AC\t0003\t0\t0\t0\t00000000\t0\t0\t0\n'
          'eth0\t000019AC\t00000000\t0001\t0\t0\t0\t0000FFFF\t0\t0\t0\n')
PROBE = {'resolv': 'nameserver 192.0.2.53\nnameserver 2001:db8::53\n', 'hosts': '',
         'route': ROUTES}
R, V, N = 'ProxyConfigRendererTests.', 'RenderConfigValidationTests.', 'ReaderUpstreamRoutingTests.'
G, E = 'EdgeGatewayTrustTests.', 'RenderConfigEntryTests.'
PARTIAL = {
    G + 'test_other_peers_and_unreadable_routes_stay_quiet':
        'the IPv6 peer string is rejected by edge-trust parsing before the gateway check, so '
        '_edge_gateway_warning(("2001:db8::1",)) is unreachable through the renderer; the IPv4 peer '
        'and missing-route halves are covered, and proxy_contract.rs::default_gateway_warning_never_prints_the_peer '
        'asserts them against fixture route text',
    G + 'test_route_table_without_a_default_route_has_no_gateway':
        '_default_gateways returns a set that is only observable through the warning (no warning for a '
        'peer that would match); proxy_contract.rs::default_gateway_warning_never_prints_the_peer is the '
        'Rust-only check of the warning decision',
    G + 'test_malformed_gateway_entries_are_skipped':
        'the exact gateway set is only observable through the warning for the peers the renderer admits',
    V + 'test_failed_writes_leave_no_temporary_files_behind':
        '_atomic_write is private: observed through the directory-as-output case (no .name.* leftovers in '
        'the recorded tree); proxy_contract.rs::atomic_write_failure_leaves_no_temporary_file_and_keeps_the_target '
        'calls atomic_write directly',
}


def make_env(overrides=None, base=BASE):
    env = dict(base)
    for name, value in (overrides or {}).items():
        if value is None:
            env.pop(name, None)
        else:
            env[name] = value
    return env


def build_templates(reference):
    templates = {
        'default': (reference / 'proxy/nginx.conf.template').read_text(encoding='utf-8'),
        'complete': COMPLETE,
        'unresolved': '\n'.join([*PLACEHOLDERS, '${BT_BOGUS_PLACEHOLDER}']),
        'unresolved_cwa': COMPLETE + '\n${CWA_LEFTOVER}',
        'unresolved_empty_name': COMPLETE + '\n${BT_}',
        'unresolved_dollar_prefix': COMPLETE + '\n$${BT_X}}',
        'lowercase_not_a_placeholder': COMPLETE + '\n${BT_lower} ${FOO} ${BT_X $ { BT_X}',
        'unterminated': COMPLETE + '\n${BT_UNTERMINATED',
        'crlf': '\r\n'.join(PLACEHOLDERS) + '\r\n',
        'lone_cr': '\r'.join(PLACEHOLDERS) + '\r',
        'bom_and_unicode': '\ufeff# caf\u00e9 \u2028\n' + COMPLETE + '\n',
        'repeated': '\n'.join(PLACEHOLDERS) + '\n' + '\n'.join(PLACEHOLDERS[::-1]) + '\n$bt${BT_PROXY_NAMESPACE}_x\n',
        'empty': '',
        'invalid_utf8': {'hex': (COMPLETE + '\n').encode().hex() + 'ff'},
    }
    for index, placeholder in enumerate(PLACEHOLDERS):
        templates[f'missing_{index:02d}'] = '\n'.join(p for p in PLACEHOLDERS if p != placeholder)
    templates['missing_two_port_then_namespace'] = '\n'.join(
        p for p in PLACEHOLDERS if p not in ('${BT_PROXY_PORT}', '${BT_PROXY_NAMESPACE}'))
    templates['missing_two_port_then_version'] = '\n'.join(
        p for p in PLACEHOLDERS if p not in ('${BT_PROXY_PORT}', '${BT_UI_VERSION}'))
    return templates


# --------------------------------------------------------------------- cases

def build_cases():
    cases = []

    def add(name, covers=(), over=None, template='complete', system=None, **extra):
        case = {'name': name, 'covers': list(covers), 'env': dict(over or {}), 'template': template,
                'system': dict(DNS if system is None else system)}
        case.update(extra)
        cases.append(case)

    # ---- edge trust
    for index, value in enumerate((None, '')):
        add(f'edge_empty_{index}', [R + 'test_empty_edge_trust_keeps_socket_peer_forwarding'],
            {'BT_EDGE_TRUSTED_PROXIES': value}, 'default')
    canonical = {'BT_EDGE_TRUSTED_PROXIES': '198.51.100.2/32, 192.0.2.8/32,192.0.2.8'}
    add('edge_canonical_sorted', [R + 'test_exact_edge_peers_are_canonicalized_without_changing_api_authority'],
        canonical, 'default')
    add('edge_canonical_sorted_ip', (), {**canonical, **IP_UPSTREAMS}, 'default')
    invalid_edge = (
        '0.0.0.0/0', '192.0.2.0/24', '2001:db8::/64', '*', 'edge.example.test', 'unix:/tmp/edge.sock',
        'fe80::1%eth0', '192.0.2.1,', ',192.0.2.1', '192.0.2.1,,192.0.2.2', '192.0.2.1\ninclude /tmp/evil;',
        '192.0.2.1\t', '192.0.2.1\x7f', '192.0.2.1; include /tmp/evil;', '192.0.2.1:8080', ' 192.0.2.1',
        '0.0.0.0', '0.0.0.0/32', '::', '224.0.0.1', 'ff02::1', '::ffff:192.0.2.1', '2001:db8::8',
        '2001:db8::8/128', '::1', ','.join(f'192.0.2.{i}' for i in range(1, 34)), '192.0.2.1,' * 500,
        # extras: prefix spellings, malformed octets, whitespace and non-ASCII
        '192.0.2.1/33', '192.0.2.1/032', '192.0.2.1/', '/32', '192.0.2.1/32/32', '192.0.2.1/ 32', '192.0.2.1/+32',
        '192.0.2.1/255.255.255.255', '1.2.3', '01.2.3.4', '192.0.2.256', '192.0.2.1.5', '0x7f.0.0.1', '1.2.3.4%',
        '239.255.255.255', '255.255.255.255/32', '192.0.2.1 192.0.2.2', '192.0.2.\u0661', '\u0661\u0669\u0662.0.2.1',
        '192.0.2.1,\u00a0192.0.2.2', '192.0.2.1\r', '192.0.2.1,\n192.0.2.2', '1' * 4097, '192.0.2.1,' * 409 + '192.0.2.1,',
        '[192.0.2.1]', '192.0.2.1/0', '::ffff:1.2.3.4/128', '192.0.2.1 /32',
    )
    for index, value in enumerate(invalid_edge):
        covers = [R + 'test_edge_trust_rejects_ambiguous_or_unbounded_authority_before_writes'] if index < 27 else []
        add(f'edge_invalid_{index:02d}', covers, {'BT_EDGE_TRUSTED_PROXIES': value})
    add('edge_whitespace_only', [R + 'test_whitespace_edge_trust_is_not_the_empty_default'],
        {'BT_EDGE_TRUSTED_PROXIES': ' '}, 'default')
    for index, value in enumerate((
            '192.0.2.1 ,192.0.2.2', '192.0.2.1,  192.0.2.2', '192.0.2.2,192.0.2.10,192.0.2.1', '10.0.0.9/32',
            '192.0.2.1/32,192.0.2.1', '255.255.255.254', '0.0.0.1', '127.0.0.1', '223.255.255.255', '240.0.0.1',
            '192.0.2.1,' * 408 + '192.0.2.1')):
        add(f'edge_valid_{index:02d}', (), {'BT_EDGE_TRUSTED_PROXIES': value})
    peers = ','.join([f'192.0.2.{index}' for index in range(1, 33)] + ['192.0.2.1/32'])
    add('edge_maximum_with_duplicate', [R + 'test_maximum_exact_edge_set_accepts_duplicate_host_forms'],
        {'BT_EDGE_TRUSTED_PROXIES': peers}, 'default')
    add('edge_thirty_three', (), {'BT_EDGE_TRUSTED_PROXIES': peers + ',192.0.2.99'})
    for index, over in enumerate(({'BT_EDGE_TRUSTED_PROXIES': '192.0.2.0/24'}, {'BT_CWA_IDENTITY_HEADER': 'User-Agent'})):
        add(f'preserve_outputs_{index}', [R + 'test_invalid_security_settings_preserve_existing_outputs'], over,
            'default', prefill={'proxy.conf': 'retained nginx configuration',
                                'browser-config.json': 'retained browser configuration'})
    add('replace_existing_outputs', (), None, 'default',
        prefill={'proxy.conf': 'retained nginx configuration', 'browser-config.json': 'retained browser configuration'})

    # ---- identity header
    add('identity_header_x_reader_login', [R + 'test_forwarded_identity_is_stripped_on_all_three_upstream_routes'],
        {'BT_CWA_IDENTITY_HEADER': 'X-Reader-Login'}, 'default')
    managed = ('User-Agent', 'uSeR-aGeNt', 'Host', 'Cookie', 'Authorization', 'X-Forwarded-For', 'X-Real-IP',
               'X-BT-Subject', 'Connection')
    more_managed = ('content-length', 'FORWARDED', 'transfer-encoding', 'Upgrade', 'x-authentik-groups',
                    'X-Authentik-UID', 'x-bt-roles', 'X-Forwarded-Host', 'X-Forwarded-Port', 'X-FORWARDED-PROTO')
    for index, header in enumerate(managed + more_managed):
        add(f'identity_header_managed_{index:02d}',
            [R + 'test_identity_header_cannot_collide_with_managed_context_or_credentials'] if index < 9 else [],
            {'BT_CWA_IDENTITY_HEADER': header})
    long_ok, long_bad = 'A' + 'b' * 63, 'A' + 'b' * 64
    for index, header in enumerate(('Remote_User', 'Remote-User; include', 'x', '1-a', long_ok, long_bad, '-a', 'a-',
                                    'a b', 'a\n', 'caf\u00e9', 'X-\uff21', '\u0661', 'Remote.User', 'a:b', '')):
        add(f'identity_header_token_{index:02d}',
            [V + 'test_tokens_are_bounded_against_nginx_injection'] if header == 'Remote_User' else [],
            {'BT_CWA_IDENTITY_HEADER': header})
    add('identity_header_unset', [V + 'test_required_values_must_be_clean_non_empty_ascii'],
        {'BT_CWA_IDENTITY_HEADER': None})

    # ---- TLS, cookie name, default render
    add('upstream_tls_https', [R + 'test_proxy_verifies_upstream_tls_and_streams_reader_uploads'],
        {'CWA_UPSTREAM': 'https://reader.example.test'}, 'default')
    add('upstream_tls_https_ip', (), {**IP_UPSTREAMS, 'CWA_UPSTREAM': 'https://192.0.2.50'}, 'default')
    add('cookie_name_plus_literal', [R + 'test_custom_cookie_name_is_a_literal_match'],
        {'BT_SESSION_COOKIE_NAME': '__Host-bt+session'}, 'default')
    for index, name in enumerate(('__Host-!#$%&\'*+.^_`|~-a0Z', '__Host-bt.session', '__Host-', '__Host-' + 'a' * 121,
                                  '__Host-' + 'a' * 122, '__host-bt', 'bt-session', '__Host-bt-session', '', 'a b',
                                  'caf\u00e9', '\uff21\uff22', '\u0661', '__Host-a=b', '__Host-a;b', '__Host-a"b',
                                  '__Host-a\\b', '__Host-a\n', '__Host-{x}', '__Host-(x)', '__Host-[x]', '__Host-a/b')):
        add(f'cookie_name_secure_{index:02d}', (), {'BT_SESSION_COOKIE_NAME': name})
    for index, name in enumerate(('bt-session', 'x', 'a.b+c', '__Host-bt', 'caf\u00e9', 'a' * 128, 'a' * 129, '$x')):
        add(f'cookie_name_plain_{index:02d}', (), {'BT_PUBLIC_ORIGIN': 'http://books.example.test',
                                                    'BT_SESSION_COOKIE_NAME': name})
    add('cookie_name_plain_default', (), {'BT_PUBLIC_ORIGIN': 'http://books.example.test'}, 'default')
    add('valid_default', [R + t for t in (
        'test_valid_contract_renders_only_validated_values', 'test_via_bearing_clients_still_get_proxied_compression',
        'test_compressed_responses_advertise_accept_encoding_in_vary', 'test_gzip_types_cover_reader_asset_mime_types',
        'test_injected_loader_script_defers_until_dom_is_parsed')], None, 'default')
    add('valid_default_ip', (), IP_UPSTREAMS, 'default')

    # ---- browser contracts
    add('browser_forwarded', [R + 'test_forwarded_browser_contract_sends_cookie_only_to_identity_edge'],
        {'BT_BROWSER_AUTH_MODE': 'forwarded', 'BT_BROWSER_CREDENTIALS': 'include'}, 'default')
    add('browser_forwarded_ip', (), {**IP_UPSTREAMS, 'BT_BROWSER_AUTH_MODE': 'forwarded',
                                    'BT_BROWSER_CREDENTIALS': 'include'}, 'default')
    add('reader_session_kavita', [R + 'test_reader_session_proxy_contains_raw_credentials_to_exchange_only'],
        KAVITA, 'default')
    add('reader_session_kavita_ip', (), {**KAVITA, 'BT_READER_UPSTREAM': 'http://192.0.2.60:5000',
                                         'BT_API_UPSTREAM': 'http://192.0.2.51:8390'}, 'default')
    add('kavita_0_9_1_4_ok', [R + 'test_kavita_0_9_1_4_requires_and_renders_its_exact_contract'],
        {**KAVITA, 'BT_READER_VERSION': '0.9.1.4', 'BT_READER_CONTRACT_VERSION': 'kavita-0.9.1.4-epub-v1'})
    add('kavita_0_9_1_4_wrong_contract', [R + 'test_kavita_0_9_1_4_requires_and_renders_its_exact_contract'],
        {**KAVITA, 'BT_READER_VERSION': '0.9.1.4'})
    add('batch_controls_valid', [R + 'test_browser_batch_controls_are_bounded_and_render_as_numbers'],
        {'BT_BATCH_SIZE': '10', 'BT_CLIENT_PREFETCH_GAP_MS': '1000'})
    for index, (name, value) in enumerate((
            ('BT_BATCH_SIZE', '0'), ('BT_BATCH_SIZE', '51'), ('BT_BATCH_SIZE', '1.5'),
            ('BT_CLIENT_PREFETCH_GAP_MS', '-1'), ('BT_CLIENT_PREFETCH_GAP_MS', '10001'),
            ('BT_CLIENT_PREFETCH_GAP_MS', '1.5'))):
        add(f'batch_controls_invalid_{index}', [R + 'test_browser_batch_controls_are_bounded_and_render_as_numbers',
                                                V + 'test_browser_contract_pairs_and_bounds_fail_closed'
                                                if value in ('1.5', '51', '-1', '10001') else R + 'test_browser_batch_controls_are_bounded_and_render_as_numbers'],
            {name: value})
    digit_values = ('1', '50', '05', '005', '+5', '-5', '', ' ', '5 ', ' 5', '5_0', '5.0', '1e1', '\u0663', '\uff15\uff10',
                    '\u0665\u0660', '\U0001d7d6', '\u00b2', '\u2463', '\u0e55', '\u096a', '0' * 4299 + '5',
                    '0' * 4300 + '5', '1' * 4301, '9' * 30, '\u0663\u0660\u00b2', '5\n', '\x0b5', '٣', 'five')
    for index, value in enumerate(digit_values):
        add(f'batch_size_value_{index:02d}', (), {'BT_BATCH_SIZE': value})
        add(f'prefetch_gap_value_{index:02d}', (), {'BT_CLIENT_PREFETCH_GAP_MS': value})
        add(f'proxy_port_value_{index:02d}', (), {'BT_PROXY_PORT': value})
    add('batch_unset_defaults', (), {'BT_BATCH_SIZE': None, 'BT_CLIENT_PREFETCH_GAP_MS': None})
    add('batch_prefetch_max', (), {'BT_CLIENT_PREFETCH_GAP_MS': '10000', 'BT_BATCH_SIZE': '50'})
    add('reader_cookie_namespace', [R + 'test_reader_specific_session_cookie_is_rendered_without_cross_reader_alias'],
        {**KAVITA, 'BT_SESSION_COOKIE_NAME': '__Host-bt-kavita-session', 'BT_PROXY_NAMESPACE': 'kavita',
         'BT_BROWSER_CONFIG_PATH': '/tmp/nginx/browser-config-kavita.json'}, 'default')
    for name, value in (('BT_PROXY_NAMESPACE', 'kavita; include /tmp/evil'), ('BT_BROWSER_CONFIG_PATH', '/etc/passwd'),
                        ('BT_BROWSER_CONFIG_PATH', '/tmp/nginx/config.json; include /tmp/evil')):
        add(f'injection_{name.lower()}_{len(cases)}', [R + 'test_proxy_namespace_and_browser_config_path_reject_nginx_injection']
            + ([V + 'test_tokens_are_bounded_against_nginx_injection'] if value in ('/etc/passwd', 'kavita; include /tmp/evil') else []),
            {name: value})
    add('injection_config_path_include', [V + 'test_tokens_are_bounded_against_nginx_injection'],
        {'BT_BROWSER_CONFIG_PATH': '/tmp/nginx/browser-config.json; include'})
    add('injection_namespace_include', [V + 'test_tokens_are_bounded_against_nginx_injection'],
        {'BT_PROXY_NAMESPACE': 'kavita; include'})
    for index, value in enumerate(('kavita', 'a', 'a' * 32, 'a' * 33, 'Kavita', '1a', '_a', 'a-b', 'a_b0', '', ' ',
                                   'a\n', 'caf\u00e9', '\u0661', 'a b')):
        add(f'namespace_value_{index:02d}', (), {'BT_PROXY_NAMESPACE': value})
    for index, value in enumerate((
            '/tmp/nginx/browser-config.json', '/tmp/nginx/browser-config-a.json', '/tmp/nginx/browser-config-' + 'a' * 32 + '.json',
            '/tmp/nginx/browser-config-' + 'a' * 33 + '.json', '/tmp/nginx/browser-config-Kavita.json',
            '/tmp/nginx/browser-config-.json', '/tmp/nginx/browser-config-1a.json', '/tmp/nginx/browser-config-a_b-c.json',
            '/tmp/nginx/browser-config.json\n', '', '/tmp/nginx/browser-config.JSON', '/tmp/nginx/../browser-config.json',
            '/tmp/nginx/browser-config-a/b.json', '/tmp/nginx/browser-config-caf\u00e9.json', '/tmp/nginx/browser-config')):
        add(f'config_path_value_{index:02d}', (), {'BT_BROWSER_CONFIG_PATH': value})
    reader_cases = (
        ('BT_READER_TYPE', 'unknown'), ('BT_READER_VERSION', '0.9.0.1'), ('BT_READER_CONTRACT_VERSION', 'kavita-latest'))
    for name, value in reader_cases:
        add(f'reader_contract_{name.lower()}', [R + 'test_reader_session_requires_exact_reader_contract'],
            {**KAVITA, 'BT_CWA_IDENTITY_HEADER': 'Remote-User', name: value})
    for index, (auth_mode, credentials) in enumerate((('forwarded', 'omit'), ('forwarded', 'same-origin'),
                                                      ('cwa_session', 'include'), ('token', 'omit'),
                                                      ('reader_session', 'include'), ('', ''), ('cwa_session', ''),
                                                      ('forwarded', 'include'), ('Forwarded', 'include'))):
        add(f'auth_pair_{index}', [R + 'test_browser_auth_and_credentials_must_be_a_supported_pair']
            + ([V + 'test_browser_contract_pairs_and_bounds_fail_closed'] if auth_mode == 'token' else []),
            {'BT_BROWSER_AUTH_MODE': auth_mode, 'BT_BROWSER_CREDENTIALS': credentials})
    add('reader_session_unset_type', (), {**KAVITA, 'BT_READER_TYPE': None})
    for index, over in enumerate((
            {'BT_READER_TYPE': 'unknown'}, {'BT_READER_VERSION': '0.9.9.9'}, {'BT_READER_CONTRACT_VERSION': 'kavita-latest'},
            {'BT_READER_TYPE': 'cwa', 'BT_READER_VERSION': '4.0.6', 'BT_READER_CONTRACT_VERSION': 'wrong'},
            {'BT_READER_TYPE': 'cwa', 'BT_READER_VERSION': '3.0.0', 'BT_READER_CONTRACT_VERSION': 'cwa-epub-v1'},
            {'BT_READER_TYPE': 'cwa', 'BT_READER_VERSION': '4.0.6', 'BT_READER_CONTRACT_VERSION': 'cwa-epub-v1'},
            {'BT_READER_TYPE': 'cwa', 'BT_READER_VERSION': '3.1.4', 'BT_READER_CONTRACT_VERSION': 'cwa-epub-v1'},
            {'BT_READER_TYPE': 'cwa', 'BT_READER_VERSION': '4.12.345', 'BT_READER_CONTRACT_VERSION': 'cwa-epub-v1'},
            {'BT_READER_TYPE': 'cwa', 'BT_READER_VERSION': '4.0', 'BT_READER_CONTRACT_VERSION': 'cwa-epub-v1'},
            {'BT_READER_TYPE': 'cwa', 'BT_READER_VERSION': '4..1', 'BT_READER_CONTRACT_VERSION': 'cwa-epub-v1'},
            {'BT_READER_TYPE': 'cwa', 'BT_READER_VERSION': '4.0.6.1', 'BT_READER_CONTRACT_VERSION': 'cwa-epub-v1'},
            {'BT_READER_TYPE': 'cwa', 'BT_READER_VERSION': '04.0.6', 'BT_READER_CONTRACT_VERSION': 'cwa-epub-v1'},
            {'BT_READER_TYPE': 'cwa', 'BT_READER_VERSION': '4.0.x', 'BT_READER_CONTRACT_VERSION': 'cwa-epub-v1'},
            {'BT_READER_TYPE': 'cwa', 'BT_READER_VERSION': '3.1.4', 'BT_READER_CONTRACT_VERSION': 'kavita-0.9.0.2-epub-v1'},
            {'BT_READER_TYPE': 'kavita', 'BT_READER_VERSION': '0.9.1.4', 'BT_READER_CONTRACT_VERSION': 'kavita-0.9.1.4-epub-v1'},
            {'BT_READER_TYPE': 'kavita', 'BT_READER_VERSION': '0.9.1.4', 'BT_READER_CONTRACT_VERSION': 'cwa-epub-v1'},
            {'BT_READER_TYPE': 'kavita', 'BT_READER_VERSION': None}, {'BT_READER_TYPE': 'kavita', 'BT_READER_CONTRACT_VERSION': None},
            {'BT_READER_VERSION': '../x'}, {'BT_READER_VERSION': 'a' * 65}, {'BT_READER_VERSION': ''},
            {'BT_READER_TYPE': ''}, {'BT_READER_TYPE': 'CWA'}, {'BT_READER_TYPE': ' kavita'},
            {'BT_READER_VERSION': '0.9.0.2\n'}, {'BT_READER_VERSION': '\uff10.9.0.2'})):
        covers = []
        if index <= 4:
            covers = [V + 'test_reader_session_contract_is_pinned_to_certified_readers']
        add(f'reader_contract_matrix_{index:02d}', covers, {**KAVITA, **over})
    for index, over in enumerate((
            {'BT_READER_TYPE': 'cwa', 'BT_READER_VERSION': '4.0.6', 'BT_READER_CONTRACT_VERSION': 'cwa-epub-v1',
             'BT_READER_UPSTREAM': None, 'CWA_UPSTREAM': 'http://calibre-web:8083'},)):
        add(f'reader_session_cwa_{index}', (), {**KAVITA, **over})

    # ---- required values and origins
    for index, over in enumerate(({'BT_PROXY_PORT': None}, {'BT_BROWSER_AUTH_MODE': ' '}, {'CWA_UPSTREAM': 'http://calibre-web:8083\n'})):
        add(f'required_value_{index}', [V + 'test_required_values_must_be_clean_non_empty_ascii'], over)
    for name in ('CWA_UPSTREAM', 'BT_API_UPSTREAM', 'BT_PROXY_PORT', 'BT_UI_VERSION', 'BT_PUBLIC_ORIGIN',
                 'BT_CWA_MAX_BODY_SIZE', 'BT_CWA_IDENTITY_HEADER', 'BT_BROWSER_AUTH_MODE', 'BT_BROWSER_CREDENTIALS'):
        for kind, value in (('unset', None), ('empty', ''), ('space', ' '), ('lead', ' x'), ('trail', 'x '),
                            ('tab', 'a\tb'), ('del', 'a\x7fb'), ('nonascii', 'caf\u00e9'), ('nul_like', 'a\x01'),
                            ('nbsp', '\u00a0')):
            add(f'required_{name.lower()}_{kind}', [R + 'test_public_origin_is_required_and_must_be_an_exact_http_origin']
                if (name, kind) in (('BT_PUBLIC_ORIGIN', 'unset'), ('BT_PUBLIC_ORIGIN', 'empty')) else [], {name: value})
    origins = (
        'books.example.test', 'file://books.example.test', 'https://user:pass@books.example.test',
        'https://books.example.test/path', 'https://books.example.test?query=1', 'https://books.example.test#fragment',
        'https://books.example.test\nserver { listen 9000; }',
        'http://h', 'HTTP://H', 'hTtPs://Books.Example.TEST:8443', 'https://h:443', 'http://h:0', 'http://h:00',
        'http://h:65535', 'http://h:65536', 'http://h:99999999999', 'http://h:' + '9' * 4400, 'http://h:+80',
        'http://h: ', 'http://h:80 ', 'http://h:\u0663', 'http://h:08', 'http://h:0080', 'http://h:80:90', 'http://h:a',
        'http://h:', 'http://h?', 'http://h#', 'http://h?#', 'http://h/', 'http://h//', 'http://h/?', 'http://h/#',
        'http://h/x', 'http://h/?x', 'http://h/#x', 'http://h;', 'http://h,', 'http://h\\', 'http://h:80/',
        'http://h@', 'http://@h', 'http://:@h', 'http://u@h', 'http://u:p@h', 'http://h:80@h2', 'http://[::1]@h',
        'http://u@[::1]', 'http://[::1]', 'http://[::1]:80', 'http://[::1]:', 'http://[::1]:0', 'http://[::]',
        'http://[::1', 'http://::1', 'http://::1]', 'http://[::1]x', 'http://[::1]x:80', 'http://x[::1]', 'http://[::1]/',
        'http://[::ffff:1.2.3.4]', 'http://[1.2.3.4]', 'http://[v1.x]', 'http://[v1.]', 'http://[vx.y]', 'http://[v.x]',
        'http://[abc]', 'http://[]', 'http://[2001:DB8::1]', 'http://[2001:db8:0:0:0:0:0:1]', 'http://[2001:db8::1%eth0]',
        'http://[2001:db8::1%ETH0]', 'http://[2001:db8::1%]', 'http://[2001:db8::1%a%b]', 'http://[fe80::1%25eth0]',
        'http://[::1%eth0]:8080', 'http://[1:2:3:4:5:6:7:8]', 'http://[1:2:3:4:5:6:7:8:9]', 'http://[::1.2.3.4]',
        'http://[::01.2.3.4]', 'http://[a]@v1.x', 'http://[::1]@[::2]', 'http://1.2.3.4', 'http://1.2.3.4:80',
        'http://01.2.3.4', 'http://1.2.3', 'http://1', 'http://1.2.3.4.5', 'http://256.1.1.1', 'http://0x7f.0.0.1',
        'http://0.0.0.0', 'http://255.255.255.255:65535', 'http://1.2.3.4%25', 'http://a%41', 'http://%41',
        'http://a..b', 'http://a.b.', 'http://-a', 'http://a-', 'http://_a', 'http://a_', 'http://a_b', 'http://a.b-c_d',
        'http://' + 'a' * 253, 'http://' + 'a' * 254, 'http://a' + '.' * 251 + 'a', 'http://caf\u00e9',
        'http://h.example.test:8080', 'http://H.EXAMPLE.test', 'http:/h', 'http:h', 'http:///h', '//h', 'http//h',
        '1http://h', 'ht+tp://h', 'ht-tp://h', 'h.t://h', 'ht_tp://h', 'http+x://h', 'http ://h', ':http://h',
        'http://h', 'http://', 'http:', 'http', 'https://', '://h', 'https://h:8443/x/../', 'ftp://h', 'ws://h',
        'http://h/%2e', 'http://h:80#', 'http://h?x#y', 'http://h#x?y', 'HTTP://H:80', 'http://[HTTP]',
        'http://a@b@c', 'http://a:b:c@h', 'http://h:80?', 'http://h:80?x', 'http://h:-1', 'http://h:1_0',
        'http://h:\uff18\uff10', 'http://h\u00a0', 'http://h\x7f', 'http://h\x01', 'http://h\t', ' http://h', 'http://h ',
    )
    for index, value in enumerate(origins):
        covers = []
        if index < 7:
            covers = [R + 'test_public_origin_is_required_and_must_be_an_exact_http_origin']
        add(f'public_origin_{index:03d}', covers, {'BT_PUBLIC_ORIGIN': value})
        if index >= 7:
            add(f'api_upstream_{index:03d}', (), {'BT_API_UPSTREAM': value})
        if index >= 7 and index % 3 == 0:
            add(f'reader_upstream_{index:03d}', (), {'CWA_UPSTREAM': value}, system={})
    for index, (name, value) in enumerate((
            ('CWA_UPSTREAM', 'file:///etc/passwd'), ('CWA_UPSTREAM', 'http://calibre-web:8083/admin'),
            ('CWA_UPSTREAM', 'http://user:secret@calibre-web:8083'), ('BT_API_UPSTREAM', 'http://api:8390/translate'),
            ('BT_API_UPSTREAM', 'http://api:bad'), ('BT_API_UPSTREAM', 'http://api:8390\ninclude /tmp/evil.conf'))):
        add(f'upstream_reject_{index}', [R + 'test_upstream_urls_reject_credentials_paths_and_non_http_schemes'], {name: value})
    for index, (over) in enumerate((
            {'BT_API_UPSTREAM': 'http://api:bad'}, {'BT_API_UPSTREAM': 'http://[::1'},
            {'BT_PUBLIC_ORIGIN': 'https://books.example.test:bad'}, {'CWA_UPSTREAM': 'ftp://calibre-web:8083'},
            {'CWA_UPSTREAM': 'http://calibre-web:8083/admin'}, {'CWA_UPSTREAM': 'http://calibre~web:8083/'},
            {'CWA_UPSTREAM': 'http://calibre-web:0'}, {'CWA_UPSTREAM': 'http://calibre-web:'})):
        add(f'authority_message_{index}', [V + 'test_authorities_must_be_exact_http_origins'], over)

    # ---- port, size, version
    for index, (name, value) in enumerate((
            ('BT_PROXY_PORT', '0'), ('BT_PROXY_PORT', '65536'), ('BT_PROXY_PORT', '8080; include /tmp/evil'),
            ('BT_CWA_MAX_BODY_SIZE', '0'), ('BT_CWA_MAX_BODY_SIZE', 'unlimited'), ('BT_CWA_MAX_BODY_SIZE', '2g; include /tmp/evil'),
            ('BT_UI_VERSION', '../../secret'), ('BT_UI_VERSION', 'v1\nscript'), ('BT_CWA_IDENTITY_HEADER', 'Remote_User'),
            ('BT_CWA_IDENTITY_HEADER', 'Remote-User; include'))):
        add(f'bounded_token_{index}', [R + 'test_port_size_and_ui_version_are_bounded_tokens'], {name: value})
    for index, (over) in enumerate((
            {'BT_PROXY_PORT': '8080.5'}, {'BT_PROXY_PORT': '65536'}, {'BT_CWA_MAX_BODY_SIZE': 'unlimited'},
            {'BT_UI_VERSION': '../secret'}, {'BT_CWA_IDENTITY_HEADER': 'Remote_User'},
            {'BT_SESSION_COOKIE_NAME': 'bt-session'}, {'BT_PROXY_NAMESPACE': 'kavita; include'},
            {'BT_BROWSER_CONFIG_PATH': '/etc/passwd'}, {'BT_BROWSER_CONFIG_PATH': '/tmp/nginx/browser-config.json; include'})):
        add(f'token_message_{index}', [V + 'test_tokens_are_bounded_against_nginx_injection'], over)
    for index, value in enumerate(('1', '2g', '2G', '10m', '1k', '1K', '9999999999', '9999999999g', '10000000000', '01',
                                   '1gg', 'g', '', '1 g', '1.5g', '-1', '+1', '0k', '1b', '1t', '1\u0663', '\u0663g',
                                   '1g\n', 'k1', '1_0')):
        add(f'size_value_{index:02d}', (), {'BT_CWA_MAX_BODY_SIZE': value})
    for index, value in enumerate(('a', '2.1.4', 'v1', 'A' + '.' * 63, 'A' + '.' * 64, '-a', '.a', 'a b', 'a/b', 'a+b',
                                   '1_2-3', 'caf\u00e9', '2.1.4\n', 'a' * 64, 'a' * 65, '0')):
        add(f'ui_version_value_{index:02d}', (), {'BT_UI_VERSION': value})

    # ---- reader upstream aliases
    kavita_env = {k: v for k, v in KAVITA.items() if k not in ('BT_READER_UPSTREAM', 'CWA_UPSTREAM')}
    add('alias_kavita_url', [V + 'test_reader_upstream_aliases_resolve_legacy_names_and_conflicts_fail'],
        {**kavita_env, 'BT_READER_UPSTREAM': None, 'CWA_UPSTREAM': None, 'KAVITA_URL': 'http://kavita-legacy:5000'})
    add('alias_cwa_url', [V + 'test_reader_upstream_aliases_resolve_legacy_names_and_conflicts_fail'],
        {'BT_READER_UPSTREAM': None, 'CWA_UPSTREAM': None, 'CWA_URL': 'http://calibre-web-legacy:8083'})
    add('alias_kavita_forbids_cwa_upstream', [V + 'test_reader_upstream_aliases_resolve_legacy_names_and_conflicts_fail'],
        {**kavita_env, 'BT_READER_UPSTREAM': None, 'CWA_UPSTREAM': 'http://calibre-web:8083'})
    add('alias_generic_conflicts_legacy', [V + 'test_reader_upstream_aliases_resolve_legacy_names_and_conflicts_fail'],
        {'BT_READER_UPSTREAM': 'http://calibre-web-a:8083', 'CWA_UPSTREAM': 'http://calibre-web-b:8083'})
    add('alias_unknown_reader_type', [V + 'test_reader_upstream_aliases_resolve_legacy_names_and_conflicts_fail'],
        {'BT_READER_TYPE': 'unknown'})
    for index, over in enumerate((
            {'BT_READER_UPSTREAM': 'http://calibre-web:8083', 'CWA_UPSTREAM': 'http://calibre-web:8083'},
            {'BT_READER_UPSTREAM': 'http://calibre-web:8083', 'CWA_UPSTREAM': None},
            {'BT_READER_UPSTREAM': 'http://generic:1', 'CWA_UPSTREAM': None, 'CWA_URL': 'http://cwa-url:2'},
            {'BT_READER_UPSTREAM': None, 'CWA_UPSTREAM': 'http://legacy:1', 'CWA_URL': 'http://cwa-url:2'},
            {'BT_READER_UPSTREAM': None, 'CWA_UPSTREAM': None, 'CWA_URL': 'http://cwa-url:2', 'CALIBRE_WEB_URL': 'http://web-url:3'},
            {'BT_READER_UPSTREAM': None, 'CWA_UPSTREAM': None, 'CALIBRE_WEB_URL': 'http://web-url:3', 'CALIBRE_URL': 'http://calibre-url:4'},
            {'BT_READER_UPSTREAM': None, 'CWA_UPSTREAM': None, 'CALIBRE_URL': 'http://calibre-url:4'},
            {'BT_READER_UPSTREAM': None, 'CWA_UPSTREAM': None, 'CWA_URL': '', 'CALIBRE_WEB_URL': 'http://web-url:3'},
            {'BT_READER_UPSTREAM': None, 'CWA_UPSTREAM': None},
            {'BT_READER_UPSTREAM': '', 'CWA_UPSTREAM': ''},
            {'BT_READER_UPSTREAM': None, 'CWA_UPSTREAM': None, 'KAVITA_URL': 'http://kavita-url:5'},
            {'BT_READER_UPSTREAM': None, 'CWA_UPSTREAM': None, 'CWA_URL': 'http://cwa-url:2/bad'},
            {'BT_READER_TYPE': 'cwa', 'BT_READER_UPSTREAM': 'http://generic:1', 'CWA_UPSTREAM': 'http://generic:1/'},
            {'BT_READER_UPSTREAM': 'http://generic:1', 'CWA_UPSTREAM': 'http://generic:1', 'BT_READER_TYPE': ''},
            {'BT_READER_UPSTREAM': {'hex': 'ff'}, 'CWA_UPSTREAM': {'hex': 'fe'}},
            {'BT_READER_UPSTREAM': {'hex': 'ff'}, 'CWA_UPSTREAM': {'hex': 'ff'}},
            {'BT_READER_UPSTREAM': None, 'CWA_UPSTREAM': {'hex': '68747470 3a2f2f68ff'.replace(' ', '')}},
            {'BT_READER_UPSTREAM': 'http://generic:1', 'CWA_UPSTREAM': None, 'BT_API_UPSTREAM': {'hex': '68747470ed a080'.replace(' ', '')}})):
        add(f'alias_cwa_matrix_{index:02d}', (), over)
    for index, over in enumerate((
            {'BT_READER_UPSTREAM': None, 'KAVITA_URL': 'http://kavita-url:5', 'KAVITA_UPSTREAM': 'http://kavita-up:6'},
            {'BT_READER_UPSTREAM': None, 'KAVITA_UPSTREAM': 'http://kavita-up:6'},
            {'BT_READER_UPSTREAM': None, 'KAVITA_URL': '', 'KAVITA_UPSTREAM': 'http://kavita-up:6'},
            {'BT_READER_UPSTREAM': None, 'CWA_URL': 'http://cwa-url:2'},
            {'BT_READER_UPSTREAM': None},
            {'BT_READER_UPSTREAM': 'http://kavita:5000', 'KAVITA_URL': 'http://kavita-url:5'},
            {'BT_READER_UPSTREAM': 'http://kavita:5000', 'CWA_UPSTREAM': 'http://kavita:5000'},
            {'BT_READER_UPSTREAM': None, 'KAVITA_URL': 'http://kavita-url:5/bad'},
            {'BT_READER_UPSTREAM': '', 'KAVITA_URL': 'http://kavita-url:5'})):
        add(f'alias_kavita_matrix_{index:02d}', (), {**kavita_env, 'BT_READER_UPSTREAM': 'http://kavita:5000',
                                                   'CWA_UPSTREAM': None, **over})
    add('edge_trust_config_error', [V + 'test_edge_trust_failures_map_to_config_errors_and_quiet_peers_render'],
        {'BT_EDGE_TRUSTED_PROXIES': '192.0.2.0/24'})
    add('edge_trust_quiet_peer', [V + 'test_edge_trust_failures_map_to_config_errors_and_quiet_peers_render'],
        {'BT_EDGE_TRUSTED_PROXIES': '192.0.2.8', 'BT_BATCH_SIZE': None, 'BT_CLIENT_PREFETCH_GAP_MS': None}, 'default')

    # ---- routing through the system files
    def routing(name, covers, upstream, resolv=None, hosts=None, namespace='cwa', over=None, template='complete'):
        system = {}
        if resolv is not None:
            system['resolv'] = resolv
        if hosts is not None:
            system['hosts'] = hosts
        add(name, covers, {'CWA_UPSTREAM': upstream, 'BT_PROXY_NAMESPACE': namespace, **(over or {})}, template, system=system)

    routing('routing_container_name', [N + 'test_container_names_re_resolve_through_the_configured_dns'],
            'http://calibre-web:8083', 'nameserver 127.0.0.11\n', '')
    routing('routing_default_bridge', [N + 'test_default_bridge_uses_the_host_nameservers'], 'https://books.example.test',
            '# generated by Docker\nsearch lan\nnameserver 192.168.0.1 ; router\nnameserver 2001:db8::53\n'
            'nameserver fe80::1%eth0\nnameserver not-an-address\noptions ndots:0\n', '')
    hosts = '127.0.0.1\tlocalhost\n172.17.0.1 host.docker.internal # extra_hosts\n# 10.0.0.9 commented.example\n'
    for index, upstream in enumerate(('http://host.docker.internal:8083', 'http://HOST.docker.internal:8083',
                                      'http://172.17.0.1:8083', 'http://[2001:db8::7]:8083', 'http://commented.example',
                                      'http://localhost', 'http://127.0.0.1')):
        routing(f'routing_hosts_{index}', [N + 'test_hosts_file_names_and_literals_keep_a_static_proxy_pass'] if index < 5 else [],
                upstream, 'nameserver 127.0.0.11\n', hosts)
    routing('routing_no_nameserver', [N + 'test_missing_or_unusable_dns_falls_back_to_startup_resolution'],
            'http://kavita:5000', 'search lan\n', None, 'kavita')
    routing('routing_absent_files', [N + 'test_missing_or_unusable_dns_falls_back_to_startup_resolution'],
            'http://kavita:5000', None, None, 'kavita')
    routing('routing_no_namespace', (), 'http://calibre-web:8083', 'nameserver 127.0.0.11\n', '', '')
    routing('routing_reader_session_namespace', (), 'http://kavita:5000', 'nameserver 127.0.0.11\n', '', 'kavita',
            {**KAVITA, 'CWA_UPSTREAM': None, 'BT_READER_UPSTREAM': 'http://kavita:5000'})
    resolvers = (
        'nameserver 192.0.2.1\nnameserver 192.0.2.1\n', 'nameserver\t192.0.2.1\r\nnameserver 192.0.2.2\r\n',
        'nameserver 192.0.2.1#comment\nnameserver 192.0.2.2;comment\n', 'NAMESERVER 192.0.2.1\n',
        'nameserver 192.0.2.01\n', 'nameserver 0.0.0.0\n', 'nameserver ::ffff:192.0.2.1\n', 'nameserver ::\n',
        'nameserver 2001:DB8:0:0:0:0:0:53\n', 'nameserver 2001:db8::1:0:0:53\n', 'nameserver 1:0:0:2:0:0:0:3\n',
        'nameserver fe80::1%eth0\nnameserver ::1%\n', 'nameserver 192.0.2.1 extra tokens\n', 'nameserver\n',
        'nameserver\u00a0192.0.2.1\n', 'nameserver\u200b192.0.2.1\n', 'nameserver\x1c192.0.2.1\n',
        'nameserver\x85192.0.2.2\n', 'nameserver 192.0.2.1\x0bnameserver 192.0.2.2\n',
        'nameserver 192.0.2.1\x0cnameserver 192.0.2.2\x1cnameserver 192.0.2.3\n',
        'nameserver 192.0.2.1\x1dnameserver 192.0.2.2\x1enameserver 192.0.2.3\n',
        'nameserver 192.0.2.1\u2028nameserver 192.0.2.2\u2029nameserver 192.0.2.3',
        'nameserver 192.0.2.1\rnameserver 192.0.2.2', '\ufeffnameserver 192.0.2.1\n', '\nnameserver 192.0.2.1',
        'nameserver 192.0.2.1\x00\n', ' \t nameserver  192.0.2.1  \n', '# nameserver 192.0.2.1\n;nameserver 192.0.2.2\n',
        'nameserver 2001:db8::1 ; v6\nnameserver [2001:db8::2]\n', 'nameserver 1.2.3.4\nnameserver 5.6.7.8\nnameserver 9.9.9.9\n',
        {'hex': '6e616d65736572766572203139322e302e322e310a6e616d6573657276657220ff0a6e616d65736572766572203139322e302e322e320a'},
        {'hex': '6e616d6573657276657220e29aa00a6e616d65736572766572203139322e302e322e330a'}, {'hex': 'ed a0 80 0a'.replace(' ', '')},
        {'hex': 'c0af6e616d65736572766572203139322e302e322e310a'}, '', 'nameserver 192.0.2.1',
    )
    for index, resolv in enumerate(resolvers):
        routing(f'routing_resolv_{index:02d}', (), 'http://calibre-web:8083', resolv, '')
    host_files = (
        '10.0.0.1 calibre-web\n', '10.0.0.1 other calibre-web\n', 'calibre-web\n', '10.0.0.1 CALIBRE-WEB\n',
        '10.0.0.1 calibre-web;x\n', '10.0.0.1 #calibre-web\n', '10.0.0.1 x # calibre-web\n', '10.0.0.1\tcalibre-web\r\n',
        '10.0.0.1\x0bcalibre-web\n', '10.0.0.1\u00a0calibre-web\n', '10.0.0.1\u200bcalibre-web\n', '10.0.0.1 calibre-web.\n',
        '10.0.0.1 calibre\n', {'hex': '31302e302e302e31 ff 63616c696272652d776562'.replace(' ', '')},
        '10.0.0.1 \u017fcalibre-web\n', '10.0.0.1 CALIBRE-WEB\u0130\n', '', '::1 calibre-web ip6-localhost\n',
        '10.0.0.1 a\n10.0.0.2 b\n10.0.0.3 calibre-web\n',
    )
    for index, hosts_text in enumerate(host_files):
        routing(f'routing_hosts_file_{index:02d}', (), 'http://calibre-web:8083', 'nameserver 127.0.0.11\n', hosts_text)
    for index, (upstream, hosts_text) in enumerate((
            ('http://s', '10.0.0.1 \u017f\n'), ('http://ss', '10.0.0.1 \u00df\n'), ('http://ss', '10.0.0.1 SS\n'),
            ('http://[fe80::1%eth0]', ''), ('http://[fe80::1%ETH0]:80', ''), ('http://HOST.example.test', '10.0.0.1 host.EXAMPLE.test\n'),
            ('http://1.2.3', ''), ('http://01.2.3.4', ''), ('http://v1.x', ''))):
        routing(f'routing_casefold_{index}', (), upstream, 'nameserver 127.0.0.11\n', hosts_text)

    # ---- default-gateway warning
    peer_gateway = {'BT_EDGE_TRUSTED_PROXIES': '192.0.2.8, 172.25.0.1'}
    add('gateway_warning_value_hidden', [G + 'test_trusting_the_default_gateway_is_reported_without_the_value'],
        peer_gateway, system={**DNS, 'route': ROUTES})
    add('gateway_other_peer_quiet', [G + 'test_other_peers_and_unreadable_routes_stay_quiet'],
        {'BT_EDGE_TRUSTED_PROXIES': '172.25.0.5'}, system={**DNS, 'route': ROUTES})
    add('gateway_route_absent_quiet', [G + 'test_other_peers_and_unreadable_routes_stay_quiet'],
        {'BT_EDGE_TRUSTED_PROXIES': '172.25.0.1'}, system=DNS)
    add('gateway_header_only', [G + 'test_route_table_without_a_default_route_has_no_gateway'],
        {'BT_EDGE_TRUSTED_PROXIES': '172.25.0.1'}, system={**DNS, 'route': ROUTES.splitlines(keepends=True)[0]})
    add('gateway_no_default_route', [G + 'test_route_table_without_a_default_route_has_no_gateway'],
        {'BT_EDGE_TRUSTED_PROXIES': '172.25.0.1'},
        system={**DNS, 'route': ROUTES.splitlines(keepends=True)[0] + ROUTES.splitlines(keepends=True)[2]})
    malformed = ('Iface\tDestination\tGateway\tFlags\neth0\t00000000\tNOTHEX\t0003\n'
                 'eth0\t00000000\t010019ACAC\t0003\neth0\t00000000\t010019AC\t0003\n')
    add('gateway_malformed_skipped', [G + 'test_malformed_gateway_entries_are_skipped'], peer_gateway,
        system={**DNS, 'route': malformed})
    add('gateway_malformed_only', [G + 'test_malformed_gateway_entries_are_skipped'], peer_gateway,
        system={**DNS, 'route': malformed.rsplit('eth0', 1)[0]})
    add('gateway_render_warns_still_writes', [G + 'test_render_warns_but_still_writes_the_configuration'],
        {'CWA_UPSTREAM': 'http://127.0.0.1:8083', 'BT_API_UPSTREAM': 'http://127.0.0.1:8390', 'BT_UI_VERSION': '2.4.2',
         'BT_PUBLIC_ORIGIN': 'https://books.example.test', 'BT_BATCH_SIZE': None, 'BT_CLIENT_PREFETCH_GAP_MS': None,
         'BT_EDGE_TRUSTED_PROXIES': '172.25.0.1'}, 'default', system={'route': ROUTES})
    add('gateway_warning_then_validation_error', (), {**peer_gateway, 'BT_PROXY_PORT': 'x'}, system={'route': ROUTES})
    add('gateway_warning_then_template_error', (), peer_gateway, 'missing_00', system={'route': ROUTES})
    add('gateway_browser_error_before_warning', (), {**peer_gateway, 'BT_BATCH_SIZE': '0'}, system={'route': ROUTES})
    add('gateway_edge_error_before_everything', (), {'BT_EDGE_TRUSTED_PROXIES': 'x', 'BT_BATCH_SIZE': '0'},
        system={'route': ROUTES})
    routes = {
        'plus_sign': '+010019AC', 'prefix_0x': '0x010019AC', 'prefix_0X': '0X010019AC', 'underscores': '01_00_19_AC',
        'prefix_underscore': '0x_010019AC', 'leading_underscore': '_010019AC', 'trailing_underscore': '010019AC_',
        'double_underscore': '01__0019AC', 'negative': '-010019AC', 'negative_zero': '-0', 'short': '10019AC',
        'padded': '0000010019AC', 'lowercase': '010019ac', 'too_wide': '010019ACAC', 'empty_prefix': '0x',
        'plus_prefix': '+0x010019AC', 'sign_only': '+', 'prefix_then_sign': '0x+10019AC', 'digit_b_prefix': '0b1',
        'nonhex': '01001GAC', 'zero_x_x': '0x0x1', 'wide_zero': '00000000000000000000000010019AC',
        'prefix_double_underscore': '0x__1', 'minus_prefix': '-0x1', 'dot': '10019.AC',
    }
    for key, gateway in routes.items():
        add(f'gateway_hex_{key}', (), {'BT_EDGE_TRUSTED_PROXIES': '172.25.0.1'},
            system={'route': f'Iface\tDestination\tGateway\nx\t00000000\t{gateway}\t0003\n'})
    for index, route in enumerate((
            ROUTES.replace('\n', '\r\n'), ROUTES.replace('\n', '\r'), ROUTES.replace('\t', ' '),
            ROUTES.replace('\n', '\x0b'), ROUTES.replace('\n', '\x1c'), ROUTES.replace('\n', '\x0c'),
            'header\n' + 'x 00000000 010019AC\n', 'x 00000000 010019AC\n', '\nx 00000000 010019AC\n',
            'header\nx 00000000\n', 'header\nx 00000000 010019AC extra\n', 'header\nx 0000000 010019AC\n',
            'header\nx 00000000 010019AC', 'header\nx\xa000000000\xa0010019AC\n', 'header\nx\u200b00000000 010019AC\n',
            ROUTES + '\u00e9', 'caf\u00e9\n' + ROUTES, 'header\n' + 'x 00000000 010019AC\x00\n',
            'header\nx 00000000 010019AC\nx 00000000 0100A8C0\n', 'header\n\n\nx 00000000 010019AC\n',
            'header\nx 00000001 010019AC\n', 'header\nx 0000000000 010019AC\n', 'header\nx 00000000 010019AC\x85',
            {'hex': '6865616465720a7820303030303030303020303130303139 4143ff0a'.replace(' ', '')},
            'header\nx 00000000 +010019AC\nx 00000000 0x1\n', '')):
        add(f'gateway_route_text_{index:02d}', (), {'BT_EDGE_TRUSTED_PROXIES': '172.25.0.1'}, system={'route': route})

    # ---- template contract
    add('template_complete', [V + 'test_template_contract_is_enforced_fail_closed'], None, 'complete')
    add('template_missing_port', [V + 'test_template_contract_is_enforced_fail_closed'], None, f'missing_{PLACEHOLDERS.index("${BT_PROXY_PORT}"):02d}')
    add('template_unresolved', [V + 'test_template_contract_is_enforced_fail_closed'], None, 'unresolved')
    for index in range(len(PLACEHOLDERS)):
        add(f'template_missing_{index:02d}', (), None, f'missing_{index:02d}')
    for name in ('missing_two_port_then_namespace', 'missing_two_port_then_version', 'unresolved_cwa',
                 'unresolved_empty_name', 'unresolved_dollar_prefix', 'lowercase_not_a_placeholder', 'unterminated',
                 'crlf', 'lone_cr', 'bom_and_unicode', 'repeated', 'empty', 'invalid_utf8'):
        add(f'template_{name}', (), None, name)
    add('template_absent', (), None, '@missing')
    add('template_directory', (), None, '@dir')
    add('template_error_after_validation_order', (), {'BT_PROXY_PORT': 'x'}, '@missing')
    add('template_missing_with_existing_outputs', (), None, 'missing_00',
        prefill={'proxy.conf': 'retained nginx configuration', 'browser-config.json': 'retained browser configuration'})
    add('template_crlf_default_kavita_ns', (), {'BT_PROXY_NAMESPACE': 'x_9'}, 'crlf')

    # ---- writing
    add('write_blocked_directory_output', [V + 'test_failed_writes_leave_no_temporary_files_behind'], None, 'complete',
        prefill={'blocked': None}, nginx='blocked')
    add('write_blocker_file_parent', [E + 'test_main_reports_usage_configuration_and_success_by_exit_code'], None, 'default',
        prefill={'blocker': 'regular file'}, nginx='blocker/proxy.conf', browser='blocker/browser.json')
    add('write_browser_output_is_directory', (), None, 'complete', prefill={'browser': None}, browser='browser')
    add('write_nested_new_directories', (), None, 'complete', nginx='a/b/c/proxy.conf', browser='a/b/browser-config.json')
    add('write_same_path_for_both_outputs', (), None, 'complete', nginx='same.out', browser='same.out')
    add('write_trailing_slash_path', (), None, 'complete', nginx='proxy.conf/', browser='browser-config.json/')
    add('write_dot_segments', (), None, 'complete', nginx='sub/./proxy.conf', browser='./browser-config.json',
        prefill={'sub': None})
    add('write_replaces_symlink_free_file_mode', (), None, 'complete', prefill={'proxy.conf': 'old'},
        modes={'proxy.conf': 0o666})
    add('write_long_name', (), None, 'complete', nginx='n' * 240, browser='browser-config.json')
    add('write_too_long_name', (), None, 'complete', nginx='n' * 250, browser='browser-config.json')
    add('write_nginx_error_keeps_browser_absent', (), {'BT_PROXY_PORT': 'x'}, 'complete', nginx='proxy.conf')

    # ---- command line
    add('main_usage_no_arguments', [E + 'test_main_reports_usage_configuration_and_success_by_exit_code'], None, 'complete', args=[])
    add('main_usage_one_argument', (), None, 'complete', args=['a'])
    add('main_usage_two_arguments', (), None, 'complete', args=['a', 'b'])
    add('main_usage_four_arguments', (), None, 'complete', args=['a', 'b', 'c', 'd'])
    add('main_usage_ignores_invalid_env', (), {'BT_PROXY_PORT': 'x'}, 'complete', args=[])
    add('main_broken_port_names_variable_only', [E + 'test_main_reports_usage_configuration_and_success_by_exit_code'],
        {'BT_PROXY_PORT': 'seventeen'}, 'default')
    add('main_success_defaults', [E + 'test_main_reports_usage_configuration_and_success_by_exit_code'],
        {'BT_BATCH_SIZE': None, 'BT_CLIENT_PREFETCH_GAP_MS': None}, 'default')
    add('main_success_defaults_ip', (), {**IP_UPSTREAMS, 'BT_BATCH_SIZE': None, 'BT_CLIENT_PREFETCH_GAP_MS': None}, 'default')
    add('main_empty_environment', (), {name: None for name in BASE}, 'complete')
    add('main_extra_environment_ignored', (), {'PATH': '/usr/bin', 'HOME': '/nonexistent', 'BT_UNRELATED': 'x'}, 'complete')
    return cases


# --------------------------------------------------------------- execution

def spec_bytes(spec):
    return bytes.fromhex(spec['hex']) if isinstance(spec, dict) else spec.encode('utf-8')


def decode_env(env):
    return {name: spec_bytes(value).decode('utf-8', 'surrogateescape') for name, value in env.items()}


def tree(out):
    result = {}
    for path in sorted(out.rglob('*'), key=lambda item: item.relative_to(out).as_posix()):
        relative = path.relative_to(out).as_posix()
        if path.is_dir():
            result[relative] = None
        else:
            result[relative] = {'text': path.read_bytes().decode('utf-8'), 'mode': format(path.stat().st_mode & 0o777, 'o')}
    return result


def materialize(case, templates, system, base):
    inputs, out = base / 'in', base / 'out'
    inputs.mkdir()
    out.mkdir()
    paths = {key: inputs / filename for key, filename in (('resolv', 'resolv.conf'), ('hosts', 'hosts'),
                                                          ('route', 'route'))}
    for key, spec in system.items():
        paths[key].write_bytes(spec_bytes(spec))
    template = inputs / 'template.conf'
    if case['template'] == '@missing':
        template = inputs / 'absent-template.conf'
    elif case['template'] == '@dir':
        template.mkdir()
    else:
        template.write_bytes(spec_bytes(templates[case['template']]))
    for relative, content in case.get('prefill', {}).items():
        target = out / relative
        if content is None:
            target.mkdir(parents=True, exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(spec_bytes(content))
            target.chmod(case.get('modes', {}).get(relative, 0o644))
    if 'args' in case:
        args = ['render_config.py', *case['args']]
    else:
        args = ['render_config.py', str(template), f"{out}/{case.get('nginx', 'proxy.conf')}",
                f"{out}/{case.get('browser', 'browser-config.json')}"]
    return paths, args, out


def observe(case, templates, system, runner, base_env=BASE):
    with tempfile.TemporaryDirectory(prefix='bth-m4-proxy-') as directory:
        paths, args, out = materialize(case, templates, system, Path(directory))
        code, stderr, crash = runner(args, decode_env(make_env(case['env'], base_env)), paths)
        result = {'exit': code, 'out': tree(out)}
        if crash:
            result['crash'] = crash
        else:
            result['stderr'] = stderr
        return result


def reference_runner(render_config):
    def run(args, env, paths):
        stderr, crash, code = io.StringIO(), None, None
        defaults = {'resolv_conf': paths['resolv'], 'hosts_file': paths['hosts']}
        with (mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stderr(stderr),
              mock.patch.object(render_config, 'RESOLV_CONF', paths['resolv']),
              mock.patch.object(render_config, 'HOSTS_FILE', paths['hosts']),
              mock.patch.object(render_config, 'ROUTE_FILE', paths['route']),
              # The routing helper binds its path defaults at definition time.
              mock.patch.object(render_config._reader_upstream_routing, '__kwdefaults__', defaults)):
            try:
                code = render_config.main(args)
            except Exception as exc:  # the reference lets these escape as a traceback (exit 1)
                code, crash = 1, type(exc).__name__
        return code, stderr.getvalue(), crash
    return run


def binary_runner(binary):
    def run(args, env, _paths):
        completed = subprocess.run(
            [binary, *args[1:]], env={k.encode('utf-8', 'surrogateescape'): v.encode('utf-8', 'surrogateescape')
                                      for k, v in env.items()},
            capture_output=True, timeout=120, check=False)
        crash = 'crash' if completed.returncode == 1 else None
        return completed.returncode, completed.stderr.decode('utf-8'), crash
    return run


def test_names(root):
    names, current = set(), None
    for line in (root / TEST_FILE).read_text(encoding='utf-8').splitlines():
        match = re.match(r'class (\w+)', line)
        if match:
            current = match.group(1)
        match = re.match(r'    def (test_\w+)', line)
        if match:
            names.add(f'{current}.{match.group(1)}')
    return names


def extract():
    root = activate_reference()
    from proxy import render_config
    templates = build_templates(root)
    cases = build_cases()
    names = [case['name'] for case in cases]
    if len(set(names)) != len(names):
        raise RuntimeError('duplicate proxy case names')
    run = reference_runner(render_config)
    for case in cases:
        system = case['system']
        expected = observe(case, templates, system, run)
        independent = all(observe(case, templates, other, run) == expected for other in ({}, PROBE))
        case['binary'] = independent
        case['expect'] = expected
    coverage = {}
    for case in cases:
        for test in case['covers']:
            coverage.setdefault(test, []).append(case['name'])
    wanted = test_names(root)
    if set(coverage) != wanted:
        raise RuntimeError(f'reference test coverage differs: missing {sorted(wanted - set(coverage))}, '
                           f'unknown {sorted(set(coverage) - wanted)}')
    return {'scope': 'frozen reference proxy renderer; synthetic inputs only', 'base_env': BASE, 'templates': templates,
            'coverage': coverage, 'partial': PARTIAL, 'cases': cases}


def replay(binary):
    fixture = json.loads(FIXTURE.read_text(encoding='utf-8'))
    run, failures, replayed = binary_runner(str(Path(binary).resolve())), [], 0
    for case in fixture['cases']:
        if not case['binary']:
            continue
        replayed += 1
        observed = observe(case, fixture['templates'], case['system'], run, fixture['base_env'])
        expected = case['expect']
        if 'crash' in expected:
            observed.pop('stderr', None)
            observed['crash'] = expected['crash'] if observed['exit'] == 1 else None
        if observed != expected:
            failures.append(case['name'])
    if failures:
        sys.exit(f'{len(failures)} of {replayed} binary replays differ: ' + ', '.join(failures[:20]))
    print(f'{replayed} of {len(fixture["cases"])} proxy cases replayed through the binary; '
          'the rest need fixture system files and run in tests/proxy_contract.rs')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--record', action='store_true')
    mode.add_argument('--check', action='store_true')
    mode.add_argument('--candidate', metavar='BINARY')
    mode.add_argument('--extract', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.extract:
        print(json.dumps(extract(), ensure_ascii=False, sort_keys=True))
        return
    if args.candidate:
        replay(args.candidate)
        return
    observed = run_extractor('tools.parity.m4_proxy', prefix='bth-m4-proxy-extract-')
    if args.record:
        print(json.dumps(observed, ensure_ascii=False, indent=1, sort_keys=True))
        return
    if json.loads(FIXTURE.read_text(encoding='utf-8')) != observed:
        sys.exit('reference M4 proxy observations differ from the frozen fixture')
    print(f'reference M4 proxy observations match the frozen fixture ({len(observed["cases"])} cases)')


if __name__ == '__main__':
    main()
