"""The generated IDNA tables in transport.rs match the reference interpreter.

The reference-parity job runs this on the pinned CPython 3.11.15 with the
frozen requirements (idna 3.18), so a hand edit or a stale regeneration of the
tables fails CI.
"""
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


class GeneratedIdnaTables(unittest.TestCase):
    def test_tables_match_a_fresh_regeneration(self):
        try:
            import idna
        except ImportError:  # pragma: no cover - the frozen lock installs idna
            self.skipTest('idna is not installed')
        if sys.version_info[:3] != (3, 11, 15) or idna.__version__ != '3.18':
            self.skipTest('needs the reference interpreter (CPython 3.11.15, idna 3.18)')
        result = subprocess.run(
            [sys.executable, str(ROOT / 'tools' / 'parity' / 'gen_idna_tables.py'), '--check'],
            cwd=ROOT, capture_output=True, text=True, timeout=600, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == '__main__':
    unittest.main()
