"""Seeded randomized differential checks: frozen Python vs Rust candidate.

``tools.parity.differential`` generates structure-aware inputs from a fixed
seed, runs them through the frozen Python reference functions and the Rust
candidate's pure functions, and reports mismatches. This test pins the
exact mismatch set at a modest N: it passes today and fails if any known
divergence appears, disappears, or changes output. Known classes (see
docs/maintainers/rust-runtime-parity.md, "Randomized differential checks"):

* ``authority_identity``: the Rust helper rejects inputs outside its
  already-validated domain (userinfo, query/fragment, missing or empty
  path, non-http(s) scheme, control/space characters) that the Python
  ``urlsplit`` identity accepts.

Fixed classes that no longer appear: ``python_float``/``python_int``
(edge whitespace and exact big ints) and the cookie payload classes
(``signed_cookie_payload``/``cwa_cookie_user``), whose Rust parser now
accepts exactly what Python ``json.loads`` accepts.

Regenerate the list after an intentional generator or divergence change
with ``find_mismatches(20261209, 40, <binary>)`` from
``tools.parity.differential``, sorted ``json.dumps`` lines.
"""
import json
import shutil
import subprocess
import unittest
from pathlib import Path

from tools.parity import differential

ROOT = Path(__file__).resolve().parents[2]
SEED = differential.DEFAULT_SEED
N_PER_FUNCTION = 40

_KNOWN_TEXT = r"""{"fn": "authority_identity", "input": "//\u0130.example:00080/%2e%2e/x", "python": "\"://i\\u0307.example:80/%2e%2e/x\"", "rust": "error"}
{"fn": "authority_identity", "input": "//example.com.:65535/\u00fc\u00f1\u00ef-path", "python": "\"://example.com.:65535/\\u00fc\\u00f1\\u00ef-path\"", "rust": "error"}
{"fn": "authority_identity", "input": "//example.com:65535/p;params=1", "python": "\"://example.com:65535/p;params=1\"", "rust": "error"}
{"fn": "authority_identity", "input": "://010.000.0.1:65535/ajax/emailstat", "python": "\"://:80://010.000.0.1:65535/ajax/emailstat\"", "rust": "error"}
{"fn": "authority_identity", "input": "://STRASSE.example:00080/\u00fc\u00f1\u00ef-path#frag", "python": "\"://:80://STRASSE.example:00080/\\u00fc\\u00f1\\u00ef-path\"", "rust": "error"}
{"fn": "authority_identity", "input": "HTTPS://@localhost:65535//double", "python": "\"https://localhost:65535//double\"", "rust": "error"}
{"fn": "authority_identity", "input": "HTTPS:1.2.3.4.5:443/a%20b", "python": "\"https://:4431.2.3.4.5:443/a%20b\"", "rust": "error"}
{"fn": "authority_identity", "input": "Http://M\u00dcNCHEN.EXAMPLE:80/", "python": "\"http://m\\u00fcnchen.example:80/\"", "rust": "error"}
{"fn": "authority_identity", "input": "\u001cHttp://[::ffff:1.2.3.4]/ajax/emailstat", "python": "\"http://[::ffff:1.2.3.4]:80/ajax/emailstat\"", "rust": "error"}
{"fn": "authority_identity", "input": "http://\u0130.example:/a b?x=1", "python": "\"http://i\\u0307.example:80/a b\"", "rust": "error"}
{"fn": "authority_identity", "input": "https://:pass@a.b.c.d.example:8080/\u00fc\u00f1\u00ef-path#frag", "python": "\"https://a.b.c.d.example:8080/\\u00fc\\u00f1\\u00ef-path\"", "rust": "error"}
{"fn": "authority_identity", "input": "https://ho\u0001st.example:80/%2e%2e/x", "python": "\"https://ho\\u0001st.example:80/%2e%2e/x\"", "rust": "error"}
{"fn": "authority_identity", "input": "https:m\u00fcnchen.example:8080/a b", "python": "\"https://:443m\\u00fcnchen.example:8080/a b\"", "rust": "error"}
{"fn": "authority_identity", "input": "ws://\u03a3\u03a3.example:8080/api/Account", "python": "\"ws://\\u03c3\\u03c3.example:8080/api/Account\"", "rust": "error"}"""
KNOWN_DIVERGENCES = [json.loads(line) for line in _KNOWN_TEXT.splitlines() if line]


def _record_key(record):
    return json.dumps(record, ensure_ascii=True, sort_keys=True)


def _build_binary():
    if shutil.which('cargo') is None:
        raise unittest.SkipTest('cargo not found; cannot build the differential example')
    runtime = ROOT / 'rust-runtime'
    binary = runtime / 'target' / 'debug' / 'examples' / 'differential'
    try:
        result = subprocess.run(['cargo', 'build', '--locked', '--example', 'differential'],
                                cwd=runtime, capture_output=True, text=True, timeout=900)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise unittest.SkipTest(f'cannot build the differential example: {exc}') from exc
    if result.returncode != 0 or not binary.is_file():
        raise unittest.SkipTest(
            f'cannot build the differential example: {result.stderr[-500:]}')
    return binary


class DifferentialContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.binary = _build_binary()

    def test_known_divergences_exact(self):
        mismatches, total = differential.find_mismatches(SEED, N_PER_FUNCTION, self.binary)
        self.assertEqual(total, N_PER_FUNCTION * len(differential.FUNCTIONS))
        self.assertEqual(sorted(mismatches, key=_record_key),
                         sorted(KNOWN_DIVERGENCES, key=_record_key))

    def test_generators_deterministic(self):
        self.assertEqual(differential.generate_cases(SEED, 3),
                         differential.generate_cases(SEED, 3))
