"""Regression tests for Wave 2 Bundle A: Dashboard Core API Slowness, Pool Isolation & Relay Hardening."""

from __future__ import annotations

import asyncio
import logging
import threading

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.testclient import TestClient


def test_api_slow_trace_contextvar_and_offload_probe_pool_queue_wait():
    """Task 1.1: bind_api_slow_trace + offload_probe records queue_wait_ms and pool=probe-pool."""
    from tools import sliced_delegation as sd

    trace: dict = {}
    token = sd.bind_api_slow_trace(trace)
    try:
        sd.record_route_cache_status("hit")
        sd.record_pool_queue_wait("probe-pool", 42.5)
        assert trace["cache_status"] == "hit"
        assert trace["pool"] == "probe-pool"
        assert trace["queue_wait_ms"] == pytest.approx(42.5)
    finally:
        sd.reset_api_slow_trace(token)

    # Verify offload_probe measures real queue wait when all 4 probe_pool workers are occupied.
    blockers_entered = threading.Barrier(sd.PROBE_POOL_MAX_WORKERS + 1)
    release_blockers = threading.Event()

    def _occupy_worker() -> None:
        blockers_entered.wait(timeout=3.0)
        release_blockers.wait(timeout=3.0)

    pool = sd.probe_pool()
    futures = [pool.submit(_occupy_worker) for _ in range(sd.PROBE_POOL_MAX_WORKERS)]
    try:
        blockers_entered.wait(timeout=3.0)

        async def _run_queued_probe() -> dict:
            req_trace: dict = {}
            tok = sd.bind_api_slow_trace(req_trace)
            try:
                probe_task = asyncio.create_task(sd.offload_probe(lambda: "ok"))
                await asyncio.sleep(0)
                release_blockers.set()
                res = await probe_task
                assert res == "ok"
                return req_trace
            finally:
                sd.reset_api_slow_trace(tok)

        recorded = asyncio.run(_run_queued_probe())
        assert recorded["pool"] == "probe-pool"
        assert recorded["queue_wait_ms"] >= 0.0
    finally:
        release_blockers.set()
        for fut in futures:
            fut.result(timeout=3.0)


def test_api_slow_route_middleware_pool_queue_wait_and_loop_stall_precedence(caplog):
    """Tasks 1.2 & 1.3: pool_queue_starvation attribution and loop_stall precedence."""
    from hermes_cli.web_server import ApiSlowRouteMiddleware
    from tools import sliced_delegation as sd

    # Request 1: 3200ms elapsed, 2800ms queue_wait in status-probe, 2ms loop lag -> pool_queue_starvation
    # Request 2: 2500ms elapsed, 10ms queue_wait in probe-pool, 1200ms loop lag -> loop_stall (handler_ms=1290.00)
    ticks = iter([0.0, 3.200, 10.0, 12.500])
    lags = iter([2.0, 1200.0])

    app = FastAPI()
    app.add_middleware(
        ApiSlowRouteMiddleware,
        clock=lambda: next(ticks),
        loop_lag_probe=lambda: next(lags),
    )

    @app.get("/api/status")
    async def status_route():
        sd.record_pool_queue_wait("status-probe", 2800.0)
        return {"ok": True}

    @app.get("/api/fs/git-root")
    async def git_root_route():
        sd.record_pool_queue_wait("probe-pool", 10.0)
        return {"root": "/repo"}

    client = TestClient(app)
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert client.get("/api/status").status_code == 200
        assert client.get("/api/fs/git-root").status_code == 200

    logs = [r.getMessage() for r in caplog.records if "[API_ROUTE_SLOW]" in r.getMessage()]
    assert len(logs) == 2

    assert "method=GET" in logs[0]
    assert "path=/api/status" in logs[0]
    assert "elapsed_ms=3200.00" in logs[0]
    assert "status=200" in logs[0]
    assert "loop_lag_ms=2.00" in logs[0]
    assert "threshold_ms=2000.0" in logs[0]
    assert "queue_wait_ms=2800.00" in logs[0]
    assert "handler_ms=398.00" in logs[0]
    assert "pool=status-probe" in logs[0]
    assert "route_class=local_api" in logs[0]
    assert "outcome_class=pool_queue_starvation" in logs[0]

    assert "path=/api/fs/git-root" in logs[1]
    assert "elapsed_ms=2500.00" in logs[1]
    assert "loop_lag_ms=1200.00" in logs[1]
    assert "queue_wait_ms=10.00" in logs[1]
    assert "handler_ms=1290.00" in logs[1]
    assert "outcome_class=loop_stall" in logs[1]


def test_api_slow_route_middleware_relay_upstream_and_external_git_thresholds(caplog):
    """Tasks 1.2 & 1.3: 5000ms relay_proxy & external_git_rpc thresholds, 2000ms local_api, SSE skip, self_relay suppression."""
    from hermes_cli.web_server import ApiSlowRouteMiddleware
    from tools import sliced_delegation as sd

    ticks = iter(
        [
            0.0,
            3.400,  # 1) relay 409 in 3400ms (<= 5000ms) -> silent
            10.0,
            13.800,  # 2) pr-list 200 in 3800ms (<= 5000ms) -> silent
            20.0,
            22.450,  # 3) update/check 200 in 2450ms (> 2000ms) -> logs local_api
            30.0,
            36.200,  # 4) relay 409 in 6200ms (> 5000ms) -> logs relay_upstream_409
            40.0,
            45.800,  # 5) relay 200 in 5800ms (> 5000ms) -> logs relay_upstream_slow
            50.0,
            58.000,  # 6) SSE in 8000ms -> silent
            60.0,
            66.500,  # 7) self-relay marked in 6500ms -> suppressed!
        ]
    )

    app = FastAPI()
    app.add_middleware(
        ApiSlowRouteMiddleware,
        clock=lambda: next(ticks),
        loop_lag_probe=lambda: 1.0,
    )

    @app.get("/api/relay/peer-1/api/profiles")
    async def relay_profiles(mode: str = "409"):
        if mode == "self":
            sd.mark_api_self_relay()
            return {"profiles": []}
        if mode == "200":
            return {"profiles": []}
        return JSONResponse(status_code=409, content={"error": "relay_reconnect"})

    @app.post("/api/git/review/pr-list")
    async def git_pr_list():
        return {"ghReady": True, "prs": []}

    @app.get("/api/hermes/update/check")
    async def update_check():
        sd.record_route_cache_status("miss")
        return {"update_available": False}

    @app.get("/api/events")
    async def sse_events():
        return StreamingResponse(iter([b"data: ping\n\n"]), media_type="text/event-stream")

    client = TestClient(app)
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert client.get("/api/relay/peer-1/api/profiles?mode=409").status_code == 409
        assert client.post("/api/git/review/pr-list").status_code == 200
        assert client.get("/api/hermes/update/check").status_code == 200
        assert client.get("/api/relay/peer-1/api/profiles?mode=409").status_code == 409
        assert client.get("/api/relay/peer-1/api/profiles?mode=200").status_code == 200
        assert client.get("/api/events").status_code == 200
        assert client.get("/api/relay/peer-1/api/profiles?mode=self").status_code == 200

    logs = [r.getMessage() for r in caplog.records if "[API_ROUTE_SLOW]" in r.getMessage()]
    assert len(logs) == 3, logs

    assert "path=/api/hermes/update/check" in logs[0]
    assert "route_class=local_api" in logs[0]
    assert "threshold_ms=2000.0" in logs[0]
    assert "cache_status=miss" in logs[0]
    assert "outcome_class=slow_ok" in logs[0]

    assert "path=/api/relay/peer-1/api/profiles" in logs[1]
    assert "route_class=relay_proxy" in logs[1]
    assert "threshold_ms=5000.0" in logs[1]
    assert "outcome_class=relay_upstream_409" in logs[1]

    assert "path=/api/relay/peer-1/api/profiles" in logs[2]
    assert "route_class=relay_proxy" in logs[2]
    assert "threshold_ms=5000.0" in logs[2]
    assert "outcome_class=relay_upstream_slow" in logs[2]


def test_health_code_skew_snapshot_sub_50ms_under_wedged_default_and_probe_pools(monkeypatch):
    """Tasks 2.1 & 2.2: GET /api/health uses warm code_skew_snapshot (<50ms, 0 loop disk I/O) under wedged pools."""
    import concurrent.futures
    import time

    import httpx

    from gateway import code_skew
    from hermes_cli import main as cli_main, web_server as ws
    from hermes_cli.version_info import VersionInfo
    from hermes_cli.web_routers import status as status_router
    from tools import sliced_delegation as sd

    boot_sha = "7ccfa2f506111111111111111111111111111111"
    monkeypatch.setattr(
        status_router,
        "get_version_info",
        lambda: VersionInfo("2026.12.1", "2026.12.1", 0, boot_sha, "main", "git"),
    )
    monkeypatch.setattr(code_skew, "_boot_fingerprint", f"git:refs/heads/main:{boot_sha}")
    monkeypatch.setattr(code_skew, "_CODE_SKEW_TEST_TTL_S", 2.0, raising=False)
    code_skew.invalidate_code_skew_cache()

    loop_tid: list[int] = []
    fp_threads: list[int] = []

    def _tracked_read_git_rev(_root):
        fp_threads.append(threading.get_ident())
        return f"git:refs/heads/main:{boot_sha}"

    monkeypatch.setattr(cli_main, "_read_git_revision_fingerprint", _tracked_read_git_rev)

    # Prime warm snapshot before wedging default & probe pools.
    disk_sha, skew = code_skew.code_skew_snapshot()
    assert disk_sha == boot_sha
    assert skew is None

    release_wedge = threading.Event()
    default_pool = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="test-wedged-default")
    default_entered = threading.Barrier(3)
    probe_entered = threading.Barrier(sd.PROBE_POOL_MAX_WORKERS + 1)

    def _wedge_default() -> None:
        default_entered.wait(timeout=3.0)
        release_wedge.wait(timeout=3.0)

    def _wedge_probe() -> None:
        probe_entered.wait(timeout=3.0)
        release_wedge.wait(timeout=3.0)

    def_futs = [default_pool.submit(_wedge_default) for _ in range(2)]
    prb_futs = [sd.probe_pool().submit(_wedge_probe) for _ in range(sd.PROBE_POOL_MAX_WORKERS)]
    try:
        default_entered.wait(timeout=3.0)
        probe_entered.wait(timeout=3.0)
        fp_threads.clear()

        async def _exercise() -> None:
            loop = asyncio.get_running_loop()
            loop.set_default_executor(default_pool)
            loop_tid.append(threading.get_ident())
            heartbeat_ticks = 0

            async def _heartbeat() -> None:
                nonlocal heartbeat_ticks
                for _ in range(3):
                    await asyncio.sleep(0)
                    heartbeat_ticks += 1

            hb_task = asyncio.create_task(_heartbeat())
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=ws.app), base_url="http://test"
            ) as ac:
                for _ in range(2):
                    t0 = time.perf_counter()
                    resp = await ac.get("/api/health")
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    assert resp.status_code == 200
                    body = resp.json()
                    assert body["commit"] == boot_sha
                    assert body["disk_commit"] == boot_sha
                    assert body["code_skew"] is False
                    assert "draining" in body
                    assert elapsed_ms < 50.0, f"/api/health took {elapsed_ms:.2f}ms while pools wedged"
            await hb_task
            assert heartbeat_ticks == 3

        asyncio.run(_exercise())
        assert fp_threads == [], f"Warm /api/health touched git fingerprint on threads {fp_threads}"
        assert loop_tid[0] not in fp_threads
    finally:
        release_wedge.set()
        for f in (*def_futs, *prb_futs):
            f.result(timeout=3.0)
        default_pool.shutdown(wait=False)
        code_skew.invalidate_code_skew_cache()


def test_model_options_single_pass_code_skew_guard_calls_detect_code_skew_once(monkeypatch):
    """Task 2.2: GET /api/model/options calls detect_code_skew() at most once and reuses skew in guard."""
    import contextlib

    from fastapi import HTTPException

    from gateway import code_skew
    from hermes_cli.web_routers import models as rt_models
    from hermes_cli import web_server_profiles

    calls = {"detect": 0}
    skew_value: list[tuple[str, str] | None] = [None]

    def _counting_detect():
        calls["detect"] += 1
        return skew_value[0]

    monkeypatch.setattr(code_skew, "detect_code_skew", _counting_detect)
    monkeypatch.setattr(web_server_profiles, "_config_profile_scope", lambda _p: contextlib.nullcontext())
    monkeypatch.setattr("hermes_cli.inventory.load_picker_context", dict)
    monkeypatch.setattr(
        "hermes_cli.inventory.build_model_options_payload",
        lambda *_a, **_kw: {"providers": [], "model": {}, "provider": None},
    )

    res = asyncio.run(rt_models.get_model_options())
    assert res == {"providers": [], "model": {}, "provider": None}
    assert calls["detect"] == 1

    # Skewed state without working subprocess adapter fails closed 503 with <= 1 detect_code_skew call.
    calls["detect"] = 0
    skew_value[0] = ("abc1234567", "def4567890")
    monkeypatch.setattr(
        rt_models,
        "get_inventory_adapter",
        lambda: type(
            "_FailAdapter",
            (),
            {"fetch_options": staticmethod(lambda _req: (_ for _ in ()).throw(rt_models.SubprocessInventoryError("boom")))},
        )(),
    )
    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(rt_models.get_model_options())
    assert excinfo.value.status_code == 503
    assert calls["detect"] == 1


def test_status_probe_pool_completes_under_500ms_when_probe_pool_wedged(tmp_path, monkeypatch):
    """Task 3.1: GET /api/status SQLite probe runs on status_probe_pool (<500ms) while all 4 probe_pool workers are wedged."""
    import time

    import httpx

    from hermes_cli import web_server as ws
    from hermes_cli.web_routers import status as status_router
    from tools import sliced_delegation as sd

    assert sd.STATUS_PROBE_POOL_MAX_WORKERS == 2
    assert ws.status_probe_pool() is sd.status_probe_pool()

    home = tmp_path / "status_home"
    home.mkdir(parents=True)
    (home / "config.yaml").write_text("{}\n", encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(home))
    status_router.STATUS_SNAPSHOT_PROVIDER.invalidate()

    # Stub non-SQLite status reads so the test isolates probe_state_db_status on status_probe_pool.
    monkeypatch.setattr(
        status_router,
        "_status_local_reads",
        lambda: {
            "version": "2026.12.1",
            "config_version": 1,
            "latest_config_version": 1,
            "can_update_hermes": True,
            "nous_session_valid": "unknown",
        },
    )

    async def _fast_gw(_pdir, _url):
        return {
            "gateway_running": False,
            "gateway_state": "stopped",
            "gateway_platforms": {},
            "gateway_exit_reason": None,
            "gateway_updated_at": None,
            "gateway_heartbeat_stale_s": None,
            "gateway_shared_with": None,
            "gateway_pid": None,
            "runtime": {},
        }

    monkeypatch.setattr(status_router, "_resolve_gateway_status", _fast_gw)
    monkeypatch.setattr(
        status_router,
        "_collect_profile_gateway_topology_cached",
        lambda: {
            "profiles": [],
            "parked_profiles": [],
            "profile_platforms": {},
            "gateway_mode": "standalone",
            "multiplex_standalone_reason": None,
            "gateways": {},
        },
    )

    probe_threads: list[str] = []
    real_probe_db = status_router.probe_state_db_status

    def _tracked_db_probe(db_path):
        probe_threads.append(threading.current_thread().name)
        return real_probe_db(db_path)

    monkeypatch.setattr(status_router, "probe_state_db_status", _tracked_db_probe)

    probe_entered = threading.Barrier(sd.PROBE_POOL_MAX_WORKERS + 1)
    release_probe = threading.Event()

    def _wedge_probe():
        probe_entered.wait(timeout=3.0)
        release_probe.wait(timeout=3.0)

    futs = [sd.probe_pool().submit(_wedge_probe) for _ in range(sd.PROBE_POOL_MAX_WORKERS)]
    try:
        probe_entered.wait(timeout=3.0)

        async def _exercise():
            req_trace: dict = {}
            tok = sd.bind_api_slow_trace(req_trace)
            try:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=ws.app), base_url="http://test"
                ) as ac:
                    t0 = time.perf_counter()
                    resp = await ac.get("/api/status")
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    assert resp.status_code == 200
                    assert elapsed_ms < 500.0, f"/api/status took {elapsed_ms:.2f}ms while probe_pool wedged"
            finally:
                sd.reset_api_slow_trace(tok)

            trace2: dict = {}
            tok2 = sd.bind_api_slow_trace(trace2)
            try:
                val = await sd.offload_status_probe(lambda: 99)
                assert val == 99
                assert trace2["pool"] == "status-probe"
                assert trace2["queue_wait_ms"] >= 0.0
            finally:
                sd.reset_api_slow_trace(tok2)

        asyncio.run(_exercise())
        assert probe_threads, "Expected probe_state_db_status to execute"
        assert all("status-probe" in name for name in probe_threads), probe_threads
    finally:
        release_probe.set()
        for f in futs:
            f.result(timeout=3.0)
        status_router.STATUS_SNAPSHOT_PROVIDER.invalidate()


def test_git_pr_pool_isolation_and_gh_repo_slug_300s_cache(tmp_path, monkeypatch):
    """Task 3.2: Blocked pr-list queries never starve local git/status or git/worktrees; gh repo view slug cached 300s."""
    import subprocess
    import time

    import httpx

    from hermes_cli import web_git, web_server as ws
    from hermes_cli.web_routers import git as git_router

    # 1. Verify 4 concurrent blocked POST /api/git/review/pr-list requests do not starve GET /api/git/status or /worktrees.
    pr_dirs = []
    for idx in range(4):
        d = tmp_path / f"pr_wt_{idx}"
        d.mkdir()
        pr_dirs.append(str(d))
    local_dir = tmp_path / "local_repo"
    local_dir.mkdir()

    pr_lock = threading.Lock()
    pr_count = 0
    all_four_pr_blocked = threading.Event()
    release_pr = threading.Event()

    def _slow_pr_list(_cwd, _branches, _numbers=None):
        nonlocal pr_count
        with pr_lock:
            pr_count += 1
            if pr_count >= 4:
                all_four_pr_blocked.set()
        assert release_pr.wait(timeout=5.0)
        return {"ghReady": True, "prs": []}

    monkeypatch.setattr(web_git, "review_pr_list", _slow_pr_list)
    monkeypatch.setattr(web_git, "repo_status", lambda _cwd: {"branch": "main", "staged": 0, "changed": 0, "untracked": 0, "files": []})
    monkeypatch.setattr(web_git, "worktree_list", lambda _cwd: [{"path": str(local_dir), "branch": "main"}])

    prev_auth = getattr(ws.app.state, "auth_required", False)
    ws.app.state.auth_required = False
    headers = {ws._SESSION_HEADER_NAME: ws._SESSION_TOKEN}

    async def _exercise_pool_isolation():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=ws.app), base_url="http://testserver", headers=headers
        ) as api:
            pr_tasks = [
                asyncio.create_task(
                    api.post("/api/git/review/pr-list", json={"path": d, "branches": [f"b-{i}"], "numbers": []})
                )
                for i, d in enumerate(pr_dirs)
            ]
            try:
                assert await asyncio.to_thread(all_four_pr_blocked.wait, 5.0)
                t0 = time.perf_counter()
                st_resp, wt_resp = await asyncio.gather(
                    api.get("/api/git/status", params={"path": str(local_dir)}),
                    api.get("/api/git/worktrees", params={"path": str(local_dir)}),
                )
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                assert st_resp.status_code == 200
                assert wt_resp.status_code == 200
                assert elapsed_ms < 500.0, f"Local git polls starved by pr-list ({elapsed_ms:.2f}ms)"
                assert all(not t.done() for t in pr_tasks)
            finally:
                release_pr.set()
                pr_resps = await asyncio.gather(*pr_tasks)
            assert all(r.status_code == 200 for r in pr_resps)

    try:
        asyncio.run(_exercise_pool_isolation())
    finally:
        ws.app.state.auth_required = prev_auth

    assert git_router._poll_cache._ttl_s == 4.0
    assert git_router._poll_cache._max_stale_s == 30.0

    # 2. Verify 300s .git/config-stat-keyed positive gh repo view slug cache in web_git.py.
    monkeypatch.undo()
    slug_repo = tmp_path / "slug_repo"
    slug_repo.mkdir()
    subprocess.run(["git", "init", "-q", str(slug_repo)], check=True)
    web_git._invalidate_read_cache()
    if hasattr(web_git, "invalidate_gh_repo_slug_cache"):
        web_git.invalidate_gh_repo_slug_cache()

    now = [10_000.0]
    monkeypatch.setattr(web_git, "_clock", lambda: now[0])
    monkeypatch.setattr(web_git, "_git_argv0_unusable", lambda *_a, **_kw: False)

    gh_calls: list[list[str]] = []

    def _fake_gh(_cwd, args, **_kw):
        gh_calls.append(list(args))
        if args[:2] == ["repo", "view"]:
            return True, "NousResearch/hermes-agent\n", ""
        return True, '{"data":{"repository":{}}}', ""

    monkeypatch.setattr(web_git, "_gh", _fake_gh)

    assert web_git.review_pr_list(str(slug_repo), ["feat-a"])["ghReady"] is True
    now[0] += 10.0  # past 3.0s _READ_CACHE_TTL_S, within 300.0s slug TTL
    assert web_git.review_pr_list(str(slug_repo), ["feat-b"])["ghReady"] is True
    repo_views = [c for c in gh_calls if c[:2] == ["repo", "view"]]
    assert len(repo_views) == 1, f"Expected 1 gh repo view within 300s, got {len(repo_views)}"

    # Advancing past 300.0s triggers a fresh gh repo view lookup.
    now[0] += 301.0
    assert web_git.review_pr_list(str(slug_repo), ["feat-c"])["ghReady"] is True
    repo_views_after_ttl = [c for c in gh_calls if c[:2] == ["repo", "view"]]
    assert len(repo_views_after_ttl) == 2

    # Mutating .git/config mtime/size invalidates slug cache immediately.
    git_cfg = slug_repo / ".git" / "config"
    git_cfg.write_text(git_cfg.read_text(encoding="utf-8") + "\n# remote comment\n", encoding="utf-8")
    now[0] += 5.0
    assert web_git.review_pr_list(str(slug_repo), ["feat-d"])["ghReady"] is True
    repo_views_after_cfg = [c for c in gh_calls if c[:2] == ["repo", "view"]]
    assert len(repo_views_after_cfg) == 3


def test_fs_git_root_warm_fast_path_singleflight_and_uncached_remote_503(tmp_path, monkeypatch):
    """Task 4.1: GET /api/fs/git-root coalesces cold local bursts in 1 offload_probe hop, serves warm <5ms under wedged default pool, and never caches remote 503."""
    import concurrent.futures
    import subprocess
    import time

    import httpx

    from hermes_cli import web_server as ws
    from hermes_cli.web_routers import files as file_routes

    repo = tmp_path / "fs_repo"
    (repo / "src").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    sample = repo / "src" / "app.py"
    sample.write_text("print('ok')\n", encoding="utf-8")

    file_routes.invalidate_fs_git_root_cache()
    monkeypatch.setattr(file_routes, "_FS_GIT_ROOT_TEST_TTL_S", 15.0, raising=False)

    entered = threading.Event()
    release = threading.Event()
    find_calls = {"n": 0}
    count_lock = threading.Lock()
    real_find = file_routes._fs_find_git_root

    def _gated_find(start):
        with count_lock:
            find_calls["n"] += 1
            first = find_calls["n"] == 1
        if first:
            entered.set()
            assert release.wait(timeout=3.0)
        return real_find(start)

    monkeypatch.setattr(file_routes, "_fs_find_git_root", _gated_find)

    prev_auth = getattr(ws.app.state, "auth_required", False)
    ws.app.state.auth_required = False
    headers = {ws._SESSION_HEADER_NAME: ws._SESSION_TOKEN}

    # 1. Cold burst of 8 identical requests coalesces onto 1 _fs_find_git_root() execution;
    #    subsequent warm request returns < 5ms from memory even when default executor is wedged
    #    and asyncio.to_thread is forbidden.
    release_wedge = threading.Event()
    default_pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="test-fs-wedged")
    wedge_ready = threading.Event()
    wedge_fut = default_pool.submit(lambda: (wedge_ready.set(), release_wedge.wait(timeout=3.0)))
    assert wedge_ready.wait(timeout=2.0)

    async def _exercise_local():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(default_pool)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=ws.app), base_url="http://testserver", headers=headers
        ) as api:
            burst = [
                asyncio.create_task(api.get("/api/fs/git-root", params={"path": str(sample)}))
                for _ in range(8)
            ]
            for _ in range(500):
                if entered.is_set():
                    break
                await asyncio.sleep(0)
            release.set()
            resps = await asyncio.gather(*burst)
            expected_root = str(repo.resolve())
            assert all(r.status_code == 200 and r.json() == {"root": expected_root} for r in resps)
            assert find_calls["n"] == 1

            def _forbid_to_thread(*_a, **_kw):
                raise AssertionError("asyncio.to_thread must not run on warm /api/fs/git-root hit")

            monkeypatch.setattr(file_routes.asyncio, "to_thread", _forbid_to_thread)
            t0 = time.perf_counter()
            warm = await api.get("/api/fs/git-root", params={"path": str(sample)})
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            assert warm.status_code == 200
            assert warm.json() == {"root": expected_root}
            assert elapsed_ms < 50.0, f"Warm git-root took {elapsed_ms:.2f}ms"
            assert find_calls["n"] == 1

    try:
        asyncio.run(_exercise_local())
    finally:
        release.set()
        release_wedge.set()
        wedge_fut.result(timeout=2.0)
        default_pool.shutdown(wait=False)
        ws.app.state.auth_required = prev_auth
        file_routes.invalidate_fs_git_root_cache()

    # 2. Remote backend 503 failure is never cached across consecutive calls.
    from hermes_cli.ssh_workspace_fs import SshWorkspaceFsError

    remote_calls = {"n": 0}

    class _FailingRemoteFs:
        def git_root(self, _p):
            remote_calls["n"] += 1
            raise SshWorkspaceFsError("ECONN", "SSH connection failed")

    monkeypatch.undo()
    monkeypatch.setattr(file_routes, "_FS_GIT_ROOT_TEST_TTL_S", 15.0, raising=False)
    monkeypatch.setattr(file_routes, "_fs_backend", lambda _profile=None: _FailingRemoteFs())
    file_routes.invalidate_fs_git_root_cache()

    ws.app.state.auth_required = False
    try:
        client = TestClient(ws.app)
        client.headers.update(headers)
        r1 = client.get("/api/fs/git-root", params={"path": "/srv/repo", "profile": "remote-dev"})
        r2 = client.get("/api/fs/git-root", params={"path": "/srv/repo", "profile": "remote-dev"})
        assert r1.status_code == 503
        assert r2.status_code == 503
        assert remote_calls["n"] == 2
    finally:
        ws.app.state.auth_required = prev_auth
        file_routes.invalidate_fs_git_root_cache()


def test_plugins_hub_singleflight_burst_warm_fast_path_and_swr_transitions(tmp_path, monkeypatch):
    """Task 5.1: GET /api/dashboard/plugins/hub coalesces 8-way cold burst onto 1 worker, serves launch-profile warm hits off asyncio.to_thread, and enforces SWR soft-deadline, error retention, 60s eviction, and invalidation fencing."""
    from types import SimpleNamespace

    import httpx

    import hermes_cli.config as cfg_mod
    from hermes_cli import plugin_catalog, plugins_cmd, plugins_cmd_catalog, web_server as ws
    from hermes_cli.web_routers import dashboard_ui as rt_dashboard_ui
    from hermes_cli import web_server_dashboard as wsd
    from hermes_cli import web_server_memory as wsm
    from tools import registry as tools_registry
    from tools.sliced_delegation import bind_api_slow_trace, reset_api_slow_trace

    assert hasattr(wsd, "_PLUGINS_HUB_SWR"), "_PLUGINS_HUB_SWR SingleflightSWRCache missing"
    tools_registry.invalidate_check_fn_cache()
    wsd._invalidate_plugins_hub_cache()

    fake_home = tmp_path / "hermes_home"
    (fake_home / "plugins").mkdir(parents=True)
    monkeypatch.setattr(cfg_mod, "get_hermes_home", lambda: fake_home)
    monkeypatch.setattr(cfg_mod, "get_process_hermes_home", lambda: fake_home)
    monkeypatch.setattr(cfg_mod, "load_config", lambda: {"dashboard": {"hidden_plugins": []}})
    monkeypatch.setattr(ws, "_get_dashboard_plugins", lambda force_rescan=False: [])
    monkeypatch.setattr(wsm, "_discover_memory_provider_statuses", list)
    monkeypatch.setattr(plugins_cmd, "_get_current_context_engine", lambda: "compressor")
    monkeypatch.setattr(plugins_cmd, "_get_current_memory_provider", lambda: "")
    monkeypatch.setattr(plugins_cmd, "_discover_context_engines", list)
    monkeypatch.setattr(plugins_cmd, "_get_disabled_set", lambda: set())
    monkeypatch.setattr(plugins_cmd, "_get_enabled_set", lambda: {"demo"})
    monkeypatch.setattr(plugins_cmd, "_read_manifest", lambda _p: {"provides_tools": []})
    monkeypatch.setattr(plugin_catalog, "resolved_removed_entries", list)
    monkeypatch.setattr(plugins_cmd_catalog, "removed_annotation", lambda *_a: None)
    monkeypatch.setattr(tools_registry.registry, "get_entry", lambda _n: SimpleNamespace(check_fn=None))

    now = [1_000.0]
    monkeypatch.setattr(wsd._PLUGINS_HUB_SWR, "_clock", lambda: now[0])

    state = {
        "builds": 0,
        "active": 0,
        "max_active": 0,
        "version": "1.0.0",
        "fail": False,
        "gate_enter": None,
        "gate_release": None,
    }
    state_lock = threading.Lock()

    def _discover_all():
        with state_lock:
            state["builds"] += 1
            state["active"] += 1
            state["max_active"] = max(state["max_active"], state["active"])
            ver = state["version"]
            should_fail = state["fail"]
            gate_enter = state["gate_enter"]
            gate_release = state["gate_release"]
        try:
            if gate_enter is not None:
                gate_enter.set()
            if gate_release is not None:
                assert gate_release.wait(timeout=3.0)
            if should_fail:
                raise RuntimeError("transient plugin scan failure")
            return [("demo", ver, "demo plugin", "user", str(fake_home / "plugins" / "demo"), "demo")]
        finally:
            with state_lock:
                state["active"] -= 1

    monkeypatch.setattr(plugins_cmd, "_discover_all_plugins", _discover_all)

    prev_auth = getattr(ws.app.state, "auth_required", False)
    ws.app.state.auth_required = False
    headers = {ws._SESSION_HEADER_NAME: ws._SESSION_TOKEN}

    # 1. 8 concurrent cold HTTP requests coalesce onto 1 worker & warm launch-profile hit bypasses asyncio.to_thread.
    burst_entered = threading.Event()
    burst_release = threading.Event()
    state["gate_enter"] = burst_entered
    state["gate_release"] = burst_release

    async def _exercise_burst_and_warm():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=ws.app), base_url="http://testserver", headers=headers
        ) as api:
            tasks = [asyncio.create_task(api.get("/api/dashboard/plugins/hub")) for _ in range(8)]
            for _ in range(500):
                if burst_entered.is_set():
                    break
                await asyncio.sleep(0)
            burst_release.set()
            resps = await asyncio.gather(*tasks)
            assert all(r.status_code == 200 and r.json()["plugins"][0]["version"] == "1.0.0" for r in resps)
            assert state["builds"] == 1
            assert state["max_active"] == 1

            # Warm launch-profile fast path must return defensive copy without asyncio.to_thread.
            from hermes_cli.web_routers import _common as rt_common

            state["gate_enter"] = None
            state["gate_release"] = None

            def _forbid_to_thread(*_a, **_kw):
                raise AssertionError("asyncio.to_thread must not run on warm launch-profile plugins/hub hit")

            monkeypatch.setattr(rt_dashboard_ui.asyncio, "to_thread", _forbid_to_thread)
            monkeypatch.setattr(rt_common.asyncio, "to_thread", _forbid_to_thread)
            fake_req = SimpleNamespace(
                method="GET",
                url=SimpleNamespace(path="/api/dashboard/plugins/hub"),
                headers=headers,
                state=SimpleNamespace(),
                app=ws.app,
            )
            warm_http = await api.get("/api/dashboard/plugins/hub")
            assert warm_http.status_code == 200
            trace: dict = {}
            tok = bind_api_slow_trace(trace)
            try:
                warm1 = await rt_dashboard_ui.get_plugins_hub(fake_req, profile=None)
                assert trace.get("cache_status") == "hit"
            finally:
                reset_api_slow_trace(tok)
            warm1["plugins"].append({"name": "mutated"})
            warm2 = await rt_dashboard_ui.get_plugins_hub(fake_req, profile=None)
            assert len(warm2["plugins"]) == 1
            assert state["builds"] == 1

    try:
        asyncio.run(_exercise_burst_and_warm())
    finally:
        burst_release.set()
        ws.app.state.auth_required = prev_auth

    # 2. Stale refresh (15s < age <= 60s) exceeding 0.25s soft deadline returns prior snapshot without resetting ts.
    from hermes_constants import hermes_home_key

    hkey = hermes_home_key(fake_home)
    orig_ts = wsd._PLUGINS_HUB_SWR._get_entry(hkey).ts
    assert orig_ts == 1_000.0
    now[0] = 1_020.0  # age = 20s (stale, <= 60s)
    state["version"] = "2.0.0"
    slow_enter = threading.Event()
    slow_release = threading.Event()
    state["gate_enter"] = slow_enter
    state["gate_release"] = slow_release
    stale_served = wsd._merged_plugins_hub()
    assert stale_served["plugins"][0]["version"] == "1.0.0"
    assert wsd._PLUGINS_HUB_SWR._get_entry(hkey).ts == orig_ts
    slow_release.set()
    assert wsd._PLUGINS_HUB_SWR.wait_idle(timeout_s=2.0)
    state["gate_enter"] = None
    state["gate_release"] = None
    fresh_2 = wsd._merged_plugins_hub()
    assert fresh_2["plugins"][0]["version"] == "2.0.0"
    ts_2 = wsd._PLUGINS_HUB_SWR._get_entry(hkey).ts
    assert ts_2 == 1_020.0

    # 3. Stale refresh error retains prior snapshot without resetting ts.
    now[0] = 1_040.0  # age = 20s from ts_2
    state["fail"] = True
    retained = wsd._merged_plugins_hub()
    assert retained["plugins"][0]["version"] == "2.0.0"
    assert wsd._PLUGINS_HUB_SWR._get_entry(hkey).ts == ts_2
    state["fail"] = False

    # 4. Age > 60s max_stale_s evicts prior snapshot and awaits fresh build.
    now[0] = 1_090.0  # age = 70s > 60s
    state["version"] = "3.0.0"
    evicted_rebuilt = wsd._merged_plugins_hub()
    assert evicted_rebuilt["plugins"][0]["version"] == "3.0.0"

    # 5. _invalidate_plugins_hub_cache() increments generation so in-flight pre-invalidation build cannot overwrite fresh state.
    wsd._invalidate_plugins_hub_cache()
    inv_enter = threading.Event()
    inv_release = threading.Event()
    state["version"] = "stale-inflight"
    state["gate_enter"] = inv_enter
    state["gate_release"] = inv_release
    inflight_holder: list = []
    t_old = threading.Thread(target=lambda: inflight_holder.append(wsd._merged_plugins_hub()), daemon=True)
    t_old.start()
    assert inv_enter.wait(timeout=2.0)
    wsd._invalidate_plugins_hub_cache()
    state["gate_enter"] = None
    state["gate_release"] = None
    state["version"] = "fresh-post-invalidate"
    inv_release.set()
    t_old.join(timeout=2.0)
    assert wsd._PLUGINS_HUB_SWR.wait_idle(timeout_s=2.0)
    now[0] += 1.0
    final_payload = wsd._merged_plugins_hub()
    assert final_payload["plugins"][0]["version"] == "fresh-post-invalidate"
    assert state["max_active"] == 1
    wsd._invalidate_plugins_hub_cache()


def test_model_options_singleflight_burst_refresh_bypass_and_skew_uncached(monkeypatch):
    """Task 5.2: GET /api/model/options coalesces 6-client non-refresh burst with defensive copies, bypasses on refresh=true or config_write_generation bump, and never caches 503/errors."""
    import httpx

    from gateway import code_skew
    from hermes_cli import config_backend, inventory, web_server as ws
    from hermes_cli.web_routers import models as models_router

    assert hasattr(models_router, "_MODEL_OPTIONS_SWR"), "_MODEL_OPTIONS_SWR missing"
    assert hasattr(models_router, "invalidate_model_options_cache"), "invalidate_model_options_cache missing"
    models_router.invalidate_model_options_cache()
    code_skew.invalidate_code_skew_cache()
    monkeypatch.setattr(models_router, "_MODEL_OPTIONS_TEST_TTL_S", 15.0, raising=False)

    skew_state = {"skew": None}
    monkeypatch.setattr(
        code_skew,
        "async_code_skew_snapshot",
        lambda include_disk_commit=False: asyncio.sleep(0, result=(None, skew_state["skew"])),
    )
    monkeypatch.setattr(models_router, "_dashboard_code_skew_guard", lambda *, skew=None: None)
    monkeypatch.setattr(inventory, "load_picker_context", lambda: object())

    gen = [100]
    monkeypatch.setattr(config_backend, "config_write_generation", lambda: gen[0])

    build_entered = threading.Event()
    build_release = threading.Event()
    calls = {"n": 0, "refresh_flags": [], "fail": False}
    calls_lock = threading.Lock()

    def _fake_build(_ctx, *, explicit_only=False, picker_usage=False, include_unconfigured=False, refresh=False):
        with calls_lock:
            calls["n"] += 1
            call_no = calls["n"]
            calls["refresh_flags"].append(bool(refresh))
            should_fail = calls["fail"]
        if call_no == 1:
            build_entered.set()
            assert build_release.wait(timeout=3.0)
        if should_fail:
            raise RuntimeError("picker inventory failure")
        return {
            "providers": [{"slug": "openai", "call": call_no, "refresh": bool(refresh)}],
            "explicit_only": explicit_only,
            "include_unconfigured": include_unconfigured,
            "picker_usage": picker_usage,
        }

    monkeypatch.setattr(inventory, "build_model_options_payload", _fake_build)

    prev_auth = getattr(ws.app.state, "auth_required", False)
    ws.app.state.auth_required = False
    headers = {ws._SESSION_HEADER_NAME: ws._SESSION_TOKEN}

    async def _exercise():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=ws.app), base_url="http://testserver", headers=headers
        ) as api:
            # 1. 6 concurrent non-refresh clients coalesce onto 1 build.
            burst = [asyncio.create_task(api.get("/api/model/options")) for _ in range(6)]
            for _ in range(500):
                if build_entered.is_set():
                    break
                await asyncio.sleep(0)
            build_release.set()
            resps = await asyncio.gather(*burst)
            assert all(r.status_code == 200 and r.json()["providers"][0]["call"] == 1 for r in resps)
            assert calls["n"] == 1

            # Defensive copies on direct calls.
            d1 = await models_router.get_model_options()
            d1["providers"].append({"slug": "mutated"})
            d2 = await models_router.get_model_options()
            assert len(d2["providers"]) == 1
            assert calls["n"] == 1

            # 2. refresh=true bypasses cache and passes refresh=True.
            ref_resp = await api.get("/api/model/options", params={"refresh": "true"})
            assert ref_resp.status_code == 200
            assert ref_resp.json()["providers"][0]["call"] == 2
            assert ref_resp.json()["providers"][0]["refresh"] is True
            assert calls["n"] == 2

            # 3. Advancing config_write_generation() invalidates/bypasses old key immediately.
            gen[0] += 1
            gen_resp = await api.get("/api/model/options")
            assert gen_resp.status_code == 200
            assert gen_resp.json()["providers"][0]["call"] == 3
            assert calls["n"] == 3

            # 4. 503 code-skew refusal and build exceptions are never cached.
            gen[0] += 1
            calls["fail"] = True
            err_resp = await api.get("/api/model/options")
            assert err_resp.status_code == 500
            calls["fail"] = False

            skew_state["skew"] = ("aaa1111", "bbb2222")
            monkeypatch.setattr(
                models_router,
                "_inventory_adapter",
                type(" _FailAdapter", (), {"fetch_options": staticmethod(lambda _req: (_ for _ in ()).throw(models_router.SubprocessInventoryError("skew fail")))})(),
            )
            skew_resp = await api.get("/api/model/options")
            assert skew_resp.status_code == 503
            skew_state["skew"] = None
            monkeypatch.setattr(models_router, "_inventory_adapter", None)

            ok_after_err = await api.get("/api/model/options")
            assert ok_after_err.status_code == 200
            assert ok_after_err.json()["providers"][0]["call"] == 5

    try:
        asyncio.run(_exercise())
    finally:
        build_release.set()
        ws.app.state.auth_required = prev_auth
        models_router.invalidate_model_options_cache()


def test_profiles_sessions_and_sidebar_async_warm_fast_path_wal_swr_and_pool_isolation(tmp_path, monkeypatch):
    """Task 6.1: GET /api/profiles/sessions and /sidebar run as async def with warm in-memory fast path under wedged AnyIO pool, decouple targets_fp into SWR revalidation, never cache errors, and offload misses onto status_probe_pool()."""
    import anyio
    import inspect
    import time

    import httpx

    from hermes_cli import profiles as profiles_mod, web_server as ws
    from hermes_cli.web_routers import profiles as profiles_routes
    from persistence_assembly import open_persistence, profile_scope
    from tests.fixtures.storage_seed import seed_messages, seed_session
    from tools.sliced_delegation import bind_api_slow_trace, reset_api_slow_trace

    assert inspect.iscoroutinefunction(profiles_routes.get_profiles_sessions), "get_profiles_sessions must be async def"
    assert inspect.iscoroutinefunction(profiles_routes.get_profiles_sessions_sidebar), "get_profiles_sessions_sidebar must be async def"

    default_home = tmp_path / "home_default"
    profiles_root = default_home / "profiles"
    worker_home = profiles_root / "worker"
    for h in (default_home, worker_home):
        h.mkdir(parents=True, exist_ok=True)
        (h / "config.yaml").write_text("{}\n", encoding="utf-8")

    def _seed(home, sid):
        with open_persistence(profile_scope(home=home)) as store:
            seed_session(store, sid, "desktop")
            seed_messages(store, sid, {"role": "user", "content": f"hello {sid}"})

    _seed(default_home, "def-1")
    _seed(worker_home, "wrk-1")

    monkeypatch.setenv("HERMES_HOME", str(default_home))
    monkeypatch.setattr(profiles_mod, "_get_default_hermes_home", lambda: default_home)
    monkeypatch.setattr(profiles_mod, "_get_profiles_root", lambda: profiles_root)
    monkeypatch.setattr(profiles_routes, "_SIDEBAR_CACHE_TTL_SECONDS", 5.0)
    monkeypatch.setattr(profiles_routes, "_SIDEBAR_SWR_SOFT_DEADLINE_S", 0.08)
    profiles_routes.invalidate_profiles_sessions_caches()

    now = [2_000.0]
    monkeypatch.setattr(profiles_routes.time, "monotonic", lambda: now[0])

    entered = threading.Event()
    release = threading.Event()
    compute_state = {"count": 0, "threads": [], "gate_next": True, "inject_error": False}
    compute_lock = threading.Lock()
    real_compute = profiles_routes._compute_profiles_sessions

    def _tracked_compute(**kwargs):
        with compute_lock:
            compute_state["count"] += 1
            compute_state["threads"].append(threading.current_thread().name)
            should_gate = compute_state["gate_next"]
            inject_err = compute_state["inject_error"]
        if should_gate:
            entered.set()
            assert release.wait(timeout=3.0)
        res = real_compute(**kwargs)
        if inject_err:
            res = dict(res, errors=[{"profile": "worker", "error": "database is locked"}])
        return res

    monkeypatch.setattr(profiles_routes, "_compute_profiles_sessions", _tracked_compute)

    prev_auth = getattr(ws.app.state, "auth_required", False)
    ws.app.state.auth_required = False
    headers = {ws._SESSION_HEADER_NAME: ws._SESSION_TOKEN}

    async def _exercise():
        # Saturate AnyIO's default threadpool limiter completely so any sync Starlette route / run_in_threadpool hangs.
        limiter = anyio.to_thread.current_default_thread_limiter()
        orig_tokens = limiter.total_tokens
        limiter.total_tokens = 1
        wedge_ready = threading.Event()
        release_wedge = threading.Event()
        wedge_task = asyncio.create_task(
            anyio.to_thread.run_sync(lambda: (wedge_ready.set(), release_wedge.wait(timeout=5.0)), limiter=limiter)
        )
        for _ in range(500):
            if wedge_ready.is_set():
                break
            await asyncio.sleep(0)

        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=ws.app), base_url="http://testserver", headers=headers
            ) as api:
                # 1. 6 concurrent cold requests coalesce onto 1 compute off the wedged default AnyIO pool.
                burst = [
                    asyncio.create_task(api.get("/api/profiles/sessions", params={"limit": 20, "profile": "all"}))
                    for _ in range(6)
                ]
                for _ in range(500):
                    if entered.is_set():
                        break
                    await asyncio.sleep(0)
                compute_state["gate_next"] = False
                release.set()
                resps = await asyncio.gather(*burst)
                assert all(r.status_code == 200 for r in resps)
                assert compute_state["count"] == 1
                etag = resps[0].headers.get("etag")
                assert etag

                # 2. Warm /api/profiles/sessions hit returns < 50ms from memory without offload_status_probe + supports 304.
                def _forbid_offload(*_a, **_kw):
                    raise AssertionError("offload_status_probe must not run on warm hit")

                monkeypatch.setattr(profiles_routes, "offload_status_probe", _forbid_offload, raising=False)
                t0 = time.perf_counter()
                warm_200 = await api.get("/api/profiles/sessions", params={"limit": 20, "profile": "all"})
                warm_ms = (time.perf_counter() - t0) * 1000.0
                assert warm_200.status_code == 200
                assert warm_ms < 50.0, f"Warm profiles/sessions took {warm_ms:.2f}ms"
                warm_304 = await api.get(
                    "/api/profiles/sessions",
                    params={"limit": 20, "profile": "all"},
                    headers={**headers, "if-none-match": etag},
                )
                assert warm_304.status_code == 304

                trace_hit: dict = {}
                tok = bind_api_slow_trace(trace_hit)
                try:
                    direct_warm = await profiles_routes.get_profiles_sessions(limit=20, profile="all")
                    assert trace_hit.get("cache_status") == "hit"
                    assert {s["id"] for s in direct_warm["sessions"]} == {"def-1", "wrk-1"}
                finally:
                    reset_api_slow_trace(tok)

                # Restore real offload_status_probe for WAL fingerprint SWR & sidebar prime.
                from tools.sliced_delegation import offload_status_probe as real_offload_status

                monkeypatch.setattr(profiles_routes, "offload_status_probe", real_offload_status, raising=False)

                # 3. Mutate state.db (targets_fp changes while age < max_stale_s): triggers singleflight SWR revalidation
                #    returning stale snapshot within soft deadline instead of cold-key thrash.
                _seed(worker_home, "wrk-2")
                entered.clear()
                release.clear()
                compute_state["gate_next"] = True
                t_swr = time.perf_counter()
                swr_resp = await api.get("/api/profiles/sessions", params={"limit": 20, "profile": "all"})
                swr_ms = (time.perf_counter() - t_swr) * 1000.0
                assert swr_resp.status_code == 200
                assert swr_ms < 450.0, f"Fingerprint change blocked past soft deadline ({swr_ms:.2f}ms)"
                assert {s["id"] for s in swr_resp.json()["sessions"]} == {"def-1", "wrk-1"}
                assert entered.is_set()
                assert compute_state["count"] == 2
                compute_state["gate_next"] = False
                release.set()
                assert profiles_routes._PROFILES_SESSIONS_SWR_CACHE.wait_idle(timeout_s=2.0)

                after_refresh = await api.get("/api/profiles/sessions", params={"limit": 20, "profile": "all"})
                assert {s["id"] for s in after_refresh.json()["sessions"]} == {"def-1", "wrk-1", "wrk-2"}

                # 4. Error payloads must never overwrite a clean stale snapshot.
                now[0] += 8.0  # stale
                compute_state["inject_error"] = True
                err_swr = await api.get("/api/profiles/sessions", params={"limit": 20, "profile": "all"})
                assert err_swr.status_code == 200
                assert err_swr.json()["errors"] == []
                assert {s["id"] for s in err_swr.json()["sessions"]} == {"def-1", "wrk-1", "wrk-2"}
                compute_state["inject_error"] = False

                # 5. Sidebar prime + warm hit under wedged AnyIO pool with 200/304 + cache_status=hit.
                sb_prime = await api.get("/api/profiles/sessions/sidebar", params={"recents_profile": "all"})
                assert sb_prime.status_code == 200
                sb_etag = sb_prime.headers.get("etag")
                assert sb_etag

                monkeypatch.setattr(profiles_routes, "offload_status_probe", _forbid_offload, raising=False)
                t_sb = time.perf_counter()
                sb_warm = await api.get("/api/profiles/sessions/sidebar", params={"recents_profile": "all"})
                sb_ms = (time.perf_counter() - t_sb) * 1000.0
                assert sb_warm.status_code == 200
                assert sb_ms < 50.0, f"Warm sidebar took {sb_ms:.2f}ms"
                sb_304 = await api.get(
                    "/api/profiles/sessions/sidebar",
                    params={"recents_profile": "all"},
                    headers={**headers, "if-none-match": sb_etag},
                )
                assert sb_304.status_code == 304

                sb_trace: dict = {}
                tok_sb = bind_api_slow_trace(sb_trace)
                try:
                    await profiles_routes.get_profiles_sessions_sidebar(recents_profile="all")
                    assert sb_trace.get("cache_status") == "hit"
                finally:
                    reset_api_slow_trace(tok_sb)
        finally:
            release.set()
            release_wedge.set()
            await wedge_task
            limiter.total_tokens = orig_tokens

    try:
        asyncio.run(_exercise())
    finally:
        ws.app.state.auth_required = prev_auth
        profiles_routes.invalidate_profiles_sessions_caches()


def test_self_relay_suppresses_outer_slow_log_and_relay_profiles_swr_timeout_and_backoff(monkeypatch):
    """Task 6.2: Self-relay strips spoofed hop headers and suppresses duplicate outer [API_ROUTE_SLOW], while /api/relay/<peer>/api/profiles coalesces via SWR, bounds reads to 8.0s, and enforces 15s per-(connection_id, actor_token) 409/unreachable backoff."""
    from fastapi import FastAPI
    import httpx

    from hermes_cli import webapp_relay_target as reach
    from hermes_cli.web_routers import webapp_relay_proxy as relay_mod
    from hermes_cli.web_server import ApiSlowRouteMiddleware

    assert hasattr(relay_mod, "_RELAY_PROFILES_SWR"), "_RELAY_PROFILES_SWR missing"
    assert hasattr(relay_mod, "invalidate_relay_profiles_cache"), "invalidate_relay_profiles_cache missing"
    assert getattr(relay_mod, "_RELAY_PROFILES_READ_TIMEOUT_S", None) == 8.0

    relay_mod.invalidate_relay_profiles_cache()
    monkeypatch.setattr(relay_mod, "_RELAY_PROFILES_TEST_TTL_S", 15.0, raising=False)
    monkeypatch.setattr(relay_mod, "_available", lambda _state: True)

    actor_holder = {"actor": "actor-a"}
    monkeypatch.setattr(relay_mod, "_actor", lambda _req: actor_holder["actor"])

    fake_clock = [100.0]
    slow_logs: list[str] = []

    class _CaptureLogger:
        def warning(self, msg, *args):
            slow_logs.append(msg % args if args else str(msg))

    inner_app = FastAPI()
    inner_app.include_router(relay_mod.router)

    @inner_app.get("/api/git/status")
    async def _slow_local_git_status():
        fake_clock[0] += 2.6  # 2600ms > 2000ms local_api threshold
        return {"branch": "main", "clean": True}

    wrapped_app = ApiSlowRouteMiddleware(
        inner_app,
        threshold_ms=2000.0,
        relay_threshold_ms=5000.0,
        clock=lambda: fake_clock[0],
        loop_lag_probe=lambda: 1.0,
        logger=_CaptureLogger(),
    )

    # Separate remote peer mock transport for vm-01, intel-nuc, hung-peer, and remote-slow.
    upstream_calls = {"vm-01": 0, "intel-nuc": 0, "hung-peer": 0, "remote-slow": 0}
    vm_entered = asyncio.Event()
    vm_release = asyncio.Event()
    never_set = asyncio.Event()
    intel_status = [401]

    def _stream_json(status: int, payload: dict, extra_headers: dict | None = None) -> httpx.Response:
        import json as _json

        raw = _json.dumps(payload).encode("utf-8")
        hdrs = {"content-type": "application/json", **(extra_headers or {})}
        hdrs.pop("content-length", None)
        hdrs.pop("Content-Length", None)
        return httpx.Response(status, headers=hdrs, stream=httpx.ByteStream(raw))

    async def _peer_handler(req: httpx.Request) -> httpx.Response:
        host = req.url.host
        if host == "self.local":
            # Forward into the SAME wrapped_app instance (self-relay), adding 3.0s outer transit so outer elapsed = 5.6s > 5.0s!
            fake_clock[0] += 3.0
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=wrapped_app), base_url="http://self.local") as self_c:
                sub = await self_c.request(req.method, str(req.url.raw_path, "latin-1"), headers=dict(req.headers))
                return httpx.Response(sub.status_code, headers=dict(sub.headers), stream=httpx.ByteStream(sub.content))
        if host == "remote-slow.local":
            upstream_calls["remote-slow"] += 1
            # Verify spoofed X-Hermes-Relay-Hop-Origin was stripped by proxy and replaced with process nonce!
            assert req.headers.get("x-hermes-relay-hop-origin") != "spoofed-by-attacker"
            fake_clock[0] += 5.5
            return _stream_json(200, {"branch": "remote"})
        if host == "vm-01.local":
            assert req.extensions.get("timeout", {}).get("read") == 8.0
            upstream_calls["vm-01"] += 1
            if upstream_calls["vm-01"] == 1:
                vm_entered.set()
                await vm_release.wait()
            return _stream_json(200, {"profiles": [{"name": "default"}, {"name": "ops"}]})
        if host == "intel-nuc.local":
            upstream_calls["intel-nuc"] += 1
            if intel_status[0] == 401:
                return _stream_json(401, {"detail": "bad token"})
            return _stream_json(200, {"profiles": [{"name": "nuc"}]})
        if host == "hung-peer.local":
            upstream_calls["hung-peer"] += 1
            await never_set.wait()
            return _stream_json(200, {"profiles": []})
        return _stream_json(404, {"detail": "not found"})

    targets = {
        "agent4070": reach.Target("agent4070", "Agent 4070", "http://self.local", {}, ""),
        "remote-slow": reach.Target("remote-slow", "Remote Slow", "http://remote-slow.local", {}, ""),
        "vm-01": reach.Target("vm-01", "VM 01", "http://vm-01.local", {}, ""),
        "intel-nuc": reach.Target("intel-nuc", "Intel NUC", "http://intel-nuc.local", {}, ""),
        "hung-peer": reach.Target("hung-peer", "Hung Peer", "http://hung-peer.local", {}, ""),
    }

    async def _fake_resolve(_state, cid, rejected=None, background=False, actor_token=""):
        return targets.get(cid)

    monkeypatch.setattr(relay_mod, "_resolve", _fake_resolve)

    async def _exercise():
        loop = asyncio.get_running_loop()
        peer_client = httpx.AsyncClient(
            transport=httpx.MockTransport(_peer_handler),
            follow_redirects=False,
            timeout=httpx.Timeout(connect=15.0, read=None, write=60.0, pool=15.0),
        )
        inner_app.state.webapp_relay_client = (loop, peer_client)
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=wrapped_app), base_url="http://browser.local"
            ) as browser:
                # 1. Spoofed headers to a non-self peer must be stripped and MUST NOT suppress [API_ROUTE_SLOW].
                slow_logs.clear()
                r_remote = await browser.get(
                    "/api/relay/remote-slow/api/git/status",
                    headers={"X-Hermes-Relay-Hop-Origin": "spoofed-by-attacker", "X-Hermes-Relay-Self": "1"},
                )
                assert r_remote.status_code == 200
                assert len(slow_logs) == 1
                assert "path=/api/relay/remote-slow/api/git/status" in slow_logs[0]

                # 2. Self-relay suppresses duplicate outer [API_ROUTE_SLOW] while keeping inner slow log + sandbox headers.
                slow_logs.clear()
                r_self = await browser.get(
                    "/api/relay/agent4070/api/git/status",
                    headers={"X-Hermes-Relay-Hop-Origin": "spoofed-by-attacker"},
                )
                assert r_self.status_code == 200
                assert r_self.headers.get("content-security-policy") == "sandbox"
                assert r_self.headers.get("cache-control") == "no-store"
                assert "x-hermes-relay-self" not in {k.lower() for k in r_self.headers.keys()}
                assert len(slow_logs) == 1, f"Expected 1 inner slow log only, got: {slow_logs}"
                assert "path=/api/git/status" in slow_logs[0]
                assert "route_class=local_api" in slow_logs[0]

                # 3. 4 concurrent GET /api/relay/vm-01/api/profiles requests coalesce onto 1 upstream call + 15s SWR cache.
                burst = [asyncio.create_task(browser.get("/api/relay/vm-01/api/profiles")) for _ in range(4)]
                for _ in range(500):
                    if vm_entered.is_set():
                        break
                    await asyncio.sleep(0)
                vm_release.set()
                vm_resps = await asyncio.gather(*burst)
                assert all(r.status_code == 200 and len(r.json()["profiles"]) == 2 for r in vm_resps)
                assert upstream_calls["vm-01"] == 1
                assert vm_resps[0].headers.get("content-security-policy") == "sandbox"
                assert vm_resps[0].headers.get("cache-control") == "no-store"

                # Warm follow-up hits SWR cache with 0 additional upstream calls.
                vm_warm = await browser.get("/api/relay/vm-01/api/profiles")
                assert vm_warm.status_code == 200
                assert vm_warm.headers.get("content-security-policy") == "sandbox"
                assert upstream_calls["vm-01"] == 1

                # 4. 409 relay_reconnect activates 15s per-(connection_id, actor_token) backoff for background probes.
                nuc_1 = await browser.get(
                    "/api/relay/intel-nuc/api/profiles", headers={"X-Hermes-Background": "1"}
                )
                assert nuc_1.status_code == 409
                assert upstream_calls["intel-nuc"] == 1

                nuc_bg_cached = await browser.get(
                    "/api/relay/intel-nuc/api/profiles", headers={"X-Hermes-Background": "1"}
                )
                assert nuc_bg_cached.status_code == 409
                assert upstream_calls["intel-nuc"] == 1  # short-circuited!

                # Different actor_token is isolated from actor-a's backoff.
                actor_holder["actor"] = "actor-b"
                nuc_other_actor = await browser.get(
                    "/api/relay/intel-nuc/api/profiles", headers={"X-Hermes-Background": "1"}
                )
                assert nuc_other_actor.status_code == 409
                assert upstream_calls["intel-nuc"] == 2
                actor_holder["actor"] = "actor-a"

                # Explicit non-background retry clears actor-a's backoff immediately.
                intel_status[0] = 200
                nuc_retry = await browser.get("/api/relay/intel-nuc/api/profiles")
                assert nuc_retry.status_code == 200
                assert upstream_calls["intel-nuc"] == 3

                # close_gateway_sockets clears SWR cache (and backoff) for that connection.
                relay_mod.close_gateway_sockets("vm-01")
                vm_after_close = await browser.get("/api/relay/vm-01/api/profiles")
                assert vm_after_close.status_code == 200
                assert upstream_calls["vm-01"] == 2

                # 5. Bounded read timeout aborts hung peer cleanly with 502 instead of hanging indefinitely.
                monkeypatch.setattr(relay_mod, "_RELAY_PROFILES_READ_TIMEOUT_S", 0.12, raising=False)
                hung_resp = await browser.get(
                    "/api/relay/hung-peer/api/profiles", headers={"X-Hermes-Background": "1"}
                )
                assert hung_resp.status_code == 502
                assert upstream_calls["hung-peer"] == 1
                # Subsequent background probe hits 15s backoff without re-dialing hung-peer.
                hung_bg = await browser.get(
                    "/api/relay/hung-peer/api/profiles", headers={"X-Hermes-Background": "1"}
                )
                assert hung_bg.status_code == 502
                assert upstream_calls["hung-peer"] == 1
        finally:
            await peer_client.aclose()
            relay_mod.invalidate_relay_profiles_cache()

    asyncio.run(_exercise())


def test_plugin_gate_pool_and_hosted_plugin_manifest_cache_under_wedged_default_pool(tmp_path, monkeypatch):
    """Task 7.3: plugin_gate_pool() isolates _plugin_api_request_refused, in_process_router_refused, _hosted_plugin_for_request (with manifest-mtime cache), and _secondary_hosted_plugin from wedged default AnyIO pool while recording dep_ms and proxy_wait_ms."""
    import anyio
    import time
    from types import SimpleNamespace

    from fastapi import FastAPI, Response
    import httpx

    from hermes_cli import config_backend, plugin_isolation, plugins_cmd, web_server as ws
    from hermes_cli import web_server_dashboard as wsd
    from hermes_cli import web_server_plugin_profiles as wspp
    from tools import sliced_delegation as sd

    assert getattr(sd, "PLUGIN_GATE_POOL_MAX_WORKERS", None) == 4
    assert hasattr(sd, "plugin_gate_pool") and hasattr(sd, "offload_plugin_gate")

    fake_home = tmp_path / "launch_home"
    plugin_root = fake_home / "plugins" / "openspec"
    dash_dir = plugin_root / "dashboard"
    dash_dir.mkdir(parents=True)
    (fake_home / "config.yaml").write_text("plugins:\n  enabled:\n    - openspec\n", encoding="utf-8")
    manifest = dash_dir / "manifest.json"
    manifest.write_text('{"name":"openspec","api":"plugin_api.py"}\n', encoding="utf-8")
    api_py = dash_dir / "plugin_api.py"
    api_py.write_text("router = None\n", encoding="utf-8")

    monkeypatch.setenv("HERMES_HOME", str(fake_home))
    monkeypatch.setattr(wsd, "get_process_hermes_home", lambda: fake_home)
    monkeypatch.setattr(wspp, "get_process_hermes_home", lambda: fake_home)

    plugin_entry = {
        "name": "openspec",
        "source": "user",
        "_dir": dash_dir,
        "_api_file": api_py,
        "_spellings": frozenset({"openspec"}),
        "_owned": frozenset({"openspec"}),
        "_stamp": wsd._dashboard_stamp(plugin_root),
    }

    rescan_calls = {"n": 0}
    enabled_set_calls = {"n": 0}

    def _fake_get_dashboard_plugins(force_rescan=False):
        if ws._dashboard_plugins_cache is None or force_rescan:
            rescan_calls["n"] += 1
            plugin_entry["_stamp"] = wsd._dashboard_stamp(plugin_root)
            ws._dashboard_plugins_cache = [dict(plugin_entry)]
        return list(ws._dashboard_plugins_cache)

    def _fake_get_enabled_set():
        enabled_set_calls["n"] += 1
        return {"openspec"}

    monkeypatch.setattr(ws, "_get_dashboard_plugins", _fake_get_dashboard_plugins)
    monkeypatch.setattr(ws, "_dashboard_plugins_cache", None)
    monkeypatch.setattr(plugins_cmd, "_get_enabled_set", _fake_get_enabled_set)
    monkeypatch.setattr(plugins_cmd, "_get_disabled_set", lambda: set())
    monkeypatch.setattr(plugin_isolation, "refuse_moved_plugin_dir", lambda _d: None)
    monkeypatch.setattr(
        plugin_isolation,
        "requested_plugin_host",
        lambda: SimpleNamespace(home=fake_home, asgi_request=lambda *_a, **_kw: {"status": 200, "headers": [], "body": b'{"ok":true}'}),
    )

    gen = [1]
    monkeypatch.setattr(config_backend, "config_write_generation", lambda: gen[0])
    if hasattr(wsd, "_invalidate_hosted_plugin_target_cache"):
        wsd._invalidate_hosted_plugin_target_cache()

    captured_traces: list[dict] = []

    async def _fake_run_hosted_request(_home, _name, _call):
        return Response(content=b'{"sources":[]}', media_type="application/json", headers={"X-Cache": "hit"})

    monkeypatch.setattr(wspp, "run_hosted_request", _fake_run_hosted_request)

    sub_app = FastAPI()
    sub_app.state.auth_required = False
    wsd._mount_hosted_plugin_api(sub_app, plugin_entry, "plugin_api.py")

    async def _capture_trace_mw(request, call_next):
        resp = await call_next(request)
        tr = request.scope.get("_plugin_budget_trace")
        if isinstance(tr, dict):
            captured_traces.append(dict(tr))
        return resp

    sub_app.middleware("http")(_capture_trace_mw)
    sub_app.middleware("http")(ws._plugin_api_runtime_gate)
    sub_app.add_middleware(ws.PluginApiBudgetMiddleware, loop_lag_probe=lambda: 0.0)
    headers = {ws._SESSION_HEADER_NAME: ws._SESSION_TOKEN}

    async def _exercise():
        # Wedge AnyIO's default threadpool limiter so ANY run_in_threadpool hangs!
        limiter = anyio.to_thread.current_default_thread_limiter()
        orig_tokens = limiter.total_tokens
        limiter.total_tokens = 1
        wedge_ready = threading.Event()
        release_wedge = threading.Event()
        wedge_task = asyncio.create_task(
            anyio.to_thread.run_sync(lambda: (wedge_ready.set(), release_wedge.wait(timeout=5.0)), limiter=limiter)
        )
        for _ in range(500):
            if wedge_ready.is_set():
                break
            await asyncio.sleep(0)

        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=sub_app), base_url="http://testserver", headers=headers
            ) as api:
                r1 = await api.get("/api/plugins/openspec/sources")
                assert r1.status_code == 200
                assert rescan_calls["n"] == 1
                assert enabled_set_calls["n"] == 1

                # Warm second call hits manifest-mtime-verified launch-profile cache (< 50ms) with 0 extra enabled_set / rescan calls!
                t0 = time.perf_counter()
                r2 = await api.get("/api/plugins/openspec/sources")
                warm_ms = (time.perf_counter() - t0) * 1000.0
                assert r2.status_code == 200
                assert warm_ms < 50.0, f"Hosted plugin warm forward took {warm_ms:.2f}ms"
                assert rescan_calls["n"] == 1
                assert enabled_set_calls["n"] == 1
                assert captured_traces
                last_trace = captured_traces[-1]
                assert last_trace.get("hosted_proxy") is True
                assert isinstance(last_trace.get("dep_ms"), float) and last_trace["dep_ms"] >= 0.0
                assert isinstance(last_trace.get("proxy_wait_ms"), float) and last_trace["proxy_wait_ms"] >= 0.0

                # Touching manifest.json mtime/content (_dashboard_stamp change) invalidates cached target immediately.
                manifest.write_text('{"name":"openspec","api":"plugin_api.py","v":2}\n', encoding="utf-8")
                r3 = await api.get("/api/plugins/openspec/sources")
                assert r3.status_code == 200
                assert rescan_calls["n"] == 2
                assert enabled_set_calls["n"] == 2

                # Advancing config_write_generation() also invalidates cached target immediately.
                gen[0] += 1
                r4 = await api.get("/api/plugins/openspec/sources")
                assert r4.status_code == 200
                assert enabled_set_calls["n"] == 3
        finally:
            release_wedge.set()
            await wedge_task
            limiter.total_tokens = orig_tokens

    asyncio.run(_exercise())
