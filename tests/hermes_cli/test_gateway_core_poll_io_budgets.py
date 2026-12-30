"""TDD regression & I/O budget tests for core Gateway polling routes:
1. cron/jobs.py::_parse_jobs_file Windows PermissionError retry (5x, 10-50ms) &
   hermes_cli/web_server_cron.py::_call_cron_for_profile list_jobs stat+TTL cache (5s TTL, invalidated on _mutate_cron_for_profile).
2. hermes_cli/web_routers/status.py::probe_state_db_status 10s TTL cache + singleflight when now is None.
3. hermes_cli/web_routers/_session_list_cache.py::_sidebar_state_db_fingerprint 2.0s monotonic WAL-only probe coalescing.
"""

from __future__ import annotations

import builtins
import io
import json
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from cron import executions as cron_executions
from cron import jobs as cron_jobs
from hermes_cli import profiles as profiles_mod
from hermes_cli import web_server_cron
from hermes_cli.web_routers import _session_list_cache as session_list_cache
from hermes_cli.web_routers import profiles as profiles_routes
from hermes_cli.web_routers import status as status_router


# ---------------------------------------------------------------------------
# Slice 1A: cron/jobs.py::_parse_jobs_file PermissionError retry (5x, 10-50ms)
# ---------------------------------------------------------------------------


def test_parse_jobs_file_retries_permission_error_up_to_5_times_with_10_to_50ms_backoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs_file = tmp_path / "jobs.json"
    payload = {"jobs": [{"id": "job-1", "name": "Test Job", "prompt": "hi"}]}
    jobs_file.write_text(json.dumps(payload), encoding="utf-8")

    real_open = builtins.open
    attempts = 0
    sleeps: list[float] = []

    def flaky_open(file: Any, *args: Any, **kwargs: Any):
        nonlocal attempts
        if Path(file) == jobs_file:
            attempts += 1
            if attempts <= 5:
                raise PermissionError(13, "Access is denied", str(jobs_file))
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", flaky_open)
    monkeypatch.setattr(cron_jobs.time, "sleep", lambda s: sleeps.append(float(s)))

    data, used_fallback = cron_jobs._parse_jobs_file(jobs_file)
    assert used_fallback is False
    assert data == payload
    assert attempts == 6  # 1 initial + 5 retries
    assert len(sleeps) == 5
    assert all(0.010 <= delay <= 0.050 for delay in sleeps), f"Delays out of 10-50ms budget: {sleeps}"


def test_parse_jobs_file_reraises_permission_error_after_5_retries_exhausted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jobs_file = tmp_path / "jobs.json"
    jobs_file.write_text('{"jobs": []}', encoding="utf-8")

    attempts = 0
    sleeps: list[float] = []
    real_open = builtins.open

    def always_denied(file: Any, *args: Any, **kwargs: Any):
        nonlocal attempts
        if Path(file) == jobs_file:
            attempts += 1
            raise PermissionError(13, "Sharing violation", str(jobs_file))
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", always_denied)
    monkeypatch.setattr(cron_jobs.time, "sleep", lambda s: sleeps.append(float(s)))

    with pytest.raises(PermissionError):
        cron_jobs._parse_jobs_file(jobs_file)

    assert attempts == 6  # 1 initial + 5 retries
    assert len(sleeps) == 5
    assert all(0.010 <= delay <= 0.050 for delay in sleeps), f"Delays out of 10-50ms budget: {sleeps}"


# ---------------------------------------------------------------------------
# Slice 1B: web_server_cron.py::_call_cron_for_profile list_jobs cache
# ---------------------------------------------------------------------------


@pytest.fixture()
def isolated_cron_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    default_home = tmp_path / ".hermes"
    profiles_root = default_home / "profiles"
    (default_home / "cron").mkdir(parents=True, exist_ok=True)
    (default_home / "config.yaml").write_text("model: test-model\n", encoding="utf-8")
    monkeypatch.setattr(profiles_mod, "_get_default_hermes_home", lambda: default_home)
    monkeypatch.setattr(profiles_mod, "_get_profiles_root", lambda: profiles_root)
    monkeypatch.setenv("HERMES_HOME", str(default_home))
    return default_home


def test_call_cron_for_profile_caches_list_jobs_by_stat_for_5s_and_invalidates_on_mutate_or_stat_change(
    isolated_cron_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    created = web_server_cron._mutate_cron_for_profile(
        "default", "create_job", prompt="hello", schedule="every 1h", name="hourly"
    )
    job_id = created["id"]

    # Touch executions.db + WAL via a real execution record so both files exist on disk.
    with web_server_cron._cron_store_scope(isolated_cron_home):
        exec_rec = cron_executions.create_execution(job_id, source="scheduler")
        assert exec_rec["job_id"] == job_id

    fake_clock = [1000.0]
    monkeypatch.setattr(web_server_cron.time, "monotonic", lambda: fake_clock[0], raising=False)

    list_calls = 0
    real_list_jobs = cron_jobs.list_jobs

    def counted_list_jobs(*args: Any, **kwargs: Any):
        nonlocal list_calls
        list_calls += 1
        return real_list_jobs(*args, **kwargs)

    monkeypatch.setattr(cron_jobs, "list_jobs", counted_list_jobs)

    # 1. Cold poll computes once.
    first = web_server_cron._call_cron_for_profile("default", "list_jobs", True)
    assert len(first) == 1
    assert first[0]["id"] == job_id
    assert list_calls == 1

    # Defensive copy check: mutating caller result must not corrupt cached snapshot.
    first[0]["name"] = "corrupted-in-place"

    # 2. Repeated polls within 5s TTL with unchanged files hit cache (0 list_jobs calls).
    fake_clock[0] = 1004.5
    second = web_server_cron._call_cron_for_profile("default", "list_jobs", True)
    assert list_calls == 1
    assert second[0]["name"] == "hourly"

    # 3. executions.db / -wal stat change invalidates immediately even within 5s TTL.
    with closing(sqlite3.connect(str(isolated_cron_home / "cron" / "executions.db"))) as conn:
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute(
            "UPDATE executions SET status='running', started_at='2026-12-30T00:00:01+00:00' WHERE id=?",
            (exec_rec["id"],),
        )
        conn.commit()
        third = web_server_cron._call_cron_for_profile("default", "list_jobs", True)
        assert list_calls == 2
        assert third[0]["latest_execution"]["status"] == "running"

        # Another poll with unchanged WAL stays cached.
        web_server_cron._call_cron_for_profile("default", "list_jobs", True)
        assert list_calls == 2

    # 4. jobs.json stat change invalidates immediately within 5s TTL.
    jobs_path = isolated_cron_home / "cron" / "jobs.json"
    raw_jobs = json.loads(jobs_path.read_text(encoding="utf-8"))
    raw_jobs["jobs"][0]["name"] = "hourly-edited-on-disk"
    jobs_path.write_text(json.dumps(raw_jobs, indent=2), encoding="utf-8")

    fourth = web_server_cron._call_cron_for_profile("default", "list_jobs", True)
    assert list_calls == 3
    assert fourth[0]["name"] == "hourly-edited-on-disk"

    # 5. _mutate_cron_for_profile explicitly invalidates cache even within 5s TTL.
    web_server_cron._mutate_cron_for_profile("default", "pause_job", job_id)
    fifth = web_server_cron._call_cron_for_profile("default", "list_jobs", True)
    assert list_calls == 4
    assert fifth[0]["state"] == "paused"

    # 6. TTL expiry (> 5.0s) forces refresh even when stats did not change.
    fake_clock[0] = 1010.0
    web_server_cron._call_cron_for_profile("default", "list_jobs", True)
    assert list_calls == 5


# ---------------------------------------------------------------------------
# Slice 2: status.py::probe_state_db_status 10s cache + singleflight (now=None)
# ---------------------------------------------------------------------------


def _seed_minimal_state_db(db_path: Path, *, wall_now: float, active_count: int = 4) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(db_path))) as conn:
        conn.executescript(
            """
            CREATE TABLE state_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY,
                started_at REAL NOT NULL,
                ended_at REAL,
                parent_session_id TEXT,
                last_activity_at REAL,
                hidden INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        conn.execute("INSERT INTO state_meta (key, value) VALUES ('fts_rebuild_high_water', '100')")
        conn.execute("INSERT INTO state_meta (key, value) VALUES ('fts_rebuild_progress', '25')")
        for idx in range(active_count):
            conn.execute(
                "INSERT INTO sessions (id, started_at, ended_at, parent_session_id, last_activity_at, hidden) "
                "VALUES (?, ?, NULL, NULL, ?, 0)",
                (f"sess-{idx}", wall_now - 60.0, wall_now - 10.0),
            )
        conn.commit()


def test_probe_state_db_status_singleflight_coalesces_concurrent_calls_when_now_is_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    status_router._reset_status_snapshot_cache()
    db_path = tmp_path / "state.db"
    _seed_minimal_state_db(db_path, wall_now=time.time(), active_count=4)

    real_connect = sqlite3.connect
    connect_lock = threading.Lock()
    connect_calls = 0
    entered = threading.Event()
    release = threading.Event()
    barrier = threading.Barrier(8)

    def gated_connect(database: Any, *args: Any, **kwargs: Any):
        nonlocal connect_calls
        with connect_lock:
            connect_calls += 1
            first = connect_calls == 1
        conn = real_connect(database, *args, **kwargs)
        if first:
            entered.set()
            assert release.wait(timeout=3.0)
        return conn

    monkeypatch.setattr(status_router.sqlite3, "connect", gated_connect)

    def _worker():
        barrier.wait(timeout=3.0)
        return status_router.probe_state_db_status(db_path)

    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(_worker) for _ in range(8)]
            assert entered.wait(timeout=3.0)
            time.sleep(0.03)  # Let remaining threads hit the in-flight lock/waiter
            release.set()
            results = [f.result(timeout=5.0) for f in futures]
    finally:
        release.set()

    assert connect_calls == 1, f"Expected singleflight 1 sqlite3.connect call, got {connect_calls}"
    assert all(r["active_sessions"] == 4 for r in results)
    assert all(r["storage_component"] == {"status": "ok"} for r in results)
    assert all(
        r["fts_rebuild"] == {"pending": True, "total": 100, "indexed": 25, "percent": 25}
        for r in results
    )

    # Mutating one caller's result must not poison the cached snapshot.
    results[0]["active_sessions"] = 999
    results[0]["storage_component"]["status"] = "corrupted_by_caller"
    warm = status_router.probe_state_db_status(db_path)
    assert connect_calls == 1
    assert warm["active_sessions"] == 4
    assert warm["storage_component"] == {"status": "ok"}


def test_probe_state_db_status_caches_for_10s_ttl_bypasses_when_now_given_and_leaks_no_handles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    status_router._reset_status_snapshot_cache()
    db_path = tmp_path / "state.db"
    wall_now = time.time()
    _seed_minimal_state_db(db_path, wall_now=wall_now, active_count=3)

    mono_clock = [500.0]
    monkeypatch.setattr(status_router.time, "monotonic", lambda: mono_clock[0])

    real_connect = sqlite3.connect
    ro_connects = 0

    def spy_connect(database: Any, *args: Any, **kwargs: Any):
        nonlocal ro_connects
        if "mode=ro" in str(database):
            ro_connects += 1
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(status_router.sqlite3, "connect", spy_connect)

    # 1. Cold probe (now=None) opens 1 read-only connection and caches for _STATUS_ACTIVE_SESSIONS_TTL (10s).
    res1 = status_router.probe_state_db_status(db_path)
    assert res1["active_sessions"] == 3
    assert ro_connects == 1

    # Add another active session row on disk while still inside the 10s TTL window.
    with closing(real_connect(str(db_path))) as writer:
        writer.execute(
            "INSERT INTO sessions (id, started_at, ended_at, parent_session_id, last_activity_at, hidden) "
            "VALUES ('sess-extra', ?, NULL, NULL, ?, 0)",
            (wall_now - 20.0, wall_now - 5.0),
        )
        writer.commit()

    # 2. Within 10s TTL (9.9s elapsed): now=None hits cache with 0 read-only SQLite opens.
    mono_clock[0] = 500.0 + status_router._STATUS_ACTIVE_SESSIONS_TTL - 0.1
    res_cached = status_router.probe_state_db_status(db_path)
    assert ro_connects == 1
    assert res_cached["active_sessions"] == 3

    # 3. Explicit `now` bypasses the cache immediately.
    res_explicit = status_router.probe_state_db_status(db_path, now=wall_now)
    assert ro_connects == 2
    assert res_explicit["active_sessions"] == 4

    # 4. Past 10s TTL: now=None re-probes once and refreshes cache to 4.
    mono_clock[0] = 500.0 + status_router._STATUS_ACTIVE_SESSIONS_TTL + 0.1
    res_refreshed = status_router.probe_state_db_status(db_path)
    assert ro_connects == 3
    assert res_refreshed["active_sessions"] == 4

    # 5. Windows handle-leak proof: state.db unlinks cleanly with zero WinError 32.
    monkeypatch.setattr(status_router.sqlite3, "connect", real_connect)
    db_path.unlink()
    assert not db_path.exists()


# ---------------------------------------------------------------------------
# Slice 3: _session_list_cache.py::_sidebar_state_db_fingerprint 2.0s WAL coalescing
# ---------------------------------------------------------------------------


def _seed_revision_tracked_wal_db(db_path: Path) -> sqlite3.Connection:
    """Create a WAL-mode state.db with sessions_list_revision trigger and keep writer open (no autocheckpoint)."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    writer = sqlite3.connect(str(db_path))
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("PRAGMA wal_autocheckpoint=0")
    writer.executescript(
        """
        CREATE TABLE state_meta (key TEXT PRIMARY KEY, value TEXT);
        INSERT INTO state_meta (key, value) VALUES ('sessions_list_revision', '1');
        CREATE TABLE sessions (id TEXT PRIMARY KEY, title TEXT);
        CREATE TABLE heartbeats (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL);
        CREATE TRIGGER sessions_list_revision_update
        AFTER UPDATE ON sessions
        BEGIN
            UPDATE state_meta
               SET value = CAST(COALESCE(CAST(value AS INTEGER), 0) + 1 AS TEXT)
             WHERE key = 'sessions_list_revision';
        END;
        INSERT INTO sessions (id, title) VALUES ('s1', 'Initial');
        """
    )
    writer.commit()
    return writer


def test_sidebar_state_db_fingerprint_coalesces_wal_only_probes_for_2s_and_resets_on_clear(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session_list_cache.clear_session_list_caches()
    db_path = tmp_path / "state.db"
    writer = _seed_revision_tracked_wal_db(db_path)
    try:
        mono_clock = [100.0]
        monkeypatch.setattr(session_list_cache.time, "monotonic", lambda: mono_clock[0], raising=False)

        probe_calls = 0
        real_connect_tracked = session_list_cache.connect_tracked

        def counted_connect_tracked(*args: Any, **kwargs: Any):
            nonlocal probe_calls
            probe_calls += 1
            return real_connect_tracked(*args, **kwargs)

        monkeypatch.setattr(session_list_cache, "connect_tracked", counted_connect_tracked)

        # 1. Cold fingerprint check probes state_meta['sessions_list_revision'] once.
        fp1 = session_list_cache._sidebar_state_db_fingerprint(db_path)
        assert fp1[-2:] == ("rev", 1)
        assert probe_calls == 1

        raw_before = profiles_routes._sidebar_db_fingerprint(db_path)

        # 2. WAL-only writes at t=100.5s and t=101.9s (< 2.0s monotonic): must coalesce to 0 SQLite probes.
        writer.execute("INSERT INTO heartbeats (ts) VALUES (1.0)")
        writer.commit()
        raw_mid = profiles_routes._sidebar_db_fingerprint(db_path)
        assert raw_mid[0] == raw_before[0] and raw_mid[1] != raw_before[1], "Expected WAL-only stat change"

        mono_clock[0] = 100.5
        assert session_list_cache._sidebar_state_db_fingerprint(db_path) == fp1
        assert probe_calls == 1

        writer.execute("UPDATE sessions SET title = 'Updated-In-WAL' WHERE id = 's1'")
        writer.commit()
        mono_clock[0] = 101.9
        assert session_list_cache._sidebar_state_db_fingerprint(db_path) == fp1
        assert probe_calls == 1, "WAL-only changes within 2.0s monotonic must perform 0 SQLite opens"

        # 3. Past 2.0s monotonic (t=102.05s): WAL-only change triggers 1 fresh probe and observes rev=2.
        mono_clock[0] = 102.05
        fp2 = session_list_cache._sidebar_state_db_fingerprint(db_path)
        assert fp2[-2:] == ("rev", 2)
        assert probe_calls == 2

        # 4. clear_session_list_caches() resets the 2.0s monotonic window immediately.
        writer.execute("UPDATE sessions SET title = 'Updated-After-Clear' WHERE id = 's1'")
        writer.commit()
        mono_clock[0] = 102.2  # Only 0.15s after last probe (< 2.0s)
        session_list_cache.clear_session_list_caches()
        fp3 = session_list_cache._sidebar_state_db_fingerprint(db_path)
        assert fp3[-2:] == ("rev", 3)
        assert probe_calls == 3

        # 5. Main state.db stat change (checkpoint writing main DB file) bypasses 2.0s WAL-only coalescing.
        writer.execute("UPDATE sessions SET title = 'Checkpointed' WHERE id = 's1'")
        writer.commit()
        raw_pre_ckpt = profiles_routes._sidebar_db_fingerprint(db_path)
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        raw_post_ckpt = profiles_routes._sidebar_db_fingerprint(db_path)
        assert raw_post_ckpt[0] != raw_pre_ckpt[0], "Checkpoint must mutate main state.db stat"

        mono_clock[0] = 102.4  # Still < 2.0s since probe #3
        fp4 = session_list_cache._sidebar_state_db_fingerprint(db_path)
        assert fp4[-2:] == ("rev", 4)
        assert probe_calls == 4
    finally:
        writer.close()

    # Windows handle-leak proof: closed writer + closed read-only probes allow immediate unlink.
    db_path.unlink()
    assert not db_path.exists()


# ---------------------------------------------------------------------------
# End-to-End 3-Route Gateway Poll I/O Budget Proof (/api/cron/jobs, /api/status, /api/profiles/sessions/sidebar)
# ---------------------------------------------------------------------------


def _get_process_read_ops() -> Optional[int]:
    """Return Windows kernel IO_COUNTERS.ReadOperationCount for the current process, or None on POSIX."""
    import ctypes
    import os

    if os.name != "nt":
        return None

    class _IoCounters(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_ulonglong),
            ("WriteOperationCount", ctypes.c_ulonglong),
            ("OtherOperationCount", ctypes.c_ulonglong),
            ("ReadTransferCount", ctypes.c_ulonglong),
            ("WriteTransferCount", ctypes.c_ulonglong),
            ("OtherTransferCount", ctypes.c_ulonglong),
        ]

    counters = _IoCounters()
    handle = ctypes.windll.kernel32.GetCurrentProcess()
    ok = ctypes.windll.kernel32.GetProcessIoCounters(handle, ctypes.byref(counters))
    return int(counters.ReadOperationCount) if ok else None


def test_e2e_three_core_gateway_routes_warm_poll_eliminates_sqlite_opens_and_read_ops(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    from starlette.testclient import TestClient
    import gateway.status as _gw_status
    import hermes_cli.config as _cli_config
    import hermes_cli.web_server_gateway as _ws_gateway
    from hermes_cli.web_server import _SESSION_HEADER_NAME, _SESSION_TOKEN, app
    import hermes_constants
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_holder import raw_holder
    from tests.fixtures.storage_seed import seed_messages, seed_session

    default_home = hermes_constants.get_hermes_home()
    profiles_root = default_home / "profiles"
    worker_home = profiles_root / "worker"
    for home in (default_home, worker_home):
        (home / "cron").mkdir(parents=True, exist_ok=True)
        (home / "config.yaml").write_text("model: test-model\ngateway:\n  platforms: {}\n", encoding="utf-8")

    current_pid = os.getpid()
    (default_home / "gateway_state.json").write_text(
        json.dumps(
            {
                "gateway_state": "running",
                "pid": current_pid,
                "start_time": 100.0,
                "updated_at": "2026-12-30T00:00:00+00:00",
                "platforms": {},
                "active_agents": 1,
            }
        ),
        encoding="utf-8",
    )
    (default_home / "gateway.pid").write_text(f"{current_pid}\n", encoding="utf-8")

    monkeypatch.setattr(profiles_mod, "_get_default_hermes_home", lambda: default_home)
    monkeypatch.setattr(profiles_mod, "_get_profiles_root", lambda: profiles_root)
    monkeypatch.setattr(profiles_routes, "_SIDEBAR_CACHE_TTL_SECONDS", 5.0)
    monkeypatch.setattr(_cli_config, "get_hermes_home", lambda: default_home)
    monkeypatch.setattr(_cli_config, "get_config_path", lambda: default_home / "config.yaml")
    monkeypatch.setattr(_cli_config, "get_env_path", lambda: default_home / ".env")
    monkeypatch.setattr(status_router, "get_hermes_home", lambda: default_home)
    monkeypatch.setattr(status_router, "get_config_path", lambda: default_home / "config.yaml")
    monkeypatch.setattr(status_router, "get_env_path", lambda: default_home / ".env")
    monkeypatch.setattr(_gw_status, "get_running_pid_cached", lambda *a, **kw: current_pid)
    monkeypatch.setattr(
        _ws_gateway,
        "_collect_profile_gateway_topology_cached",
        lambda: {
            "profiles": ["default", "worker"],
            "parked_profiles": [],
            "gateway_mode": "multiplex",
            "multiplex_standalone_reason": None,
            "gateways": [{"profile": "default", "ports": {}}],
            "profile_platforms": {},
        },
    )

    web_server_cron._invalidate_cron_list_jobs_cache()
    status_router._reset_status_snapshot_cache()
    profiles_routes.invalidate_profiles_sessions_caches()

    # Seed cron jobs + execution rows in both profiles.
    for prof_name, prof_home in (("default", default_home), ("worker", worker_home)):
        job = web_server_cron._mutate_cron_for_profile(
            prof_name, "create_job", prompt="ping", schedule="every 1h", name=f"job-{prof_name}"
        )
        with web_server_cron._cron_store_scope(prof_home):
            cron_executions.create_execution(job["id"], source="scheduler")

    client = TestClient(app)
    client.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN

    with (
        open_persistence(profile_scope(home=default_home)) as default_store,
        open_persistence(profile_scope(home=worker_home)) as worker_store,
    ):
        holder = raw_holder(default_store)
        holder._execute_write(lambda conn: conn.execute("PRAGMA wal_autocheckpoint=0"))
        seed_session(default_store, "e2e-s1", "desktop", title="Active Chat")
        seed_messages(default_store, "e2e-s1", {"role": "user", "content": "check io"})
        seed_session(worker_store, "e2e-w1", "cli", title="Worker Task")

        # 1. Cold poll across all 3 core Gateway routes primes caches.
        r_cron_cold = client.get("/api/cron/jobs?profile=all")
        r_status_cold = client.get("/api/status")
        r_sidebar_cold = client.get("/api/profiles/sessions/sidebar?recents_profile=all&recents_limit=20")
        assert r_cron_cold.status_code == 200 and len(r_cron_cold.json()) == 2
        assert r_status_cold.status_code == 200 and r_status_cold.json()["gateway_running"] is True
        assert r_sidebar_cold.status_code == 200

        # Simulate background heartbeat WAL noise between polls (< 2.0s monotonic).
        holder._execute_write(
            lambda conn: conn.execute(
                "INSERT OR REPLACE INTO gateway_heartbeats "
                "(backend_id, pid, started_at, last_heartbeat, profile, host) "
                "VALUES ('hb-e2e', 9999, 100.0, 200.0, 'default', 'localhost')"
            )
        )

        # Force StatusSnapshotProvider 3s outer SWR expiry while keeping 10s probe_state_db_status TTL warm.
        status_router.STATUS_SNAPSHOT_PROVIDER.age_entries_for_test(4.0)

        # 2. Warm poll round across all 3 routes must open 0 SQLite connections and stay well under budget.
        sqlite_opens = 0
        real_connect = sqlite3.connect

        def spy_connect(*args: Any, **kwargs: Any):
            nonlocal sqlite_opens
            sqlite_opens += 1
            return real_connect(*args, **kwargs)

        monkeypatch.setattr(sqlite3, "connect", spy_connect)
        read_ops_before = _get_process_read_ops()

        r_cron_warm = client.get("/api/cron/jobs?profile=all")
        r_status_warm = client.get("/api/status")
        r_sidebar_warm = client.get("/api/profiles/sessions/sidebar?recents_profile=all&recents_limit=20")

        read_ops_after = _get_process_read_ops()
        monkeypatch.setattr(sqlite3, "connect", real_connect)

        assert r_cron_warm.status_code == 200 and len(r_cron_warm.json()) == 2
        assert r_status_warm.status_code == 200
        assert r_sidebar_warm.status_code == 200
        assert sqlite_opens == 0, f"Expected 0 SQLite opens across warm 3-route poll, got {sqlite_opens}"
        if read_ops_before is not None and read_ops_after is not None:
            delta_read_ops = read_ops_after - read_ops_before
            assert delta_read_ops < 50, (
                f"Expected warm 3-route poll ReadOps << 50 (down from ~1,840), got {delta_read_ops}"
            )
