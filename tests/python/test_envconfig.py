"""Numeric settings fail startup with the variable name, never silently."""

from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from envconfig import env_float, env_int


ROOT = Path(__file__).resolve().parents[2]


class EnvConfigTests(unittest.TestCase):
    def test_parses_defaults_and_values(self):
        with mock.patch.dict(os.environ, {"BT_X": " 7 "}, clear=False):
            self.assertEqual(env_int("BT_X", 3), 7)
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(env_int("BT_X", 3), 3)
            self.assertEqual(env_int("BT_X", 0, minimum=0), 0)
            self.assertEqual(env_float("BT_X", 2.5), 2.5)

    def test_rejects_malformed_and_out_of_range_values(self):
        cases = [
            (env_int, "abc", {}),
            (env_int, "1.5", {}),
            (env_int, "0", {}),
            (env_int, "-1", {"minimum": 0}),
            (env_float, "nan", {}),
            (env_float, "inf", {}),
            (env_float, "0", {}),
            (env_float, "", {}),
        ]
        for parse, raw, options in cases:
            with self.subTest(parse=parse.__name__, raw=raw):
                with mock.patch.dict(os.environ, {"BT_X": raw}):
                    with self.assertRaisesRegex(ValueError, "^BT_X must be"):
                        parse("BT_X", 1, **options)

    def test_server_startup_names_the_bad_setting(self):
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("BT_", "LLM_", "DB_PATH"))
        }
        env.update({
            "BT_AUTH_MODE": "disabled",
            "BT_ALLOW_INSECURE_AUTH": "true",
            "LLM_PROVIDER": "local",
            "LLM_MODEL": "envconfig-test-model",
            "BT_LOCAL_URL": "http://127.0.0.1:1234/v1/chat/completions",
            "BT_MAX_CONCURRENT": "two",
        })
        result = subprocess.run(
            [sys.executable, "-c", "import server"],
            cwd=ROOT, env=env, text=True, capture_output=True, check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("BT_MAX_CONCURRENT must be an integer", result.stderr)


class EnvIntTests(unittest.TestCase):
    def test_default_when_unset(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(env_int("BT_TEST_INT", 3), 3)
            self.assertEqual(env_int("BT_TEST_INT", 0, minimum=0), 0)

    def test_whitespace_padded_valid_ints(self):
        cases = [(" 7 ", 7), ("\t42\n", 42), ("1", 1)]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                with mock.patch.dict(os.environ, {"BT_TEST_INT": raw}):
                    self.assertEqual(env_int("BT_TEST_INT", 3), expected)

    def test_underscore_literal(self):
        with mock.patch.dict(os.environ, {"BT_TEST_INT": " 1_000 "}):
            self.assertEqual(env_int("BT_TEST_INT", 3), 1000)

    def test_minimum_zero_accepts_zero_and_negative_zero(self):
        for raw in ("0", "-0"):
            with self.subTest(raw=raw):
                with mock.patch.dict(os.environ, {"BT_TEST_INT": raw}):
                    self.assertEqual(env_int("BT_TEST_INT", 3, minimum=0), 0)

    def test_minimum_one_rejects_zero_and_negative_one(self):
        for raw in ("0", "-1"):
            with self.subTest(raw=raw):
                with mock.patch.dict(os.environ, {"BT_TEST_INT": raw}):
                    with self.assertRaises(ValueError) as ctx:
                        env_int("BT_TEST_INT", 3)
                    self.assertIn("BT_TEST_INT", str(ctx.exception))
                    with self.assertRaises(ValueError) as ctx:
                        env_int("BT_TEST_INT", 3, minimum=1)
                    self.assertIn("BT_TEST_INT", str(ctx.exception))

    def test_rejects_floats_booleans_empty_and_whitespace(self):
        for raw in ("1.5", "true", "True", "", "   ", "\t\n"):
            with self.subTest(raw=raw):
                with mock.patch.dict(os.environ, {"BT_TEST_INT_EXACT": raw}):
                    with self.assertRaises(ValueError) as ctx:
                        env_int("BT_TEST_INT_EXACT", 3, minimum=0)
                    self.assertIn("BT_TEST_INT_EXACT", str(ctx.exception))


class EnvFloatTests(unittest.TestCase):
    def test_default_when_unset(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(env_float("BT_TEST_FLOAT", 2.5), 2.5)

    def test_whitespace_padded_positive_floats_and_ints(self):
        cases = [(" 2.5 ", 2.5), (" 3 ", 3.0), ("\t0.5\n", 0.5), (" 1e2 ", 100.0)]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                with mock.patch.dict(os.environ, {"BT_TEST_FLOAT": raw}):
                    self.assertEqual(env_float("BT_TEST_FLOAT", 1.5), expected)

    def test_rejects_non_positive_non_finite_and_malformed(self):
        cases = ("0", "0.0", "-0.1", "nan", "inf", "-inf", "abc", "", "   ")
        for raw in cases:
            with self.subTest(raw=raw):
                with mock.patch.dict(os.environ, {"BT_TEST_FLOAT_EXACT": raw}):
                    with self.assertRaises(ValueError) as ctx:
                        env_float("BT_TEST_FLOAT_EXACT", 1.5)
                    self.assertIn("BT_TEST_FLOAT_EXACT", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
