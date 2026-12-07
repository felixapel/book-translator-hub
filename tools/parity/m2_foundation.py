"""Frozen M2 pure persistence and private artifact contract, synthetic only."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile

from tools.parity.source import activate_reference, run_extractor


def observe():
    return run_extractor('tools.parity.m2_foundation', prefix='bth-m2-foundation-')


def extract():
    activate_reference()
    from dataclasses import asdict, replace
    from datetime import datetime, timezone
    import stat
    import unicodedata
    from unittest.mock import patch
    from auth import CwaSessionBinding, RequestAuthenticator, AuthConfigError
    from cache import CacheScope, CacheStore
    from epub_export import epub_filename
    from feedback import _normalize_key
    from glossary import _normalize_term
    from reader_session import BrokerConfigError, _authority_identity, load_or_create_session_key, broker_from_environment

    if sys.version_info[:2] != (3, 11) or unicodedata.unidata_version != '14.0.0':
        raise RuntimeError('M2 persistence foundation requires Python Unicode 14')
    casefold = []
    lowercase = []
    sigma_cased = []
    sigma_ignorable = []
    ascii_lower = []
    whitespace = []
    for cp in range(0x110000):
        if 0xd800 <= cp <= 0xdfff:
            continue  # Rust and our persisted UTF-8 domain contain Unicode scalars.
        char = chr(cp)
        folded = char.casefold()
        if folded != char:
            casefold.append([cp, folded])
        lower = char.lower()
        if lower != char:
            lowercase.append([cp, lower])
        # Python's only locale-independent contextual lowercase mapping is
        # final sigma. Extract the two observable context properties rather
        # than using a newer host Unicode database in the candidate.
        if (char + 'Σ').lower().endswith('ς'):
            sigma_cased.append(cp)
        elif ('A' + char + 'Σ').lower().endswith('ς'):
            sigma_ignorable.append(cp)
        if cp > 127 and any(ch.isascii() for ch in lower):
            ascii_lower.append([cp, lower])
        if char.isspace():
            whitespace.append(cp)

    anonymous = RequestAuthenticator.from_environment({
        'BT_AUTH_MODE': 'disabled', 'BT_ALLOW_INSECURE_AUTH': 'true',
    }).authenticate({}, None).subject
    # Offline, after synthetic successful authority validation. No real cookie,
    # credential, authority connection, or assertion of live authorization.
    opaque_cwa = []
    auth = RequestAuthenticator(mode='cwa_session', cwa_auth_url='http://127.0.0.1:1/ajax/emailstat')
    for label in ('synthetic-opaque-one', 'synthetic-opaque-two'):
        header = f'session={label}'
        _, canonical = auth._selected_cookies({'Cookie': header})
        with patch.object(auth, '_cwa_cookie_valid', return_value=True):
            subject = auth.authenticate({'Cookie': header}, '127.0.0.1',
                                        cwa_binding=CwaSessionBinding('192.0.2.1', 'fixture')).subject
        opaque_cwa.append({'canonical_material': canonical, 'subject': subject})
    # The combined opaque namespace can contain multiple selected cookie
    # names. These are fabricated labels, not a rejected-session probe or
    # an authentication acceptance vector; probe ordering remains M4.
    with patch.object(auth, '_cwa_cookie_valid', return_value=True):
        header = 'session=synthetic-opaque-one; remember_token=synthetic-opaque-two'
        _, canonical = auth._selected_cookies({'Cookie': header})
        subject = auth.authenticate({'Cookie': header}, '127.0.0.1',
                                    cwa_binding=CwaSessionBinding('192.0.2.1', 'fixture')).subject
        opaque_cwa.append({'canonical_material': canonical, 'subject': subject})

    key_cases = []
    for group_access in (False, True):
        with tempfile.TemporaryDirectory(prefix='bth-m2-cwa-key-') as directory:
            root = Path(directory)
            env = {'BT_AUTH_MODE': 'cwa_session', 'BT_CWA_AUTH_URL': 'http://127.0.0.1:1/ajax/emailstat',
                   'DB_PATH': str(root / 'translations.db'),
                   'BT_CACHE_OPERATOR_GROUP_ACCESS': str(group_access).lower()}
            first = RequestAuthenticator.from_environment(env)
            key = root / 'cwa_tenant_key'
            before = key.read_bytes()
            second = RequestAuthenticator.from_environment(env)
            meta = key.stat()
            key_cases.append({'group_access': group_access, 'name': key.name, 'mode': f'{stat.S_IMODE(meta.st_mode):04o}',
                              'length': meta.st_size, 'link_count': meta.st_nlink,
                              'key_retained': first._tenant_key == second._tenant_key == before == key.read_bytes()})
    key_rejections = []
    for case_id, size, mode in [('invalid-length', 31, 0o600), ('inappropriate-mode', 32, 0o644)]:
        with tempfile.TemporaryDirectory(prefix='bth-m2-key-rejected-') as directory:
            key = Path(directory) / 'reader_session_key'
            # Fixed nonsecret placeholder bytes only, never recorded.
            key.write_bytes(b'x' * size)
            key.chmod(mode)
            try:
                load_or_create_session_key(key)
                result = {'accepted': True}
            except BrokerConfigError as exc:
                result = {'accepted': False, 'diagnostic': str(exc)}
            if result['accepted']:
                raise AssertionError('reference accepted inappropriate key file')
            result.update({'id': case_id, 'input_length': size, 'input_mode': f'{mode:04o}',
                           'file_unchanged': key.read_bytes() == b'x' * size})
            key_rejections.append(result)
    reader_migrations = []
    for legacy in (False, True):
        with tempfile.TemporaryDirectory(prefix='bth-m2-reader-key-') as directory:
            root = Path(directory)
            session = root / 'reader_session_key'
            if legacy:
                load_or_create_session_key(session)
            env = {'BT_READER_TYPE': 'kavita', 'BT_READER_VERSION': '0.9.1.4',
                   'BT_READER_AUTH_URL': 'http://reader.example.test/api/Account',
                   'BT_READER_CONNECTOR_ID': '01234567-89ab-4cde-8123-0123456789ab',
                   'BT_PUBLIC_ORIGIN': 'https://reader.example.test', 'BT_SESSION_KEY_PATH': str(session)}
            first = broker_from_environment(env)
            original = first._subject('fixture-user')
            tenant = root / 'tenant_key'
            seeded = session.read_bytes() == tenant.read_bytes()
            session.unlink()
            second = broker_from_environment(env)
            reader_migrations.append({'legacy_session_only': legacy, 'tenant_seeded_from_session': seeded,
                                      'subject_retained_after_session_renewal': second._subject('fixture-user') == original,
                                      'renewed_session_independent': session.read_bytes() != tenant.read_bytes()})
    with tempfile.TemporaryDirectory(prefix='bth-m2-invalid-cwa-') as directory:
        root = Path(directory)
        try:
            RequestAuthenticator.from_environment({'BT_AUTH_MODE': 'cwa_session', 'BT_CWA_AUTH_URL': 'not-a-url',
                                                   'DB_PATH': str(root / 'translations.db')})
        except AuthConfigError:
            invalid_cwa_wrote_key = (root / 'cwa_tenant_key').exists()
        else:
            raise AssertionError('reference accepted invalid CWA configuration')

    roots = []
    for case_id, initial, harden, group in [('harden-existing', 0o755, True, False),
                                            ('existing-unchanged', 0o755, False, False),
                                            ('group-root-required', 0o750, False, True)]:
        with tempfile.TemporaryDirectory(prefix='bth-m2-root-') as directory:
            root = Path(directory) / 'cache'
            root.mkdir(mode=initial)
            root.chmod(initial)
            try:
                store = CacheStore(root / 'translations.db', ttl_days=90, max_entries=100,
                                   harden_existing_directory=harden, operator_group_access=group)
            except PermissionError:
                accepted = False
            else:
                accepted = True
                store.close()
            roots.append({'id': case_id, 'input_mode': f'{initial:04o}', 'harden': harden,
                          'operator_group_access': group, 'accepted': accepted,
                          'result_mode': f'{stat.S_IMODE(root.stat().st_mode):04o}',
                          'database_created': (root / 'translations.db').exists()})

    normalizations = []
    for kind, fn, limit in [('glossary', lambda value: _normalize_term(value, 'source'), 200),
                            ('feedback', _normalize_key, 128)]:
        for label, value in [('trimmed', '\u00a0Straße\u2003'), ('empty', '\u2003'),
                             ('interior-control', 'one\n two'), ('interior-nel', 'one\u0085two'),
                             ('interior-separator', 'one\u2028two'), ('non-bmp-at-limit', '🌱' * limit),
                             ('non-bmp-over-limit', '🌱' * (limit + 1))]:
            try:
                result = {'accepted': True, 'normalized': fn(value)}
            except ValueError as exc:
                result = {'accepted': False, 'diagnostic': str(exc)}
            normalizations.append({'kind': kind, 'id': label, 'input': value, 'result': result})

    scope = CacheScope(tenant='synthetic-tenant', book_id='fixture-book', chapter_id='fixture-chapter',
                       context_hash='fixture-context', provider='local', model='fixture-model',
                       prompt_hash='fixture-prompt', protocol_version='cwa-translate-single/v1')
    with tempfile.TemporaryDirectory(prefix='bth-m2-scope-') as directory:
        store = CacheStore(Path(directory) / 'translations.db', ttl_days=90, max_entries=100,
                           now=lambda: datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc))
        try:
            keys = [{'dimension': 'base', 'scope': asdict(scope), 'text': ' Synthetic input ',
                     'source_lang': ' English ', 'target_lang': 'Spanish',
                     'key': store.compute_key(' Synthetic input ', ' English ', 'Spanish', scope)}]
            for name in asdict(scope):
                changed = replace(scope, **{name: 'alternate-' + name})
                keys.append({'dimension': name, 'scope': asdict(changed), 'text': ' Synthetic input ',
                             'source_lang': ' English ', 'target_lang': 'Spanish',
                             'key': store.compute_key(' Synthetic input ', ' English ', 'Spanish', changed)})
            for name, text, source, target in [('text', 'Alternate input', 'English', 'Spanish'),
                                               ('source_lang', 'Synthetic input', 'French', 'Spanish'),
                                               ('target_lang', 'Synthetic input', 'English', 'French')]:
                keys.append({'dimension': name, 'scope': asdict(scope), 'text': text,
                             'source_lang': source, 'target_lang': target,
                             'key': store.compute_key(text, source, target, scope)})
        finally:
            store.close()
    scope_validation = []
    for case_id, value in [('empty', '\u2003'), ('at-limit', '🌱' * 1024), ('over-limit', '🌱' * 1025)]:
        try:
            normalized_scope = replace(scope, book_id=value)
            result = {'accepted': True, 'book_id': normalized_scope.book_id}
        except ValueError as exc:
            result = {'accepted': False, 'diagnostic': str(exc)}
        scope_validation.append({'id': case_id, 'book_id': value, 'result': result})
    timestamps = [{'input': value, 'utc': datetime.fromisoformat(value).astimezone(timezone.utc).isoformat()}
                  for value in ('2026-01-02T03:04:05+01:30', '2026-01-02T03:04:05.000001-03:00')]
    def ranges(values):
        result = []
        for cp in values:
            if result and cp == result[-1][1] + 1:
                result[-1][1] = cp
            else:
                result.append([cp, cp])
        return result

    authority = [{'input': url, 'canonical': _authority_identity(url)} for url in (
        'https://Bücher.example/ajax/emailstat', 'https://AΣ-123.example/ajax/emailstat',
        'https://reader.example.test:0/ajax/emailstat', 'http://[2001:0DB8:0000::1]:080/api/Account',
        'http://[fe80::1%Zone]/api/Account')]
    nested = {'z': {'b': 'first', 'a': ['second', {'z': 1, 'a': 2}]}, 'a': 'last'}
    json_profiles = {name: json.dumps(nested, ensure_ascii=ascii_only, sort_keys=sorted_keys, **kwargs)
                     for name, ascii_only, sorted_keys, kwargs in (
                         ('compact_utf8', False, False, {'separators': (',', ':')}),
                         ('default_utf8', False, False, {}),
                         ('sorted_compact_utf8', False, True, {'separators': (',', ':')}),
                         ('sorted_compact_ascii', True, True, {'separators': (',', ':')}))}
    return {'scope': 'Pure persisted data and private file compatibility; no live authority or identity proof',
            'unicode': {'version': unicodedata.unidata_version, 'casefold': casefold,
                        'lowercase': lowercase, 'sigma_cased_ranges': ranges(sigma_cased),
                        'sigma_ignorable_ranges': ranges(sigma_ignorable),
                        'non_ascii_lower_with_ascii': ascii_lower, 'whitespace': whitespace},
            'authority': authority, 'nested_json': {'input': json.dumps(nested, ensure_ascii=False), 'profiles': json_profiles},
            'lower_context': [{'input': s, 'output': s.lower()} for s in ('Σ', 'AΣ', 'AΣA', 'A\u0301Σ', 'AΣ\u0301A', 'AΣ-123', 'İ', '𐐀')],
            'anonymous_subject': anonymous, 'opaque_cwa_subjects': opaque_cwa,
            'cwa_key_lifecycle': key_cases, 'reader_key_migration': reader_migrations, 'key_rejections': key_rejections,
            'invalid_cwa_wrote_key': invalid_cwa_wrote_key, 'root_modes': roots,
            'normalization': normalizations, 'cache_key_dimensions': keys,
            'scope_validation': scope_validation, 'timestamps': timestamps,
            'filename': [{'input': name, 'output': epub_filename(name)} for name in (' Café & <Chapter> ', 'K İ', '🌱', 'A' * 81)]}


if __name__ == '__main__':
    print(json.dumps(extract() if sys.argv[1:] == ['--extract'] else observe(), ensure_ascii=False, indent=2, sort_keys=True))
