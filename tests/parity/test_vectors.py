"""Checked-in language-neutral vectors must remain equal to v2 reference."""
import json
from pathlib import Path
import shutil
import tarfile
import tempfile
import unittest
from unittest.mock import patch
from tools.parity import inventory, source, vectors


class GoldenVectors(unittest.TestCase):
    def test_candidate_job_prepares_runner_tools_before_checkout(self):
        for forge in ('.gitea', '.github'):
            workflow = (source.ROOT / forge / 'workflows/ci.yml').read_text()
            job = workflow.split('\n  rust-candidate:\n', 1)[1].split('\n  frontend:', 1)[0]
            preparation = job.split('uses: actions/checkout@', 1)[0]
            for tool in ('node', 'python3', 'setpriv'):
                self.assertIn(f'command -v {tool}', preparation, forge)

    def test_git_environment_trusts_only_the_given_checkout(self):
        env = source.git_environment(Path('/checkout'))
        self.assertEqual(
            (env['GIT_CONFIG_COUNT'], env['GIT_CONFIG_KEY_0'], env['GIT_CONFIG_VALUE_0']),
            ('1', 'safe.directory', '/checkout'),
        )
        self.assertEqual(env['GIT_NO_REPLACE_OBJECTS'], '1')
        self.assertFalse({'HOME', 'GIT_DIR', 'GIT_CONFIG_GLOBAL'} & env.keys())

    def test_reference_source_identity(self):
        with source.reference_source() as root:
            source.verify_reference(root)

    def test_reference_archive_on_python_without_tar_filter(self):
        def legacy_extractall(_archive, *args, **kwargs):
            if 'filter' in kwargs:
                raise TypeError("TarFile.extractall() got an unexpected keyword argument 'filter'")
            raise AssertionError('unfiltered bulk extraction is not allowed')

        with patch.object(tarfile.TarFile, 'extractall', legacy_extractall):
            with source.reference_source() as root:
                source.verify_reference(root)
                self.assertTrue((root / 'btctl').stat().st_mode & 0o100)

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
        self.assertEqual(inventory.validate(run_scripts=True), 978)

    def test_script_failure_is_not_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / 'script.log'
            log.write_text('FAIL - synthetic assertion\n')
            with self.assertRaisesRegex(ValueError, 'failed script check'):
                list(inventory.script_cases(log, 'synthetic'))

    def test_shared_shell_cases_have_first_use_gate(self):
        import csv
        with inventory.LEDGER.open(newline='') as file:
            cases = {row['case']: row for row in csv.DictReader(file)}
        for case in inventory.M1_CASES:
            self.assertEqual(cases[case]['first_required'], 'M1', case)
            shell, separator, residual = cases[case]['evidence_or_replacement'].partition('. Remaining: ')
            self.assertTrue(shell.startswith('M1 shell: ') and separator and residual, case)

    def test_frozen_m1_first_use_original_unit_assertions(self):
        expected = sum(not case.startswith(('tests/python/test_translation.py::', 'tests/python/test_hardening.py::'))
                       for case in inventory.M1_CASES)
        self.assertGreater(expected, 0)
        self.assertEqual(inventory.verify_m1_reference_units(), expected)

    def test_frozen_vectors(self):
        path = Path(__file__).with_name('fixtures') / 'reference-vectors.json'
        self.assertEqual(vectors.observe(), json.loads(path.read_text()))


if __name__ == '__main__':
    unittest.main()
