"""Pure managed parser and browser configuration vectors; no deploy or DNS."""
from __future__ import annotations

import json
import sys
from tools.parity.source import ROOT, activate_reference, run_extractor


def observe():
    return run_extractor('tools.parity.profiles')


def extract():
    activate_reference()
    from btctl_core import ConfigError, DeploymentPlan, InstallConfig, ReleaseIdentity, redact_mapping
    from btctl_hub import HubInstallConfig, HubPlan
    from hub_runtime import HubConfigError, process_specs
    from proxy.render_config import _validated_browser_config

    source = json.loads((ROOT / 'tests/parity/fixtures/reference-vectors.json').read_text())['operator_plan']
    identity = ReleaseIdentity.from_checkout(version=source['synthetic_version'],
                                             sha=source['synthetic_revision'], clean=True)
    split = source['cases'][0]['input']
    hub = source['hub_case']['input']
    observed = []

    def split_case(case_id, values, accepted=True):
        try:
            config = InstallConfig.from_mapping(values, identity)
            result = {'accepted': True, 'plan': DeploymentPlan.from_config(config).to_dict(),
                      'browser': _validated_browser_config(config.proxy_environment())}
        except (ConfigError, ValueError) as exc:
            result = {'accepted': False, 'diagnostic': str(exc)}
        if result['accepted'] != accepted:
            raise AssertionError(f'{case_id}: unexpected result {result}')
        observed.append({'id': case_id, 'family': 'split', 'environment': values, 'result': result})

    def hub_case(case_id, values, accepted=True):
        try:
            config = HubInstallConfig.from_mapping(values, identity)
            result = {
                'accepted': True,
                'plan': HubPlan.from_config(config).to_dict(),
                'readers': [{
                    'name': reader.name,
                    'api': redact_mapping(reader.environment),
                    'browser': _validated_browser_config(reader.proxy_environment),
                } for reader in config.runtime.readers],
                'processes': [{'name': process.name, 'argv': list(process.argv)}
                              for process in process_specs(config.runtime)],
            }
        except (ConfigError, HubConfigError, ValueError) as exc:
            result = {'accepted': False, 'diagnostic': str(exc)}
        if result['accepted'] != accepted:
            raise AssertionError(f'{case_id}: unexpected result {result}')
        observed.append({'id': case_id, 'family': 'hub', 'environment': values, 'result': result})

    split_case('cwa-legacy', split)
    aliases = {'CWA_UPSTREAM': 'BT_READER_UPSTREAM', 'BT_CWA_CONTAINER': 'BT_READER_CONTAINER',
               'BT_CWA_NETWORK': 'BT_READER_NETWORK', 'BT_CWA_VERSION': 'BT_READER_VERSION'}
    canonical = {aliases.get(name, name): value for name, value in split.items()}
    split_case('cwa-canonical', canonical)
    split_case('cwa-matching-aliases', {**split, **canonical})
    split_case('cwa-conflicting-aliases', {**split, 'BT_READER_VERSION': '4.0.8'}, False)
    split_case('cwa-unraid', {**split, 'BT_INSTALL_PROFILE': 'unraid',
                             'BT_STATE_DIR': '/mnt/user/fixture/state',
                             'BT_DATA_DIR': '/mnt/user/fixture/data',
                             'BT_BACKUP_DIR': '/mnt/user/fixture/backups'})
    for version in ('0.9.0.2', '0.9.1.4'):
        kavita = {**canonical, 'BT_AUTH_PROFILE': 'reader-session', 'BT_READER_TYPE': 'kavita',
                  'BT_READER_UPSTREAM': 'http://kavita:5000', 'BT_READER_CONTAINER': 'kavita',
                  'BT_READER_NETWORK': 'kavita_fixture', 'BT_READER_VERSION': version}
        split_case(f'kavita-{version}', kavita)
        split_case(f'kavita-{version}-unraid', {**kavita, 'BT_INSTALL_PROFILE': 'unraid',
                                               'BT_STATE_DIR': '/mnt/user/fixture/state',
                                               'BT_DATA_DIR': '/mnt/user/fixture/data',
                                               'BT_BACKUP_DIR': '/mnt/user/fixture/backups'})
    split_case('batch-over-limit', {**split, 'BT_BATCH_SIZE': '8', 'BT_MAX_BATCH_PARAGRAPHS': '5'}, False)
    split_case('managed-number-whitespace', {**split, 'BT_BATCH_SIZE': ' 7 '}, False)
    split_case('managed-number-unicode', {**split, 'BT_BATCH_SIZE': '７'})
    split_case('cwa-forwarded', {
        **split, 'BT_INGRESS_MODE': 'docker-edge', 'BT_EDGE_NETWORK': 'fixture_edge',
        'BT_PROXY_PORT': '', 'BT_AUTH_PROFILE': 'authentik-forwarded',
        'BT_IDENTITY_PROXY_IP': '192.0.2.7/32', 'BT_AUTHENTIK_VERSION': '2026.5.4',
        'BT_AUTHENTIK_OUTPOST_URL': 'http://synthetic-outpost:9000', 'BT_REVERSE_PROXY': 'nginx',
    })

    hub_case('dual-default', hub)
    hub_case('cwa-only', {**hub, 'BT_ENABLE_KAVITA': 'false'})
    hub_case('kavita-only', {**hub, 'BT_ENABLE_CWA': 'false'})
    hub_case('dual-unraid', {**hub, 'BT_INSTALL_PROFILE': 'unraid',
                             'BT_STATE_DIR': '/mnt/user/fixture/state',
                             'BT_DATA_DIR': '/mnt/user/fixture/data',
                             'BT_BACKUP_DIR': '/mnt/user/fixture/backups'})
    hub_case('dual-odd-total', {**hub, 'BT_MAX_CONCURRENT': '3', 'BT_MAX_UPSTREAM_INFLIGHT': '3'})
    for suffix in ('MAX_CONCURRENT', 'MAX_UPSTREAM_INFLIGHT'):
        hub_case(f'{suffix}-explicit', {**hub, 'BT_' + suffix: '4',
                                      'BT_CWA_' + suffix: '1', 'BT_KAVITA_' + suffix: '3'})
        hub_case(f'{suffix}-partial', {**hub, 'BT_CWA_' + suffix: '1'}, False)
        hub_case(f'{suffix}-over-total', {**hub, 'BT_CWA_' + suffix: '2', 'BT_KAVITA_' + suffix: '2'}, False)
        hub_case(f'{suffix}-under-total', {**hub, 'BT_' + suffix: '1'}, False)
    hub_case('per-reader-model', {**hub, 'BT_KAVITA_LLM_MODEL': 'synthetic-kavita-model'})
    hub_case('per-reader-local-url', {**hub, 'BT_CWA_LOCAL_URL': 'http://alternate:1234/v1/chat/completions'})
    hub_case('duplicate-port', {**hub, 'BT_KAVITA_PUBLISHED_PORT': hub['BT_CWA_PUBLISHED_PORT']}, False)
    hub_case('batch-over-limit', {**hub, 'BT_BATCH_SIZE': '8', 'BT_MAX_BATCH_PARAGRAPHS': '5'}, False)
    hub_case('long-deadline', {**hub, 'BT_REQUEST_DEADLINE_SECONDS': '150.25'})
    for reader in ('CWA', 'KAVITA'):
        alias = dict(hub)
        alias[reader + '_URL'] = alias.pop('BT_' + reader + '_READER_UPSTREAM')
        hub_case(f'{reader.lower()}-upstream-alias', alias)
    return {'scope': 'pure parser plans, browser config and process descriptions only', 'cases': observed}


if __name__ == '__main__':
    print(json.dumps(extract() if sys.argv[1:] == ['--extract'] else observe(), ensure_ascii=False, indent=2, sort_keys=True))
