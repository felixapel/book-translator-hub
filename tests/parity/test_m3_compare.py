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
        _compare('s', [metrics(up_to_250=1, up_to_2500=2)], [metrics(up_to_2500=2, over_5000=1)])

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
