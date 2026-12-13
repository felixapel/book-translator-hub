"""Ordinary documented rate/queue limits on isolated reference processes."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from tools.parity.reference import exchange, launch


def observe():
    echo_payload = {'text': 'Synthetic input.', 'source_lang': 'English', 'target_lang': 'English'}
    translation = {'text': 'Synthetic queued paragraph.', 'source_lang': 'English', 'target_lang': 'Spanish'}
    results = []
    for kind, setting in (('api_admission', 'BT_RATE_LIMIT_PER_MINUTE'),
                          ('auth_admission', 'BT_AUTH_RATE_LIMIT_PER_MINUTE')):
        settings = {setting: '1'}
        with launch(settings=settings) as (port, token, calls, _data, _pid):
            first = exchange(port, token, 'POST', '/translate', echo_payload, origin=True)
            second = exchange(port, token, 'POST', '/translate', echo_payload, origin=True)
            if (first['status'], second['status']) != (200, 429) or second['body']['scope'] != kind:
                raise AssertionError(f'{kind}: unexpected admission responses')
            if calls:
                raise AssertionError('self-pair admission used provider')
            result = {'id': kind, 'settings': settings, 'json': echo_payload,
                      'first': first, 'second': second, 'provider_calls': 0}
            if kind == 'auth_admission':
                # Metadata is exempt from API-rate admission, but is still
                # protected by ordinary credential admission.
                metadata = exchange(port, token, 'GET', '/stats')
                if metadata['status'] != 429 or metadata['body']['scope'] != kind:
                    raise AssertionError('metadata did not retain auth admission')
                result['metadata_after_auth_limit'] = metadata
            results.append(result)

    # Health remains callable under ordinary API admission pressure. The
    # reference admits specific health/metadata requests independently of
    # the translation rate limit; other authority modes remain separate.
    settings = {'BT_RATE_LIMIT_PER_MINUTE': '1'}
    with launch(settings=settings) as (port, token, calls, _data, _pid):
        completed = exchange(port, token, 'POST', '/translate', echo_payload)
        status = {path: exchange(port, token, 'GET', path)['status']
                  for path in ('/ping', '/health', '/ready', '/stats', '/metrics')}
        preflight = exchange(port, token, 'OPTIONS', '/translate', origin=True)
        if completed['status'] != 200 or any(value != 200 for value in status.values()) or preflight['status'] != 200 or calls:
            raise AssertionError('normal reference health/metadata admission differs')
        results.append({'id': 'm1-health-and-metadata-admission', 'settings': settings,
                        'accepted_translation': completed, 'status_by_route': status,
                        'preflight': preflight, 'provider_calls': 0})

    settings = {'BT_MAX_UPSTREAM_INFLIGHT': '1', 'BT_UPSTREAM_QUEUE_TIMEOUT': '0.05'}
    with launch(settings=settings, provider_delay=0.5) as (port, token, calls, _data, _pid):
        with ThreadPoolExecutor(max_workers=1) as pool:
            active = pool.submit(exchange, port, token, 'POST', '/translate',
                                 {**translation, 'text': 'Synthetic active paragraph.'}, timing=True)
            if not calls.first_started.wait(30):
                raise AssertionError('fixture provider did not start')
            waiting = exchange(port, token, 'POST', '/translate', translation)
            completed = active.result(timeout=5)
        if (completed['status'], waiting['status']) != (200, 503):
            raise AssertionError('unexpected queue result')
        if waiting['body'].get('reason') != 'queue' or len(calls) != 1:
            raise AssertionError('queue rejection did not preserve work budget')
        results.append({'id': 'provider_queue', 'settings': settings, 'provider_delay_seconds': 0.5,
                        'queued_json': translation, 'active': completed, 'waiting': waiting,
                        'provider_calls': list(calls)})
    with launch(auth_mode='reader_session') as (port, _token, calls, _data, _pid):
        bad_origin = exchange(port, None, 'POST', '/session', origin='https://other.example.test')
        no_proof = exchange(port, None, 'POST', '/session', origin=True)
        preflight = exchange(port, None, 'OPTIONS', '/session', origin='https://other.example.test')
        if (bad_origin['status'], no_proof['status'], preflight['status']) != (403, 401, 200):
            raise AssertionError('unexpected reader-origin/session rejection')
        if calls or 'Access-Control-Allow-Origin' in preflight['headers']:
            raise AssertionError('disallowed origin received provider work or CORS grant')
        results.append({'id': 'reader_origin_rejection', 'auth_mode': 'reader_session',
                        'method': 'POST', 'path': '/session', 'no_proof': True,
                        'bad_origin': bad_origin, 'allowed_origin_without_proof': no_proof,
                        'disallowed_preflight': preflight, 'provider_calls': 0})
    with launch() as (port, _token, calls, _data, _pid):
        preflight = exchange(port, None, 'OPTIONS', '/translate', origin='https://other.example.test')
        if preflight['status'] != 200 or 'Access-Control-Allow-Origin' in preflight['headers'] or calls:
            raise AssertionError('token-mode nonmatching preflight differs')
        results.append({'id': 'm1-token-disallowed-preflight', 'method': 'OPTIONS', 'path': '/translate',
                        'origin': 'https://other.example.test', 'response': preflight, 'provider_calls': 0})
    return {'cases': results}


if __name__ == '__main__':
    print(json.dumps(observe(), ensure_ascii=False, indent=2, sort_keys=True))
