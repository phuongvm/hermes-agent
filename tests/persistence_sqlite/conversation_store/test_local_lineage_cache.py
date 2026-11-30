"""The SQLite backend's session listings and counts scan reset receipts once while the store is unchanged, and a
read-only open of a legacy database reads its lineage projection without a schema change."""
import json
import sqlite3
from contextlib import closing

import pytest

from persistence.sqlite._holder import StoreHolder
from persistence.sqlite.conversation._store import local as local_module
from persistence.sqlite.conversation._store.local import (
    POLICY_PREFIX,
    _cached_local_lineage_index,
    local_lineage_index,
)
from persistence.sqlite.conversation._store.sessions import (
    create_session,
    list_sessions_rich,
    session_count,
    session_count_by_source,
)
from persistence_assembly import open_persistence_reader, open_store_admin


@pytest.fixture
def db(tmp_path):
    database = StoreHolder(tmp_path / 'state.db')
    create_session(database, 'owner', source='cli')
    create_session(database, 'head', source='cli')
    assert database._conn is not None
    database._conn.execute("UPDATE sessions SET end_reason='session_reset' WHERE id='owner'")
    database._conn.execute('INSERT INTO state_meta(key,value) VALUES(?,?)', (
        POLICY_PREFIX + 'owner', json.dumps({'session_id': 'owner', 'lineage': ['owner', 'head']})))
    database._conn.commit()
    yield database
    database.close()


def _receipt_scans(statements):
    return [sql for sql in statements if 'FROM state_meta' in sql and 'GLOB' in sql and POLICY_PREFIX in sql]


def test_unchanged_session_lists_and_counts_scan_receipts_once(db):
    statements = []
    with db._read_ctx() as conn:
        conn.set_trace_callback(statements.append)
    for _ in range(5):
        rows = list_sessions_rich(db, limit=10)
        assert [row['id'] for row in rows] == ['head']
        assert set(rows[0]['_lineage_ids']) == {'owner', 'head'}
        assert session_count(db, exclude_children=True) == 1
        assert session_count_by_source(db, exclude_children=True) == {'cli': 1}
    assert len(_receipt_scans(statements)) == 1


def test_read_only_legacy_database_needs_no_schema_change(tmp_path):
    path = tmp_path / 'legacy.db'
    conn = sqlite3.connect(path)
    conn.executescript('CREATE TABLE sessions(id TEXT PRIMARY KEY,end_reason TEXT);'
                       'CREATE TABLE state_meta(key TEXT PRIMARY KEY,value TEXT);')
    conn.executemany('INSERT INTO sessions VALUES(?,?)', [('old', 'session_reset'), ('new', None)])
    conn.execute('INSERT INTO state_meta VALUES(?,?)', (
        POLICY_PREFIX + 'old', json.dumps({'session_id': 'old', 'lineage': ['old', 'new']})))
    conn.commit()
    conn.close()
    before = path.read_bytes()
    db = StoreHolder(path, read_only=True)
    try:
        with db._read_ctx() as reader:
            expected = ({'old'}, {'new': ('old', ['old', 'new'])})
            assert _cached_local_lineage_index(db, reader) == expected
            assert _cached_local_lineage_index(db, reader) == expected
    finally:
        db.close()
    assert path.read_bytes() == before


class _RecordingConn:
    """Forwards ``execute`` to *conn* while capturing exact ``(sql, params)`` before parameter expansion."""

    def __init__(self, conn):
        self._conn = conn
        self.calls = []

    def execute(self, sql, *args):
        params = args[0] if args else ()
        self.calls.append((sql, params))
        return self._conn.execute(sql, *args)


def _lineage_query_plan(conn):
    recorder = _RecordingConn(conn)
    result = local_lineage_index(recorder)
    scans = [(sql, params) for sql, params in recorder.calls if 'FROM state_meta' in sql]
    assert len(scans) == 1, recorder.calls
    sql, params = scans[0]
    plan = ' '.join(str(row[-1]) for row in conn.execute('EXPLAIN QUERY PLAN ' + sql, params))
    return result, plan


def test_local_lineage_index_uses_partial_index_on_fresh_and_upgraded_stores(tmp_path):
    path = tmp_path / 'state.db'
    expected = ({'owner'}, {'head': ('owner', ['owner', 'head'])})
    with closing(StoreHolder(path)) as store:
        create_session(store, 'owner', source='cli')
        create_session(store, 'head', source='cli')
        create_session(store, 'solo', source='cli')
        assert store._conn is not None
        store._conn.execute("UPDATE sessions SET end_reason='session_reset' WHERE id='owner'")
        store._conn.executemany(
            'INSERT INTO state_meta(key,value) VALUES(?,?)',
            [
                (POLICY_PREFIX + 'owner', json.dumps({'session_id': 'owner', 'lineage': ['owner', 'head']})),
                (POLICY_PREFIX + 'solo', json.dumps({'session_id': 'solo', 'lineage': ['solo'], 'pad': 'x' * 4096})),
                (POLICY_PREFIX + 'broken', 'nope'),
            ],
        )
        store._conn.commit()
        with store._read_ctx() as reader:
            result, plan = _lineage_query_plan(reader)
            unpinned_plan = ' '.join(
                str(row[-1])
                for row in reader.execute(
                    "EXPLAIN QUERY PLAN SELECT value FROM state_meta "
                    "WHERE key GLOB 'gateway.local_policy.v1:*' AND json_valid(value) "
                    "AND json_array_length(value, '$.lineage') > 1"
                )
            )
        assert result == expected
        assert 'idx_state_meta_local_lineage' in plan, plan
        assert 'idx_state_meta_local_lineage' in unpinned_plan, unpinned_plan

    # Simulate a pre-index store carrying stale early ANALYZE stats, then verify drift-free read + writable upgrade.
    with closing(sqlite3.connect(path)) as raw:
        raw.execute('DROP INDEX IF EXISTS idx_state_meta_local_lineage')
        raw.execute('ANALYZE')
        raw.executemany(
            'INSERT INTO state_meta(key,value) VALUES(?,?)',
            [
                (f'{POLICY_PREFIX}bulk-{i}', json.dumps({'session_id': f's-{i}', 'lineage': [f's-{i}']}))
                for i in range(200)
            ],
        )
        raw.commit()

    assert open_store_admin(path).schema_drift_reason() is None
    with open_persistence_reader(path, check_drift=True) as reader:
        reader.ready()

    with closing(StoreHolder(path)) as upgraded:
        with upgraded._read_ctx() as reader:
            result, plan = _lineage_query_plan(reader)
        assert result == expected
        assert 'idx_state_meta_local_lineage' in plan, plan


def test_local_lineage_index_falls_back_when_policy_prefix_is_overridden(db, monkeypatch):
    assert db._conn is not None
    create_session(db, 'custom-owner', source='cli')
    create_session(db, 'custom-head', source='cli')
    db._conn.execute("UPDATE sessions SET end_reason='session_reset' WHERE id='custom-owner'")
    db._conn.execute(
        'INSERT INTO state_meta(key,value) VALUES(?,?)',
        (
            'custom.policy.v1:custom-owner',
            json.dumps({'session_id': 'custom-owner', 'lineage': ['custom-owner', 'custom-head']}),
        ),
    )
    db._conn.commit()
    monkeypatch.setattr(local_module, 'POLICY_PREFIX', 'custom.policy.v1:')
    with db._read_ctx() as reader:
        assert local_lineage_index(reader) == (
            {'custom-owner'},
            {'custom-head': ('custom-owner', ['custom-owner', 'custom-head'])},
        )
