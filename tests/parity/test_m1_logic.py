"""Source-only first-use logic evidence from the immutable reference."""
import json
from pathlib import Path
import unittest

from tools.parity import m1_logic


class M1LogicContract(unittest.TestCase):
    def test_offline_control_logic(self):
        expected = json.loads((Path(__file__).with_name('fixtures') / 'reference-m1-logic.json').read_text())
        self.assertEqual(m1_logic.observe(), expected)

    def test_extractor_rejects_ambient_configuration(self):
        with self.assertRaisesRegex(RuntimeError, 'requires the isolated fixture environment'):
            m1_logic.extract()
