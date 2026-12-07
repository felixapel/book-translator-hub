"""Extract deterministic, synthetic compatibility vectors from Python 3.11.

Run the extractor in a fresh process with no inherited deployment config.
All sample material is fabricated; no production databases/keys are read.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from tools.parity.source import verify_reference

ROOT = Path(__file__).resolve().parents[2]


def observe():
    with tempfile.TemporaryDirectory(prefix='bth-vectors-') as directory:
        env = {
            'PATH': os.defpath, 'HOME': directory, 'LANG': 'C.UTF-8',
            'PYTHONPATH': str(ROOT), 'PYTHONDONTWRITEBYTECODE': '1',
            'LLM_PROVIDER': 'local', 'LLM_MODEL': 'synthetic-fixture',
            'BT_LOCAL_URL': 'http://127.0.0.1:1/v1/chat/completions',
            'DB_PATH': str(Path(directory) / 'translations.db'),
            'BT_CACHE_DIR': directory,
        }
        output = subprocess.check_output(
            [sys.executable, '-m', 'tools.parity.vectors', '--extract'],
            cwd=directory, env=env, timeout=20,
        )
        return json.loads(output)


def extract():
    verify_reference()
    from dataclasses import asdict
    from datetime import datetime, timezone
    import hashlib
    import io
    import sqlite3
    import zipfile
    import xml.etree.ElementTree as ET
    import unicodedata
    from unittest.mock import patch

    from auth import CwaSessionBinding, RequestAuthenticator, _opaque_subject
    from btctl_core import (ConfigError, DeploymentPlan, DeploymentState, InstallAttemptStore,
                            InstallConfig, ReleaseIdentity)
    from btctl_hub import HubInstallConfig, HubPlan, HubState, HubTopologyMigration
    from btctl_lifecycle import MigrationJournalStore
    from btctl_reconfigure import ProviderReconfigurer, _parse_raw_environment
    from types import SimpleNamespace
    from cache import CacheScope, CacheStore
    from envconfig import env_float, env_int
    from epub_export import build_epub, epub_filename
    from reader_session import ReaderSessionBroker, _authority_identity
    import translator
    from work_budget import WorkBudget
    from translator import (batch_cache_contract, format_glossary_block,
                            glossary_fingerprint, matching_glossary,
                            single_cache_contract, _contract_hash)

    if sys.version_info[:2] != (3, 11) or unicodedata.unidata_version != '14.0.0':
        raise RuntimeError('reference vectors require Python 3.11 with Unicode 14.0.0')

    samples = ['  Straße  ', '\u00a0Café\u2003', 'Cafe\u0301',
               'Σσς', 'İıI', 'ﬃ', '🌱𝄞', '\u001c\u0085X\u2028', '𐐀']
    text = [
        {'input': sample, 'stripped': sample.strip(), 'casefold': sample.casefold(),
         'code_points': len(sample), 'utf8_hex': sample.encode().hex(),
         'nfc': unicodedata.normalize('NFC', sample)}
        for sample in samples
    ]
    json_input = {'🌱': 'Café', 'z': ['𐐀', '\n', '"'], 'a': 'Cafe\u0301'}
    profiles = {
        'compact_utf8': json.dumps(json_input, ensure_ascii=False, separators=(',', ':')),
        'sorted_compact_utf8': json.dumps(json_input, ensure_ascii=False, separators=(',', ':'), sort_keys=True),
        'sorted_compact_ascii': json.dumps(json_input, separators=(',', ':'), sort_keys=True),
        'default_utf8': json.dumps(json_input, ensure_ascii=False),
    }
    json_profiles = {name: {'utf8_hex': encoded.encode().hex(),
                            'sha256': hashlib.sha256(encoded.encode()).hexdigest()}
                     for name, encoded in profiles.items()}
    glossary = [('Straße', 'calle'), ('STRASSE', 'duplicado'), ('Café', 'café'),
                ('Σ', 'sigma'), ('🌱', 'planta')]
    matched = matching_glossary(glossary, 'STRASSE café ς 🌱')
    scope = CacheScope(tenant='synthetic-subject', book_id='fixture-book',
                       chapter_id='fixture-chapter', context_hash='fixture-context',
                       provider='local', model='synthetic-model', prompt_hash='fixture-prompt',
                       protocol_version='cwa-translate-single/v1')
    timestamps = []
    keys = []
    with tempfile.TemporaryDirectory(prefix='bth-vector-store-') as directory:
        for microseconds in (0, 1, 123456):
            now = datetime(2026, 1, 2, 3, 4, 5, microseconds, tzinfo=timezone.utc)
            path = Path(directory) / f'{microseconds}.db'
            store = CacheStore(path, ttl_days=30, max_entries=100, now=lambda: now)
            try:
                for sample in samples:
                    key = store.compute_key(sample, ' English ', 'Spanish', scope)
                    if microseconds == 0:
                        keys.append({'input': sample, 'key': key})
                store.put('Fixture sentence', 'English', 'Spanish', 'Texto', scope)
                created, accessed = store.connection().execute(
                    'SELECT created_at, last_accessed_at FROM translations_v2'
                ).fetchone()
                timestamps.append({'input_microseconds': microseconds, 'created_at': created,
                                   'last_accessed_at': accessed, 'cutoff': store._cutoff()})
            finally:
                store.close()

    env_cases = []
    for kind, raw, default, minimum in [
        ('int', None, 3, 1), ('int', ' 7 ', 3, 1), ('int', '０７', 3, 1),
        ('int', '1_000', 3, 1), ('int', '-1', 3, 0), ('int', '1.5', 3, 1),
        ('int', 'abc', 1, 1), ('int', '0', 1, 1), ('int', None, 0, 0),
        ('float', None, 2.5, None), ('float', ' 1.25 ', 2.5, None),
        ('float', 'nan', 2.5, None), ('float', 'inf', 2.5, None),
        ('float', '0', 1, None), ('float', '', 1, None),
    ]:
        with patch.dict(os.environ, {} if raw is None else {'FIXTURE_VALUE': raw}, clear=True):
            try:
                result = (env_int('FIXTURE_VALUE', default, minimum=minimum)
                          if kind == 'int' else env_float('FIXTURE_VALUE', default))
                expected = {'accepted': True, 'value': result}
            except ValueError as exc:
                expected = {'accepted': False, 'error': str(exc)}
        env_cases.append({'kind': kind, 'input': raw, 'default': default,
                          'minimum': minimum, 'result': expected})

    base = dict(install_id='12345678-1234-4234-8234-123456789abc',
                status='installed', version='2.5.3', revision='a' * 40,
                image='fixture-image', config_fingerprint='b' * 64,
                install_profile='compose-existing', auth_profile='cwa-session',
                resources={})
    states = []
    for schema in (1, 2, 3):
        document = {'schema_version': schema, **base}
        if schema >= 2:
            document.update(reader_type='cwa', reader_contract_version='cwa-epub-v1')
        state = DeploymentState.from_dict(document)
        states.append({'input': document, 'normalized': asdict(state), 'serialized': state.to_dict()})
    identity = ReleaseIdentity.from_checkout(version='2.5.3', sha='a' * 40, clean=True)
    plan_values = {
        'BT_INSTALL_PROFILE': 'compose-existing',
        'BT_INGRESS_MODE': 'published',
        'BT_AUTH_PROFILE': 'cwa-session',
        'BT_PUBLIC_ORIGIN': 'https://reader.example.test',
        'CWA_UPSTREAM': 'http://synthetic-reader:8083',
        'BT_CWA_CONTAINER': 'synthetic-reader',
        'BT_CWA_NETWORK': 'fixture_network',
        'BT_CWA_VERSION': '4.0.6',
        'BT_STATE_DIR': '/srv/synthetic-fixture/state',
        'BT_DATA_DIR': '/srv/synthetic-fixture/data',
        'BT_BACKUP_DIR': '/srv/synthetic-fixture/backups',
        'BT_PROXY_PORT': '8385',
        'LLM_PROVIDER': 'local',
        'LLM_MODEL': 'synthetic-fixture',
        'BT_LOCAL_URL': 'http://fixture-provider:1234/v1/chat/completions',
    }
    plans = []
    for overrides in ({}, {'BT_PROXY_PORT': '8386'}, {'BT_PROXY_PORT': 'not-a-port'}):
        values = {**plan_values, **overrides}
        try:
            cfg = InstallConfig.from_mapping(values, identity)
            result = {'accepted': True, 'redacted_plan': DeploymentPlan.from_config(cfg).to_dict()}
        except ConfigError as exc:
            result = {'accepted': False, 'error': str(exc)}
        plans.append({'input': values, 'result': result})
    hub_values = {
        'BT_TOPOLOGY': 'hub', 'BT_INSTALL_PROFILE': 'compose-existing',
        'BT_INSTALL_NAME': 'fixture-hub',
        'BT_STATE_DIR': '/srv/synthetic-hub/state',
        'BT_DATA_DIR': '/srv/synthetic-hub/data',
        'BT_BACKUP_DIR': '/srv/synthetic-hub/backup',
        'BT_ENABLE_CWA': 'true', 'BT_ENABLE_KAVITA': 'true',
        'BT_CWA_PUBLIC_ORIGIN': 'https://cwa.example.test',
        'BT_CWA_READER_UPSTREAM': 'http://cwa:8083',
        'BT_CWA_READER_CONTAINER': 'cwa',
        'BT_CWA_READER_NETWORK': 'cwa_fixture',
        'BT_CWA_READER_VERSION': '4.0.6',
        'BT_CWA_AUTH_PROFILE': 'reader-session',
        'BT_CWA_READER_CONNECTOR_ID': '01234567-89ab-4cde-8123-0123456789ab',
        'BT_CWA_PUBLISHED_PORT': '8385',
        'BT_KAVITA_PUBLIC_ORIGIN': 'https://kavita.example.test',
        'BT_KAVITA_READER_UPSTREAM': 'http://kavita:5000',
        'BT_KAVITA_READER_CONTAINER': 'kavita',
        'BT_KAVITA_READER_NETWORK': 'kavita_fixture',
        'BT_KAVITA_READER_VERSION': '0.9.1.4',
        'BT_KAVITA_AUTH_PROFILE': 'reader-session',
        'BT_KAVITA_READER_CONNECTOR_ID': '11234567-89ab-4cde-8123-0123456789ab',
        'BT_KAVITA_PUBLISHED_PORT': '8386',
        'LLM_PROVIDER': 'local', 'LLM_MODEL': 'synthetic-fixture',
        'BT_LOCAL_URL': 'http://fixture-provider:1234/v1/chat/completions',
    }
    hub_plan = HubPlan.from_config(HubInstallConfig.from_mapping(hub_values, identity)).to_dict()
    hub = {key: value for key, value in base.items() if key != 'auth_profile'}
    hub.update(schema_version=3, topology='hub', readers={'cwa': {'fixture': True}})
    attempt = {key: value for key, value in base.items() if key != 'auth_profile'}
    attempt.update(schema_version=1, status='prepared', cleanup_errors=[])
    raw_env = 'FIXTURE_LABEL=literal "quotes" plus = and \\ slash\nFIXTURE_EMPTY=\n'

    journal_shapes = {}
    with tempfile.TemporaryDirectory(prefix='bth-vector-journals-') as directory:
        cfg = SimpleNamespace(state_dir=directory)
        store = MigrationJournalStore(Path(directory))
        prepared = {
            'status': 'prepared', 'legacy_container': 'synthetic-legacy',
            'legacy_container_id': 'fixture-container-id', 'legacy_image_id': 'fixture-image-id',
            'legacy_image_ref': 'fixture-image-ref',
            'legacy_data_dir': '/fixture/legacy', 'legacy_initial_status': 'running',
            'snapshot_path': '/fixture/snapshot', 'snapshot_work_path': '/fixture/snapshot.partial',
            'target_data_dir': '/fixture/data', 'target_work_path': '/fixture/data.partial',
            'attempt': 1,
        }
        store.save(prepared)
        journal_shapes['legacy_prepared'] = store.load()
        topology = HubTopologyMigration(None)
        topology._save_journal(cfg, {
            'status': 'prepared', 'migration_id': base['install_id'],
            'hub_fingerprint': base['config_fingerprint'],
            'sources': {}, 'initial_statuses': {}, 'copied': {},
        })
        journal_shapes['topology_prepared'] = topology._load_journal(cfg)
        reconfigure = {
            'schema_version': 1, 'status': 'prepared', 'install_id': base['install_id'],
            'old_config_fingerprint': 'b' * 64, 'new_config_fingerprint': 'c' * 64,
            'old_snapshot_sha256': 'd' * 64, 'new_snapshot_sha256': 'e' * 64,
            'role': 'api', 'credentials_changed': False, 'custom_endpoint_changed': False,
            'old_api_id': 'fixture-old-api', 'new_api_id': None,
        }
        path = Path(directory) / 'reconfigure.json'
        ProviderReconfigurer._save_journal(path, reconfigure)
        journal_shapes['reconfigure_prepared'] = ProviderReconfigurer._load_journal(cfg, path)

    reader_subjects = []
    # Nonsecret deterministic input material, not a persisted deployment key.
    tenant_label = 'public synthetic tenant vector'
    tenant_key = hashlib.sha256(tenant_label.encode()).digest()
    for reader_type, reader_version, auth_url in (
        ('cwa', '4.0.6', 'http://reader.example.test/ajax/emailstat'),
        ('kavita', '0.9.1.4', 'http://reader.example.test/api/Account'),
        ('kavita', '0.9.1.4', 'http://READER.example.test:080/api/Account'),
    ):
        for user_id in ('7', '8'):
            broker = ReaderSessionBroker(
                reader_type=reader_type, reader_version=reader_version,
                auth_url=auth_url, connector_id='12345678-1234-4234-8234-123456789abc',
                public_origin='https://reader.example.test',
                secret_key=hashlib.sha256(b'public synthetic session vector').digest(),
                tenant_key=tenant_key,
            )
            reader_subjects.append({
                'reader_type': reader_type, 'reader_version': reader_version,
                'authority': auth_url, 'upstream_identity': user_id,
                'tenant_material_label': tenant_label,
                'subject': broker._subject(user_id),
            })

    from tests.python.test_cwa_strong_fixture import create_cwa_strong_app, session_cookie_from
    cwa_client = create_cwa_strong_app().test_client(use_cookies=False)
    peer = '198.51.100.7'
    agent = 'SyntheticParity/1.0'
    cwa_url = 'http://reader.example.test/ajax/emailstat'

    def transport(_url, *, headers, **_kwargs):
        response = cwa_client.get('/ajax/emailstat', headers=headers,
                                  environ_base={'REMOTE_ADDR': '127.0.0.1'})

        class FixtureResponse:
            status_code = response.status_code
            headers = {'Content-Type': response.content_type}

            def iter_content(self, chunk_size=8192):
                yield response.data

            def close(self):
                response.close()

        return FixtureResponse()

    cwa = RequestAuthenticator(mode='cwa_session', cwa_auth_url=cwa_url,
                               http_get=transport, tenant_key=tenant_key)
    cwa_subjects = []
    for user in ('7', '8'):
        login = cwa_client.get('/fixture/login', query_string={'user': user},
                               headers={'User-Agent': agent, 'X-Forwarded-For': peer},
                               environ_base={'REMOTE_ADDR': '127.0.0.1'})
        cookie = session_cookie_from(login)
        subject = cwa.authenticate({'Cookie': cookie}, '127.0.0.1',
                                   cwa_binding=CwaSessionBinding(peer, agent)).subject
        # Deliberately record no session/cookie bytes or authority proof.
        cwa_subjects.append({'authority': cwa_url, 'upstream_identity': user,
                             'tenant_material_label': tenant_label, 'subject': subject})
    if not all(item['subject'].startswith('cwa-user:') for item in cwa_subjects):
        raise AssertionError('expected durable synthetic CWA subjects')

    export_input = {
        'title': '  Café & <chapter>  ',
        'paragraphs': ['  Primero & <segundo>. ', '  ', 'Después 🌱.'],
        'target_lang': 'Spanish', 'identifier': '12345678123442348234123456789abc',
    }
    export_bytes = build_epub(**export_input)
    with zipfile.ZipFile(io.BytesIO(export_bytes)) as archive:
        export_members = []
        for info in archive.infolist():
            member = archive.read(info)
            if info.filename != 'mimetype':
                ET.fromstring(member)
            export_members.append({'name': info.filename, 'compression': info.compress_type,
                                   'content_utf8': member.decode('utf-8')})

    adapter_vectors = []
    provider_specs = [
        (name, translator._provider_spec(name))
        for name in translator.PROVIDER_ENDPOINTS
    ] + [('openai-compatible', translator.ProviderSpec(
        provider_id='openai-compatible',
        endpoint='https://provider.example.test/v1/chat/completions',
        protocol='openai', locality='remote', cache_namespace='fixture-custom',
    ))]
    for name, spec in provider_specs:
        # The custom spec is deliberately pre-resolved by the fixture; this
        # tests protocol encoding only, not real endpoint/transport validation.
        provider = translator._Provider(
            name, 'synthetic-model', '' if name == 'local' else 'synthetic-only',
            spec=spec,
        )
        for complete in (True, False):
            if spec.protocol == 'openai':
                response_body = {'choices': [
                    {'message': {'content': '  Texto sintético.  '},
                     'finish_reason': 'stop' if complete else 'length'}
                ]}
                encode = translator._translate_openai
            else:
                response_body = {
                    'content': [{'type': 'text', 'text': '  Texto sintético.  '}],
                    'stop_reason': 'end_turn' if complete else 'max_tokens',
                }
                encode = translator._translate_anthropic
            captured = {}

            class Response:
                status_code = 200
                headers = {'Content-Type': 'application/json'}

                def raise_for_status(self):
                    pass

                def iter_content(self, chunk_size=8192):
                    yield json.dumps(response_body).encode()

                def close(self):
                    pass

            def fake_post(url, **kwargs):
                captured.update({
                    'endpoint': url,
                    'headers': {
                        key: (value.replace('synthetic-only', '<synthetic credential>') if key.lower() in
                              ('authorization', 'x-api-key') else value)
                        for key, value in kwargs['headers'].items()
                    },
                    'payload': kwargs['json'],
                    'timeout': kwargs['timeout'],
                    'stream_response': kwargs['stream'],
                })
                return Response()

            budget = WorkBudget(max_attempts=20, max_input_bytes=100000,
                                max_output_tokens=10000, deadline_seconds=30)
            with patch.object(translator, '_provider_post', fake_post):
                try:
                    output = {'accepted': True, 'translation': encode(
                        provider, 'Synthetic input.', 'Synthetic system prompt.', 5, 128, budget)}
                except ValueError as exc:
                    output = {'accepted': False, 'error_type': type(exc).__name__, 'diagnostic': str(exc)}
            if output['accepted'] != complete:
                raise AssertionError('adapter completion contract mismatch')
            adapter_vectors.append({
                'provider': name, 'protocol': spec.protocol,
                'input': {'text': 'Synthetic input.', 'system': 'Synthetic system prompt.',
                          'model': 'synthetic-model', 'max_tokens': 128},
                'request': captured, 'response_fixture': response_body, 'result': output,
            })

    return {
        'format_version': 1, 'reference': '2.5.3',
        'unicode_version': unicodedata.unidata_version,
        'text': text,
        'whitespace_code_points': [ord(char) for char in map(chr, range(0x110000)) if char.isspace()],
        'json': {'input_ordered_pairs': list(json_input.items()), 'profiles': json_profiles,
                 'translation_contract_hash': _contract_hash(json_input)},
        'glossary': {'input': glossary, 'search': 'STRASSE café ς 🌱',
                     'matched': matched, 'fingerprint': glossary_fingerprint(glossary),
                     'prompt_block': format_glossary_block(glossary)},
        'translation_contracts': {
            'single': asdict(single_cache_contract('English', 'Spanish', glossary)),
            'batch': asdict(batch_cache_contract(['STRASSE', 'Café'], [0, 1], 'English', 'Spanish', glossary)),
        },
        'cache': {'scope': asdict(scope), 'source_lang_input': ' English ',
                  'target_lang_input': 'Spanish', 'keys': keys, 'timestamps': timestamps},
        'authority': [{'input': url, 'canonical': _authority_identity(url)}
                      for url in ('https://READER.example.test/ajax/emailstat',
                                  'https://reader.example.test:0443/ajax/emailstat',
                                  'http://[::1]:8080/api/Account')],
        'opaque_subjects': [{'family': family, 'material': 'fabricated identity label',
                             'subject': _opaque_subject(family, 'fabricated identity label')}
                            for family in ('token', 'forwarded')],
        'epub': {'input': export_input, 'filename': epub_filename(export_input['title']), 'members': export_members},
        'offline_adapter_vectors': adapter_vectors,
        'reader_subjects': reader_subjects,
        'legacy_cwa_subjects': cwa_subjects,
        'numeric_config': env_cases,
        'raw_environment': {'input': raw_env, 'parsed': _parse_raw_environment(raw_env)},
        'operator_plan': {'synthetic_version': identity.version, 'synthetic_revision': identity.sha, 'cases': plans, 'hub_case': {'input': hub_values, 'redacted_plan': hub_plan}},
        'operator_parser_shapes': {'split': states, 'journal_prepared_shapes': journal_shapes,
                                   'hub': {'input': hub, 'normalized': HubState.from_dict(hub).to_dict()},
                                   'attempt': {'input': attempt, 'normalized': InstallAttemptStore._validate(attempt)}},
    }


if __name__ == '__main__':
    # Extraction is normally invoked by observe() in an isolated child.
    print(json.dumps(extract() if sys.argv[1:] == ['--extract'] else observe(),
                     ensure_ascii=False, indent=2, sort_keys=True))
