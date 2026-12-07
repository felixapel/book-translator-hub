"""Local-only v2 contract harness regressions (Python 3.11 reference)."""
import json
import subprocess
from pathlib import Path
import unittest
from unittest import mock

from tools.parity import reference

FIXTURES = Path(__file__).with_name('fixtures')


class ReferenceParity(unittest.TestCase):
    def test_reference_matches_checked_in_observations(self):
        expected = json.loads((FIXTURES / 'reference-http.json').read_text())
        self.assertEqual(reference.observe(), expected)

    def test_two_fresh_engines_have_identical_normalized_observations(self):
        self.assertEqual(reference.observe(), reference.observe())

    def test_failed_readiness_still_stops_spawned_engine(self):
        spawned = []
        actual_popen = subprocess.Popen

        def launch_process(*args, **kwargs):
            process = actual_popen(*args, **kwargs)
            if "gunicorn" in args[0]:
                spawned.append(process)
            return process

        with mock.patch.object(reference.subprocess, 'Popen', side_effect=launch_process), \
                mock.patch.object(reference, 'exchange', side_effect=RuntimeError('fixture readiness failed')):
            with self.assertRaisesRegex(RuntimeError, 'fixture readiness failed'):
                with reference.launch():
                    self.fail('failed readiness cannot yield a running engine')
        self.assertEqual(len(spawned), 1)
        self.assertIsNotNone(spawned[0].poll())

    def test_normalization_preserves_incidental_fields_not_explicitly_allowed(self):
        value = {'request_id': 'a', 'elapsed_ms': 0, 'nested': {'request_id': 'literal'}}
        self.assertEqual(reference.normalize_json(value, 'a'), {
            'request_id': '<request-id>', 'elapsed_ms': 0, 'nested': {'request_id': 'literal'},
        })
        with self.assertRaises(AssertionError):
            reference.normalize_json({'request_id': 'b'}, 'a')
        with self.assertRaises(AssertionError):
            reference.normalize_json({'elapsed_ms': -1}, 'a', timing=True)


if __name__ == '__main__':
    unittest.main()
