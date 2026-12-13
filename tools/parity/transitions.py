"""Observe record shapes emitted by frozen fake-Docker lifecycle tests.

Only field shapes and selected non-secret enums are retained. The existing
unit tests exercise transactions with fake Docker; this is not host recovery.
"""
from __future__ import annotations

import json
import sys
import unittest
from unittest.mock import patch

from tools.parity.source import activate_reference, run_extractor


def observe():
    # Runs three frozen fake-Docker test modules: about 12 s locally, 20 s on
    # an idle CI runner and over 30 s on a loaded one (PR #113, runs 9055 and
    # 9059), so its hang guard is wider than the default.
    return run_extractor('tools.parity.transitions', prefix='bth-transition-shapes-', timeout=120)


def extract():
    activate_reference()
    from btctl_core import StateStore, InstallAttemptStore
    from btctl_hub import HubStateStore, HubTopologyMigration
    from btctl_lifecycle import MigrationJournalStore
    from btctl_reconfigure import ProviderReconfigurer

    current_case = None
    records = {}

    def shape(value):
        if isinstance(value, dict):
            return {key: shape(item) for key, item in sorted(value.items())}
        if isinstance(value, list):
            return {'type': 'list', 'element_shapes': sorted(
                {json.dumps(shape(item), sort_keys=True) for item in value}
            )}
        return 'null' if value is None else type(value).__name__

    def capture(family, payload):
        observation = {
            'family': family, 'status': payload.get('status'),
            'schema_version': payload.get('schema_version'),
            'fields': shape(payload),
        }
        # Enum states and nullability have recovery meaning; no IDs, paths,
        # manifests, credentials or arbitrary values leave the test process.
        for key in ('target_reupgrade_status', 'target_reupgrade_reason', 'hub_cleanup'):
            if key in payload:
                observation[key] = payload[key]
        identity = json.dumps(observation, sort_keys=True)
        if identity not in records:
            records[identity] = {**observation, 'reference_cases': set()}
        records[identity]['reference_cases'].add(current_case)

    def save_wrapper(cls, method, family, convert):
        original = getattr(cls, method)

        def wrapped(self, *args, **kwargs):
            # Capture only successfully saved records, not failed writes.
            result = original(self, *args, **kwargs)
            capture(family, convert(args, kwargs))
            return result
        return wrapped

    original_reconfigure = ProviderReconfigurer._save_journal
    def save_reconfigure(path, payload):
        result = original_reconfigure(path, payload)
        capture('reconfigure-journal', payload)
        return result

    class Result(unittest.TestResult):
        def startTest(self, test):
            nonlocal current_case
            current_case = test.id()
            super().startTest(test)

    with (
        patch.object(StateStore, 'save', save_wrapper(StateStore, 'save', 'split-state',
                                                     lambda args, kw: args[0].to_dict())),
        patch.object(HubStateStore, 'save', save_wrapper(HubStateStore, 'save', 'hub-state',
                                                        lambda args, kw: args[0].to_dict())),
        patch.object(InstallAttemptStore, 'save', save_wrapper(InstallAttemptStore, 'save', 'attempt',
                                                              lambda args, kw: {**args[0], 'schema_version': 1})),
        patch.object(MigrationJournalStore, 'save', save_wrapper(MigrationJournalStore, 'save', 'legacy-journal',
                                                                lambda args, kw: {**args[0], 'schema_version': 1})),
        patch.object(HubTopologyMigration, '_save_journal',
                     save_wrapper(HubTopologyMigration, '_save_journal', 'topology-journal',
                                  lambda args, kw: {**args[1], 'schema_version': 1})),
        patch.object(ProviderReconfigurer, '_save_journal', staticmethod(save_reconfigure)),
    ):
        suite = unittest.defaultTestLoader.loadTestsFromNames([
            'tests.python.test_btctl_lifecycle', 'tests.python.test_btctl_reconfigure',
            'tests.python.test_btctl_hub',
        ])
        result = Result()
        suite.run(result)
        if not result.wasSuccessful():
            raise RuntimeError('frozen lifecycle fixture tests failed: ' +
                               ', '.join(str(test) for test, _ in result.failures + result.errors))
    return {
        'scope': 'observed shapes from successful record saves in frozen fake-Docker tests',
        'cases': [{**record, 'reference_cases': sorted(record['reference_cases'])}
                  for _identity, record in sorted(records.items())],
    }


if __name__ == '__main__':
    print(json.dumps(extract() if sys.argv[1:] == ['--extract'] else observe(),
                     ensure_ascii=False, indent=2, sort_keys=True))
