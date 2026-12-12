"""Seeded randomized differential checks: frozen Python vs Rust candidate.

``tools.parity.differential`` generates structure-aware inputs from a fixed
seed, runs them through the frozen Python reference functions and the Rust
candidate's pure functions, and reports mismatches. CI checks both the
original 400 and the larger 4,000 inputs per function. The larger corpus
also covers non-public IP literals in custom endpoints. Both engines now
reject these during configuration and still vet destinations at runtime.

Fixed classes that no longer appear: ``authority_identity`` (the Rust
helper is now a pure ``urlsplit`` view like the reference, so spellings
both validators accept -- embedded tab/CR/LF, leading C0 controls,
empty ``?``/``#`` markers, space-bearing hosts -- keep their identity
instead of failing at login), ``python_float``/``python_int``
(edge whitespace and exact big ints), the cookie payload classes
(``signed_cookie_payload``/``cwa_cookie_user``), whose Rust parser now
accepts exactly what Python ``json.loads`` accepts. The cookie header
classes (``simple_cookie``/``reader_cookie_header``,
``cwa_selected_cookies``/``reader_selected_cookies`` and
``cookie_name_ok``) report no divergence at the pinned seed/N or at
N=4000 per function. The validation classes (``cwa_auth_url``,
``reader_auth_url``, ``public_origin_reader``, ``public_origin_server``,
``cors_origin``, ``cors_origins``, ``trusted_proxies``, ``local_url``,
``edge_trusted_proxies``, ``identity_header``, ``identity_header_proxy``,
``reader_upstream_base``, ``hub_origin``) match too: the Rust ``urlsplit``
view, IPv6 zone handling, vFuture hosts and CORS hostname rules now follow
the frozen reference. ``cors_origin``/``trusted_proxies`` rejections
compare accept/reject only: Rust reports the bare setting name where
Python raises a sentence (the candidate's M1 convention).

Regenerate the list after an intentional generator or divergence change
with ``find_mismatches(20261209, 400, <binary>)`` from
``tools.parity.differential``, sorted ``json.dumps`` lines. A substantial
share of cases per function is single-defect (an exactly-valid shape with
one aspect mutated) and cookie payloads include raw duplicate-key JSON,
so one-clause candidate regressions diverge at this seed/N instead of
hiding behind a second defect or an absent shape.

``BT_DIFFERENTIAL_BINARY`` supplies a prebuilt example binary (CI builds it
in the pinned Rust image and passes it in); ``BT_REQUIRE_DIFFERENTIAL=1``
turns a missing cargo/binary into a failure instead of a skip. Without
either variable the local behaviour is unchanged: build with cargo, skip
when cargo is unavailable.
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools.parity import differential

ROOT = Path(__file__).resolve().parents[2]
SEED = differential.DEFAULT_SEED
N_PER_FUNCTION = 400

_KNOWN_TEXT = ""
KNOWN_DIVERGENCES = [json.loads(line) for line in _KNOWN_TEXT.splitlines() if line]


def _record_key(record):
    return json.dumps(record, ensure_ascii=True, sort_keys=True)


def _required(env):
    return env.get('BT_REQUIRE_DIFFERENTIAL') == '1'


def _unavailable(message, env):
    """The exception for a missing binary: failure when required, else skip."""
    if _required(env):
        return AssertionError(message)
    return unittest.SkipTest(message)


def _build_binary(env=None):
    env = os.environ if env is None else env
    configured = env.get('BT_DIFFERENTIAL_BINARY', '')
    if configured:
        binary = Path(configured)
        if not binary.is_file():
            raise _unavailable(
                f'BT_DIFFERENTIAL_BINARY does not exist: {configured}', env)
        return binary
    if shutil.which('cargo') is None:
        raise _unavailable(
            'cargo not found; cannot build the differential example', env)
    runtime = ROOT / 'rust-runtime'
    binary = runtime / 'target' / 'debug' / 'examples' / 'differential'
    try:
        result = subprocess.run(['cargo', 'build', '--locked', '--example', 'differential'],
                                cwd=runtime, capture_output=True, text=True, timeout=900)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise _unavailable(
            f'cannot build the differential example: {exc}', env) from exc
    if result.returncode != 0 or not binary.is_file():
        raise _unavailable(
            f'cannot build the differential example: {result.stderr[-500:]}', env)
    return binary


class BinarySelectionTests(unittest.TestCase):
    """``BT_DIFFERENTIAL_BINARY`` / ``BT_REQUIRE_DIFFERENTIAL`` handling."""

    def test_configured_binary_is_used_without_cargo(self):
        with tempfile.TemporaryDirectory() as directory:
            binary = Path(directory) / 'differential'
            binary.touch()
            with mock.patch.object(shutil, 'which', return_value=None):
                self.assertEqual(
                    _build_binary({'BT_DIFFERENTIAL_BINARY': str(binary)}), binary)

    def test_missing_configured_binary_skips_unless_required(self):
        env = {'BT_DIFFERENTIAL_BINARY': '/nonexistent/differential'}
        with self.assertRaises(unittest.SkipTest):
            _build_binary(env)
        with self.assertRaises(AssertionError):
            _build_binary({**env, 'BT_REQUIRE_DIFFERENTIAL': '1'})

    def test_missing_cargo_skips_unless_required(self):
        with mock.patch.object(shutil, 'which', return_value=None):
            with self.assertRaises(unittest.SkipTest):
                _build_binary({})
            with self.assertRaises(AssertionError):
                _build_binary({'BT_REQUIRE_DIFFERENTIAL': '1'})

    def test_failed_build_skips_unless_required(self):
        completed = subprocess.CompletedProcess([], 1, stderr='boom')
        with mock.patch.object(shutil, 'which', return_value='/usr/bin/cargo'), \
                mock.patch.object(subprocess, 'run', return_value=completed):
            with self.assertRaises(unittest.SkipTest):
                _build_binary({})
            with self.assertRaises(AssertionError):
                _build_binary({'BT_REQUIRE_DIFFERENTIAL': '1'})

    def test_unavailable_exception_kind_follows_required_flag(self):
        self.assertIsInstance(_unavailable('x', {}), unittest.SkipTest)
        self.assertIsInstance(
            _unavailable('x', {'BT_REQUIRE_DIFFERENTIAL': '1'}), AssertionError)
        # Only the exact value CI sets counts.
        self.assertIsInstance(
            _unavailable('x', {'BT_REQUIRE_DIFFERENTIAL': '0'}), unittest.SkipTest)


class DifferentialContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.binary = _build_binary()

    def test_known_divergences_exact(self):
        mismatches, total = differential.find_mismatches(SEED, N_PER_FUNCTION, self.binary)
        self.assertEqual(total, N_PER_FUNCTION * len(differential.FUNCTIONS))
        self.assertEqual(sorted(mismatches, key=_record_key),
                         sorted(KNOWN_DIVERGENCES, key=_record_key))

    def test_expanded_corpus_matches_all_reference_functions(self):
        # The smaller deterministic corpus misses the scoped IPv6 literal
        # and the address with leading controls found in the expanded run.
        mismatches, total = differential.find_mismatches(SEED, 4000, self.binary)
        self.assertEqual(total, 4000 * len(differential.FUNCTIONS))
        self.assertEqual(mismatches, [])

    def test_generators_deterministic(self):
        self.assertEqual(differential.generate_cases(SEED, 3),
                         differential.generate_cases(SEED, 3))
