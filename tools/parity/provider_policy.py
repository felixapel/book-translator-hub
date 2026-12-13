"""Offline deterministic consent and error classification (no provider I/O)."""
from __future__ import annotations

import json
import sys
from tools.parity.source import activate_reference, run_extractor


def observe():
    return run_extractor('tools.parity.provider_policy', overrides=lambda _root: {
        'LLM_PROVIDER': 'local', 'LLM_MODEL': 'synthetic-model',
        'BT_LOCAL_URL': 'http://127.0.0.1:1/v1/chat/completions',
    })


def extract():
    activate_reference()
    import requests
    from unittest.mock import patch
    from types import SimpleNamespace
    import translator

    local = translator._Provider('local', 'synthetic-local', '')
    remote = translator._Provider('openai', 'synthetic-remote', 'fixture-only')
    other = translator._Provider('anthropic', 'synthetic-other', 'fixture-only')
    eligibility = []
    for primary, fallback in ((local, None), (local, remote), (remote, local), (remote, other)):
        with patch.object(translator, '_get_primary', return_value=primary), \
                patch.object(translator, '_get_fallback', return_value=fallback):
            for consent in (False, True):
                providers = translator._eligible_providers(allow_cloud_fallback=consent)
                eligibility.append({
                    'primary': primary.name, 'fallback': fallback.name if fallback else None,
                    'allow_cloud_fallback': consent, 'eligible': [item.name for item in providers],
                    'policy': translator.provider_policy(),
                })
    retry_after = []
    for value in (None, '', '0', '1', ' 3 ', '30', '31', '100000', '1000000', 'tomorrow'):
        response = SimpleNamespace(headers={'Retry-After': value})
        retry_after.append({'input': value, 'seconds': translator._retry_after_seconds(response)})
    errors = []
    for status in (400, 401, 403, 408, 429, 500, 502, 503, 504):
        response = requests.Response()
        response.status_code = status
        response.headers['Retry-After'] = '3'
        exc = requests.HTTPError('synthetic fixture response', response=response)
        classified = translator._stream_provider_error(local, exc)
        errors.append({
            'http_status': status, 'retry_after_header': '3',
            'result': {'retryable': classified.retryable,
                       'fallback_eligible': classified.fallback_eligible,
                       'retry_after_seconds': classified.retry_after_seconds},
        })
    return {'scope': 'offline consent policy, Retry-After and streaming error classification',
            'eligibility': eligibility, 'retry_after': retry_after, 'stream_error_classification': errors}


if __name__ == '__main__':
    print(json.dumps(extract() if sys.argv[1:] == ['--extract'] else observe(),
                     ensure_ascii=False, indent=2, sort_keys=True))
