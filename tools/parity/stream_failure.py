"""Synthetic incomplete completion, then a successful retry in the same store."""
from __future__ import annotations

from contextlib import closing
import json
import sqlite3

from tools.parity.reference import exchange, launch


def row_count(data):
    with closing(sqlite3.connect(data / 'translations.db')) as conn:
        if conn.execute("SELECT count(*) FROM sqlite_master WHERE type='table' AND name='translations_v2'").fetchone()[0] == 0:
            return 0
        return conn.execute('SELECT count(*) FROM translations_v2').fetchone()[0]


def observe():
    payload = {'text': 'Synthetic interrupted paragraph.', 'book_id': 'stream-fixture',
               'source_lang': 'English', 'target_lang': 'Spanish'}
    with launch(stream_complete=False) as (port, token, calls, data, _pid):
        interrupted = exchange(port, token, 'POST', '/translate/stream', payload)
        if interrupted['status'] != 200 or interrupted['body'][-1]['event'] != 'error':
            raise AssertionError('incomplete provider completion did not terminate with an error')
        after_failure = row_count(data)
        if after_failure:
            raise AssertionError('incomplete translation was persisted')
        # Only the local synthetic provider changes its response. No production
        # setting or upstream trust behavior changes.
        calls.stream_complete = True
        retried = exchange(port, token, 'POST', '/translate/stream', payload, timing=True)
        if retried['status'] != 200 or retried['body'][-1]['event'] != 'done':
            raise AssertionError('retry did not complete')
        if retried['body'][-1]['data']['cached'] is not False:
            raise AssertionError('retry unexpectedly served from cache')
        after_retry = row_count(data)
        if after_retry != 1:
            raise AssertionError('completed retry was not stored')
        return {'input': payload, 'incomplete': interrupted, 'rows_after_failure': after_failure,
                'retry': retried, 'rows_after_retry': after_retry, 'provider_calls': list(calls)}


if __name__ == '__main__':
    print(json.dumps(observe(), ensure_ascii=False, indent=2, sort_keys=True))
