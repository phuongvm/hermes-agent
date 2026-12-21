"""State-machine, scope-isolation, and concurrency tests for GET /api/profiles/sessions SWR cache (Task 3.3)."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from starlette.testclient import TestClient

from hermes_cli import isolated_scope, profiles as profiles_mod
from hermes_cli.web_routers import profiles as profiles_routes


@pytest.fixture(autouse=True)
def _reset_sessions_swr_caches(monkeypatch):
    monkeypatch.setattr(profiles_routes, "_SIDEBAR_CACHE_TTL_SECONDS", 5.0)
    if hasattr(profiles_routes, "invalidate_profiles_sessions_caches"):
        profiles_routes.invalidate_profiles_sessions_caches()
    yield
    isolated_scope._LAUNCH_PROFILE = None
    if hasattr(profiles_routes, "invalidate_profiles_sessions_caches"):
        profiles_routes.invalidate_profiles_sessions_caches()


@pytest.fixture
def client(tmp_path, monkeypatch, _isolate_hermes_home):
    from hermes_cli.web_server import _SESSION_HEADER_NAME, _SESSION_TOKEN, app
    from hermes_constants import get_hermes_home
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_seed import seed_messages, seed_session

    root = get_hermes_home()
    worker = root / "profiles" / "worker"
    for home in (root, worker):
        home.mkdir(parents=True, exist_ok=True)
        (home / "config.yaml").write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(profiles_mod, "_get_default_hermes_home", lambda: root)
    monkeypatch.setattr(profiles_mod, "_get_profiles_root", lambda: root / "profiles")

    with open_persistence(profile_scope(home=root)) as store:
        seed_session(store, "default-s1", "cli")
        seed_messages(store, "default-s1", {"role": "user", "content": "hello"})
    with open_persistence(profile_scope(home=worker)) as store:
        seed_session(store, "worker-s1", "cli")
        seed_messages(store, "worker-s1", {"role": "user", "content": "world"})

    c = TestClient(app)
    c.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN
    return c


def test_concurrent_profiles_sessions_burst_executes_single_scan_and_returns_defensive_copies(
    client, monkeypatch
):
    scans = []
    scans_lock = threading.Lock()
    entered = threading.Event()
    release = threading.Event()
    start_barrier = threading.Barrier(8)
    real_targets = profiles_routes._profile_targets

    def counting_targets(label):
        if label == "GET /api/profiles/sessions":
            with scans_lock:
                scans.append(1)
            entered.set()
            assert release.wait(timeout=3.0)
        return real_targets(label)

    monkeypatch.setattr(profiles_routes, "_profile_targets", counting_targets)

    def _poll():
        start_barrier.wait(timeout=3.0)
        return client.get("/api/profiles/sessions?limit=20&offset=0&profile=all")

    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            futs = [pool.submit(_poll) for _ in range(8)]
            assert entered.wait(timeout=2.0)
            time.sleep(0)
            release.set()
            responses = [f.result(timeout=5.0) for f in futs]
    finally:
        release.set()

    assert all(r.status_code == 200 for r in responses)
    assert len(scans) == 1
    bodies = [r.json() for r in responses]
    assert {row["id"] for row in bodies[0]["sessions"]} == {"default-s1", "worker-s1"}

    # Mutate returned dict in-process via direct endpoint call to verify defensive copy isolation
    import asyncio

    direct_1 = asyncio.run(profiles_routes.get_profiles_sessions(limit=20, offset=0, profile="all"))
    direct_1["sessions"][0]["id"] = "mutated-id"
    direct_2 = asyncio.run(profiles_routes.get_profiles_sessions(limit=20, offset=0, profile="all"))
    assert {row["id"] for row in direct_2["sessions"]} == {"default-s1", "worker-s1"}
    assert len(scans) == 1


def test_stale_profiles_sessions_serves_within_soft_deadline_and_evicts_after_max_stale(
    client, monkeypatch
):
    now = [1000.0]
    scans = []
    refresh_entered = threading.Event()
    refresh_release = threading.Event()
    real_targets = profiles_routes._profile_targets

    def timed_targets(label):
        if label == "GET /api/profiles/sessions":
            scans.append(1)
            if len(scans) == 2:
                refresh_entered.set()
                assert refresh_release.wait(timeout=3.0)
        return real_targets(label)

    monkeypatch.setattr(profiles_routes, "_profile_targets", timed_targets)
    monkeypatch.setattr(profiles_routes.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(profiles_routes, "_SIDEBAR_SWR_SOFT_DEADLINE_S", 0.08)

    try:
        first = client.get("/api/profiles/sessions?limit=20&offset=0&profile=all")
        assert first.status_code == 200
        assert len(scans) == 1

        # Stale hit (5.0 < 8.0 <= 30.0): returns prior snapshot within soft deadline
        now[0] = 1008.0
        t0 = time.perf_counter()
        stale = client.get("/api/profiles/sessions?limit=20&offset=0&profile=all")
        elapsed = time.perf_counter() - t0
        assert stale.status_code == 200
        assert elapsed < 0.35
        assert refresh_entered.wait(timeout=1.0)
        assert len(scans) == 2

        # Release background refresh worker and wait for it to store at ts=1008.0
        refresh_release.set()
        assert profiles_routes._PROFILES_SESSIONS_SWR_CACHE.wait_idle(timeout_s=2.0)

        # Past max_stale_s (1008.0 + 31.0 = 1039.0 > 30.0): evicted -> cold scan #3
        now[0] = 1039.0
        after_evict = client.get("/api/profiles/sessions?limit=20&offset=0&profile=all")
        assert after_evict.status_code == 200
        assert len(scans) == 3
    finally:
        refresh_release.set()


def test_profiles_sessions_isolates_launch_profile_scope_and_returns_504_on_cold_timeout(
    client, monkeypatch
):
    # Warm cache with unscoped all-profiles response
    unscoped = client.get("/api/profiles/sessions?limit=20&offset=0&profile=all").json()
    assert {row["id"] for row in unscoped["sessions"]} == {"default-s1", "worker-s1"}

    # Switching isolated_launch_profile must NOT reuse unscoped cache entry
    monkeypatch.setattr(isolated_scope, "_LAUNCH_PROFILE", "worker")
    scoped = client.get("/api/profiles/sessions?limit=20&offset=0&profile=all").json()
    assert {row["id"] for row in scoped["sessions"]} == {"worker-s1"}

    # Cold timeout returns HTTP 504 instead of hanging for 60s
    profiles_routes.invalidate_profiles_sessions_caches()
    release = threading.Event()
    real_targets = profiles_routes._profile_targets

    def hung_targets(label):
        if label == "GET /api/profiles/sessions":
            release.wait(timeout=2.0)
        return real_targets(label)

    monkeypatch.setattr(profiles_routes, "_profile_targets", hung_targets)
    monkeypatch.setattr(profiles_routes, "_SIDEBAR_COLD_TIMEOUT_S", 0.08)
    try:
        timed_out = client.get("/api/profiles/sessions?limit=20&offset=0&profile=all")
        assert timed_out.status_code == 504
    finally:
        release.set()
