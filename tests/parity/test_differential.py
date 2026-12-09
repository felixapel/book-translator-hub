"""Seeded randomized differential checks: frozen Python vs Rust candidate.

``tools.parity.differential`` generates structure-aware inputs from a fixed
seed, runs them through the frozen Python reference functions and the Rust
candidate's pure functions, and reports mismatches. This test pins the
exact mismatch set at a modest N: it passes today and fails if any known
divergence appears, disappears, or changes output. Known classes (see
docs/maintainers/rust-runtime-parity.md, "Randomized differential checks"):

* ``python_float``/``python_int`` accept U+001C..U+001F edge whitespace
  that Python ``float()``/``int()`` reject.
* ``python_int`` saturates at i128 where Python ints are exact.
* ``authority_identity``: the Rust helper rejects inputs outside its
  already-validated domain (userinfo, query/fragment, missing or empty
  path, non-http(s) scheme, control/space characters) that the Python
  ``urlsplit`` identity accepts.
* ``signed_cookie_payload``: Python ``json.loads`` accepts NaN/Infinity
  literals, ``1e400`` overflow, lone surrogates, and arbitrary-precision
  ints that serde_json rejects or rounds to f64.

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
{"fn": "authority_identity", "input": "ws://\u03a3\u03a3.example:8080/api/Account", "python": "\"ws://\\u03c3\\u03c3.example:8080/api/Account\"", "rust": "error"}
{"fn": "python_float", "input": "\u001d+56885\u2028\u1680", "python": "null", "rust": "f40ebc6a000000000"}
{"fn": "python_float", "input": "\u001f+1\u06607.99670\u000b\f", "python": "null", "rust": "f405affc9eecbfb16"}
{"fn": "python_float", "input": "\u001f\u1680\u001e-43\u09680E+59\u00a0 \u001e", "python": "null", "rust": "fccf0cd5921047d42"}
{"fn": "python_float", "input": "\u2007\u001e\n+721364.0E+2\ud835\udfcf\u2007\u0085", "python": "null", "rust": "f4582a596266191f5"}
{"fn": "python_float", "input": "\u2007\u001e\u001c\uff17.E7\t\u001d", "python": "null", "rust": "f4190b07600000000"}
{"fn": "python_float", "input": "\u2007\u001f\t32.\u001c\u3000", "python": "null", "rust": "f4040000000000000"}
{"fn": "python_float", "input": "\u2028\u001d-4385E9\f\f\t", "python": "null", "rust": "fc28fe7b2f0500000"}
{"fn": "python_int", "input": " \u0969669538891593512\u001d\u2028\u3000", "python": "null", "rust": "i3669538891593512"}
{"fn": "python_int", "input": "-3\u09677\u096d7\u06657834\u0669219656359037750496646630002335822679479\u06615", "python": "i-3177757834921965635903775049664663000233582267947915", "rust": "i-170141183460469231731687303715884105727"}
{"fn": "python_int", "input": "-7\u0968392793115\uff139\u0967\ud835\udfd7\u0968\uff10626\uff1342\uff1264\uff190\u0660388\u066548897\uff16\uff102\ud835\udfd19288181", "python": "i-7239279311539192062634226490038854889760239288181", "rust": "i-170141183460469231731687303715884105727"}
{"fn": "python_int", "input": "30716\uff1618\ud835\udfd4164807279\u0663121\u096e\u066110\uff1397\uff12\u06634\u096e874903626502", "python": "i307166186164807279312181103972348874903626502", "rust": "i170141183460469231731687303715884105727"}
{"fn": "python_int", "input": "\u001c \n-7125808\uff15\uff139\ud835\udfd1003\ud835\udfd77\r\u000b", "python": "null", "rust": "i-7125808539300397"}
{"fn": "python_int", "input": "\u001f\u001c07012\u096962\uff167483086752131989084\r", "python": "null", "rust": "i701236267483086752131989084"}
{"fn": "python_int", "input": "\u0085 343716537\u096854\u066339\u06648\uff102615440516113652466428\u096e7883_77021\u0667108 \u000b\u001e", "python": "null", "rust": "i170141183460469231731687303715884105727"}
{"fn": "python_int", "input": "\u0085\f\u001f+98282155175285\uff145791\ud835\udfd3\uff11135117\uff174567\ud835\udfd258165890\ud835\udfcf\u066386_72\r", "python": "null", "rust": "i170141183460469231731687303715884105727"}
{"fn": "python_int", "input": "\u2028\u000b\f-04\ud835\udfd559\uff123\u06605860\u096704\uff11203\ud835\udfcf91\ud835\udfcf28\ud835\udfce50\u066450899\u09668797\uff19825\u066341303\u2000", "python": "i-475923058601041203191128050450899087979825341303", "rust": "i-170141183460469231731687303715884105727"}
{"fn": "python_int", "input": "\u2028\u000b\u00a0089\ud835\udfcf\u09669\u096f09\ud835\udfd7\ud835\udfd7\u0668046\u0662_554\u096f5860672762_62\u001c\t", "python": "null", "rust": "i8910990999804625549586067276262"}
{"fn": "python_int", "input": "\u2028\u0969861\u06655959\u2000\u001c\u2007", "python": "null", "rust": "i386155959"}
{"fn": "python_int", "input": "\u3000+\u0966\uff1452\u0660916\u0966794\u096d516\ud835\udfcf60\uff1296\u096a6\u06662\uff153428112\u06617\ud835\udfd4495\u06668\ud835\udfd2\uff1842626\ud835\udfd327441\u001f", "python": "null", "rust": "i170141183460469231731687303715884105727"}
{"fn": "signed_cookie_payload", "input": ".eJyrVqpQslIwNDI2MTUzt7A0wMaqBQCcqgg2", "python": "{\"x\":i123456789012345678901234567890}", "rust": "{\"x\":f45f8ee90ff6c373e}"}
{"fn": "signed_cookie_payload", "input": ".eJyrVqpQslJQiilNsTAwUKoFACFUBCA=", "python": "{\"x\":s\"\\ud800\"}", "rust": "null"}
{"fn": "signed_cookie_payload", "input": "ODEzMjQ0NjQ5NDcxNzU5NDgyNTM3NzMwNTkwMzI2=", "python": "i813244649471759482537730590326", "rust": "f462487786a23f30d"}"""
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
