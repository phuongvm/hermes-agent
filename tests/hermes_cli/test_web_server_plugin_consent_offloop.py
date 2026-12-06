"""Regression tests for Cluster C: off-loop plugin consent/discovery,
zero-deepcopy startup readiness, and default-executor starvation isolation."""

from __future__ import annotations

import asyncio
import concurrent.futures
import itertools
import json
import threading
import time
from pathlib import Path

import httpx
import pytest
from fastapi import APIRouter, Depends

from hermes_cli import config as config_mod
from hermes_cli import config_backend, profiles
from hermes_cli import web_server, web_server_dashboard, web_server_plugin_profiles
from hermes_cli.dashboard_auth.base import DashboardAuthProvider, Session
from hermes_constants import reset_hermes_home_override, set_hermes_home_override


@pytest.fixture()
def isolated_plugin_homes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Set up isolated launch + secondary profile homes with user and bundled plugin fixtures."""
    default_home = tmp_path / ".hermes"
    profiles_root = default_home / "profiles"
    secondary_home = profiles_root / "worker_beta"
    bundled_root = tmp_path / "bundled_plugins"

    for home in (default_home, secondary_home):
        (home / "plugins").mkdir(parents=True, exist_ok=True)
        (home / "config.yaml").write_text(
            "model: test-model\nplugins:\n  enabled:\n    - alpha\n  disabled: []\n",
            encoding="utf-8",
        )
        (home / ".env").write_text("TEST_SECRET=ok\n", encoding="utf-8")

    # Create a bundled plugin so secondary profile can route in-process when enabled.
    bundled_dir = bundled_root / "bundled_demo"
    (bundled_dir / "dashboard").mkdir(parents=True, exist_ok=True)
    (bundled_dir / "plugin.yaml").write_text(
        "name: bundled_demo\n",
        encoding="utf-8",
    )
    (bundled_dir / "dashboard" / "manifest.json").write_text(
        json.dumps({"name": "bundled_demo", "api": "api.py"}),
        encoding="utf-8",
    )
    (bundled_dir / "dashboard" / "api.py").write_text(
        "from fastapi import APIRouter\nrouter = APIRouter()\n"
        "@router.get('/ping')\ndef ping():\n    return {'ok': True}\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(profiles, "_get_default_hermes_home", lambda: default_home)
    monkeypatch.setattr(profiles, "_get_profiles_root", lambda: profiles_root)
    monkeypatch.setattr(config_mod, "get_process_hermes_home", lambda: default_home)
    monkeypatch.setattr(web_server_dashboard, "get_process_hermes_home", lambda: default_home)
    monkeypatch.setattr(web_server_plugin_profiles, "get_process_hermes_home", lambda: default_home)
    monkeypatch.setattr("hermes_cli.plugins.get_bundled_plugins_dir", lambda: bundled_root)

    token = set_hermes_home_override(default_home)
    try:
        yield {
            "default": default_home,
            "secondary": secondary_home,
            "bundled": bundled_root,
        }
    finally:
        reset_hermes_home_override(token)


async def _measure_heartbeats(coro):
    """Run ``coro`` alongside a 20ms heartbeat ticker and return (result, tick_count, max_gap_s)."""
    ticks: list[float] = [time.perf_counter()]
    stop = False

    async def _ticker() -> None:
        while not stop:
            # health: allow HX013 -- event-loop heartbeat ticker measuring stall duration
            await asyncio.sleep(0.02)
            ticks.append(time.perf_counter())

    ticker_task = asyncio.create_task(_ticker())
    try:
        result = await coro
    finally:
        stop = True
        await ticker_task

    gaps = [b - a for a, b in itertools.pairwise(ticks)]
    return result, len(ticks) - 1, (max(gaps) if gaps else 0.0)


@pytest.mark.asyncio
async def test_plugin_http_and_ws_consent_offloads_slow_discovery_and_config(
    isolated_plugin_homes,
    monkeypatch: pytest.MonkeyPatch,
):
    """(a) Event-loop heartbeats keep ticking while load_config_readonly, _get_dashboard_plugins,
    or _secondary_hosted_plugin blocks for 0.5s during HTTP and WebSocket plugin gates."""
    user_plugin = {"name": "alpha", "source": "user", "_owned": ("alpha",), "_spellings": ("alpha",)}

    def _slow_plugins(*_args, **_kwargs):
        # health: allow HX013 -- intentional 0.5s blocking stub proving off-loop execution
        time.sleep(0.25)
        return [user_plugin]

    def _slow_config(*_args, **_kwargs):
        # health: allow HX013 -- intentional 0.5s blocking stub proving off-loop execution
        time.sleep(0.25)
        return {"plugins": {"enabled": ["alpha"], "disabled": []}}

    monkeypatch.setattr(web_server, "_get_dashboard_plugins", _slow_plugins)
    monkeypatch.setattr(config_mod, "load_config_readonly", _slow_config)
    monkeypatch.setattr(web_server.app.state, "auth_required", False, raising=False)
    web_server.set_startup_ready(True)

    # 1. HTTP gate path (/api/plugins/alpha/missing -> _plugin_api_runtime_gate -> _plugin_api_request_refused)
    transport = httpx.ASGITransport(app=web_server.app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://127.0.0.1:8642",
        headers={
            "Host": "127.0.0.1:8642",
            web_server._SESSION_HEADER_NAME: web_server._SESSION_TOKEN,
        },
    ) as client:
        _, tick_count, max_gap = await _measure_heartbeats(client.get("/api/plugins/alpha/missing"))

    assert tick_count >= 8, f"Expected >=8 heartbeat ticks during 0.5s HTTP plugin gate, got {tick_count}"
    assert max_gap < 0.20, f"Event loop stalled for {max_gap:.3f}s during HTTP plugin gate"

    # 2. WebSocket gate + secondary hosted plugin socket refusal path
    sent_messages: list[dict] = []

    async def _send(msg: dict) -> None:
        sent_messages.append(msg)

    async def _receive() -> dict:
        return {"type": "websocket.connect"}

    async def _noop_app(_scope, _receive, send_fn) -> None:
        await send_fn({"type": "websocket.close", "code": 1000})

    def _slow_secondary_hosted(_name: str):
        # health: allow HX013 -- intentional 0.25s blocking stub proving off-loop WS refusal check
        time.sleep(0.25)

    monkeypatch.setattr(web_server_plugin_profiles, "_secondary_hosted_plugin", _slow_secondary_hosted)
    monkeypatch.setattr("hermes_cli.web_server_chat._ws_request_is_allowed", lambda _ws: True)

    ws_gate = web_server_dashboard.PluginApiWebSocketGate(_noop_app)
    ws_scope = {
        "type": "websocket",
        "path": "/api/plugins/alpha/ws",
        "raw_path": b"/api/plugins/alpha/ws",
        "query_string": b"profile=worker_beta",
        "headers": [(b"host", b"127.0.0.1:8642")],
        "client": ("127.0.0.1", 55000),
        "scheme": "ws",
        "state": {},
    }
    _, ws_ticks, ws_max_gap = await _measure_heartbeats(ws_gate(ws_scope, _receive, _send))
    assert ws_ticks >= 10, f"Expected >=10 heartbeat ticks during 0.75s WS plugin gate, got {ws_ticks}"
    assert ws_max_gap < 0.20, f"Event loop stalled for {ws_max_gap:.3f}s during WS plugin gate"
    assert sent_messages and sent_messages[-1]["code"] == 1000


@pytest.mark.asyncio
async def test_config_write_generation_and_explicit_invalidation_evict_plugin_consent_cache(
    isolated_plugin_homes,
    monkeypatch: pytest.MonkeyPatch,
):
    """(b) Cached plugin enable sets reuse within TTL, return defensive set copies, and evict
    immediately on config_write_generation() bumps or invalidate_plugin_consent_cache()."""
    assert hasattr(web_server_dashboard, "invalidate_plugin_consent_cache")
    assert web_server_dashboard._PLUGIN_CONSENT_CACHE_TTL_S == 2.0
    assert web_server_dashboard._PLUGIN_CONSENT_CACHE_TTL_UNDER_PYTEST == 0.0

    monkeypatch.setattr(web_server_dashboard, "_PLUGIN_CONSENT_CACHE_TTL_UNDER_PYTEST", 2.0)
    web_server_dashboard.invalidate_plugin_consent_cache()

    default_home = isolated_plugin_homes["default"]
    config_path = default_home / "config.yaml"
    user_alpha = {"name": "alpha", "source": "user", "_owned": ("alpha",), "_spellings": ("alpha",)}
    monkeypatch.setattr(web_server, "_get_dashboard_plugins", lambda **_kw: [user_alpha])

    read_calls = 0
    real_load_readonly = config_mod.load_config_readonly

    def _counting_readonly(*args, **kwargs):
        nonlocal read_calls
        read_calls += 1
        return real_load_readonly(*args, **kwargs)

    monkeypatch.setattr(config_mod, "load_config_readonly", _counting_readonly)

    enabled_1, disabled_1 = web_server_dashboard._plugin_enable_sets_here()
    assert enabled_1 == {"alpha"}
    assert disabled_1 == set()
    assert read_calls == 1

    # Mutating returned sets must never poison the cache.
    enabled_1.add("poisoned")
    disabled_1.add("alpha")

    enabled_2, disabled_2 = web_server_dashboard._plugin_enable_sets_here()
    assert enabled_2 == {"alpha"}
    assert disabled_2 == set()
    assert read_calls == 1
    assert await web_server_dashboard._plugin_api_request_refused("alpha") is False

    # Writing config bumps config_write_generation() -> immediate invalidation without waiting 2s TTL!
    config_backend.write_config_document(
        config_path,
        {"model": "test-model", "plugins": {"enabled": ["beta"], "disabled": ["alpha"]}},
    )
    assert await web_server_dashboard._plugin_api_request_refused("alpha") is True
    assert read_calls == 2
    enabled_3, disabled_3 = web_server_dashboard._plugin_enable_sets_here()
    assert enabled_3 == {"beta"}
    assert disabled_3 == {"alpha"}
    assert read_calls == 2

    # Explicit invalidation helper evicts cached entry immediately as well.
    web_server_dashboard.invalidate_plugin_consent_cache(default_home)
    web_server_dashboard._plugin_enable_sets_here()
    assert read_calls == 3


@pytest.mark.asyncio
async def test_unreadable_config_fails_closed_without_caching_error_state(
    isolated_plugin_homes,
    monkeypatch: pytest.MonkeyPatch,
):
    """(c) Unreadable config raises in load_config_readonly -> fails closed (empty sets)
    and NEVER caches the error state so subsequent healthy reads recover immediately."""
    assert hasattr(web_server_dashboard, "invalidate_plugin_consent_cache")
    monkeypatch.setattr(web_server_dashboard, "_PLUGIN_CONSENT_CACHE_TTL_UNDER_PYTEST", 2.0)
    web_server_dashboard.invalidate_plugin_consent_cache()

    user_alpha = {"name": "alpha", "source": "user", "_owned": ("alpha",), "_spellings": ("alpha",)}
    monkeypatch.setattr(web_server, "_get_dashboard_plugins", lambda **_kw: [user_alpha])

    attempt = 0

    def _flaky_readonly(*_args, **_kwargs):
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            raise OSError("transient read error")
        return {"plugins": {"enabled": ["alpha"], "disabled": []}}

    monkeypatch.setattr(config_mod, "load_config_readonly", _flaky_readonly)

    # Attempt 1 fails closed: user plugin "alpha" is refused.
    assert await web_server_dashboard._plugin_api_request_refused("alpha") is True
    assert attempt == 1

    # Attempt 2 (no generation bump, within 2.0s TTL) must NOT serve cached empty sets.
    assert await web_server_dashboard._plugin_api_request_refused("alpha") is False
    assert attempt == 2


@pytest.mark.asyncio
async def test_is_startup_ready_uses_load_config_readonly_and_preserves_503_retry_after(
    isolated_plugin_homes,
    monkeypatch: pytest.MonkeyPatch,
):
    """(d) is_startup_ready() uses load_config_readonly() (zero load_config deepcopy)
    while preserving HTTP 503 + Retry-After: 3 on both loopback and gated auth middlewares."""
    readonly_calls = 0

    def _forbid_deepcopy_load_config(*_args, **_kwargs):
        raise AssertionError("is_startup_ready() must not invoke deepcopy load_config()")

    def _spy_readonly(*_args, **_kwargs):
        nonlocal readonly_calls
        readonly_calls += 1
        return {"dashboard": {"startup_grace_seconds": 30.0}}

    monkeypatch.setattr(config_mod, "load_config", _forbid_deepcopy_load_config)
    monkeypatch.setattr(config_mod, "load_config_readonly", _spy_readonly)

    prev_auth_required = getattr(web_server.app.state, "auth_required", False)
    try:
        web_server.set_startup_ready(False)
        assert web_server.is_startup_ready() is False
        assert readonly_calls >= 1

        transport = httpx.ASGITransport(app=web_server.app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://127.0.0.1:8642",
            headers={"Host": "127.0.0.1:8642"},
        ) as client:
            # 1. Loopback auth_middleware
            web_server.app.state.auth_required = False
            resp_loopback = await client.get(
                "/api/sessions",
                headers={web_server._SESSION_HEADER_NAME: web_server._SESSION_TOKEN},
            )
            assert resp_loopback.status_code == 503
            assert resp_loopback.headers.get("retry-after") == "3"
            assert resp_loopback.json()["error"] == "server_initializing"

            # 2. Gated auth middleware
            web_server.app.state.auth_required = True
            resp_gated = await client.get("/api/sessions")
            assert resp_gated.status_code == 503
            assert resp_gated.headers.get("retry-after") == "3"
            assert resp_gated.json()["error"] == "server_initializing"
    finally:
        web_server.app.state.auth_required = prev_auth_required
        web_server.set_startup_ready(True)


@pytest.mark.asyncio
async def test_gated_authenticated_plugin_request_survives_wedged_default_executor(
    isolated_plugin_homes,
    monkeypatch: pytest.MonkeyPatch,
):
    """(e) Gated authenticated plugin requests (requiring bearer verify + async profile scope +
    plugin consent/discovery + secondary rescanned_plugin) complete within 2.0s while
    asyncio's default executor is permanently wedged."""

    class _BearerProvider(DashboardAuthProvider):
        name = "test-bearer"

        def is_configured(self) -> bool:
            return True

        def start_login(self, **_kwargs):
            raise NotImplementedError

        def complete_login(self, **_kwargs):
            raise NotImplementedError

        def refresh_session(self, **_kwargs):
            pass

        def revoke_session(self, **_kwargs) -> None:
            pass

        def verify_session(self, *, access_token: str):
            if access_token == "valid-gated-bearer":
                return Session(
                    user_id="u-1",
                    email="u1@example.com",
                    display_name="User One",
                    org_id="",
                    provider=self.name,
                    expires_at=int(time.time()) + 3600,
                    access_token=access_token,
                    refresh_token="",
                )
            return None

    provider = _BearerProvider()
    monkeypatch.setattr("hermes_cli.dashboard_auth.request_utils.list_session_providers", lambda: [provider])
    monkeypatch.setattr("hermes_cli.webapp_sign_in.access_token_works_alone", lambda _req, _tok: True)

    # Mount an in-process bundled plugin route matching bundled_demo so ?profile=worker_beta
    # traverses: gated_auth_middleware (verify_access_token_async) -> _plugin_api_runtime_gate
    # (async_plugin_request_scope + _plugin_api_request_refused + forward_secondary_plugin_request)
    # -> _plugin_route_secret_scope -> handler.
    bundled_api = (isolated_plugin_homes["bundled"] / "bundled_demo" / "dashboard" / "api.py").resolve()
    bundled_entry = {
        "name": "bundled_demo",
        "source": "bundled",
        "_dir": str(bundled_api.parent),
        "_api_file": "api.py",
    }
    monkeypatch.setattr(web_server, "_get_dashboard_plugins", lambda **_kw: [bundled_entry])
    monkeypatch.setattr(
        web_server_plugin_profiles,
        "_in_process_api_file",
        lambda name: bundled_api if name == "bundled_demo" else None,
    )

    router = APIRouter(
        prefix="/api/plugins/bundled_demo",
        dependencies=[Depends(web_server_dashboard._plugin_route_secret_scope)],
    )

    @router.get("/ping")
    async def _ping():
        return {"ok": True}

    prev_routes = list(web_server.app.router.routes)
    prev_auth_required = getattr(web_server.app.state, "auth_required", False)
    web_server.app.include_router(router)
    fresh = web_server.app.router.routes[len(prev_routes):]
    web_server.app.router.routes[:] = fresh + prev_routes
    web_server.app.state.auth_required = True
    web_server.set_startup_ready(True)

    loop = asyncio.get_running_loop()
    release = threading.Event()
    started = threading.Event()
    wedged_pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    loop.set_default_executor(wedged_pool)

    def _wedge_worker() -> None:
        started.set()
        release.wait()

    blocker = loop.run_in_executor(None, _wedge_worker)
    try:
        deadline = time.monotonic() + 2.0
        while not started.is_set() and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert started.is_set(), "wedged default-executor worker did not start"

        transport = httpx.ASGITransport(app=web_server.app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://127.0.0.1:8642",
            headers={
                "Host": "127.0.0.1:8642",
                "Authorization": "Bearer valid-gated-bearer",
            },
        ) as client:
            # 1. Enabled bundled plugin under secondary profile ?profile=worker_beta -> 200 within 2.0s
            resp_ok = await asyncio.wait_for(
                client.get("/api/plugins/bundled_demo/ping?profile=worker_beta"),
                timeout=2.0,
            )
            assert resp_ok.status_code == 200
            assert resp_ok.json() == {"ok": True}

            # 2. Unknown plugin under secondary profile triggers rescanned_plugin -> 404 within 2.0s
            # (Previously used asyncio.to_thread on the wedged default executor and timed out!)
            resp_missing = await asyncio.wait_for(
                client.get("/api/plugins/newly_probed_unknown/ping?profile=worker_beta"),
                timeout=2.0,
            )
            assert resp_missing.status_code == 404
    finally:
        release.set()
        await blocker
        wedged_pool.shutdown(wait=True, cancel_futures=True)
        loop.set_default_executor(concurrent.futures.ThreadPoolExecutor())
        web_server.app.router.routes[:] = prev_routes
        web_server.app.state.auth_required = prev_auth_required
