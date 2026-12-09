"""The M3 comparison tolerates only load-induced latency shifts."""
import unittest

from tools.parity.m3_scenarios import LATENCY_BUCKETS, _compare


def metrics(**buckets):
    histogram = {bucket: buckets.get(bucket, 0) for bucket in LATENCY_BUCKETS}
    return {'metrics': {'cache_hits': 1, 'translation_latency_ms_buckets': histogram}}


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


if __name__ == '__main__':
    unittest.main()
