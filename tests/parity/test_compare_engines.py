"""Pure-logic regressions for tools.parity.compare_engines (no engines launched)."""
import tempfile
import threading
import hashlib
from pathlib import Path
import unittest
from unittest import mock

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

    def test_bytecode_excluded_and_single_file_module_counted(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'sample' / '__pycache__').mkdir(parents=True)
            (root / 'sample' / 'module.py').write_bytes(b'x' * 1025)
            (root / 'sample' / '__pycache__' / 'module.pyc').write_bytes(b'y' * 4096)
            (root / 'standalone.py').write_bytes(b'z' * 123)
            sizes = cmp.distribution_sizes_bytes(root, ['sample', 'standalone'])
        self.assertEqual(sizes, {'sample': 1025, 'standalone': 123})


class ValidateConfigTests(unittest.TestCase):
    def test_defaults_accepted(self):
        cmp.validate_config(3, 0.02, [1, 8, 32], 4)

    def test_batch_larger_than_single_provider_group_rejected(self):
        cmp.validate_config(1, 0.02, [1], 5)
        with self.assertRaisesRegex(ValueError, 'paragraphs'):
            cmp.validate_config(1, 0.02, [1], 6)

    def test_minimum_cohort_samples_stay_within_admission_budget(self):
        self.assertEqual(cmp.cohort_count(1, 32), 32)
        self.assertEqual(cmp.cohort_count(7, 32), 35)
        self.assertEqual(cmp.cohort_count(32, 1), 32)
        cmp.validate_config(3, 0.02, [1, 8, 32], 4, samples=32)
        with self.assertRaisesRegex(ValueError, 'admission budget'):
            cmp.validate_config(3, 0.02, [1, 8, 32], 4, samples=64)
        with self.assertRaisesRegex(ValueError, 'samples'):
            cmp.validate_config(3, 0.02, [1], 4, samples=0)

    def test_bounds_rejected(self):
        for args in ((0, 0.02, [1], 4), (6, 0.02, [1], 4), (3, 0, [1], 4),
                     (3, 0.6, [1], 4), (3, 0.02, [0], 4), (3, 0.02, [33], 4),
                     (3, 0.02, [8, 8], 4), (3, 0.02, [], 4), (3, 0.02, [1], 0),
                     (3, 0.02, [1], 11), (3, 0.02, [32, 32 // 2, 24, 16, 15], 4)):
            with self.assertRaises(ValueError, msg=str(args)):
                cmp.validate_config(*args)


class MeasurementTests(unittest.TestCase):
    def test_rss_sample_tolerates_only_vanished_children(self):
        from tools.parity import benchmark

        def read(path):
            if str(path).endswith('/children'):
                return '23 24'
            if str(path) == '/proc/23/status':
                raise FileNotFoundError('child exited')
            return 'VmRSS:\t100 kB\n'

        with mock.patch.object(Path, 'read_text', autospec=True, side_effect=read):
            self.assertEqual(benchmark.rss_kib(22), 200)

    def test_sequential_calibration_retains_explicit_metric_definitions(self):
        from tools.parity.benchmark import summarize
        result = summarize([10, 20, 30, 40])
        self.assertEqual(result['p50_ms'], 25)
        self.assertEqual(result['p95_ms'], 40)
        self.assertEqual(result['requests_per_second'], 40)

    def test_readiness_polls_at_the_same_interval_after_non_200_and_io_failure(self):
        process = mock.Mock()
        process.poll.return_value = None
        with mock.patch.object(cmp, 'exchange', side_effect=[OSError(), {'status': 503}, {'status': 200}]) as probe, \
                mock.patch.object(cmp.time, 'sleep') as pause:
            cmp._wait_http_ready(process, 1234, mock.Mock(), 'fixture')
        self.assertEqual(probe.call_count, 3)
        self.assertEqual(pause.call_args_list, [mock.call(0.005), mock.call(0.005)])

    def test_provenance_git_failure_does_not_discard_measurements(self):
        from tools.parity import provenance
        with mock.patch.object(provenance.subprocess, 'check_output', side_effect=OSError('unavailable')), \
                mock.patch.object(provenance, 'version', return_value='fixture'):
            result = provenance.describe()
        self.assertIsNone(result['harness_revision'])
        self.assertIsNone(result['harness_dirty'])

    def test_active_rss_sampling_records_transient_peak(self):
        observed = threading.Event()

        def rss(_pid):
            observed.set()
            return 500

        with mock.patch.object(cmp, 'rss_kib', side_effect=rss):
            with cmp.sample_rss(1, interval_seconds=0.001) as samples:
                self.assertTrue(observed.wait(2), 'no active RSS sample')
        self.assertGreaterEqual(len(samples), 1)
        self.assertEqual(max(samples), 500)

    def test_harness_hashes_include_content_without_git(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for path, content in (
                ('tools/parity/compare_engines.py', b'old'),
                ('tools/parity/source.py', b'reference loader'),
                ('requirements/requirements.txt', b'locked'),
                ('tests/parity/fixtures/reference-source.json', b'manifest'),
            ):
                target = root / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
            first = cmp.harness_sha256(root)
            self.assertEqual(first['tools/parity/compare_engines.py'], hashlib.sha256(b'old').hexdigest())
            (root / 'tools/parity/compare_engines.py').write_bytes(b'new')
            second = cmp.harness_sha256(root)
            self.assertNotEqual(first, second)
            self.assertEqual(first['requirements/requirements.txt'], second['requirements/requirements.txt'])

    def test_launch_measures_all_unique_batches_then_reuses_them(self):
        from contextlib import nullcontext
        requests = []
        seen = set()

        def batch(port, paragraphs):
            key = tuple(paragraphs)
            requests.append(key)
            seen.add(key)
            return 1.0

        with mock.patch.object(cmp, '_batch_once', side_effect=batch), \
                mock.patch.object(cmp, '_provider_calls', side_effect=lambda _: len(seen)), \
                mock.patch.object(cmp, 'rss_kib', return_value=100):
            result = cmp._measure_launch(lambda: nullcontext((1234, 1, 10)), None,
                                         label='test', repeat_index=0, levels=[1],
                                         paragraphs=2, samples=4)
        self.assertEqual(len(seen), 4)
        self.assertEqual(requests[:4], requests[4:])
        self.assertEqual(result['cohorts']['miss@1']['count'], 4)
        self.assertEqual(result['cohorts']['hit@1']['count'], 4)
        self.assertIn('active_rss_samples', result['cohorts']['miss@1'])
        self.assertIn('active_rss_samples', result['cohorts']['hit@1'])

    def test_batch_requires_correct_translations(self):
        paragraphs = ['First.', 'Second.']
        with mock.patch.object(cmp, 'exchange', return_value={
            'status': 200, 'body': {'translations': ['ES:First.', 'ES:Second.']},
        }):
            self.assertGreaterEqual(cmp._batch_once(1234, paragraphs), 0)
        for body in ({'translations': ['ES:First.']},
                     {'translations': ['ES:Second.', 'ES:First.']},
                     {'translations': ['ES:First.', '[TRANSLATION ERROR: provider_unavailable]']}):
            with mock.patch.object(cmp, 'exchange', return_value={'status': 200, 'body': body}):
                with self.assertRaisesRegex(AssertionError, 'translation'):
                    cmp._batch_once(1234, paragraphs)

    def test_measure_counterbalances_engine_order(self):
        from types import SimpleNamespace
        recorded = []

        def launch(engine, provider, *, label, repeat_index, **kwargs):
            recorded.append((label, repeat_index))
            return {}

        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory) / 'candidate'
            binary.write_bytes(b'fixture')
            with mock.patch.object(cmp, '_provider') as provider, \
                    mock.patch.object(cmp, '_measure_launch', side_effect=launch), \
                    mock.patch.object(cmp, '_aggregate_engine', return_value={}), \
                    mock.patch.object(cmp, 'machine_fingerprint', return_value={}), \
                    mock.patch.object(cmp, 'python_dependency_sizes', return_value={}):
                provider.return_value.__enter__.return_value = SimpleNamespace(server_port=1234)
                cmp.measure(binary, repeats=3, levels=(1,))
        self.assertEqual(recorded, [('python', 0), ('rust', 0),
                                    ('rust', 1), ('python', 1),
                                    ('python', 2), ('rust', 2)])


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
        self.assertIn('site-packages deps 1234.5 KiB (excludes interpreter', table)
        self.assertIn('binary 567 KiB', table)
        self.assertIn('/translate/batch cache miss p50_ms @ concurrency 1', table)
        self.assertIn('/translate/batch cache hit requests/s @ concurrency 1', table)

    def test_table_discloses_unsampled_fast_cohorts(self):
        result = self._result()
        result['engines']['rust-candidate']['cohorts']['hit@1']['active_rss_samples'] = [0, 1, 0]
        self.assertIn('no in-window RSS sample', cmp.markdown_table(result))

    def test_table_discloses_sample_counts_and_repeat_counts(self):
        result = self._result()
        for engine in result['engines'].values():
            for cohort in engine['cohorts'].values():
                cohort['count'] = 8
        table = cmp.markdown_table(result)
        self.assertIn('observations per repeat', table)
        self.assertIn('3 repeats', table)
        self.assertIn('p99 is the maximum', table)


if __name__ == '__main__':
    unittest.main()
