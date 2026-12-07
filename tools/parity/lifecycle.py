"""Synthetic persisted-record and mount serialization vectors (no Docker calls)."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace

from tools.parity.source import ROOT, activate_reference, run_extractor

FIXTURE = ROOT / 'tests/parity/fixtures/reference-vectors.json'


def observe():
    return run_extractor('tools.parity.lifecycle', prefix='bth-lifecycle-records-')


def extract():
    activate_reference()
    from btctl_container import MountPlan, MountSpec
    from btctl_core import DeploymentState, StateStore, InstallAttemptStore
    from btctl_hub import HubState, HubStateStore, HubTopologyMigration
    from btctl_lifecycle import MigrationJournalStore
    from btctl_reconfigure import ProviderReconfigurer

    vectors = json.loads(FIXTURE.read_text())
    baseline = vectors['operator_parser_shapes']
    split_resources = vectors['operator_plan']['cases'][0]['result']['redacted_plan']['resources']
    hub_resources = vectors['operator_plan']['hub_case']['redacted_plan']['resources']
    split_resources = {**split_resources, 'data': {**split_resources['data'], 'path': '/fixture/café-🌱'}}
    hub_resources = {**hub_resources, 'data': {**hub_resources['data'], 'path': '/fixture/hub-café-🌱'}}
    split_id = '12345678-1234-4234-8234-123456789abc'
    hub_id = '22345678-1234-4234-8234-123456789abc'
    migration_id = '32345678-1234-4234-8234-123456789abc'
    records = []
    def snapshot(family, payload, path, readback):
        if payload != readback:
            raise AssertionError(f'{family}: record readback differs')
        records.append({
            'family': family, 'input': payload, 'readback': readback,
            'utf8': path.read_bytes().decode('utf-8'), 'sha256_bytes': hashlib.sha256(path.read_bytes()).hexdigest(), 'mode': f'{stat.S_IMODE(path.stat().st_mode):04o}',
            'parent_mode': f'{stat.S_IMODE(path.parent.stat().st_mode):04o}',
        })
        if records[-1]['mode'] != '0600' or records[-1]['parent_mode'] != '0700':
            raise AssertionError(f'{family}: unexpected private file modes')

    with tempfile.TemporaryDirectory(prefix='bth-records-') as directory:
        root = Path(directory)
        for state in baseline['split']:
            for status in ('installed', 'adopted', 'uninstalling', 'uninstalled', 'rolled_back'):
                payload = {**state['input'], 'status': status, 'resources': split_resources, 'install_id': split_id}
                store = StateStore(root / 'split')
                store.save(DeploymentState.from_dict(payload))
                snapshot('split-state', payload, store.path, store.load().to_dict())
        for status in ('installed', 'adopted', 'uninstalling', 'uninstalled', 'rolled_back'):
            payload = {**baseline['hub']['input'], 'status': status, 'resources': hub_resources, 'install_id': hub_id}
            store = HubStateStore(root / 'hub')
            store.save(HubState.from_dict(payload))
            snapshot('hub-state', payload, store.path, store.load().to_dict())
        for status in ('prepared', 'starting', 'cleaned', 'cleanup-failed'):
            payload = {**baseline['attempt']['input'], 'status': status, 'resources': split_resources,
                       'cleanup_errors': ['synthetic cleanup failure'] if status == 'cleanup-failed' else []}
            store = InstallAttemptStore(root / 'attempt')
            store.save(payload)
            snapshot('install-attempt', payload, store.path, store.load())

        prepared = baseline['journal_prepared_shapes']
        legacy = prepared['legacy_prepared']
        copied = {**legacy, 'snapshot_manifest': 'a' * 64, 'snapshot_files': 2,
                  'target_manifest': 'a' * 64, 'target_files': 2}
        installed = {**copied, 'install_id': split_id}
        rollback = {**installed, 'target_reupgrade_status': 'verified'}
        unavailable = {**installed, 'target_reupgrade_status': 'unavailable',
                       'target_reupgrade_reason': 'missing-or-unsafe'}
        reupgrade = {**legacy, 'previous_snapshot_path': '/fixture/previous',
                     'previous_install_id': split_id, 'prior_rollback': rollback}
        for status, shape in (
            ('prepared', legacy), ('snapshot-complete', copied), ('upgraded', installed),
            ('upgrade-failed', legacy), ('upgrade-failed', copied), ('reupgrade-failed', reupgrade),
            ('upgrade-journal-failed', installed),
            ('rollback-failed', installed), ('rolled_back', rollback), ('rolled_back', unavailable),
        ):
            payload = {**shape, 'status': status}
            store = MigrationJournalStore(root / 'legacy')
            store.save(payload)
            snapshot('legacy-journal', payload, store.path, store.load())

        topology = HubTopologyMigration(None)
        config = SimpleNamespace(state_dir=str(root / 'topology'))
        Path(config.state_dir).mkdir(mode=0o700)
        source = {
            'reader': 'cwa', 'install_id': split_id,
            'state_dir': '/fixture/split/state', 'data_dir': '/fixture/split/data',
            'api_name': 'fixture-api', 'api_id': 'fixture-api-id',
            'proxy_name': 'fixture-proxy', 'proxy_id': 'fixture-proxy-id',
        }
        initial = {**prepared['topology_prepared'], 'migration_id': migration_id, 'sources': {'cwa': source},
                   'initial_statuses': {'cwa': {'api': 'running', 'proxy': 'running'}}}
        copied = {**initial, 'copied': {'cwa': {'manifest': 'a' * 64, 'files': 2}}}
        committed = {**copied, 'hub_install_id': hub_id}
        for status, shape in (
            ('prepared', initial), ('copying', copied),
            ('failed', {**copied, 'error': 'InstallError', 'hub_cleanup': 'failed'}),
            ('committed', committed), ('rolled_back', committed),
        ):
            payload = {**shape, 'status': status}
            topology._save_journal(config, payload)
            snapshot('topology-journal', payload, topology._journal_path(config),
                     topology._load_journal(config))

        config = SimpleNamespace(state_dir=str(root / 'reconfigure'))
        Path(config.state_dir).mkdir(mode=0o700)
        path = Path(config.state_dir) / 'reconfigure.json'
        prepared_reconfigure = prepared['reconfigure_prepared']
        replacing = {**prepared_reconfigure, 'new_api_id': 'fixture-new-api'}
        for status, shape in (
            ('prepared', prepared_reconfigure), ('replacing', prepared_reconfigure), ('verified', replacing),
            ('rolling-back', replacing), ('rolling-back', prepared_reconfigure),
            ('rollback-failed', replacing), ('rollback-failed', prepared_reconfigure),
            ('rollback-verified', {**replacing, 'restored_api_id': 'fixture-restored-api'}),
        ):
            payload = {**shape, 'status': status}
            ProviderReconfigurer._save_journal(path, payload)
            snapshot('reconfigure-journal', payload, path, ProviderReconfigurer._load_journal(config, path))

    # These fixed identities are synthetic serialization inputs, not a host
    # filesystem assertion or authority to execute the rendered plan.
    mounts = (
        MountSpec(Path('/fixture/checkout with spaces'), 'ro', '1:2:41c0:1000:700:2'),
        MountSpec(Path('/fixture/state'), 'ro', '1:3:41c0:1000:700:2'),
    )
    plan = MountPlan('doctor', True, 'a' * 64, mounts, Path('/fixture/lock'), '1:4:41c0:1000:700:2')
    return {'scope': 'synthetic record serialization and loader acceptance only; actual emitted shapes are separate', 'records': records,
            'mount_protocol': {'synthetic': True, 'rendered': plan.render()}}


if __name__ == '__main__':
    if sys.version_info[:2] != (3, 11):
        raise RuntimeError('reference requires Python 3.11')
    print(json.dumps(extract() if sys.argv[1:] == ['--extract'] else observe(),
                     ensure_ascii=False, indent=2, sort_keys=True))
