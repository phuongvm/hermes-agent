"""Regression tests for Remote Gateway & WebAccess server-side scaling fixes (R1-R4)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from hermes_cli import profiles as profiles_mod
from hermes_cli.web_routers import profiles as profiles_routes
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_holder import raw_holder
from tests.fixtures.storage_seed import seed_messages, seed_session


@pytest.fixture
def isolated_profiles(monkeypatch, _isolate_hermes_home):
    from hermes_constants import get_hermes_home

    default_home = get_hermes_home()
    profiles_root = default_home / "profiles"
    worker_home = profiles_root / "worker"
    for home in (default_home, worker_home):
        home.mkdir(parents=True, exist_ok=True)
        (home / "config.yaml").write_text("{}\n", encoding="utf-8")

    monkeypatch.setattr(profiles_mod, "_get_default_hermes_home", lambda: default_home)
    monkeypatch.setattr(profiles_mod, "_get_profiles_root", lambda: profiles_root)
    monkeypatch.setattr(profiles_routes, "_SIDEBAR_CACHE_TTL_SECONDS", 5.0)
    profiles_routes.invalidate_profiles_sessions_caches()
    yield {"default": default_home, "worker": worker_home}
    profiles_routes.invalidate_profiles_sessions_caches()


@pytest.fixture
def dashboard_client(isolated_profiles):
    from starlette.testclient import TestClient
    from hermes_cli.web_server import _SESSION_HEADER_NAME, _SESSION_TOKEN, app

    http = TestClient(app)
    http.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN
    return http


class TestR1SidebarWalNoiseFingerprint:
    """R1: Non-session WAL writes must not thrash sidebar cache; session writes invalidate immediately."""

    def test_wal_heartbeat_noise_keeps_sidebar_cached_while_session_write_invalidates(
        self, dashboard_client, isolated_profiles, monkeypatch
    ):
        default_home: Path = isolated_profiles["default"]
        db_path = default_home / "state.db"

        from hermes_cli.web_routers import _session_list_cache

        real_mono = _session_list_cache.time.monotonic
        mono_offset = [0.0]
        monkeypatch.setattr(
            _session_list_cache.time, "monotonic", lambda: real_mono() + mono_offset[0]
        )

        reads = 0
        real_read = profiles_routes._read_profile_db

        def counting_read(*args, **kwargs):
            nonlocal reads
            reads += 1
            return real_read(*args, **kwargs)

        monkeypatch.setattr(profiles_routes, "_read_profile_db", counting_read)

        with open_persistence(profile_scope(home=default_home)) as store:
            holder = raw_holder(store)
            holder._execute_write(lambda conn: conn.execute("PRAGMA wal_autocheckpoint=0"))
            seed_session(store, "r1-s1", "desktop", title="Initial")
            seed_messages(store, "r1-s1", {"role": "user", "content": "hello"})

            first = dashboard_client.get(
                "/api/profiles/sessions/sidebar",
                params={"recents_profile": "default", "recents_limit": 20},
            )
            assert first.status_code == 200
            assert [s["id"] for s in first.json()["recents"]["sessions"]] == ["r1-s1"]
            assert reads == 1

            wal_path = Path(f"{db_path}-wal")
            raw_before = profiles_routes._sidebar_db_fingerprint(db_path)

            # Non-session WAL writes: gateway_heartbeats + non-projected last_activity_at heartbeat
            holder._execute_write(
                lambda conn: conn.execute(
                    "INSERT OR REPLACE INTO gateway_heartbeats "
                    "(backend_id, pid, started_at, last_heartbeat, profile, host) "
                    "VALUES ('hb-1', 1234, 100.0, 200.0, 'default', 'localhost')"
                )
            )
            holder._execute_write(
                lambda conn: conn.execute(
                    "UPDATE sessions SET last_activity_at = 999.0 WHERE id = 'r1-s1'"
                )
            )
            assert wal_path.exists() and wal_path.stat().st_size > 0
            raw_after = profiles_routes._sidebar_db_fingerprint(db_path)
            assert raw_after != raw_before, "WAL file stat must have changed"

            # Sidebar poll must NOT re-scan state.db on non-session WAL noise (even past 2.0s WAL coalesce)
            mono_offset[0] += 2.5
            second = dashboard_client.get(
                "/api/profiles/sessions/sidebar",
                params={"recents_profile": "default", "recents_limit": 20},
            )
            assert second.status_code == 200
            assert reads == 1, "non-session WAL write must not invalidate sidebar cache"

            # Unchanged file must also perform 0 SQLite opens on repeated fingerprint checks
            from hermes_cli.web_routers._session_list_cache import _sidebar_state_db_fingerprint

            fp_once = _sidebar_state_db_fingerprint(db_path)
            sqlite_opens = 0
            real_connect = sqlite3.connect

            def counting_connect(*args, **kwargs):
                nonlocal sqlite_opens
                sqlite_opens += 1
                return real_connect(*args, **kwargs)

            monkeypatch.setattr(sqlite3, "connect", counting_connect)
            assert _sidebar_state_db_fingerprint(db_path) == fp_once
            assert sqlite_opens == 0, "memoized raw_fp must perform 0 SQLite opens"
            monkeypatch.setattr(sqlite3, "connect", real_connect)

            # Real session mutation (rename / new session) bumps sessions_list_revision -> invalidates past 2.0s WAL coalesce
            store.sessions.set_title("r1-s1", "Renamed")
            mono_offset[0] += 2.5
            third = dashboard_client.get(
                "/api/profiles/sessions/sidebar",
                params={"recents_profile": "default", "recents_limit": 20},
            )
            assert third.status_code == 200
            assert third.json()["recents"]["sessions"][0]["title"] == "Renamed"
            assert reads == 2


class TestR2PrUrlHitsRevisionCache:
    """R2: Per-session transcript_revision PR-hit cache + per-profile pull-requests cache."""

    def test_find_pr_url_hits_skips_messages_scan_when_unchanged_and_rescans_changed(
        self, tmp_path
    ):
        import json as _json
        from persistence.core.identity import SessionId

        home = tmp_path / "pr_home"
        home.mkdir(parents=True)
        pr_10 = _json.dumps({"output": "https://github.com/org/repo/pull/10"})
        pr_22 = _json.dumps({"output": "https://github.com/org/repo/pull/22"})
        pr_33 = _json.dumps({"output": "https://github.com/org/repo/pull/33"})

        with open_persistence(profile_scope(home=home)) as store:
            seed_session(store, "s-zero", "cli")
            seed_session(store, "s-pr", "cli")
            seed_messages(store, "s-zero", {"role": "tool", "content": "plain tool output", "tool_call_id": "c0"})
            seed_messages(store, "s-pr", {"role": "tool", "content": pr_10, "tool_call_id": "c1"})

            first_hits = store.messages.find_pr_url_hits([SessionId("s-zero"), SessionId("s-pr")])
            assert [(str(h.session_id), h.content) for h in first_hits] == [("s-pr", pr_10)]

            # Trace all active & pooled connections on holder to prove 0 `FROM messages` scans on cache hit
            holder = raw_holder(store)
            traced: list[str] = []
            conns = [holder._conn]
            while not holder._read_pool.empty():
                conns.append(holder._read_pool.get_nowait())
            for c in conns[1:]:
                holder._read_pool.put_nowait(c)
            for c in conns:
                if c is not None:
                    c.set_trace_callback(traced.append)

            try:
                cached_hits = store.messages.find_pr_url_hits([SessionId("s-zero"), SessionId("s-pr")])
                assert [(str(h.session_id), h.content) for h in cached_hits] == [("s-pr", pr_10)]
                msg_scans = [s for s in traced if "FROM messages" in s]
                assert msg_scans == [], f"expected 0 messages table scans on cache hit, got: {msg_scans}"

                # Append new tool PR message to s-zero -> rescans ONLY s-zero, preserves msg_id ASC order
                seed_messages(store, "s-zero", {"role": "tool", "content": pr_22, "tool_call_id": "c2"})
                traced.clear()
                after_append = store.messages.find_pr_url_hits([SessionId("s-zero"), SessionId("s-pr")])
                assert [(str(h.session_id), h.content) for h in after_append] == [
                    ("s-pr", pr_10),
                    ("s-zero", pr_22),
                ]
                append_msg_scans = [s for s in traced if "FROM messages" in s and "SELECT" in s.upper()]
                assert len(append_msg_scans) == 1
                assert "s-pr" not in append_msg_scans[0], "unchanged s-pr must not be rescanned"

                # In-place UPDATE of tool content bumps transcript_revision without changing message_count
                holder._execute_write(
                    lambda conn: conn.execute(
                        "UPDATE messages SET content = ? WHERE session_id = 's-pr' AND role = 'tool'",
                        (pr_33,),
                    )
                )
                traced.clear()
                after_rewrite = store.messages.find_pr_url_hits([SessionId("s-zero"), SessionId("s-pr")])
                assert [(str(h.session_id), h.content) for h in after_rewrite] == [
                    ("s-pr", pr_33),
                    ("s-zero", pr_22),
                ]
            finally:
                for c in conns:
                    if c is not None:
                        c.set_trace_callback(None)

    def test_pull_requests_route_skips_idle_profile_opens_and_rescans_on_new_tool_pr(
        self, dashboard_client, isolated_profiles, monkeypatch
    ):
        import json as _json

        default_home: Path = isolated_profiles["default"]
        worker_home: Path = isolated_profiles["worker"]
        pr_11 = _json.dumps({"output": "https://github.com/org/repo/pull/11"})
        pr_77 = _json.dumps({"output": "https://github.com/org/repo/pull/77"})

        from hermes_cli.web_routers import _session_list_cache

        real_mono = _session_list_cache.time.monotonic
        mono_offset = [0.0]
        monkeypatch.setattr(
            _session_list_cache.time, "monotonic", lambda: real_mono() + mono_offset[0]
        )

        opened: list[str] = []
        real_read = profiles_routes._read_profile_db

        def tracking_read(name, home, errors, fn):
            opened.append(name)
            return real_read(name, home, errors, fn)

        monkeypatch.setattr(profiles_routes, "_read_profile_db", tracking_read)

        with (
            open_persistence(profile_scope(home=default_home)) as default_store,
            open_persistence(profile_scope(home=worker_home)) as worker_store,
        ):
            raw_holder(default_store)._execute_write(
                lambda conn: conn.execute("PRAGMA wal_autocheckpoint=0")
            )
            seed_session(default_store, "pr-idle", "cli")
            seed_messages(default_store, "pr-idle", {"role": "user", "content": "working"})
            seed_session(default_store, "pr-active", "cli")
            seed_messages(
                default_store, "pr-active", {"role": "tool", "content": pr_11, "tool_call_id": "t1"}
            )
            seed_session(worker_store, "worker-idle", "cli")
            seed_messages(worker_store, "worker-idle", {"role": "user", "content": "quiet"})

            wanted = ["pr-idle", "pr-active", "worker-idle"]
            r1 = dashboard_client.post("/api/profiles/sessions/pull-requests", json={"ids": wanted})
            assert r1.status_code == 200
            assert r1.json()["pull_requests"] == {
                "pr-active": {"number": 11, "url": "https://github.com/org/repo/pull/11"}
            }
            assert set(opened) == {"default", "worker"}

            # Non-session WAL write on default + completely idle worker -> 0 store opens
            opened.clear()
            raw_holder(default_store)._execute_write(
                lambda conn: conn.execute(
                    "INSERT OR REPLACE INTO gateway_heartbeats "
                    "(backend_id, pid, started_at, last_heartbeat, profile, host) "
                    "VALUES ('hb-pr', 4321, 10.0, 20.0, 'default', 'localhost')"
                )
            )
            mono_offset[0] += 2.5
            r2 = dashboard_client.post("/api/profiles/sessions/pull-requests", json={"ids": wanted})
            assert r2.status_code == 200
            assert r2.json()["pull_requests"] == {
                "pr-active": {"number": 11, "url": "https://github.com/org/repo/pull/11"}
            }
            assert opened == [], f"expected 0 profile store opens when cached, got {opened}"

            # New tool PR message on default -> opens ONLY default, skips idle worker
            seed_messages(
                default_store, "pr-idle", {"role": "tool", "content": pr_77, "tool_call_id": "t2"}
            )
            mono_offset[0] += 2.5
            r3 = dashboard_client.post("/api/profiles/sessions/pull-requests", json={"ids": wanted})
            assert r3.status_code == 200
            assert r3.json()["pull_requests"] == {
                "pr-active": {"number": 11, "url": "https://github.com/org/repo/pull/11"},
                "pr-idle": {"number": 77, "url": "https://github.com/org/repo/pull/77"},
            }
            assert opened == ["default"]


class TestR3UnanalyzedPartialIndexPlans:
    """R3: Un-analyzed store EXPLAIN QUERY PLAN uses partial indexes for cron list, count, and usage."""

    def test_unanalyzed_store_uses_partial_indexes_for_cron_page_count_and_usage(
        self, tmp_path, monkeypatch
    ):
        from persistence.conversation.sessions import SessionCountQuery
        from persistence.sqlite.conversation._store.sessions import list_sessions_rich

        home = tmp_path / "r3_home"
        home.mkdir(parents=True)
        db_path = home / "state.db"

        with open_persistence(profile_scope(home=home)) as store:
            holder = raw_holder(store)
            holder._execute_write(
                lambda conn: conn.executemany(
                    "INSERT INTO sessions (id, source, started_at, last_activity_at, message_count, "
                    "input_tokens, output_tokens, estimated_cost_usd, archived, hidden, pinned) "
                    "VALUES (?, 'cli', ?, ?, 2, 100, 50, 0.01, 1, 0, 0)",
                    [(f"arch-cli-{i}", 1000.0 + i, 1000.0 + i) for i in range(500)],
                )
            )
            holder._execute_write(
                lambda conn: conn.executemany(
                    "INSERT INTO sessions (id, source, started_at, last_activity_at, message_count, "
                    "archived, hidden, pinned) VALUES (?, 'cron', ?, ?, 1, 1, 0, 0)",
                    [(f"arch-cron-{i}", 2000.0 + i, 2000.0 + i) for i in range(500)],
                )
            )
            for i in range(5):
                seed_session(store, f"vis-cli-{i}", "cli")
                seed_messages(store, f"vis-cli-{i}", {"role": "user", "content": f"hi {i}"})
                seed_session(store, f"vis-cron-{i}", "cron")
                seed_messages(store, f"vis-cron-{i}", {"role": "user", "content": f"tick {i}"})
            holder._execute_write(
                lambda conn: conn.execute(
                    "UPDATE sessions SET input_tokens = 25, output_tokens = 15, estimated_cost_usd = 0.05 "
                    "WHERE id = 'vis-cli-0'"
                )
            )

        with sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True) as check_conn:
            assert (
                check_conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sqlite_stat1'"
                ).fetchone()
                is None
            ), "fresh store must remain un-analyzed"

        statements: list[str] = []
        real_connect = sqlite3.connect

        def traced_connect(*args, **kwargs):
            conn = real_connect(*args, **kwargs)
            conn.set_trace_callback(statements.append)
            return conn

        monkeypatch.setattr(sqlite3, "connect", traced_connect)
        with open_persistence(profile_scope(home=home)) as store:
            holder = raw_holder(store)

            statements.clear()
            cron_recent = list_sessions_rich(
                holder, sources=["cron"], limit=20, order_by_last_active=True, include_pinned=True
            )
            cron_recent_sql = [
                s for s in statements if s.lstrip().split(None, 1)[0].upper() in ("SELECT", "WITH")
            ]

            statements.clear()
            cron_started = list_sessions_rich(
                holder, sources=["cron"], limit=20, order_by_last_active=False
            )
            cron_started_sql = [
                s for s in statements if s.lstrip().split(None, 1)[0].upper() in ("SELECT", "WITH")
            ]

            statements.clear()
            cron_count = store.sessions.count_sessions(
                SessionCountQuery(sources=("cron",), include_archived=False, exclude_children=True)
            )
            count_sql = [
                s for s in statements if "COUNT(*)" in s.upper() and "FROM SESSIONS" in s.upper()
            ]

            statements.clear()
            usage = store.usage.usage_totals()
            usage_sql = [
                s for s in statements if "FROM SESSIONS" in s.upper() and "INPUT_TOKENS" in s.upper()
            ]
        monkeypatch.undo()

        assert len(cron_recent) == 5
        assert len(cron_started) == 5
        assert cron_count == 5
        assert usage.tokens == 40

        with sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True) as plan_conn:
            recent_plans = [
                row[3] for sql in cron_recent_sql for row in plan_conn.execute("EXPLAIN QUERY PLAN " + sql)
            ]
            started_plans = [
                row[3] for sql in cron_started_sql for row in plan_conn.execute("EXPLAIN QUERY PLAN " + sql)
            ]
            count_plans = [
                row[3] for sql in count_sql for row in plan_conn.execute("EXPLAIN QUERY PLAN " + sql)
            ]
            usage_plans = [
                row[3] for sql in usage_sql for row in plan_conn.execute("EXPLAIN QUERY PLAN " + sql)
            ]

        assert any("idx_sessions_visible_source (" in p for p in recent_plans), recent_plans
        assert any("idx_sessions_pinned_source" in p for p in recent_plans), recent_plans
        assert not any("idx_sessions_source (" in p for p in recent_plans), recent_plans
        assert not any("idx_sessions_source_id" in p for p in recent_plans), recent_plans
        assert any("idx_sessions_visible_source_started" in p for p in started_plans), started_plans
        assert any("idx_sessions_unarchived_source" in p for p in count_plans), count_plans
        assert "SCAN s" not in count_plans, count_plans
        assert any("idx_sessions_unarchived_usage" in p for p in usage_plans), usage_plans


class TestR4SessionsSingleflightAndEtag:
    """R4: Direct GET /api/sessions coalescing + cached 304 + mutation invalidation on :9119 & :9120."""

    def test_dashboard_get_sessions_coalesces_serves_cached_304_and_invalidates(
        self, dashboard_client, isolated_profiles, monkeypatch
    ):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from hermes_cli import web_server_sessions
        from persistence.sqlite._backend import translated

        default_home: Path = isolated_profiles["default"]
        with open_persistence(profile_scope(home=default_home)) as store:
            seed_session(store, "d-s1", "cli", title="First")
            seed_messages(store, "d-s1", {"role": "user", "content": "hi"})

        opens = 0
        opens_lock = threading.Lock()
        entered = threading.Event()
        release = threading.Event()
        barrier = threading.Barrier(8)
        fail_once = [False]
        real_open = web_server_sessions._open_session_db_for_profile

        def gated_open(*args, **kwargs):
            if fail_once[0]:
                fail_once[0] = False
                with translated():
                    raise sqlite3.OperationalError("disk I/O error")
            with opens_lock:
                nonlocal opens
                opens += 1
                first_call = opens == 1
            if first_call:
                entered.set()
                assert release.wait(timeout=3.0)
            return real_open(*args, **kwargs)

        monkeypatch.setattr(web_server_sessions, "_open_session_db_for_profile", gated_open)

        def _hit():
            barrier.wait(timeout=3.0)
            return dashboard_client.get("/api/sessions?limit=20&offset=0")

        try:
            with ThreadPoolExecutor(max_workers=8) as pool:
                futs = [pool.submit(_hit) for _ in range(8)]
                assert entered.wait(timeout=2.0)
                release.set()
                responses = [f.result(timeout=5.0) for f in futs]
        finally:
            release.set()

        assert all(r.status_code == 200 for r in responses)
        assert opens == 1, f"expected 8 concurrent GET /api/sessions calls to coalesce to 1 open, got {opens}"
        etag = responses[0].headers["etag"]

        # Conditional GET hits cache with 0 SQLite opens
        not_mod = dashboard_client.get(
            "/api/sessions?limit=20&offset=0", headers={"If-None-Match": etag}
        )
        assert not_mod.status_code == 304
        assert not_mod.content == b""
        assert opens == 1

        # Transient error propagates uncached (503 -> next healthy request returns 200)
        profiles_routes.invalidate_profiles_sessions_caches()
        fail_once[0] = True
        err_resp = dashboard_client.get("/api/sessions?limit=20&offset=0")
        assert err_resp.status_code == 503
        recovered = dashboard_client.get("/api/sessions?limit=20&offset=0")
        assert recovered.status_code == 200
        etag2 = recovered.headers["etag"]

        # DB session write bumps sessions_list_revision -> invalidates immediately within 2.0s TTL
        with open_persistence(profile_scope(home=default_home)) as store:
            store.sessions.set_title("d-s1", "Renamed Direct")
        fresh = dashboard_client.get(
            "/api/sessions?limit=20&offset=0", headers={"If-None-Match": etag2}
        )
        assert fresh.status_code == 200
        assert fresh.headers["etag"] != etag2
        assert fresh.json()["sessions"][0]["title"] == "Renamed Direct"

    @pytest.mark.asyncio
    async def test_gateway_api_server_list_sessions_coalesces_serves_304_and_invalidates(
        self, tmp_path, monkeypatch
    ):
        import asyncio
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer
        from gateway.config import PlatformConfig
        from gateway.platforms import api_server_store
        from gateway.platforms.api_server import APIServerAdapter

        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        (tmp_path / "config.yaml").write_text("{}\n", encoding="utf-8")
        if hasattr(api_server_store, "invalidate_api_sessions_cache"):
            api_server_store.invalidate_api_sessions_cache()

        store = open_persistence(profile_scope(home=tmp_path))
        adapter = APIServerAdapter(PlatformConfig(enabled=True))
        adapter._home_stores[str(tmp_path)] = store
        monkeypatch.setattr(api_server_store, "adapter_persistence", lambda *_a, **_kw: store)

        app = web.Application()
        app.router.add_get("/api/sessions", adapter._handle_list_sessions)
        app.router.add_post("/api/sessions", adapter._handle_create_session)
        app.router.add_patch("/api/sessions/{session_id}", adapter._handle_patch_session)
        app.router.add_delete("/api/sessions/{session_id}", adapter._handle_delete_session)

        try:
            seed_session(store, "g-s1", "api_server", title="Gateway First")
            seed_messages(store, "g-s1", {"role": "user", "content": "hello gateway"})

            import threading

            calls = 0
            calls_lock = threading.Lock()
            entered = threading.Event()
            release = threading.Event()
            real_list = store.sessions.list_sessions

            def gated_list(*args, **kwargs):
                nonlocal calls
                with calls_lock:
                    calls += 1
                    is_first = calls == 1
                if is_first:
                    entered.set()
                    assert release.wait(timeout=3.0)
                return real_list(*args, **kwargs)

            monkeypatch.setattr(store.sessions, "list_sessions", gated_list)

            async with TestClient(TestServer(app)) as cli:
                tasks = [
                    asyncio.create_task(cli.get("/api/sessions?limit=20&offset=0"))
                    for _ in range(8)
                ]
                await asyncio.to_thread(entered.wait, 2.0)
                assert entered.is_set()
                await asyncio.sleep(0)
                release.set()
                resps = await asyncio.gather(*tasks)

                assert all(r.status == 200 for r in resps)
                assert calls == 1, f"expected 8 concurrent gateway reads to coalesce to 1, got {calls}"
                etag = resps[0].headers.get("ETag")
                assert etag and etag.startswith('"')
                assert resps[0].headers.get("Cache-Control") == "no-cache"

                # Conditional GET hits cache with 304 and 0 list_sessions calls
                r304 = await cli.get(
                    "/api/sessions?limit=20&offset=0", headers={"If-None-Match": etag}
                )
                assert r304.status == 304
                assert await r304.read() == b""
                assert calls == 1

                # title filter bypasses list cache
                by_title = await cli.get("/api/sessions?title=Gateway%20First")
                assert by_title.status == 200
                assert calls == 2

                # Create / patch / delete mutations invalidate immediately
                created = await cli.post("/api/sessions", json={"id": "g-s2", "title": "Created"})
                assert created.status == 201
                after_create = await cli.get(
                    "/api/sessions?limit=20&offset=0", headers={"If-None-Match": etag}
                )
                assert after_create.status == 200
                etag_create = after_create.headers["ETag"]
                assert {row["id"] for row in (await after_create.json())["data"]} == {"g-s1", "g-s2"}

                patched = await cli.patch("/api/sessions/g-s2", json={"title": "Patched"})
                assert patched.status == 200
                after_patch = await cli.get(
                    "/api/sessions?limit=20&offset=0", headers={"If-None-Match": etag_create}
                )
                assert after_patch.status == 200
                etag_patch = after_patch.headers["ETag"]

                deleted = await cli.delete("/api/sessions/g-s2")
                assert deleted.status == 200
                after_delete = await cli.get(
                    "/api/sessions?limit=20&offset=0", headers={"If-None-Match": etag_patch}
                )
                assert after_delete.status == 200
                assert {row["id"] for row in (await after_delete.json())["data"]} == {"g-s1"}
        finally:
            adapter._response_store.close()
            adapter._run_idempotency_store.close()
            store.close()



