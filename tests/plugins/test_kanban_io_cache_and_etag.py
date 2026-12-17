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

    # Advance 6s (> 5s boards TTL, < 60s workspace-kind TTL): SQLite counts refresh, still 0 git calls!
    clock.now += 6.0
    r_mid = client.get("/api/plugins/kanban/boards")
    assert r_mid.status_code == 200
    assert git_calls == [], f"Expected 0 git calls within 60s workspace-kind TTL, got {git_calls}"

    # Task mutation invalidates /boards immediately so counts & ETag update without waiting 5s.
    create_resp = client.post(
        "/api/plugins/kanban/tasks",
        json={"title": "New card", "status": "todo"},
    )
    assert create_resp.status_code in (200, 201), create_resp.text

    r_after = client.get("/api/plugins/kanban/boards", headers={"If-None-Match": etag1})
    assert r_after.status_code == 200
    assert r_after.headers.get("etag") != etag1
    default_entry = next(b for b in r_after.json()["boards"] if b["slug"] == "default")
    assert default_entry["total"] >= 1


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
