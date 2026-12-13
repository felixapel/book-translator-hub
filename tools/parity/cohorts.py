"""Bounded synthetic concurrent baseline, not a real-provider load test."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import argparse
import http.client
import json
import time

from tools.parity.benchmark import rss_kib, summarize
from tools.parity.reference import exchange, launch
from tools.parity.provenance import describe


def concurrent_once(requests=16, delay_seconds=0.05):
    if not 1 <= requests <= 60 or not 0 < delay_seconds <= 0.5:
        raise ValueError('bounded fixture cohort requires 1–60 requests and positive delay <= 0.5s')
    startup = time.monotonic()
    with launch(provider_delay=delay_seconds) as (port, token, calls, _data, pid):
        result = {'startup_ms': round((time.monotonic() - startup) * 1000, 3),
                  'requests_per_cohort': requests, 'provider_delay_seconds': delay_seconds,
                  'concurrent_clients': 4}
        peak = rss_kib(pid)

        for cohort in ('cold', 'warm'):
            def translate(index):
                start = time.monotonic()
                # The client socket guard must outlast the reference
                # engine's own upstream queue window (BT_UPSTREAM_QUEUE_TIMEOUT
                # defaults to 15 s in the frozen translator): under runner
                # load a queued request may legitimately wait that long for
                # one of the two provider slots, and the engine — not this
                # client — must be the side that answers first. The exact
                # provider call count and peak-inflight assertions below
                # are unaffected.
                response = exchange(port, token, 'POST', '/translate', {
                    'text': f'Synthetic concurrent paragraph {index}.',
                    'source_lang': 'English', 'target_lang': 'Spanish',
                    'book_id': 'synthetic-calibration',
                }, timing=True, timeout=30)
                elapsed = (time.monotonic() - start) * 1000
                if (response['status'] != 200 or
                        response['body']['cached'] is not (cohort == 'warm')):
                    raise AssertionError(f'{cohort}: unexpected reference response')
                return elapsed, rss_kib(pid)

            start = time.monotonic()
            with ThreadPoolExecutor(max_workers=4) as pool:
                observations = list(pool.map(translate, range(requests)))
            wall_seconds = time.monotonic() - start
            latencies = [latency for latency, _rss in observations]
            peak = max(peak, *(rss for _latency, rss in observations))
            result[cohort] = {
                **summarize(latencies),
                'wall_requests_per_second': round(len(latencies) / wall_seconds, 2),
                'successful': len(latencies),
            }
            # The sum-of-latencies throughput is not concurrent wall throughput.
            del result[cohort]['requests_per_second']
        if len(calls) != requests or calls.peak_inflight > 2:
            raise AssertionError('provider call count or process concurrency differs')
        result.update(provider_calls=len(calls), provider_peak_inflight=calls.peak_inflight,
                      sampled_peak_rss_kib=peak)
        return result


def saturation_once():
    """Ten ordinary slow streams at the default cap; measure concurrent health."""
    with launch(provider_delay=0.25) as (port, token, calls, _data, _pid):
        def stream(index):
            start = time.monotonic()
            response = exchange(port, token, 'POST', '/translate/stream', {
                'text': f'Synthetic stream {index}.', 'target_lang': 'Spanish',
            }, timing=True)
            return {'status': response['status'], 'elapsed_ms': round((time.monotonic()-start)*1000, 3),
                    'terminal': response['body'][-1]['event'] if isinstance(response['body'], list) else None}
        with ThreadPoolExecutor(max_workers=10) as pool:
            pending = [pool.submit(stream, index) for index in range(10)]
            if not calls.first_started.wait(30):
                raise AssertionError('slow provider did not start')
            health = {}
            for path in ('/ping', '/health'):
                start = time.monotonic()
                response = exchange(port, None, 'GET', path)
                health[path] = {'status': response['status'],
                                'elapsed_ms': round((time.monotonic()-start)*1000, 3)}
            streams = [future.result(timeout=10) for future in pending]
        if calls.peak_inflight > 2:
            raise AssertionError('fixture work exceeded provider cap')
        if len(calls) != 10 or any(item['status'] != 200 or item['terminal'] != 'done' for item in streams):
            raise AssertionError('ordinary saturation cohort did not complete')
        if any(item['status'] != 200 for item in health.values()):
            raise AssertionError('health probe failed during the reference cohort')
        return {'client_count': 10, 'provider_delay_seconds': 0.25,
                'fixture_peak_active': calls.peak_inflight, 'provider_calls': len(calls),
                'health': health, 'stream_observations': streams}


def two_reader_once():
    """Two independent token-mode reference processes, not ten reader identities."""
    with launch(provider_delay=0.05) as first, launch(provider_delay=0.05) as second:
        def translate(case):
            reader, index = case
            port, token, _calls, _data, _pid = (first, second)[reader]
            response = exchange(port, token, 'POST', '/translate', {
                'text': f'Synthetic shared paragraph {index}.', 'target_lang': 'Spanish',
            }, timing=True)
            return {'reader': reader, 'status': response['status'],
                    'cached': response['body'].get('cached')}
        with ThreadPoolExecutor(max_workers=10) as pool:
            outcomes = list(pool.map(translate, [(reader, index) for reader in range(2) for index in range(5)]))
        return {'clients': 10, 'reference_processes': 2, 'synthetic_token_tenants': 2,
                'outcomes': outcomes,
                'provider_calls_per_process': [len(first[2]), len(second[2])],
                'fixture_peak_active_per_process': [first[2].peak_inflight, second[2].peak_inflight]}


def handler_occupancy_once():
    """Bounded, event-controlled reference cohort, separate from default capacity."""
    with launch(settings={'BT_MAX_UPSTREAM_INFLIGHT': '8'}, provider_hold=True) as (port, token, calls, _data, _pid):
        def translate(index):
            return exchange(port, token, 'POST', '/translate', {
                'text': f'Synthetic occupied handler {index}.',
                'source_lang': 'English', 'target_lang': 'Spanish',
            }, timing=True)

        with ThreadPoolExecutor(max_workers=8) as pool:
            pending = [pool.submit(translate, index) for index in range(8)]
            connection = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
            try:
                if not calls.wait_active(8, timeout=8):
                    raise AssertionError('eight ordinary fixture requests did not reach the provider')
                # The fixture keeps all eight requests in progress until the
                # health request has been sent, avoiding sleep-based guesses.
                connection.request('GET', '/ping')
                if not calls.wait_active(8, timeout=0):
                    raise AssertionError('fixture hold ended before the health probe')
                calls.release.set()
                health = connection.getresponse()
                health.read()
                status = health.status
            finally:
                calls.release.set()
                connection.close()
            results = [future.result(timeout=10) for future in pending]
        if status != 200 or any(item['status'] != 200 for item in results) or len(calls) != 8:
            raise AssertionError('controlled occupancy cohort did not complete')
        return {'configured_fixture_upstream_limit': 8, 'active_when_probe_sent': 8,
                'health_status': status, 'successful_translations': len(results), 'provider_calls': len(calls)}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--requests', type=int, default=16)
    parser.add_argument('--delay', type=float, default=0.05)
    parser.add_argument('--repeats', type=int, default=3, choices=range(1, 6))
    args = parser.parse_args()
    print(json.dumps({'reference_environment': describe(),
                      'concurrent': [concurrent_once(args.requests, args.delay) for _ in range(args.repeats)],
                      'stream_saturation': saturation_once(),
                      'two_reader_simulation': two_reader_once()}, indent=2))
