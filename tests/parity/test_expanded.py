"""M0 supplemental corpus is reproducible from frozen source."""
import json
from pathlib import Path
import unittest

from tools.parity import validation

FIXTURES = Path(__file__).with_name('fixtures')


class ExpandedReferenceCorpus(unittest.TestCase):
    def test_wire_validation_corpus(self):
        self.assertEqual(validation.observe(),
                         json.loads((FIXTURES / 'reference-validation.json').read_text()))

    def test_runtime_configuration_corpus(self):
        from tools.parity import configuration
        self.assertEqual(configuration.observe(),
                         json.loads((FIXTURES / 'reference-configuration.json').read_text()))

    def test_configuration_extractor_refuses_ambient_environment(self):
        from tools.parity import configuration
        with self.assertRaisesRegex(RuntimeError, 'requires the isolated fixture environment'):
            configuration.extract()

    def test_lifecycle_record_corpus(self):
        from tools.parity import lifecycle
        self.assertEqual(lifecycle.observe(),
                         json.loads((FIXTURES / 'reference-lifecycle.json').read_text()))

    def test_slow_fixture_respects_reference_provider_concurrency(self):
        from tools.parity import cohorts
        result = cohorts.concurrent_once(requests=8, delay_seconds=0.02)
        self.assertEqual(result['provider_calls'], 8)
        self.assertGreaterEqual(result['provider_peak_inflight'], 1)
        self.assertLessEqual(result['provider_peak_inflight'], 2)
        self.assertEqual(result['cold']['successful'], 8)
        self.assertEqual(result['warm']['successful'], 8)

    def test_managed_profile_configuration_corpus(self):
        from tools.parity import profiles
        self.assertEqual(profiles.observe(),
                         json.loads((FIXTURES / 'reference-profiles.json').read_text()))

    def test_incomplete_provider_stream_corpus(self):
        from tools.parity import stream_failure
        self.assertEqual(stream_failure.observe(),
                         json.loads((FIXTURES / 'reference-stream-failure.json').read_text()))

    def test_private_identity_configuration_and_key_lifecycle(self):
        from tools.parity import identities
        self.assertEqual(identities.observe(),
                         json.loads((FIXTURES / 'reference-identities.json').read_text()))

    def test_admission_wire_corpus(self):
        from tools.parity import admission
        self.assertEqual(admission.observe(),
                         json.loads((FIXTURES / 'reference-admission.json').read_text()))

    def test_reference_transition_shapes(self):
        from tools.parity import transitions
        self.assertEqual(transitions.observe(),
                         json.loads((FIXTURES / 'reference-transition-shapes.json').read_text()))

    def test_offline_provider_policy_corpus(self):
        from tools.parity import provider_policy
        self.assertEqual(provider_policy.observe(),
                         json.loads((FIXTURES / 'reference-provider-policy.json').read_text()))

    def test_local_provider_failure_corpus(self):
        from tools.parity import provider_failures
        self.assertEqual(provider_failures.observe(),
                         json.loads((FIXTURES / 'reference-provider-failures.json').read_text()))

    def test_config_reference_inventory(self):
        from tools.parity import config_registry
        actual = config_registry.observe()
        self.assertEqual(actual, json.loads((FIXTURES / 'reference-config-registry.json').read_text()))
        variables = {item['name']: item for item in actual['variables']}
        for name in ('BT_API_TOKEN', 'BT_AUTH_MODE', 'BT_MAX_BATCH_PARAGRAPHS', 'BT_TRUSTED_PROXIES'):
            self.assertEqual(variables[name]['first_required'], 'M1')
        for name in ('DB_PATH', 'BT_SESSION_KEY_PATH', 'BT_CACHE_OPERATOR_GROUP_ACCESS'):
            self.assertEqual(variables[name]['first_required'], 'M2')
            self.assertIn('reference-data-modes.json#cases', variables[name]['explicit_case_references'])
        for item in variables.values():
            self.assertEqual(set(item['coverage']), {'default', 'accepted', 'rejected', 'alias', 'normalization', 'constraint'})

    def test_private_data_artifact_modes(self):
        from tools.parity import data_modes
        self.assertEqual(data_modes.observe(),
                         json.loads((FIXTURES / 'reference-data-modes.json').read_text()))
