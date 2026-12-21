"""Tasks 3.1 & 3.2: Kanban /boards N+1 + git elimination and /board async-pure DB-sig ETag cache."""

from __future__ import annotations

import hashlib
import sqlite3
import subprocess
import threading
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_db_workspace as kbw
from plugins.kanban.dashboard import plugin_api as kapi


class _Clock:
    def __init__(self) -> None:
        self.now = 10_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def kanban_env(tmp_path, monkeypatch):
    home = tmp_path / "hermes_home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()

    clock = _Clock()
    if hasattr(kapi, "invalidate_boards_list_cache"):
        kapi.invalidate_boards_list_cache()
    if hasattr(kapi, "reset_kanban_api_caches_for_tests"):
        kapi.reset_kanban_api_caches_for_tests()
    monkeypatch.setattr(kapi, "_kanban_cache_clock", clock, raising=False)

    app = FastAPI()
    app.include_router(kapi.router, prefix="/api/plugins/kanban")
    client = TestClient(app)
    yield client, tmp_path, home, clock
    if hasattr(kapi, "reset_kanban_api_caches_for_tests"):
        kapi.reset_kanban_api_caches_for_tests()


def test_warm_boards_executes_zero_git_spawns_zero_sqlite_connects_and_supports_etag_304(
    kanban_env, monkeypatch
):
    client, tmp_path, _home, clock = kanban_env

    # Provision 6 boards total (default + 5 named; 3 with git workdirs).
    for idx in range(1, 6):
        wdir = tmp_path / f"proj_{idx}"
        wdir.mkdir()
        if idx <= 3:
            subprocess.run(["git", "init", "-q", str(wdir)], check=True)
        r = client.post(
            "/api/plugins/kanban/boards",
            json={"slug": f"board-{idx}", "default_workdir": str(wdir)},
        )
        assert r.status_code == 200, r.text

    git_calls: list[str] = []
    real_git_toplevel = kbw._git_toplevel

    def spy_git_toplevel(path: Path):
        git_calls.append(str(path))
        return real_git_toplevel(path)

    sql_connects: list[str] = []
    real_connect = kbc.connect

    def spy_connect(*args, **kwargs):
        sql_connects.append(str(kwargs.get("board") or (args[0] if args else "default")))
        return real_connect(*args, **kwargs)

    # Clear caches so first GET /boards is a true cold fill.
    kapi.reset_kanban_api_caches_for_tests()
    monkeypatch.setattr(kbw, "_git_toplevel", spy_git_toplevel)
    monkeypatch.setattr(kbc, "connect", spy_connect)

    r1 = client.get("/api/plugins/kanban/boards")
    assert r1.status_code == 200
    etag1 = r1.headers.get("etag")
    assert etag1
    boards1 = r1.json()["boards"]
    assert len(boards1) == 6
    by_slug = {b["slug"]: b for b in boards1}
    assert by_slug["board-1"]["default_workspace_kind"] == "worktree"
    assert by_slug["board-4"]["default_workspace_kind"] == "dir"

    git_calls.clear()
    sql_connects.clear()

    # Consecutive warm GET /boards within 5s TTL: 0 git calls, 0 SQLite connects.
    r2 = client.get("/api/plugins/kanban/boards")
    assert r2.status_code == 200
    assert r2.headers.get("x-cache") == "hit"
    assert git_calls == []
    assert sql_connects == []

    # Matching If-None-Match returns 304 Not Modified with 0 git/SQLite work.
    r304 = client.get("/api/plugins/kanban/boards", headers={"If-None-Match": etag1})
    assert r304.status_code == 304
    assert r304.content == b""
    assert git_calls == []
    assert sql_connects == []

    # Advance 6s and 60s (> 5s boards TTL): unchanged boards + DB signatures reuse cached snapshot!
    clock.now += 6.0
    r_mid = client.get("/api/plugins/kanban/boards")
    assert r_mid.status_code == 200
    assert r_mid.headers.get("x-cache") == "hit"
    assert git_calls == [], f"Expected 0 git calls within 60s workspace-kind TTL, got {git_calls}"
    assert sql_connects == [], f"Expected 0 SQLite connects when boards+DB sigs unchanged, got {sql_connects}"

    clock.now += 60.0
    r_60s = client.get("/api/plugins/kanban/boards", headers={"If-None-Match": etag1})
    assert r_60s.status_code == 304
    assert r_60s.headers.get("x-cache") == "hit"
    assert sql_connects == []

    # Task mutation invalidates /boards immediately so counts & ETag update without waiting 5s.
    create_resp = client.post(
        "/api/plugins/kanban/tasks",
        json={"title": "New card", "status": "todo"},
    )
    assert create_resp.status_code in (200, 201), create_resp.text

    r_after = client.get("/api/plugins/kanban/boards", headers={"If-None-Match": etag1})
    assert r_after.status_code == 200
    assert r_after.headers.get("x-cache") == "miss"
    etag2 = r_after.headers.get("etag")
    assert etag2 and etag2 != etag1
    default_entry = next(b for b in r_after.json()["boards"] if b["slug"] == "default")
    assert default_entry["total"] >= 1

    # Direct external DB mutation (without HTTP router invalidation) also updates /boards via DB sig!
    from contextlib import closing
    with closing(kbc.connect()) as ext_conn:
        kb.create_task(ext_conn, title="External CLI card")
        ext_conn.commit()
    r_ext = client.get("/api/plugins/kanban/boards", headers={"If-None-Match": etag2})
    assert r_ext.status_code == 200
    assert r_ext.headers.get("x-cache") == "miss"
    assert r_ext.headers.get("etag") != etag2


@pytest.mark.anyio
async def test_active_workers_coalesces_concurrent_polls_and_serves_db_sig_etag_304(
    tmp_path, monkeypatch
):
    import asyncio
    import httpx
    from tests.hermes_cli.test_plugin_io_budgets_ci1 import lint_plugin_api_ast

    plugin_src = (Path(__file__).resolve().parents[2] / "plugins/kanban/dashboard/plugin_api.py").read_text(
        encoding="utf-8-sig"
    )
    read_route_violations = [
        v for v in lint_plugin_api_ast(plugin_src, filename="kanban/dashboard/plugin_api.py")
        if any(fn in v for fn in ("list_active_workers", "list_boards", "get_board"))
    ]
    assert read_route_violations == []

    home = tmp_path / "hermes_home_workers"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    clock = _Clock()
    kapi.reset_kanban_api_caches_for_tests()
    monkeypatch.setattr(kapi, "_kanban_cache_clock", clock, raising=False)

    # Seed one running worker row in task_runs + tasks.
    from contextlib import closing
    with closing(kbc.connect()) as conn:
        task_id = kb.create_task(conn, title="Active worker card", assignee="coder")
        conn.execute(
            "UPDATE tasks SET status = 'running', worker_pid = 4242, claim_lock = 'lk1' WHERE id = ?",
            (task_id,),
        )
        conn.execute(
            "INSERT INTO task_runs (task_id, profile, status, claim_lock, worker_pid, started_at) "
            "VALUES (?, 'coder', 'running', 'lk1', 4242, 1700000000)",
            (task_id,),
        )
        conn.commit()

    entered = threading.Event()
    release = threading.Event()
    connect_calls = {"n": 0}
    count_lock = threading.Lock()
    real_connect = kbc.connect

    def gated_connect(*args, **kwargs):
        with count_lock:
            connect_calls["n"] += 1
            first = connect_calls["n"] == 1
        if first:
            entered.set()
            assert release.wait(5), "test did not release gated connect"
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(kbc, "connect", gated_connect)

    app = FastAPI()
    app.include_router(kapi.router, prefix="/api/plugins/kanban")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as ac:
        # 1. Cold burst of 4 concurrent polls coalesces into 1 SQLite connect.
        cold_tasks = [asyncio.create_task(ac.get("/api/plugins/kanban/workers/active")) for _ in range(4)]
        for _ in range(500):
            if entered.is_set():
                break
            await asyncio.sleep(0)
        release.set()
        cold_resps = await asyncio.gather(*cold_tasks)
        assert all(r.status_code == 200 for r in cold_resps)
        assert connect_calls["n"] == 1
        etag1 = cold_resps[0].headers.get("etag")
        assert etag1
        assert all(r.headers.get("etag") == etag1 for r in cold_resps)
        assert cold_resps[0].json()["count"] == 1

        # 2. Warm burst of 4 concurrent polls within TTL hits cache with 0 SQLite connects.
        warm_resps = await asyncio.gather(
            *[ac.get("/api/plugins/kanban/workers/active") for _ in range(4)]
        )
        assert all(r.status_code == 200 for r in warm_resps)
        assert all(r.headers.get("x-cache") == "hit" for r in warm_resps)
        assert connect_calls["n"] == 1

        # 3. Matching If-None-Match returns 304 Not Modified with X-Cache: hit and 0 SQLite connects.
        r304 = await ac.get("/api/plugins/kanban/workers/active", headers={"If-None-Match": etag1})
        assert r304.status_code == 304
        assert r304.headers.get("x-cache") == "hit"
        assert r304.content == b""
        assert connect_calls["n"] == 1

        # 4. Unknown board query param still returns 404.
        r404 = await ac.get("/api/plugins/kanban/workers/active?board=nonexistent")
        assert r404.status_code == 404

        # 5. Ending the worker run in SQLite changes DB signature -> immediate miss + updated count=0.
        monkeypatch.setattr(kbc, "connect", real_connect)
        with closing(real_connect()) as conn:
            conn.execute("UPDATE task_runs SET ended_at = 1700000099, status = 'done' WHERE task_id = ?", (task_id,))
            conn.execute("UPDATE tasks SET status = 'done', worker_pid = NULL WHERE id = ?", (task_id,))
            conn.commit()

        r_after = await ac.get("/api/plugins/kanban/workers/active", headers={"If-None-Match": etag1})
        assert r_after.status_code == 200
        assert r_after.headers.get("x-cache") == "miss"
        assert r_after.headers.get("etag") != etag1
        assert r_after.json()["count"] == 0


@pytest.mark.anyio
async def test_board_endpoint_offloads_get_current_board_and_serves_db_sig_etag_304(
    tmp_path, monkeypatch
):
    import httpx

    home = tmp_path / "hermes_home_async"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    if hasattr(kapi, "reset_kanban_api_caches_for_tests"):
        kapi.reset_kanban_api_caches_for_tests()

    loop_thread_id = threading.get_ident()
    seen_get_current_threads: list[int] = []
    real_get_current = kb.get_current_board

    def tracked_get_current_board():
        seen_get_current_threads.append(threading.get_ident())
        return real_get_current()

    list_tasks_calls = {"n": 0}
    real_list_tasks = kb.list_tasks

    def tracked_list_tasks(*args, **kwargs):
        list_tasks_calls["n"] += 1
        return real_list_tasks(*args, **kwargs)

    monkeypatch.setattr(kb, "get_current_board", tracked_get_current_board)
    monkeypatch.setattr(kb, "list_tasks", tracked_list_tasks)

    app = FastAPI()
    app.include_router(kapi.router, prefix="/api/plugins/kanban")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as ac:
        r1 = await ac.get("/api/plugins/kanban/board")
        assert r1.status_code == 200
        etag1 = r1.headers.get("etag")
        assert etag1
        assert list_tasks_calls["n"] == 1
        assert seen_get_current_threads, "Expected get_current_board() to run"
        assert all(
            tid != loop_thread_id for tid in seen_get_current_threads
        ), "kanban_db.get_current_board() ran synchronously on the asyncio event loop thread!"

        # Warm call with unchanged DB signature hits cache without calling list_tasks.
        r2 = await ac.get("/api/plugins/kanban/board")
        assert r2.status_code == 200
        assert r2.headers.get("x-cache") == "hit"
        assert list_tasks_calls["n"] == 1

        # Warm call with matching If-None-Match returns 304 Not Modified.
        r304 = await ac.get("/api/plugins/kanban/board", headers={"If-None-Match": etag1})
        assert r304.status_code == 304
        assert r304.content == b""
        assert list_tasks_calls["n"] == 1

        # Direct DB write changes kanban.db/-wal signature -> cache invalidates automatically!
        rc = await ac.post("/api/plugins/kanban/tasks", json={"title": "Card 2", "status": "todo"})
        assert rc.status_code in (200, 201)
        r_after = await ac.get("/api/plugins/kanban/board", headers={"If-None-Match": etag1})
        assert r_after.status_code == 200
        assert r_after.headers.get("etag") != etag1
        assert list_tasks_calls["n"] == 2


def test_kanban_board_and_active_workers_stay_x_cache_hit_past_15s_until_db_mutates(
    kanban_env, monkeypatch
):
    """Task 7.1: _BOARD_SNAPSHOT_CACHE and _ACTIVE_WORKERS_CACHE use ttl_s=None (pure _board_db_signature) so idle boards remain X-Cache: hit after 300s while mutations invalidate immediately."""
    from contextlib import closing

    client, _tmp_path, _home, clock = kanban_env
    assert kapi._BOARD_SNAPSHOT_CACHE_TTL_S is None
    assert kapi._ACTIVE_WORKERS_CACHE_TTL_S is None

    create_resp = client.post(
        "/api/plugins/kanban/tasks",
        json={"title": "Idle board card", "status": "todo"},
    )
    assert create_resp.status_code in (200, 201)

    kapi.reset_kanban_api_caches_for_tests()
    sql_connects: list[str] = []
    real_connect = kbc.connect

    def spy_connect(*args, **kwargs):
        sql_connects.append("connect")
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(kbc, "connect", spy_connect)

    b1 = client.get("/api/plugins/kanban/board")
    w1 = client.get("/api/plugins/kanban/workers/active")
    assert b1.status_code == 200 and b1.headers.get("x-cache") == "miss"
    assert w1.status_code == 200 and w1.headers.get("x-cache") == "miss"
    b_etag = b1.headers.get("etag")
    w_etag = w1.headers.get("etag")
    assert b_etag and w_etag
    sql_connects.clear()

    # Advance 300.0s (> former 15.0s TTL) with zero DB mutations: must remain X-Cache: hit with 0 SQLite connects!
    clock.now += 300.0
    b2 = client.get("/api/plugins/kanban/board")
    w2 = client.get("/api/plugins/kanban/workers/active")
    assert b2.status_code == 200 and b2.headers.get("x-cache") == "hit"
    assert w2.status_code == 200 and w2.headers.get("x-cache") == "hit"
    b304 = client.get("/api/plugins/kanban/board", headers={"If-None-Match": b_etag})
    w304 = client.get("/api/plugins/kanban/workers/active", headers={"If-None-Match": w_etag})
    assert b304.status_code == 304 and b304.headers.get("x-cache") == "hit"
    assert w304.status_code == 304 and w304.headers.get("x-cache") == "hit"
    assert sql_connects == []

    # Mutate SQLite DB directly (external commit) -> immediate X-Cache: miss on both endpoints!
    monkeypatch.setattr(kbc, "connect", real_connect)
    with closing(real_connect()) as conn:
        tid = kb.create_task(conn, title="Mutated card", assignee="coder")
        conn.execute(
            "UPDATE tasks SET status = 'running', worker_pid = 9999, claim_lock = 'lk9' WHERE id = ?",
            (tid,),
        )
        conn.execute(
            "INSERT INTO task_runs (task_id, profile, status, claim_lock, worker_pid, started_at) "
            "VALUES (?, 'coder', 'running', 'lk9', 9999, 1700000500)",
            (tid,),
        )
        conn.commit()

    b_after = client.get("/api/plugins/kanban/board")
    w_after = client.get("/api/plugins/kanban/workers/active")
    assert b_after.status_code == 200 and b_after.headers.get("x-cache") == "miss"
    assert w_after.status_code == 200 and w_after.headers.get("x-cache") == "miss"
    assert w_after.json()["count"] == 1
