"""Small local M0 calibration; not a capacity or production load test.

Each repeat uses a fresh reference process and isolated deterministic provider.
Measure sequential single-paragraph cold and warm requests at default limits.
Linux /proc RSS is sampled (master + worker), not continuous peak RSS.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import statistics
import time

from tools.parity.reference import exchange, launch
from tools.parity.provenance import describe


def rss_kib(pid):
    children = Path(f'/proc/{pid}/task/{pid}/children').read_text().split()
    total = 0
    for process in [str(pid), *children]:
        try:
            lines = Path(f'/proc/{process}/status').read_text().splitlines()
        except FileNotFoundError:
            if process == str(pid):
                raise
            continue  # A child may exit between listing and reading status.
        for line in lines:
            if line.startswith('VmRSS:'):
                total += int(line.split()[1])
                break
    return total


def summarize(values):
    """Sequential calibration: median p50, nearest-rank p95, sum-latency rate.

    Unlike compare_engines, this is not wall-clock cohort throughput.
    Concurrent callers must compute their rate from elapsed wall time.
    """
    return {
        'p50_ms': round(statistics.median(values), 3),
        'p95_ms': round(sorted(values)[math.ceil(len(values) * .95) - 1], 3),
        'requests_per_second': round(len(values) * 1000 / sum(values), 2),
    }


def run(repeats=3, requests=40):
    if not 1 <= repeats <= 10 or not 1 <= requests <= 100:
        raise ValueError('calibration limited to 1–10 repeats and 1–100 requests per cohort')
    environment = describe()
    results = []
    for _ in range(repeats):
        with launch() as (port, token, calls, _data, pid):
            run_result = {}
            peak_rss = rss_kib(pid)
            for cohort in ('cold', 'warm'):
                latencies = []
                for i in range(requests):
                    payload = {'text': f'Synthetic sample {i}.', 'source_lang': 'English',
                               'target_lang': 'Spanish'}
                    started = time.monotonic()
                    response = exchange(port, token, 'POST', '/translate', payload, timing=True)
                    latencies.append((time.monotonic() - started) * 1000)
                    if (response['status'] != 200 or
                            response['body']['cached'] is not (cohort == 'warm')):
                        raise AssertionError(f'unexpected {cohort} response')
                    peak_rss = max(peak_rss, rss_kib(pid))
                run_result[cohort] = summarize(latencies)
            if len(calls) != requests:
                raise AssertionError('unexpected provider count')
            run_result.update(provider_calls=len(calls), sampled_peak_rss_kib=peak_rss)
            results.append(run_result)
    return {'reference_environment': environment, 'requests_per_cohort': requests, 'repeats': results}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repeats', type=int, default=3)
    parser.add_argument('--requests', type=int, default=40)
    args = parser.parse_args()
    print(json.dumps(run(args.repeats, args.requests), indent=2))
