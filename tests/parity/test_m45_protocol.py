"""Ordinary HTTP protocol and fixture consistency for the admin probes."""
import json
import subprocess
import sys
import unittest

import bt_admin
from tools.parity import m45_admin as admin


class AdminProtocolTests(unittest.TestCase):
    def test_recorded_cases_match_generator(self):
        fixture = json.loads(admin.FIXTURE.read_text())
        definitions = [{key: value for key, value in case.items() if key != 'expect'}
                       for case in fixture['cases']]
        self.assertEqual(definitions, admin.build_cases())

    def test_stderr_class_is_compared_for_http_probes(self):
        fixture = json.loads(admin.FIXTURE.read_text())
        probes = [case for case in fixture['cases'] if case['operation'] in admin.HTTP_PROBES]
        self.assertTrue(probes)
        for case in probes:
            for expected in case['expect']:
                with self.subTest(case=case['name']):
                    self.assertEqual(expected['stderr'], 'empty')
                    self.assertTrue(admin.conforms(expected, expected))
                    self.assertFalse(admin.conforms(expected, {**expected, 'stderr': 'diagnostic'}))

    def test_python_admin_reads_normal_chunked_response(self):
        with admin.authority() as port:
            url = f'http://127.0.0.1:{port}/200-chunked-html'
            self.assertEqual(bt_admin.probe_http(url), 0)
            self.assertEqual(bt_admin.probe_auth(url), 3)
            self.assertEqual(bt_admin.probe_reader_auth('cwa', url), 0)
            self.assertEqual(bt_admin.probe_reader_auth('kavita', url), 3)

    def test_python_early_hints_observation(self):
        # CPython urllib exposes 103, rather than the subsequent final 200.
        # Rust's separate admin contract checks its final-response behavior.
        with admin.authority() as port:
            url = f'http://127.0.0.1:{port}/103-then-200-html'
            result = subprocess.run([sys.executable, bt_admin.__file__, '1',
                                     'probe-reader-auth', 'cwa', url],
                                    capture_output=True, timeout=10)
            self.assertEqual((result.returncode, result.stdout, result.stderr), (3, b'', b''))


if __name__ == '__main__':
    unittest.main()
