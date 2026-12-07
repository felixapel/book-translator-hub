"""Observe private generated artifact names/modes without recording secrets."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import sys
from tools.parity.source import activate_reference, run_extractor


def observe():
    return {'scope': 'Artifact modes on a fixture-prepared private root; root mode starts at 0700 or 2750, not a test of hardening an existing permissive root.', 'cases': [
        run_extractor('tools.parity.data_modes', prefix='bth-data-modes-', overrides=lambda root: {
            'BT_AUTH_MODE': 'reader_session', 'BT_READER_TYPE': 'kavita',
            'BT_READER_VERSION': '0.9.1.4', 'BT_READER_AUTH_URL': 'http://127.0.0.1:1/api/Account',
            'BT_READER_CONNECTOR_ID': '01234567-89ab-4cde-8123-0123456789ab',
            'BT_PUBLIC_ORIGIN': 'https://reader.example.test',
            'BT_SESSION_KEY_PATH': str(root / 'reader_session_key'),
            'DB_PATH': str(root / 'translations.db'), 'BT_CACHE_DIR': str(root),
            'BT_CACHE_HARDEN_EXISTING_DIR': 'true',
            'BT_CACHE_OPERATOR_GROUP_ACCESS': 'true' if group_access else 'false',
            'LLM_PROVIDER': 'local', 'LLM_MODEL': 'synthetic-model',
            'BT_LOCAL_URL': 'http://127.0.0.1:1/v1/chat/completions',
        }) for group_access in (False, True)
    ]}


def extract():
    activate_reference()
    root = Path.cwd()
    if (not root.name.startswith('bth-data-modes-') or
            os.environ.get('BT_CACHE_DIR') != str(root) or
            os.environ.get('DB_PATH') != str(root / 'translations.db') or
            os.environ.get('BT_SESSION_KEY_PATH') != str(root / 'reader_session_key') or
            os.environ.get('BT_LOCAL_URL') != 'http://127.0.0.1:1/v1/chat/completions'):
        raise RuntimeError('requires the isolated data fixture environment')
    if os.environ['BT_CACHE_OPERATOR_GROUP_ACCESS'] == 'true':
        root.chmod(0o2750)  # Model the operator's preflight-prepared fixture dir.
    import cache
    import server
    from auth import RequestAuthenticator

    # Create the persistent credential only in this synthetic data root.
    server._get_cleanup_token()
    cwa = RequestAuthenticator.from_environment({
        'BT_AUTH_MODE': 'cwa_session', 'BT_CWA_AUTH_URL': 'http://127.0.0.1:1/ajax/emailstat',
        'DB_PATH': str(root / 'translations.db'),
        'BT_CACHE_OPERATOR_GROUP_ACCESS': os.environ['BT_CACHE_OPERATOR_GROUP_ACCESS'],
    })
    del cwa
    store = cache._store()
    try:
        store.connection()
        artifacts = []
        for path in sorted(root.iterdir()):
            info = path.stat()
            # Only names and file modes, never credentials or database bytes.
            artifacts.append({'name': path.name, 'mode': f'{stat.S_IMODE(info.st_mode):04o}',
                              'regular_file': stat.S_ISREG(info.st_mode), 'link_count': info.st_nlink})
        return {'operator_group_access': os.environ['BT_CACHE_OPERATOR_GROUP_ACCESS'] == 'true',
                'root_mode': f'{stat.S_IMODE(root.stat().st_mode):04o}', 'artifacts': artifacts}
    finally:
        store.close()


if __name__ == '__main__':
    print(json.dumps(extract() if sys.argv[1:] == ['--extract'] else observe(),
                     ensure_ascii=False, indent=2, sort_keys=True))
