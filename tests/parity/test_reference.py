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

    def test_exchange_honors_caller_socket_timeout(self):
        import uuid

        seen = {}

        class FakeResponse:
            status = 200

            def read(self, _size):
                return b'{}'

            def getheader(self, name, default=None):
                return str(uuid.uuid4()) if name == 'X-Request-ID' else (
                    'application/json' if name == 'Content-Type' else default)

        class FakeConnection:
            def __init__(self, _host, _port, timeout=None):
                seen['timeout'] = timeout

            def request(self, *_args, **_kwargs):
                pass

            def getresponse(self):
                return FakeResponse()

            def close(self):
                pass

        with mock.patch.object(reference.http.client, 'HTTPConnection', FakeConnection):
            reference.exchange(1, None, 'GET', '/ping')
            self.assertEqual(seen['timeout'], 60)
            reference.exchange(1, None, 'GET', '/ping', timeout=30)
            self.assertEqual(seen['timeout'], 30)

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
