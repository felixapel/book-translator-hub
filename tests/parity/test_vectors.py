"""Checked-in language-neutral vectors must remain equal to v2 reference."""
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from tools.parity import inventory, source, vectors


class GoldenVectors(unittest.TestCase):
    def test_reference_source_identity(self):
        with source.reference_source() as root:
            source.verify_reference(root)

    def test_modified_reference_source_is_rejected(self):
        with source.reference_source() as original, tempfile.TemporaryDirectory(prefix='reference-source-test-') as directory:
            root = Path(directory)
            manifest = json.loads(source.MANIFEST.read_text())
            for relative in manifest['sha256']:
                destination = root / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(original / relative, destination)
            source.verify_reference(root)
            version = root / 'VERSION'
            version.write_text('9.9.9\n')
            with self.assertRaisesRegex(RuntimeError, 'frozen reference source differs: VERSION'):
                source.verify_reference(root)

    def test_unit_case_inventory_is_complete(self):
        self.assertEqual(inventory.validate(), 978)

    def test_frozen_vectors(self):
        path = Path(__file__).with_name('fixtures') / 'reference-vectors.json'
        self.assertEqual(vectors.observe(), json.loads(path.read_text()))


if __name__ == '__main__':
    unittest.main()
