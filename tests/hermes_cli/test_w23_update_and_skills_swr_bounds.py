"""W2.3: Off-loop probes and SingleflightSWRCache 20s bounds for update/check & skills/hub/updates."""

from __future__ import annotations

import asyncio
import threading
import time

import httpx
import pytest

from hermes_cli import config as cfg_mod, web_server as ws
from hermes_cli.web_routers import actions as actions_router, skills as skills_router


@pytest.mark.anyio
async def test_update_check_runs_probes_off_loop_caches_and_bounds_cold_hang(monkeypatch, _isolate_hermes_home):
    assert getattr(actions_router, "_UPDATE_CHECK_DEADLINE_S", None) == 20.0
    if hasattr(actions_router, "reset_update_check_cache_for_tests"):
        actions_router.reset_update_check_cache_for_tests()

    loop_tid = threading.get_ident()
    probe_threads: list[int] = []
    check_calls = {"n": 0}

    def fake_detect(root):
        probe_threads.append(threading.get_ident())
        return "git"

    def fake_is_commit(root):
        probe_threads.append(threading.get_ident())
        return False

    monkeypatch.setattr(cfg_mod, "detect_install_method", fake_detect)
    monkeypatch.setattr(actions_router, "is_commit_build", fake_is_commit)
    monkeypatch.setattr(
        "hermes_cli.source_check.check_for_updates",
        lambda **kw: (check_calls.__setitem__("n", check_calls["n"] + 1) or {"behind": 2, "commits": []}),
    )

    headers = {ws._SESSION_HEADER_NAME: ws._SESSION_TOKEN}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=ws.app), base_url="http://127.0.0.1", headers=headers) as ac:
        resps = await asyncio.gather(*(ac.get("/api/hermes/update/check") for _ in range(5)))
        assert all(r.status_code == 200 and r.json()["behind"] == 2 for r in resps)
        assert check_calls["n"] == 1
        assert probe_threads and all(
            tid != loop_tid for tid in probe_threads
        ), "Sync update probes ran directly on the asyncio event loop thread!"

        # Warm repeat hits SingleflightSWRCache without calling check_for_updates again.
        r_warm = await ac.get("/api/hermes/update/check")
        assert r_warm.status_code == 200 and r_warm.json()["behind"] == 2
        assert check_calls["n"] == 1

        # Cold hang past bounded deadline returns graceful behind=None fallback instead of hanging 30s.
        actions_router.reset_update_check_cache_for_tests()
        release = threading.Event()
        monkeypatch.setattr(actions_router, "_UPDATE_CHECK_DEADLINE_S", 0.15)
        monkeypatch.setattr(
            "hermes_cli.source_check.check_for_updates",
            lambda **kw: (release.wait(timeout=5.0), {"behind": 9, "commits": []})[1],
        )
        try:
            t0 = time.perf_counter()
            r_hung = await ac.get("/api/hermes/update/check")
            elapsed = time.perf_counter() - t0
            assert r_hung.status_code == 200
            assert elapsed < 1.5, elapsed
            body = r_hung.json()
            assert body["behind"] is None
            assert body["update_available"] is False
            assert "Couldn't reach the update source" in body["message"]
        finally:
            release.set()
            actions_router.reset_update_check_cache_for_tests()


@pytest.mark.anyio
async def test_skills_hub_updates_swr_caches_and_bounds_cold_hang(monkeypatch, _isolate_hermes_home):
    assert getattr(skills_router, "_SKILL_HUB_UPDATES_DEADLINE_S", None) == 20.0
    if hasattr(skills_router, "reset_skill_hub_updates_cache_for_tests"):
        skills_router.reset_skill_hub_updates_cache_for_tests()

    calls = {"n": 0}

    def fast_updates():
        calls["n"] += 1
        return [{"name": "demo", "identifier": "official/general/demo", "source": "official", "status": "update_available"}]

    monkeypatch.setattr("tools.skills_hub_install.check_for_skill_updates", fast_updates)
    headers = {ws._SESSION_HEADER_NAME: ws._SESSION_TOKEN}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=ws.app), base_url="http://127.0.0.1", headers=headers) as ac:
        r1 = await ac.get("/api/skills/hub/updates")
        r2 = await ac.get("/api/skills/hub/updates")
        assert r1.status_code == r2.status_code == 200
        assert r1.json() == {"updates": [{"name": "demo", "identifier": "official/general/demo", "source": "official"}]}
        assert calls["n"] == 1

        # Cold hang past bounded deadline returns degraded empty updates quickly instead of hanging 120s.
        skills_router.reset_skill_hub_updates_cache_for_tests()
        release = threading.Event()
        monkeypatch.setattr(skills_router, "_SKILL_HUB_UPDATES_DEADLINE_S", 0.15)
        monkeypatch.setattr(
            "tools.skills_hub_install.check_for_skill_updates",
            lambda: (release.wait(timeout=5.0), [])[1],
        )
        try:
            t0 = time.perf_counter()
            r_hung = await ac.get("/api/skills/hub/updates")
            elapsed = time.perf_counter() - t0
            assert r_hung.status_code == 200
            assert elapsed < 1.5, elapsed
            assert r_hung.json()["updates"] == []
            assert r_hung.json().get("degraded") is True
        finally:
            release.set()
            skills_router.reset_skill_hub_updates_cache_for_tests()
