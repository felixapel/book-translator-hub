"""Pure-logic regressions for tools.parity.compare_engines (no engines launched)."""
import tempfile
from pathlib import Path
import unittest

from tools.parity import compare_engines as cmp


class PercentileTests(unittest.TestCase):
    def test_nearest_rank(self):
        values = [10, 20, 30, 40]
        self.assertEqual(cmp.percentile(values, 50), 20)
        self.assertEqual(cmp.percentile(values, 95), 40)
        self.assertEqual(cmp.percentile(values, 99), 40)
        self.assertEqual(cmp.percentile(values, 100), 40)
        self.assertEqual(cmp.percentile(values, 0), 10)

    def test_single_value_and_unsorted_input(self):
        self.assertEqual(cmp.percentile([7.5], 99), 7.5)
        self.assertEqual(cmp.percentile([40, 10, 30, 20], 50), 20)

    def test_empty_and_out_of_range_rejected(self):
        with self.assertRaises(ValueError):
            cmp.percentile([], 50)
        with self.assertRaises(ValueError):
            cmp.percentile([1], 101)
        with self.assertRaises(ValueError):
            cmp.percentile([1], -1)


class SummarizeTests(unittest.TestCase):
    def test_latency_summary_uses_wall_clock_throughput(self):
        summary = cmp.summarize_latencies([10, 20, 30, 40], wall_seconds=0.08)
        self.assertEqual(summary['count'], 4)
        self.assertEqual(summary['p50_ms'], 20)
        self.assertEqual(summary['p95_ms'], 40)
        self.assertEqual(summary['p99_ms'], 40)
        self.assertEqual(summary['requests_per_second'], 50.0)

    def test_empty_and_nonpositive_wall_rejected(self):
        with self.assertRaises(ValueError):
            cmp.summarize_latencies([], 1.0)
        with self.assertRaises(ValueError):
            cmp.summarize_latencies([1.0], 0)


class AggregateTests(unittest.TestCase):
    def test_median_and_spread(self):
        result = cmp.aggregate([30, 10, 20])
        self.assertEqual(result, {'median': 20, 'min': 10, 'max': 30, 'n': 3})

    def test_even_count_median(self):
        self.assertEqual(cmp.aggregate([10, 20])['median'], 15.0)

    def test_empty_rejected(self):
        with self.assertRaises(ValueError):
            cmp.aggregate([])


class ParsingTests(unittest.TestCase):
    def test_mem_total(self):
        self.assertEqual(cmp.parse_mem_total_kib('MemTotal:  16384 kB\nMemFree: 1 kB\n'), 16384)
        with self.assertRaises(ValueError):
            cmp.parse_mem_total_kib('MemFree: 1 kB\n')

    def test_cpu_model(self):
        text = 'model name\t: AMD Ryzen 7 8845HS\n'
        self.assertEqual(cmp.parse_cpu_model(text), 'AMD Ryzen 7 8845HS')
        self.assertEqual(cmp.parse_cpu_model('nothing here\n'), 'unknown')

    def test_vmrss(self):
        self.assertEqual(cmp.parse_vmrss_kib('Name:\tx\nVmRSS:\t  1234 kB\n'), 1234)
        with self.assertRaises(ValueError):
            cmp.parse_vmrss_kib('Name:\tx\n')

    def test_pinned_names(self):
        text = 'flask==3.1.3 \\\n    --hash=sha256:abc\nrequests==2.34.2\n# comment\n'
        self.assertEqual(cmp.pinned_requirement_names(text), ['flask', 'requests'])


class DistributionSizeTests(unittest.TestCase):
    def test_sizes_packages_and_dist_info(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'flask').mkdir()
            (root / 'flask' / '__init__.py').write_bytes(b'x' * 2048)
            (root / 'flask-3.1.3.dist-info').mkdir()
            (root / 'flask-3.1.3.dist-info' / 'METADATA').write_bytes(b'y' * 1024)
            (root / 'charset_normalizer').mkdir()
            (root / 'charset_normalizer' / 'api.py').write_bytes(b'z' * 1024)
            sizes = cmp.distribution_sizes_kib(root, ['flask', 'charset-normalizer', 'missing'])
        self.assertEqual(sizes['flask'], 3.0)
        self.assertEqual(sizes['charset-normalizer'], 1.0)
        self.assertEqual(sizes['missing'], 0.0)


class ValidateConfigTests(unittest.TestCase):
    def test_defaults_accepted(self):
        cmp.validate_config(3, 0.02, [1, 8, 32], 4)

    def test_bounds_rejected(self):
        for args in ((0, 0.02, [1], 4), (6, 0.02, [1], 4), (3, 0, [1], 4),
                     (3, 0.6, [1], 4), (3, 0.02, [0], 4), (3, 0.02, [33], 4),
                     (3, 0.02, [8, 8], 4), (3, 0.02, [], 4), (3, 0.02, [1], 0),
                     (3, 0.02, [1], 11), (3, 0.02, [32, 32 // 2, 24, 16, 15], 4)):
            with self.assertRaises(ValueError, msg=str(args)):
                cmp.validate_config(*args)


class MarkdownTableTests(unittest.TestCase):
    def _result(self):
        def summary(median):
            return {'median': median, 'min': median - 1, 'max': median + 1, 'n': 3}
        engine = {
            'startup_ms': summary(100), 'idle_rss_kib': summary(1000),
            'peak_rss_kib': summary(2000),
            'cohorts': {f'{phase}@{level}': {
                'p50_ms': summary(10), 'p95_ms': summary(20), 'p99_ms': summary(30),
                'requests_per_second': summary(40)}
                for level in (1,) for phase in ('miss', 'hit')},
        }
        return {
            'engines': {'python-reference': engine, 'rust-candidate': engine},
            'config': {'levels': [1]},
            'python_site_packages': {'total_kib': 1234.5},
            'rust_binary': {'size_kib': 567.0},
        }

    def test_table_renders_cells_and_sizes(self):
        table = cmp.markdown_table(self._result())
        self.assertIn('| Cold start to ready, ms median (min-max) | 100 (99-101) | 100 (99-101) |', table)
        self.assertIn('site-packages deps 1234.5 KiB (not an image size)', table)
        self.assertIn('binary 567 KiB', table)
        self.assertIn('/translate/batch cache miss p50_ms @ concurrency 1', table)
        self.assertIn('/translate/batch cache hit requests/s @ concurrency 1', table)


if __name__ == '__main__':
    unittest.main()
