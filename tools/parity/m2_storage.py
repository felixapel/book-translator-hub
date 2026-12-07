"""Frozen SQLite schema and normal operation vectors; no deployment data."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys

from tools.parity.source import activate_reference, run_extractor


def observe():
    return run_extractor('tools.parity.m2_storage', prefix='bth-m2-storage-', overrides=lambda root: {
        'DB_PATH': str(root / 'translations.db'), 'BT_CACHE_DIR': str(root),
        'BT_CACHE_OPERATOR_GROUP_ACCESS': 'false'
    })


def snapshot(connection):
    tables = {}
    names = [row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    for name in names:
        if name not in {'translations', 'translations_v1', 'translations_v2', 'glossary_v1', 'feedback_v1'}:
            raise AssertionError('unexpected synthetic table')
        columns = [list(row) for row in connection.execute(f'PRAGMA table_info({name})')]
        indices = {}
        for _, index, unique, origin, partial in connection.execute(f'PRAGMA index_list({name})'):
            indices[index] = {'unique': bool(unique), 'origin': origin, 'partial': bool(partial),
                              'columns': [row[2] for row in connection.execute(f'PRAGMA index_info({index})')]}
        order = ','.join(str(i + 1) for i in range(len(columns)))
        tables[name] = {'columns': columns, 'indices': indices,
                        'rows': [list(row) for row in connection.execute(f'SELECT * FROM {name} ORDER BY {order}')]}
    return {'user_version': connection.execute('PRAGMA user_version').fetchone()[0],
            'integrity': connection.execute('PRAGMA integrity_check').fetchone()[0], 'tables': tables}


def extract():
    activate_reference()
    from dataclasses import asdict, replace
    from datetime import datetime, timezone, timedelta
    import sqlite3
    import tempfile
    from unittest.mock import patch
    from cache import CacheScope, CacheStore
    import feedback
    import glossary

    root = Path.cwd()
    if not root.name.startswith('bth-m2-storage-') or os.environ.get('DB_PATH') != str(root / 'translations.db'):
        raise RuntimeError('requires disposable reference root')
    clock = [datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)]

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz)

    scope = CacheScope(tenant='fixture-tenant-one', book_id='fixture-book', chapter_id='fixture-chapter',
                       context_hash='fixture-context', provider='local', model='fixture-model',
                       prompt_hash='fixture-prompt', protocol_version='cwa-translate-single/v1')
    store = CacheStore(root / 'translations.db', ttl_days=30, max_entries=4,
                       hit_flush_threshold=2, now=lambda: clock[0])
    try:
        store.put_many([('Synthetic chapter one', ' English ', 'Spanish', 'Texto uno', scope),
                        ('Synthetic chapter two', 'English', 'Spanish', 'Texto dos',
                         replace(scope, tenant='fixture-tenant-two'))])
        clock[0] += timedelta(seconds=1, microseconds=1)
        reads = [store.get('Synthetic chapter one', 'English', 'Spanish', scope),
                 store.get(' Synthetic chapter one ', 'English', 'Spanish', scope),
                 store.get('Synthetic chapter one', 'English', 'Spanish',
                           replace(scope, chapter_id='other-chapter'))]
        with patch.object(glossary, 'datetime', FixedDateTime), patch.object(feedback, 'datetime', FixedDateTime):
            glossary.put_entry(scope.tenant, scope.book_id, ' Straße ', ' calle ')
            glossary.put_entry('fixture-tenant-two', scope.book_id, 'Straße', 'otro')
            feedback.record_feedback(scope.tenant, scope.book_id, ' para-one ', 'up')
            clock[0] += timedelta(seconds=1)
            glossary.put_entry(scope.tenant, scope.book_id, 'STRASSE', 'avenida')
            glossary.put_entry(scope.tenant, scope.book_id, 'Café', 'café')
            feedback.record_feedback(scope.tenant, scope.book_id, 'para-one', 'down')
            feedback.record_feedback(scope.tenant, scope.book_id, 'para-two', 1)
        result = snapshot(store.connection())
        with sqlite3.connect(str(root / 'snapshot.db')) as backup:
            store.connection().backup(backup)
            backup_matches = snapshot(backup) == result
        metadata = {'glossary': glossary.list_entries(scope.tenant, scope.book_id),
                    'other_glossary': glossary.list_entries('fixture-tenant-two', scope.book_id),
                    'feedback': feedback.get_summary(scope.tenant, scope.book_id),
                    'other_feedback': feedback.get_summary('fixture-tenant-two', scope.book_id)}
        v2_sql = store.connection().execute("SELECT sql FROM sqlite_master WHERE name='translations_v2'").fetchone()[0]
    finally:
        store.close()

    # Ordinary supported historical layouts and fail-closed ambiguous schema.
    v1_sql = """CREATE TABLE translations (cache_key TEXT PRIMARY KEY, source_text TEXT NOT NULL,
        source_lang TEXT NOT NULL, target_lang TEXT NOT NULL, translated_text TEXT NOT NULL,
        model TEXT NOT NULL, created_at TEXT NOT NULL, hit_count INTEGER NOT NULL DEFAULT 0)"""
    layouts = []
    for name in ('v1', 'draft', 'ambiguous-v2', 'invalid-v2'):
        with tempfile.TemporaryDirectory(prefix='bth-m2-layout-') as directory:
            path = Path(directory) / 'translations.db'
            with sqlite3.connect(path) as conn:
                if name in ('v1', 'draft'):
                    conn.execute(v1_sql)
                    conn.execute("INSERT INTO translations VALUES (?,?,?,?,?,?,?,?)",
                                 ('legacy-key', 'Synthetic old source', 'English', 'Spanish', 'Texto anterior', 'legacy', '2026-01-01T00:00:00+00:00', 1))
                    if name == 'draft':
                        conn.execute('ALTER TABLE translations RENAME TO translations_v1')
                        conn.execute(v2_sql.replace('translations_v2', 'translations', 1))
                elif name == 'ambiguous-v2':
                    conn.execute(v2_sql)
                    conn.execute(v2_sql.replace('translations_v2', 'translations', 1))
                else:
                    conn.execute('CREATE TABLE translations_v2 (cache_key TEXT PRIMARY KEY)')
                before = snapshot(conn)
            try:
                candidate = CacheStore(path, ttl_days=30, max_entries=4, now=lambda: clock[0])
            except RuntimeError as exc:
                accepted, diagnostic = False, str(exc)
            else:
                accepted, diagnostic = True, None
                candidate.close()
            with sqlite3.connect(path) as conn:
                after = snapshot(conn)
            layouts.append({'id': name, 'before': before, 'accepted': accepted,
                            'diagnostic': diagnostic, 'after': after})
    return {'scope': asdict(scope), 'reads': reads, 'metadata': metadata,
            'snapshot': result, 'backup_matches': backup_matches, 'layouts': layouts}


if __name__ == '__main__':
    print(json.dumps(extract() if sys.argv[1:] == ['--extract'] else observe(), ensure_ascii=False, indent=2, sort_keys=True))
