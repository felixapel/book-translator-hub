"""M3 corpus consistency and comparison tolerance."""
import json
import threading
import unittest

from tools.parity.m3_scenarios import (
    FIXTURE,
    LATENCY_BUCKETS,
    Script,
    _compare,
    _scenarios,
)


def metrics(**buckets):
    histogram = {bucket: buckets.get(bucket, 0) for bucket in LATENCY_BUCKETS}
    return {'metrics': {'cache_hits': 1, 'translation_latency_ms_buckets': histogram}}


class CorpusTests(unittest.TestCase):
    def test_fixture_definitions_match_generator(self):
        fixture = json.loads(FIXTURE.read_text())
        definitions = [{key: value for key, value in scenario.items()
                        if key != 'observations'} for scenario in fixture['scenarios']]
        self.assertEqual(definitions, _scenarios())

    def test_candidate_rows_are_model_bound_and_all_other_fields_stay_exact(self):
        from tools.parity.m3_scenarios import MODEL_KEYS, model_bound_observations

        keys = json.loads(MODEL_KEYS.read_text())
        frozen = json.loads(FIXTURE.read_text())
        seen, corrected = set(), []
        for scenario in frozen['scenarios']:
            expected = model_bound_observations(scenario, keys)
            for before, after in zip(scenario['observations'], expected, strict=True):
                if 'rows' not in before:
                    self.assertEqual(before, after)
                    continue
                rows = {r[0]: r for r in after['rows']}
                self.assertEqual(len(rows), len(before['rows']))
                for old in before['rows']:
                    seen.add(old[0])
                    key, model = keys[old[0]]
                    new = rows[key]
                    self.assertRegex(key, r'^[0-9a-f]{64}$')
                    self.assertNotEqual(old[0], key)
                    self.assertEqual(new[1:8] + new[10:], old[1:8] + old[10:])
                    self.assertEqual(new[9], model)
                    self.assertRegex(new[8], r'^local#[0-9a-f]{20}$')
                    if model != old[9]:
                        self.assertEqual(model, 'synthetic-fallback')
                        corrected.append(new[7])
        self.assertEqual(set(keys), seen)
        self.assertCountEqual(corrected, [
            'ES:Please fail over.', 'ES:Fail before output.', 'ES:Only blank output.',
            'ES:Group fails over a', 'ES:Group fails over b',
        ])

    def test_raw_eof_does_not_cache_partial_translation(self):
        fixture = json.loads(FIXTURE.read_text())
        scenario = next(s for s in fixture['scenarios']
                        if s['name'] == 'stream-content-then-eof-retry')
        partial, empty, retry, complete, _metrics = scenario['observations']
        self.assertEqual(partial['response']['body'][-1]['event'], 'error')
        self.assertEqual(partial['response']['body'][-1]['data']['error_code'],
                         'provider_stream_interrupted')
        self.assertEqual(empty['rows'], [])
        self.assertEqual(retry['response']['body'][-1]['event'], 'done')
        self.assertEqual(retry['response']['body'][-1]['data']['translated'], 'Complete')
        self.assertIs(retry['response']['body'][-1]['data']['cached'], False)
        self.assertEqual(len(complete['rows']), 1)

    def test_content_bearing_stop_chunk_is_cached_whole(self):
        fixture = json.loads(FIXTURE.read_text())
        scenario = next(s for s in fixture['scenarios'] if s['name'] == 'stream-content-with-stop')
        cold, warm, rows = scenario['observations']
        for observation, cached in ((cold, False), (warm, True)):
            frames = observation['response']['body']
            self.assertEqual(frames[0]['data']['delta'], 'Hola')
            self.assertEqual(frames[-1]['event'], 'done')
            self.assertEqual(frames[-1]['data']['translated'], 'Hola')
            self.assertIs(frames[-1]['data']['cached'], cached)
        self.assertEqual(len(cold['provider']), 1)
        self.assertEqual(warm['provider'], [])
        self.assertEqual([row[7] for row in rows['rows']], ['Hola'])

    def test_cleanup_removes_only_aged_row_and_refreshes_stats(self):
        fixture = json.loads(FIXTURE.read_text())
        scenario = next(s for s in fixture['scenarios'] if s['name'] == 'cache-cleanup-invalidates-stats')
        _, _, aged, before, cleanup, after, rows = scenario['observations']
        self.assertEqual(aged, {'aged': 1})
        self.assertEqual(cleanup['response']['body'], {'days': 1, 'deleted': 1})
        for observation, count in ((before, 2), (after, 1)):
            self.assertEqual(observation['response']['body']['total_entries'], count)
            self.assertEqual(observation['response']['body']['language_pairs'], {'English→Spanish': count})
        self.assertEqual([row[7] for row in rows['rows']], ['ES:Fresh paragraph.'])

    def test_context_only_glossary_term_is_in_group_prompt(self):
        fixture = json.loads(FIXTURE.read_text())
        scenario = next(s for s in fixture['scenarios'] if s['name'] == 'batch-context-window-and-glossary')
        _, cold, warm, rows = scenario['observations']
        messages = [json.loads(record['body'])['messages'] for record in cold['provider']]
        group = next(m for m in messages if 'walks.' in
                     [s['text'] for s in json.loads(m[1]['content'])['segments']])
        envelope = json.loads(group[1]['content'])
        self.assertEqual([s['text'] for s in envelope['segments']], ['walks.', 'After.'])
        self.assertIn('The elf', envelope['context'])
        self.assertIn('{"source": "Elf", "target": "Elfo"}', group[0]['content'])
        self.assertEqual(warm['provider'], [])
        hashes = {row[7]: row[10] for row in rows['rows']}
        self.assertEqual(hashes['ES:walks.'], hashes['ES:After.'])
        self.assertNotEqual(hashes['ES:walks.'], hashes['ES:Alone.'])


class LatencyBucketComparison(unittest.TestCase):
    def test_a_request_slowed_by_runner_load_still_matches(self):
        # Run 9216: one of three requests recorded in up_to_250 landed in up_to_5000.
        _compare('s', [metrics(up_to_250=3)], [metrics(up_to_250=2, up_to_5000=1)])
        _compare('s', [metrics(up_to_250=1, up_to_2500=2)], [metrics(up_to_2500=2, up_to_5000=1)])

    def test_a_request_pushed_past_five_seconds_fails(self):
        # Bounded tolerance: a stalled candidate must not pass as "runner load".
        with self.assertRaisesRegex(AssertionError, 's step 0'):
            _compare('s', [metrics(up_to_250=3)], [metrics(over_5000=3)])
        with self.assertRaisesRegex(AssertionError, 's step 0'):
            _compare('s', [metrics(up_to_250=3)], [metrics(up_to_250=2, over_5000=1)])
        _compare('s', [metrics(up_to_250=1, over_5000=1)], [metrics(up_to_5000=1, over_5000=1)])

    def test_a_failure_reports_the_measured_histogram(self):
        actual = metrics(up_to_250=2, up_to_5000=1)
        actual['metrics']['cache_hits'] = 2
        with self.assertRaises(AssertionError) as raised:
            _compare('s', [metrics(up_to_250=3)], [actual])
        self.assertIn('"up_to_5000": 1', str(raised.exception).split('actual', 1)[1])

    def test_unexpected_histogram_shapes_are_compared_exactly(self):
        missing_key = metrics(up_to_250=3)
        del missing_key['metrics']['translation_latency_ms_buckets']['over_5000']
        extra_key = metrics(up_to_250=2, up_to_500=1)
        extra_key['metrics']['translation_latency_ms_buckets']['up_to_100'] = 0
        no_metrics = {'status': 200}
        for actual in (missing_key, extra_key, no_metrics):
            with self.subTest(actual=actual), self.assertRaisesRegex(AssertionError, 's step 0'):
                _compare('s', [metrics(up_to_250=3)], [actual])

    def test_a_request_faster_than_recorded_fails(self):
        with self.assertRaisesRegex(AssertionError, 's step 0'):
            _compare('s', [metrics(up_to_2500=1)], [metrics(up_to_250=1)])
        with self.assertRaisesRegex(AssertionError, 's step 0'):
            _compare('s', [metrics(up_to_250=1, up_to_2500=2)], [metrics(up_to_250=2, up_to_5000=1)])

    def test_a_different_request_count_fails(self):
        with self.assertRaisesRegex(AssertionError, 's step 0'):
            _compare('s', [metrics(up_to_250=3)], [metrics(up_to_250=2)])
        with self.assertRaisesRegex(AssertionError, 's step 0'):
            _compare('s', [metrics(up_to_250=3)], [metrics(up_to_250=3, over_5000=1)])

    def test_other_metrics_stay_exact_when_latency_shifts(self):
        actual = metrics(up_to_250=2, up_to_5000=1)
        actual['metrics']['cache_hits'] = 2
        with self.assertRaisesRegex(AssertionError, 's step 0'):
            _compare('s', [metrics(up_to_250=3)], [actual])

    def test_missing_or_extra_observations_still_fail(self):
        with self.assertRaisesRegex(AssertionError, 'observation count'):
            _compare('s', [metrics(up_to_250=1)], [metrics(up_to_250=1), {'status': 200}])
        with self.assertRaisesRegex(AssertionError, 'observation count'):
            _compare('s', [metrics(up_to_250=1), {'status': 200}], [metrics(up_to_250=1)])


class ProviderArrivalTests(unittest.TestCase):
    """Parallel calls wait for provider arrivals, not for a fixed head start."""

    def test_wait_returns_once_the_earlier_call_reached_the_provider(self):
        script = Script([])
        threading.Timer(0.05, script.choose, args=({'record': {'user': 'slow first'}},)).start()
        script.wait_for(1, timeout=5)
        self.assertEqual(script.drain(), [{'user': 'slow first'}])

    def test_wait_counts_only_requests_since_the_last_drain(self):
        script = Script([])
        script.choose({'record': {'user': 'earlier step'}})
        script.drain()
        with self.assertRaisesRegex(AssertionError, 'provider saw 0 of 1 requests'):
            script.wait_for(1, timeout=0.05)

    def test_parallel_steps_never_rely_on_a_fixed_head_start(self):
        for scenario in _scenarios():
            for step in scenario['steps']:
                for call in step.get('calls', []):
                    self.assertNotIn('after', call, scenario['name'])


if __name__ == '__main__':
    unittest.main()
