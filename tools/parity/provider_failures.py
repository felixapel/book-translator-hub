"""Normal synthetic upstream failures, exercised only through localhost."""
from __future__ import annotations

import json
from tools.parity.reference import exchange, launch
from tools.parity.stream_failure import row_count


def observe():
    cases = []
    payload = {'text': 'Synthetic paragraph.', 'source_lang': 'English', 'target_lang': 'Spanish'}
    for mode, path, expected_status, expected_attempts in (
        ('early-incomplete', '/translate/stream', 200, 1),
        ('blank', '/translate/stream', 200, 1),
        ('invalid-json', '/translate/stream', 200, 1),
        ('rate-limit', '/translate/stream', 200, 1),
        ('rate-limit', '/translate', 502, 1),
        ('unavailable', '/translate', 502, 2),
    ):
        with launch(response_mode=mode) as (port, token, calls, data, _pid):
            response = exchange(port, token, 'POST', path, payload)
            if response['status'] != expected_status or len(calls) != expected_attempts or row_count(data):
                raise AssertionError(f'{mode}/{path}: unexpected failure accounting')
            if path.endswith('/stream') and response['body'][-1]['event'] != 'error':
                raise AssertionError('failed stream missing error terminal')
            metrics = exchange(port, token, 'GET', '/metrics')
            if metrics['status'] != 200:
                raise AssertionError('metrics not available')
            cases.append({
                'mode': mode, 'path': path, 'json': payload, 'response': response,
                'provider_calls': list(calls), 'translation_rows': 0,
                'selected_metrics': {name: metrics['body'][name] for name in (
                    'provider_calls', 'outcomes', 'http_responses', 'total_requests', 'errors',
                )},
            })
    return {'cases': cases, 'scope': 'local synthetic failures; metric subset omits timing-derived fields'}


if __name__ == '__main__':
    print(json.dumps(observe(), ensure_ascii=False, indent=2, sort_keys=True))
