"""Task 2.2 — Persistent child ASGI AsyncClient reuse & loop-safe teardown + CI-2 partition check."""
from __future__ import annotations

import io
from pathlib import Path
from typing import Any

import httpx
import pytest


def _make_host_runtime():
    from hermes_cli.plugin_host_child import HostRuntime

    reader = io.BytesIO(b"")
    writer = io.BytesIO()
    return HostRuntime(reader, writer)


def _write_test_plugin_api(dashboard_dir: Path, tag: str = "v1") -> None:
    dashboard_dir.mkdir(parents=True, exist_ok=True)
    (dashboard_dir / "plugin_api.py").write_text(
        "from fastapi import APIRouter, Request\n"
        "router = APIRouter()\n\n"
        "@router.get('/probe')\n"
        "async def probe(request: Request):\n"
        "    authed = bool(getattr(request.state, 'hosted_http_authenticated', False))\n"
        f"    return {{'tag': '{tag}', 'authed': authed}}\n",
        encoding="utf-8",
    )


def test_op_asgi_reuses_persistent_async_client_per_revision_and_closes_on_reload_and_shutdown(
    tmp_path, monkeypatch
):
    """10 sequential op_asgi requests reuse one AsyncClient per auth bucket and close cleanly on reload/shutdown."""
    from hermes_cli.plugin_host_wire import decode

    dashboard_dir = tmp_path / "sample_plugin" / "dashboard"
    _write_test_plugin_api(dashboard_dir, tag="v1")

    created_clients: list[httpx.AsyncClient] = []
    closed_clients: list[httpx.AsyncClient] = []
    real_async_client = httpx.AsyncClient

    class TrackingAsyncClient(real_async_client):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            created_clients.append(self)

        async def aclose(self) -> None:
            closed_clients.append(self)
            await super().aclose()

    monkeypatch.setattr(httpx, "AsyncClient", TrackingAsyncClient)

    runtime = _make_host_runtime()
    try:
        base_params: dict[str, Any] = {
            "plugin": "sample_plugin",
            "dashboard_dir": str(dashboard_dir),
            "api_file": "plugin_api.py",
            "method": "GET",
            "path": "/probe",
            "query": "",
            "headers": [],
            "body": None,
        }

        # 10 sequential unauthenticated requests on rev-1 -> 1 persistent AsyncClient created!
        for _ in range(10):
            res = decode(runtime.op_asgi({**base_params, "revision": "rev-1", "authenticated": False}))
            assert res["status"] == 200
            assert b'"tag":"v1"' in res["body"]
            assert b'"authed":false' in res["body"]

        assert len(created_clients) == 1
        unauthed_client_v1 = created_clients[0]
        assert not unauthed_client_v1.is_closed

        # Authenticated requests on rev-1 use a separate partitioned persistent AsyncClient (preserving admission isolation).
        for _ in range(5):
            res_auth = decode(runtime.op_asgi({**base_params, "revision": "rev-1", "authenticated": True}))
            assert res_auth["status"] == 200
            assert b'"authed":true' in res_auth["body"]

        assert len(created_clients) == 2
        authed_client_v1 = created_clients[1]
        assert authed_client_v1 is not unauthed_client_v1
        assert closed_clients == []

        # Loading a newer revision (rev-2) replaces rev-1 and deterministically closes rev-1's clients outside lock.
        _write_test_plugin_api(dashboard_dir, tag="v2")
        res_v2 = decode(runtime.op_asgi({**base_params, "revision": "rev-2", "authenticated": False}))
        assert res_v2["status"] == 200
        assert b'"tag":"v2"' in res_v2["body"]

        assert unauthed_client_v1 in closed_clients
        assert authed_client_v1 in closed_clients
        assert unauthed_client_v1.is_closed
        assert authed_client_v1.is_closed
        assert len(created_clients) == 3
        client_v2 = created_clients[2]
        assert not client_v2.is_closed

        # Shutting down HostRuntime deterministically closes active rev-2 client too.
        runtime.op_shutdown({})
        assert client_v2 in closed_clients
        assert client_v2.is_closed
    finally:
        if not runtime.stopped.is_set():
            runtime.op_shutdown({})
        runtime.loop.call_soon_threadsafe(runtime.loop.stop)


def test_ci2_readiness_partition_does_not_raise_plugin_host_unsupported(tmp_path):
    """Verify CI-2 partition: openspec/radar/redline/advanced-delegation/crew isolated; camofox/deskrpg in-process."""
    from hermes_cli.plugin_isolation import ISOLATION_HOST, ISOLATION_IN_PROCESS, resolve_plugin_isolation
    from tests.hermes_cli.test_selective_plugin_isolation_ci2 import (
        HOST_READY_PLUGINS,
        IN_PROCESS_ONLY_PLUGINS,
        _build_synthetic_plugin_catalog,
    )

    dirs = _build_synthetic_plugin_catalog(tmp_path / "plugins")
    cfg = {"plugins": {"isolation": "auto_host"}}

    for name in HOST_READY_PLUGINS:
        mode, _ = resolve_plugin_isolation(name, source="user", plugin_dir=dirs[name], config=cfg)
        assert mode == ISOLATION_HOST

    for name in IN_PROCESS_ONLY_PLUGINS:
        mode, _ = resolve_plugin_isolation(name, source="user", plugin_dir=dirs[name], config=cfg)
        assert mode == ISOLATION_IN_PROCESS


def test_concurrent_cold_op_asgi_across_distinct_plugins_serializes_invalidate_caches(tmp_path):
    """Regression for CPython 3.14 cold-boot race: concurrent op_asgi loads on distinct plugins
    (e.g. radar + redline + openspec) must not call importlib.invalidate_caches() mid-exec_module
    of a sibling plugin and wipe sys.path_importer_cache['__editable__...__path_hook__']."""
    import concurrent.futures
    import sys
    import threading
    from hermes_cli.plugin_host_wire import decode

    import types as _types
    coord = _types.SimpleNamespace(alpha_entered=threading.Event())
    sys.modules["_test_asgi_import_race_coord"] = coord

    alpha_dir = tmp_path / "radar_like" / "dashboard"
    beta_dir = tmp_path / "redline_like" / "dashboard"
    alpha_dir.mkdir(parents=True, exist_ok=True)
    beta_dir.mkdir(parents=True, exist_ok=True)

    hook_key = "__editable__.hermes_agent-0.0.0.finder.__path_hook__"
    (alpha_dir / "plugin_api.py").write_text(
        "import sys, time\n"
        "from fastapi import APIRouter\n"
        "import _test_asgi_import_race_coord as coord\n"
        f"HOOK_KEY = {hook_key!r}\n"
        "sys.path_importer_cache[HOOK_KEY] = object()\n"
        "coord.alpha_entered.set()\n"
        "time.sleep(0.08)\n"
        "# Simulates CPython importlib._bootstrap_external._path_importer_cache lookup mid-import:\n"
        "_ = sys.path_importer_cache[HOOK_KEY]\n"
        "router = APIRouter()\n"
        "@router.get('/board.json')\n"
        "async def board():\n"
        "    return {'ok': True, 'plugin': 'alpha'}\n",
        encoding="utf-8",
    )
    (beta_dir / "plugin_api.py").write_text(
        "from fastapi import APIRouter\n"
        "router = APIRouter()\n"
        "@router.get('/recent')\n"
        "async def recent():\n"
        "    return {'ok': True, 'plugin': 'beta'}\n",
        encoding="utf-8",
    )

    runtime = _make_host_runtime()
    try:
        def call_alpha():
            return decode(runtime.op_asgi({
                "plugin": "radar_like",
                "dashboard_dir": str(alpha_dir),
                "api_file": "plugin_api.py",
                "method": "GET",
                "path": "/board.json",
                "query": "",
                "headers": [],
                "body": None,
                "revision": "rev-1",
                "authenticated": True,
            }))

        def call_beta():
            coord.alpha_entered.wait(timeout=1.0)
            return decode(runtime.op_asgi({
                "plugin": "redline_like",
                "dashboard_dir": str(beta_dir),
                "api_file": "plugin_api.py",
                "method": "GET",
                "path": "/recent",
                "query": "",
                "headers": [],
                "body": None,
                "revision": "rev-1",
                "authenticated": True,
            }))

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f_alpha = pool.submit(call_alpha)
            f_beta = pool.submit(call_beta)
            res_alpha = f_alpha.result(timeout=10.0)
            res_beta = f_beta.result(timeout=10.0)

        assert res_alpha["status"] == 200
        assert res_beta["status"] == 200
    finally:
        sys.modules.pop("_test_asgi_import_race_coord", None)
        sys.path_importer_cache.pop(hook_key, None)
        if not runtime.stopped.is_set():
            runtime.op_shutdown({})
        runtime.loop.call_soon_threadsafe(runtime.loop.stop)
