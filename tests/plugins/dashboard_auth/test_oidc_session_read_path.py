"""Regression tests for read-only OIDCSessionStore.verify() connection path (ISS-06 Cluster A)."""

from __future__ import annotations

from pathlib import Path
import sqlite3

import pytest

from hermes_cli.dashboard_auth import ProviderError, Session
from plugins.dashboard_auth.self_hosted import sessions as session_module
from plugins.dashboard_auth.self_hosted.sessions import ACCESS_PREFIX, OIDCSessionStore


def _sample_identity() -> Session:
    return Session(
        user_id="user-oidc-1",
        email="user@example.com",
        display_name="OIDC User",
        org_id="org-1",
        provider="self-hosted",
        expires_at=0,
        access_token="",
        refresh_token="",
    )


def test_steady_state_verify_skips_mkdir_touch_ddl_and_caches_tracking_path(tmp_path, monkeypatch):
    nested_dir = tmp_path / "sessions" / "nested"
    nested_dir.mkdir(parents=True)
    db_path = nested_dir / ".." / "oidc.db"
    writer_store = OIDCSessionStore(
        db_path,
        issuer="https://idp.example.com",
        client_id="hermes-dashboard",
        ttl_seconds=86400,
    )
    issued = writer_store.issue(_sample_identity())

    # Fresh reader store instance to prove tracking_path is resolved once and cached on the instance.
    store = OIDCSessionStore(
        db_path,
        issuer="https://idp.example.com",
        client_id="hermes-dashboard",
        ttl_seconds=86400,
    )

    mkdir_calls: list[Path] = []
    touch_calls: list[Path] = []
    tracking_paths: list[object] = []
    statements: list[str] = []
    resolve_calls: list[Path] = []

    real_mkdir = Path.mkdir
    real_touch = Path.touch
    real_resolve = Path.resolve
    real_connect_tracked = session_module.connect_tracked
    canonical_db = real_resolve(db_path)

    def spy_mkdir(self: Path, *args, **kwargs):
        if self in (db_path.parent, canonical_db.parent):
            mkdir_calls.append(self)
        return real_mkdir(self, *args, **kwargs)

    def spy_touch(self: Path, *args, **kwargs):
        if self in (db_path, canonical_db):
            touch_calls.append(self)
        return real_touch(self, *args, **kwargs)

    def spy_resolve(self: Path, *args, **kwargs):
        if str(self) == str(db_path):
            resolve_calls.append(self)
        return real_resolve(self, *args, **kwargs)

    def spy_connect_tracked(path, *args, **kwargs):
        tracking_paths.append(kwargs.get("tracking_path"))
        conn = real_connect_tracked(path, *args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(Path, "mkdir", spy_mkdir)
    monkeypatch.setattr(Path, "touch", spy_touch)
    monkeypatch.setattr(Path, "resolve", spy_resolve)
    monkeypatch.setattr(session_module, "connect_tracked", spy_connect_tracked)

    first = store.verify(issued.access_token)
    second = store.verify(issued.access_token)

    assert first is not None and first.user_id == "user-oidc-1"
    assert second is not None and second.user_id == "user-oidc-1"
    assert mkdir_calls == [], f"verify() must not invoke Path.mkdir on steady-state reads: {mkdir_calls}"
    assert touch_calls == [], f"verify() must not invoke Path.touch on steady-state reads: {touch_calls}"

    upper_sql = "\n".join(s.upper() for s in statements)
    assert "CREATE TABLE" not in upper_sql, f"verify() executed DDL statements: {statements}"
    assert "CREATE INDEX" not in upper_sql, f"verify() executed DDL index statements: {statements}"
    assert "PRAGMA DATABASE_LIST" not in upper_sql, f"verify() executed PRAGMA database_list: {statements}"

    expected_tracking = str(canonical_db)
    assert tracking_paths == [expected_tracking, expected_tracking]
    assert len(resolve_calls) == 1, (
        f"store instance must resolve self.path once and cache tracking_path, got {len(resolve_calls)} resolves"
    )

    # Re-pointing store.path invalidates the cached tracking_path rather than pinning the old path.
    other_db = tmp_path / "sessions" / "other.db"
    other_store = OIDCSessionStore(
        other_db,
        issuer="https://idp.example.com",
        client_id="hermes-dashboard",
        ttl_seconds=86400,
    )
    other_issued = other_store.issue(_sample_identity())
    store.path = other_db
    repointed = store.verify(other_issued.access_token)
    assert repointed is not None and repointed.user_id == "user-oidc-1"
    assert tracking_paths[-1] == str(real_resolve(other_db))


def test_missing_or_empty_uninitialized_db_returns_none_without_creating_files_or_tables(tmp_path):
    missing_db = tmp_path / "absent-dir" / "oidc.db"
    missing_store = OIDCSessionStore(
        missing_db,
        issuer="https://idp.example.com",
        client_id="hermes-dashboard",
        ttl_seconds=86400,
    )
    assert missing_store.verify(ACCESS_PREFIX + "nonexistent") is None
    assert not missing_db.exists()
    assert not missing_db.parent.exists()

    empty_db = tmp_path / "empty.db"
    empty_db.write_bytes(b"")
    empty_store = OIDCSessionStore(
        empty_db,
        issuer="https://idp.example.com",
        client_id="hermes-dashboard",
        ttl_seconds=86400,
    )
    assert empty_store.verify(ACCESS_PREFIX + "uninitialized") is None
    assert empty_db.stat().st_size == 0


@pytest.mark.parametrize(
    "exc",
    [
        sqlite3.OperationalError("database is locked"),
        sqlite3.DatabaseError("database disk image is malformed"),
        OSError("input/output error"),
    ],
)
def test_sqlite_lock_or_io_error_raises_provider_error(tmp_path, monkeypatch, exc):
    db_path = tmp_path / "oidc.db"
    store = OIDCSessionStore(
        db_path,
        issuer="https://idp.example.com",
        client_id="hermes-dashboard",
        ttl_seconds=86400,
    )
    issued = store.issue(_sample_identity())

    def broken_connect(*_args, **_kwargs):
        raise exc

    monkeypatch.setattr(session_module, "connect_tracked", broken_connect)
    with pytest.raises(ProviderError, match="OIDC application session store unavailable"):
        store.verify(issued.access_token)
