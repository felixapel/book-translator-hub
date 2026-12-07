"""Offline reader/key configuration outcomes from disposable private roots."""
from __future__ import annotations

import json
import sys
from pathlib import Path
import stat
import tempfile
from tools.parity.source import activate_reference, run_extractor


def observe():
    return run_extractor('tools.parity.identities')


def extract():
    activate_reference()
    from auth import RequestAuthenticator, AuthConfigError
    from reader_session import broker_from_environment

    cases = []
    reader_base = {
        'BT_AUTH_MODE': 'reader_session',
        'BT_READER_TYPE': 'kavita',
        'BT_READER_VERSION': '0.9.1.4',
        'BT_READER_AUTH_URL': 'http://reader.example.test/api/Account',
        'BT_READER_CONNECTOR_ID': '01234567-89ab-4cde-8123-0123456789ab',
        'BT_PUBLIC_ORIGIN': 'https://reader.example.test',
    }
    variants = [
        ('default-token', {}, True),
        ('missing-token', {'BT_API_TOKEN': None}, False),
        ('legacy-cwa', {'BT_AUTH_MODE': 'cwa_session',
                        'BT_CWA_AUTH_URL': 'http://reader.example.test/ajax/emailstat'}, True),
        ('development-anonymous', {'BT_AUTH_MODE': 'disabled', 'BT_ALLOW_INSECURE_AUTH': 'true'}, True),
        ('development-without-ack', {'BT_AUTH_MODE': 'disabled'}, False),
        ('reader-defaults', reader_base, True),
        ('reader-ttl-cap', {**reader_base, 'BT_SESSION_TTL_SECONDS': '301'}, False),
        ('reader-ttl-short', {**reader_base, 'BT_SESSION_TTL_SECONDS': '120'}, True),
        ('reader-zero-cap', {**reader_base, 'BT_SESSION_MAX_ENTRIES': '0'}, False),
        ('reader-invalid-timeout', {**reader_base, 'BT_READER_AUTH_TIMEOUT_SECONDS': 'not-a-number'}, False),
        ('reader-response-cap', {**reader_base, 'BT_READER_AUTH_MAX_RESPONSE_BYTES': '1024'}, True),
    ]
    for case_id, overrides, accepted in variants:
        with tempfile.TemporaryDirectory(prefix='bth-identity-') as directory:
            env = {'BT_API_TOKEN': 'fixture-only-token',
                   'DB_PATH': str(Path(directory) / 'translations.db'),
                   'BT_SESSION_KEY_PATH': str(Path(directory) / 'reader_session_key')}
            for name, value in overrides.items():
                if value is None:
                    env.pop(name, None)
                else:
                    env[name] = value
            try:
                auth = RequestAuthenticator.from_environment(env)
                result = {
                    'accepted': True, 'mode': auth.mode,
                    'cwa_timeout': auth._cwa_timeout_seconds,
                    'cwa_cache_ttl': auth._validation_cache.ttl_seconds,
                    'cwa_cache_max_entries': auth._validation_cache.max_entries,
                    'cwa_max_inflight': auth._validation_flights.max_entries,
                    'cwa_max_response_bytes': auth._cwa_max_response_bytes,
                }
                if auth.reader_session_broker is not None:
                    broker = auth.reader_session_broker
                    result['session'] = {
                        'reader_type': broker.reader_type, 'reader_version': broker.reader_version,
                        'origin': broker.public_origin, 'cookie_name': broker.cookie_name,
                        'ttl': broker.ttl_seconds, 'max_entries': broker.max_entries,
                        'timeout': broker.timeout_seconds, 'max_response_bytes': broker.max_response_bytes,
                    }
            except AuthConfigError as exc:
                result = {'accepted': False, 'diagnostic': str(exc)}
            if result['accepted'] != accepted:
                raise AssertionError(f'{case_id}: unexpected identity config result {result}')
            cases.append({'id': case_id, 'environment_overrides': overrides, 'result': result})

    # Observe durable ownership without recording keys, subject digests or proof.
    key_relations = []
    for group_access in (False, True):
        with tempfile.TemporaryDirectory(prefix='bth-identity-') as directory:
            root = Path(directory)
            session_path = root / 'reader_session_key'
            env = {**reader_base, 'BT_SESSION_KEY_PATH': str(session_path),
                   'BT_CACHE_OPERATOR_GROUP_ACCESS': 'true' if group_access else 'false'}
            broker = broker_from_environment(env)
            subject = broker._subject('synthetic-reader-identity')
            session_key_before = session_path.read_bytes()
            tenant_path = root / 'tenant_key'
            tenant_key_before = tenant_path.read_bytes()
            session_path.unlink()  # Only the temporary fixture file.
            renewed = broker_from_environment(env)
            result = {
                'operator_group_access': group_access,
                'session_mode': f'{stat.S_IMODE(session_path.stat().st_mode):04o}',
                'tenant_mode': f'{stat.S_IMODE(tenant_path.stat().st_mode):04o}',
                'session_key_length': session_path.stat().st_size,
                'tenant_key_length': tenant_path.stat().st_size,
                'session_key_renewed': session_path.read_bytes() != session_key_before,
                'tenant_key_retained': tenant_path.read_bytes() == tenant_key_before,
                'durable_subject_retained': renewed._subject('synthetic-reader-identity') == subject,
                'durable_subject_separate': renewed._subject('another-fixture-identity') != subject,
            }
            if not all(result[key] for key in ('session_key_renewed', 'tenant_key_retained',
                                               'durable_subject_retained', 'durable_subject_separate')):
                raise AssertionError('reader key lifecycle relation differs')
            key_relations.append(result)
    return {'scope': 'offline config and key relations, no session exchange or live authority',
            'cases': cases, 'key_lifecycle': key_relations}


if __name__ == '__main__':
    print(json.dumps(extract() if sys.argv[1:] == ['--extract'] else observe(), ensure_ascii=False, indent=2, sort_keys=True))
