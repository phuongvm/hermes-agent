"""Task 1.5 — Bundled hermes-achievements event-loop offload & async 202 /rescan tests."""
from __future__ import annotations

import asyncio
import importlib.util
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

PLUGIN_MODULE_PATH = (
    Path(__file__).resolve().parents[2]
    / "plugins"
    / "hermes-achievements"
    / "dashboard"
    / "plugin_api.py"
)


@pytest.fixture
def achievements_module(tmp_path, monkeypatch):
    """Load a fresh isolated instance of hermes-achievements dashboard/plugin_api.py."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    spec = importlib.util.spec_from_file_location(
        f"hermes_achievements_offload_{id(tmp_path)}",
        PLUGIN_MODULE_PATH,
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    yield module
    thread = getattr(module, "_BACKGROUND_SCAN_THREAD", None)
    if thread is not None and thread.is_alive():
        thread.join(timeout=2.0)


async def _measure_max_loop_lag_during(coro) -> tuple[Any, float]:
    """Run ``coro`` concurrently with a 5 ms loop ticker and return (result, max_lag_ms)."""
    stop = False
    max_lag_s = 0.0
    interval_s = 0.005

    async def _ticker() -> None:
        nonlocal max_lag_s
        last = time.perf_counter()
        while not stop:
            await asyncio.sleep(interval_s)
            now = time.perf_counter()
            lag = max(0.0, (now - last) - interval_s)
            if lag > max_lag_s:
                max_lag_s = lag
            last = now

    ticker_task = asyncio.create_task(_ticker())
    await asyncio.sleep(interval_s)
    try:
        result = await coro
    finally:
        stop = True
        await ticker_task
    return result, max_lag_s * 1000.0


def test_read_routes_offload_evaluate_all_from_event_loop(achievements_module, monkeypatch):
    """GET /achievements, /recent-unlocks, and /sessions/{id}/badges must not block the asyncio loop."""
    sample_snapshot = {
        "achievements": [
            {
                "id": "let_him_cook",
                "name": "Let Him Cook",
                "unlocked": True,
                "unlocked_at": 1700000000,
            }
        ],
        "sessions": [
            {
                "session_id": "sess-1",
                "tool_call_count": 250,
                "tool_names": ["terminal"],
            }
        ],
        "unlocked_count": 1,
        "discovered_count": 1,
        "secret_count": 0,
        "total_count": 1,
        "error": None,
        "generated_at": int(time.time()),
        "scan_meta": {"mode": "full", "sessions_total": 1},
    }

    call_threads: list[int] = []

    def slow_evaluate_all(force: bool = False) -> dict[str, Any]:
        call_threads.append(threading.get_ident())
        time.sleep(0.18)
        return sample_snapshot

    monkeypatch.setattr(achievements_module, "evaluate_all", slow_evaluate_all)

    app = FastAPI()
    app.include_router(achievements_module.router, prefix="/api/plugins/hermes-achievements")

    async def _exercise() -> None:
        loop_thread = threading.get_ident()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            for path in (
                "/api/plugins/hermes-achievements/achievements",
                "/api/plugins/hermes-achievements/recent-unlocks",
                "/api/plugins/hermes-achievements/sessions/sess-1/badges",
            ):
                resp, max_lag_ms = await _measure_max_loop_lag_during(client.get(path))
                assert resp.status_code == 200, f"{path} failed: {resp.text}"
                assert max_lag_ms < 50.0, (
                    f"{path} blocked asyncio event loop for {max_lag_ms:.1f} ms (budget < 50 ms)"
                )
        assert len(call_threads) == 3
        assert all(tid != loop_thread for tid in call_threads), (
            "evaluate_all() executed on the asyncio event loop thread instead of a worker thread"
        )

    asyncio.run(_exercise())


def test_post_rescan_returns_202_and_triggers_background_scan_without_blocking(
    achievements_module, monkeypatch
):
    """POST /rescan must return HTTP 202 immediately and run _start_background_scan asynchronously."""
    scan_started = threading.Event()
    release_scan = threading.Event()

    def slow_scan(*args, **kwargs) -> None:
        achievements_module._SCAN_STATUS.update(state="running", started_at=int(time.time()))
        scan_started.set()
        release_scan.wait(timeout=3.0)
        achievements_module._SCAN_STATUS.update(state="idle", finished_at=int(time.time()))

    monkeypatch.setattr(achievements_module, "_run_scan_and_update_cache", slow_scan)

    app = FastAPI()
    app.include_router(achievements_module.router, prefix="/api/plugins/hermes-achievements")

    async def _exercise() -> dict[str, Any]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            resp, max_lag_ms = await _measure_max_loop_lag_during(
                client.post("/api/plugins/hermes-achievements/rescan")
            )
            assert resp.status_code == 202, f"expected 202 Accepted, got {resp.status_code}: {resp.text}"
            assert max_lag_ms < 50.0, f"POST /rescan blocked event loop for {max_lag_ms:.1f} ms"
            assert scan_started.wait(timeout=1.5), "background scan did not start on POST /rescan"
            return resp.json()

    try:
        body = asyncio.run(_exercise())
    finally:
        release_scan.set()
        thread = achievements_module._BACKGROUND_SCAN_THREAD
        if thread is not None:
            thread.join(timeout=2.0)

    assert body["ok"] is True
    assert body["accepted"] is True
    assert "scan_meta" in body
    assert isinstance(body["scan_meta"].get("status"), dict)
