"""Isolated reference observations for shared M1 defensive control logic."""
from __future__ import annotations

import io
import json
import logging
import os
from pathlib import Path
import sys
from unittest.mock import patch

from tools.parity.reference import normalize_json
from tools.parity.source import activate_reference, extraction_environment, run_extractor


def fixture_settings(root):
    return {'BT_AUTH_MODE': 'token', 'BT_API_TOKEN': 'synthetic-fixture-token',
            'BT_CACHE_DIR': str(root), 'DB_PATH': str(root / 'translations.db'),
            'BT_AUTH_MAX_INFLIGHT_PER_CLIENT': '2', 'BT_RATE_LIMIT_MAX_CLIENTS': '2',
            'BT_RATE_LIMIT_PER_MINUTE': '1'}


def observe():
    return run_extractor('tools.parity.m1_logic', prefix='bth-m1-logic-', overrides=fixture_settings)


def extract():
    root = Path.cwd()
    reference = Path(os.environ.get('BTH_PARITY_REFERENCE_ROOT', '/nonexistent'))
    if (not root.name.startswith('bth-m1-logic-') or
            dict(os.environ) != {**extraction_environment(root, reference), **fixture_settings(root)}):
        raise RuntimeError('M1 logic extraction requires the isolated fixture environment')
    activate_reference()
    import server

    # Exercise normal reservation and release directly, with symbolic keys.
    # No spoofed request headers, real authority, or timing-dependent traffic.
    decisions = []
    for _ in range(3):
        decisions.append(server._acquire_auth_inflight('fixture-client-one'))
    server._release_auth_inflight('fixture-client-one')
    decisions.append(server._acquire_auth_inflight('fixture-client-one'))
    server._release_auth_inflight('fixture-client-one')
    server._release_auth_inflight('fixture-client-one')
    if decisions != [True, True, False, True] or server._auth_inflight_store:
        raise AssertionError('auth reservation/release reference contract differs')
    capacity = [server._acquire_auth_inflight('fixture-client-one'),
                server._acquire_auth_inflight('fixture-client-two'),
                server._acquire_auth_inflight('fixture-client-three')]
    server._release_auth_inflight('fixture-client-one')
    capacity.append(server._acquire_auth_inflight('fixture-client-three'))
    server._release_auth_inflight('fixture-client-two')
    server._release_auth_inflight('fixture-client-three')
    if capacity != [True, True, False, True] or server._auth_inflight_store:
        raise AssertionError('auth reservation map capacity differs')

    client = server.app.test_client()
    headers = {'X-BT-Token': 'synthetic-fixture-token'}
    echo = {'text': 'Synthetic input.', 'source_lang': 'English', 'target_lang': 'English'}
    statuses = [client.post('/translate', json=echo, headers=headers).status_code,
                client.post('/translate', json=echo, headers=headers).status_code]
    # As in the frozen observability unittest, start a fresh test-only
    # in-memory window to inspect ordinary schema validation separately.
    with server._rate_limit_lock:
        server._rate_limit_store.clear()
    statuses.append(client.post('/translate', json={'text': 17}, headers=headers).status_code)
    metrics = client.get('/metrics', headers=headers).get_json()
    if statuses != [200, 429, 400] or metrics['http_responses']['2xx'] != 1 or metrics['http_responses']['4xx'] != 2 or metrics['outcomes']['api_rate_limited'] != 1:
        raise AssertionError('reference response metrics contract differs')

    # A controlled internal fault in the Flask test client, not an external
    # request that causes a real application failure. Preserve only the public
    # envelope and whether synthetic diagnostic details stayed private.
    diagnostic = 'synthetic-internal-diagnostic'
    def failing_view():
        raise RuntimeError(diagnostic)

    logged = io.StringIO()
    handler = logging.StreamHandler(logged)
    logger = logging.getLogger('book-translator.server')
    logger.addHandler(handler)
    try:
        with patch.dict(server.app.view_functions, {'metrics': failing_view}):
            response = server.app.test_client().get('/metrics', headers={'X-BT-Token': 'synthetic-fixture-token'})
    finally:
        logger.removeHandler(handler)
    request_id = response.headers.get('X-Request-ID')
    body = normalize_json(response.get_json(), request_id)
    if (response.status_code != 500 or not request_id or body['error'] != 'internal_error'
            or diagnostic in response.get_data(as_text=True) or diagnostic in logged.getvalue()
            or 'RuntimeError' not in logged.getvalue()):
        raise AssertionError('public framework failure contract differs')
    return {'scope': 'Offline reference reservation and internal error observations; not a wire fault reproduction or authority test.',
            'auth_reservation': {'per_client_limit': 2, 'reserve_reserve_denied_release_reserve': decisions,
                                 'client_capacity': 2, 'client_capacity_decisions': capacity,
                                 'empty_after_release': not server._auth_inflight_store},
            'response_metrics': {'statuses': statuses, 'http_responses': metrics['http_responses'],
                                 'api_rate_limited': metrics['outcomes']['api_rate_limited']},
            'internal_error': {'status': response.status_code, 'content_type': response.content_type,
                               'body': body, 'diagnostic_absent': True, 'log_diagnostic_absent': True}}


if __name__ == '__main__':
    print(json.dumps(extract() if sys.argv[1:] == ['--extract'] else observe(), indent=2, sort_keys=True))
