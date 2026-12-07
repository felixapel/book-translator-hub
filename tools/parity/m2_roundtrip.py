"""Sequential frozen Python -> Rust -> Python synthetic database rehearsal."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import zipfile
import xml.etree.ElementTree as ET

from tools.parity.source import activate_reference, extraction_environment, reference_source
from tools.parity.m2_storage import snapshot

ROOT = Path(__file__).resolve().parents[2]
KEYS = ('reader_session_key', 'tenant_key', 'cwa_tenant_key')


def observe(binary, reader_python=None):
    binary = Path(binary).resolve(strict=True)
    with reference_source() as reference, tempfile.TemporaryDirectory(prefix='bth-m2-roundtrip-') as directory:
        root = Path(directory)
        for name in ('data', 'backup', 'restored'):
            (root / name).mkdir(mode=0o700)
        (root / 'synthetic-fixture').write_text('disposable M2 round-trip\n')
        env = extraction_environment(root, reference)
        env.update({'DB_PATH': str(root / 'data/translations.db'), 'BT_CACHE_DIR': str(root / 'data')})
        def python_phase(phase):
            return json.loads(subprocess.check_output([sys.executable, '-m', 'tools.parity.m2_roundtrip', phase],
                                                    cwd=root, env=env, timeout=30))
        before = python_phase('--seed')
        keys = [(root / 'data' / name).read_bytes() for name in KEYS]
        result = json.loads(subprocess.check_output([str(binary), str(root)], cwd=root,
                                                  env={'PATH': os.defpath, 'HOME': directory, 'LANG': 'C.UTF-8'},
                                                  timeout=60))
        if any((root / 'data' / name).read_bytes() != key for name, key in zip(KEYS, keys)):
            raise AssertionError('Rust rewrote retained key material')
        after = python_phase('--verify')
        for name, key in zip(KEYS[1:], keys[1:]):
            if (root / 'restored' / name).read_bytes() != key:
                raise AssertionError('restored durable identity key differs')
        if (root / 'restored' / 'reader_session_key').read_bytes() == keys[0]:
            raise AssertionError('renewable session key was restored rather than renewed')
        if not after['original_and_restored_equal'] or not after['v1_retained'] or before['legacy_row'] != after['legacy_row']:
            raise AssertionError('cross-engine restore or legacy data differs')
        if after['rows'] != 2 or after['old_and_new_hit'] != ['Texto Python', 'Texto Rust']:
            raise AssertionError('cross-engine cache rows differ')
        epub = root / 'synthetic.epub'
        expected = json.loads((ROOT / 'tests/parity/fixtures/reference-m2-export.json').read_text())['cases'][0]['result']['members']
        with zipfile.ZipFile(io.BytesIO(epub.read_bytes())) as archive:
            members = []
            for info in archive.infolist():
                content = archive.read(info).decode('utf-8')
                if info.filename != 'mimetype':
                    ET.fromstring(content)
                members.append({'name': info.filename, 'compression': info.compress_type, 'content_utf8': content})
            if members != expected:
                raise AssertionError('independent Python ZIP/XML reading differs from reference')
        if reader_python:
            subprocess.run([str(Path(reader_python).absolute()), str(ROOT / 'tools/parity/m2_epub_reader.py'), str(epub)],
                           cwd=root, env={'PATH': os.defpath, 'HOME': directory, 'LANG': 'C.UTF-8'},
                           check=True, timeout=15, stdout=subprocess.DEVNULL)
        return {'independent_epub_library': bool(reader_python), 'scope': 'synthetic sequential v2/Rust/v2 only; no real keys or live DB', 'rust': result,
                'retained_key_files': True, 'restored_durable_keys_and_renewed_session': True, 'python': after, 'independent_zip_xml_parse': True}


def phase(arguments):
    root = Path.cwd()
    if not root.name.startswith('bth-m2-roundtrip-') or not (root / 'synthetic-fixture').is_file():
        raise RuntimeError('requires marked disposable fixture root')
    activate_reference()
    from cache import CacheScope, CacheStore
    from reader_session import load_or_create_session_key, broker_from_environment
    import glossary
    import feedback
    from unittest.mock import patch
    def broker(path):
        return broker_from_environment({
            'BT_READER_TYPE': 'kavita', 'BT_READER_VERSION': '0.9.1.4',
            'BT_READER_AUTH_URL': 'http://reader.example.test/api/Account',
            'BT_READER_CONNECTOR_ID': '01234567-89ab-4cde-8123-0123456789ab',
            'BT_PUBLIC_ORIGIN': 'https://reader.example.test',
            'BT_SESSION_KEY_PATH': str(path / 'reader_session_key'),
        })
    def scope_for(broker):
        return CacheScope(tenant=broker._subject('fixture-user'), book_id='fixture-book', chapter_id='fixture-chapter',
                          context_hash='fixture-context', provider='local', model='fixture-model',
                          prompt_hash='fixture-prompt', protocol_version='cwa-translate-single/v1')
    primary_broker = broker(root / 'data')
    scope = scope_for(primary_broker)
    other_subject = primary_broker._subject('fixture-other-user')
    now = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)
    if arguments == '--seed':
        path = root / 'data/translations.db'
        store = CacheStore(path, ttl_days=90, max_entries=100000, now=lambda: now)
        try:
            store.put('Python fixture paragraph', 'English', 'Spanish', 'Texto Python', scope)
            with patch.object(glossary, 'datetime', FixedDateTime), patch.object(feedback, 'datetime', FixedDateTime):
                glossary.put_entry(scope.tenant, scope.book_id, 'Straße', 'calle')
                feedback.record_feedback(scope.tenant, scope.book_id, 'para-one', 1)
                glossary.put_entry(other_subject, scope.book_id, 'Straße', 'otro')
            conn = store.connection()
            conn.execute("CREATE TABLE translations (cache_key TEXT PRIMARY KEY,source_text TEXT NOT NULL,source_lang TEXT NOT NULL,target_lang TEXT NOT NULL,translated_text TEXT NOT NULL,model TEXT NOT NULL,created_at TEXT NOT NULL,hit_count INTEGER NOT NULL DEFAULT 0)")
            legacy = ('fixture-legacy', 'Synthetic legacy source', 'English', 'Spanish', 'Texto legacy', 'legacy', now.isoformat(), 1)
            conn.execute('INSERT INTO translations VALUES (?,?,?,?,?,?,?,?)', legacy)
            conn.commit()
            load_or_create_session_key(path.parent / "cwa_tenant_key")
            return {'legacy_row': list(legacy)}
        finally:
            store.close()
    now = datetime(2026, 1, 2, 3, 4, 6, tzinfo=timezone.utc)
    snapshots = []
    reads = []
    for name in ('data', 'restored'):
        path = root / name / 'translations.db'
        derived = scope_for(broker(path.parent))
        assert derived.tenant == scope.tenant
        store = CacheStore(path, ttl_days=90, max_entries=100000, now=lambda: now)
        try:
            with patch.dict(os.environ, {'DB_PATH': str(path)}):
                got = [store.get(text, 'English', 'Spanish', derived, record_hit=False)
                       for text in ('Python fixture paragraph', 'Rust fixture paragraph')]
                assert glossary.list_entries(scope.tenant, scope.book_id) == [
                    {'source':'Café','target':'café'}, {'source':'STRASSE','target':'avenida'}]
                assert glossary.list_entries(other_subject, scope.book_id) == [{'source':'Straße','target':'otro'}]
                assert feedback.get_summary(scope.tenant, scope.book_id) == {'up':1,'down':1,'total':2,'score':0}
                snapshots.append(snapshot(store.connection()))
                reads.append(got)
        finally:
            store.close()
    assert reads[0] == reads[1]
    assert snapshots[0]['integrity'] == snapshots[1]['integrity'] == 'ok'
    return {'original_and_restored_equal': snapshots[0] == snapshots[1],
            'v1_retained': 'translations' in snapshots[0]['tables'],
            'legacy_row': snapshots[0]['tables']['translations']['rows'][0],
            'rows': len(snapshots[0]['tables']['translations_v2']['rows']),
            'old_and_new_hit': reads[0], 'glossary_and_feedback_ownership': True,
            'integrity': 'ok'}


if __name__ == '__main__':
    if sys.argv[1:] in (['--seed'], ['--verify']):
        result = phase(sys.argv[1])
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument('--binary', required=True)
        parser.add_argument('--reader-python', help='optional separately installed EbookLib reader interpreter')
        args = parser.parse_args()
        result = observe(args.binary, args.reader_python)
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
