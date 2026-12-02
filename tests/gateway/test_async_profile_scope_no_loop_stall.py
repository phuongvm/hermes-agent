"""Regression for Gateway asyncio event-loop stalls on profile secret hydration.

Entering a hydrating ``_profile_runtime_scope`` or adapter ``._profile_scope`` directly inside
an ``async def`` coroutine runs ``hydrate_profile_secret_sources`` synchronously on the gateway
event loop (15-27s stalls when external secret sources such as Vaultwarden fetch cold after a
cache reset). Coroutines in ``gateway/`` must enter ``_async_profile_runtime_scope`` /
``_async_profile_scope`` so secret-source hydration and terminal-policy file reads run off-loop
via ``asyncio.to_thread``.
"""

from __future__ import annotations

import ast
import asyncio
from contextlib import contextmanager
import importlib.util
import logging
from pathlib import Path
import sys
import threading
import time
from types import ModuleType, SimpleNamespace

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
import pytest

from agent import secret_scope as ss
from gateway.config import GatewayConfig, PlatformConfig
from gateway.platforms.api_server import APIServerAdapter, _api_request_profile
from gateway.platforms.webhook import WebhookAdapter
from tests.waiting import async_wait_until
from tui_gateway import ws as ws_mod

REPO_ROOT = Path(__file__).resolve().parents[2]
GATEWAY_DIR = REPO_ROOT / "gateway"


@pytest.fixture(autouse=True)
def _ensure_dotenv_main_when_venv_stubbed(monkeypatch: pytest.MonkeyPatch):
    """Provide a minimal ``dotenv.main.DotEnv`` only when a partial venv lacks ``python-dotenv``."""
    if importlib.util.find_spec("dotenv.main") is not None:
        return

    class _FallbackDotEnv:
        def __init__(self, dotenv_path=None, stream=None, interpolate: bool = False) -> None:
            self._stream = stream

        def parse(self):
            text = self._stream.read() if self._stream is not None else ""
            for raw in text.splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                yield key.strip(), value.strip().strip("\"'")

    mod = ModuleType("dotenv.main")
    mod.DotEnv = _FallbackDotEnv  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "dotenv.main", mod)
    if importlib.util.find_spec("dotenv.variables") is None:
        vars_mod = ModuleType("dotenv.variables")
        vars_mod.parse_variables = lambda value: [SimpleNamespace(resolve=lambda _lookup, v=value: v)]  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "dotenv.variables", vars_mod)


@pytest.fixture(autouse=True)
def _reset_multiplex_flag():
    ss.set_multiplex_active(False)
    yield
    ss.set_multiplex_active(False)


def _is_non_hydrating_runtime_scope_call(call: ast.Call) -> bool:
    """True when ``_profile_runtime_scope(...)`` skips secret hydration on the loop."""
    if len(call.args) >= 2:
        second = call.args[1]
        if not (isinstance(second, ast.Constant) and second.value is None):
            return True
    for kw in call.keywords:
        if kw.arg == "hydrate_secrets" and isinstance(kw.value, ast.Constant) and kw.value.value is False:
            return True
        if kw.arg == "prepared_secret_scope" and not (
            isinstance(kw.value, ast.Constant) and kw.value.value is None
        ):
            return True
    return False


def _is_hydrating_async_call(call: ast.Call) -> bool:
    """True when *call* enters a hydrating profile scope synchronously."""
    func = call.func
    is_runtime_scope = (
        (isinstance(func, ast.Name) and func.id == "_profile_runtime_scope")
        or (isinstance(func, ast.Attribute) and func.attr == "_profile_runtime_scope")
    )
    if is_runtime_scope and not _is_non_hydrating_runtime_scope_call(call):
        return True
    if isinstance(func, ast.Attribute) and func.attr == "_profile_scope":
        return True
    return (
        isinstance(func, ast.Attribute)
        and func.attr == "_scope_or_null"
        and bool(call.args)
        and (
            (isinstance(call.args[0], ast.Name) and call.args[0].id == "_profile_runtime_scope")
            or (isinstance(call.args[0], ast.Attribute) and call.args[0].attr == "_profile_runtime_scope")
        )
    )


def _find_async_hydrating_scope_violations() -> list[str]:
    """Return every ``gateway/*.py`` call inside ``async def`` that hydrates profile secrets on-loop."""
    violations: list[str] = []
    for py_file in sorted(GATEWAY_DIR.rglob("*.py")):
        source = py_file.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(py_file))
        rel = py_file.relative_to(REPO_ROOT).as_posix()

        def _walk(node: ast.AST, *, in_async: bool, fn_name: str) -> None:
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.AsyncFunctionDef):
                    _walk(child, in_async=True, fn_name=child.name)
                    continue
                if isinstance(child, (ast.FunctionDef, ast.Lambda)):
                    _walk(child, in_async=False, fn_name=getattr(child, "name", "<lambda>"))
                    continue
                if in_async and isinstance(child, ast.Call) and _is_hydrating_async_call(child):
                    violations.append(f"{rel}:{child.lineno} in async def {fn_name}: {ast.unparse(child)}")
                _walk(child, in_async=in_async, fn_name=fn_name)

        _walk(tree, in_async=False, fn_name="<module>")
    return violations


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("request_path", "expected_profile", "key_char"),
    [
        ("/p/worker/v1/test", "worker", "w"),
        ("/v1/test", "default", "d"),
    ],
)
async def test_api_server_profile_prefix_middleware_hydrates_off_loop_without_stall(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request_path: str,
    expected_profile: str,
    key_char: str,
) -> None:
    """Slow (0.25s) ``hydrate_profile_secret_sources`` under multiplexed ``profile_prefix_middleware``
    must run off-loop via ``asyncio.to_thread`` and keep ``_LoopLagMonitor.stall_count == 0``."""
    default_home = tmp_path / "default_home"
    worker_home = tmp_path / "profiles" / "worker"
    default_home.mkdir(parents=True)
    worker_home.mkdir(parents=True)
    default_key = "d" * 32
    worker_key = "w" * 32
    (default_home / ".env").write_text(f"API_SERVER_KEY={default_key}\n", encoding="utf-8")
    (worker_home / ".env").write_text(f"API_SERVER_KEY={worker_key}\n", encoding="utf-8")

    monkeypatch.setenv("HERMES_HOME", str(default_home))
    monkeypatch.setattr(
        "hermes_cli.profiles.profiles_to_serve",
        lambda multiplex: [("default", default_home), ("worker", worker_home)],
    )
    monkeypatch.setattr(
        "hermes_cli.profiles.get_profile_dir",
        lambda name: default_home if name == "default" else worker_home,
    )

    adapter = APIServerAdapter(PlatformConfig(enabled=True))
    adapter._api_key = default_key
    adapter.gateway_runner = SimpleNamespace(config=GatewayConfig(multiplex_profiles=True))
    ss.set_multiplex_active(True)

    release_hydration = threading.Event()
    hydration_entered = threading.Event()
    hydration_threads: list[int] = []
    hydrated_homes: list[Path] = []

    def _slow_hydrate(hermes_home: str | Path) -> dict[str, str]:
        hydration_threads.append(threading.get_ident())
        hydrated_homes.append(Path(hermes_home))
        hydration_entered.set()
        release_hydration.wait(0.25)
        return {}

    monkeypatch.setattr("hermes_cli.env_loader.hydrate_profile_secret_sources", _slow_hydrate)

    async def _authenticated(request: web.Request) -> web.Response:
        auth_err = adapter._check_auth(request)
        if auth_err is not None:
            return auth_err
        return web.json_response(
            {
                "profile": _api_request_profile.get() or "default",
                "scoped_key": ss.get_secret("API_SERVER_KEY"),
            }
        )

    app = web.Application(middlewares=[adapter._make_profile_prefix_middleware()])
    app.router.add_get("/v1/test", _authenticated)
    app.router.add_get("/p/{profile}/v1/test", _authenticated)

    importlib.import_module("gateway.run")  # warm cold import before loop-lag monitor arms

    loop = asyncio.get_running_loop()
    loop_thread_id = threading.get_ident()
    lag_logger = logging.getLogger("test.gateway.profile_scope_lag")
    mon = ws_mod.install_loop_lag_monitor(
        loop, logger=lag_logger, interval_s=0.02, stall_threshold_s=0.10,
    )
    token = key_char * 32
    try:
        # Ensure at least one clean baseline tick has armed before the slow request starts.
        armed_at = time.monotonic()
        await async_wait_until(
            lambda: mon.last_tick_at >= armed_at,
            timeout=2.0,
            what="initial _LoopLagMonitor tick",
        )
        assert mon.stall_count == 0

        async with TestClient(TestServer(app)) as client:
            resp = await client.get(
                request_path,
                headers={"Authorization": f"Bearer {token}"},
            )
            body = await resp.json()

        request_finished_at = time.monotonic()
        await async_wait_until(
            lambda: mon.last_tick_at >= request_finished_at,
            timeout=2.0,
            what="post-request _LoopLagMonitor tick",
        )

        assert resp.status == 200
        assert body == {"profile": expected_profile, "scoped_key": token}
        expected_home = worker_home if expected_profile == "worker" else default_home
        assert expected_home in hydrated_homes
        assert mon.stall_count == 0, (
            f"Expected 0 event-loop stalls during 0.25s secret hydration, "
            f"got stall_count={mon.stall_count}, max_lag_s={mon.max_lag_s:.3f}"
        )
        assert loop_thread_id not in hydration_threads
    finally:
        release_hydration.set()
        mon.stop()


@pytest.mark.asyncio
async def test_webhook_handle_hydrates_off_loop_without_stall(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Webhook ``/p/worker/webhooks/<route>`` enters ``_async_profile_scope`` off-loop."""
    worker_home = tmp_path / "profiles" / "worker"
    worker_home.mkdir(parents=True)
    (worker_home / ".env").write_text("WEBHOOK_SECRET=unused\n", encoding="utf-8")

    monkeypatch.setattr(
        "hermes_cli.profiles.profiles_to_serve",
        lambda multiplex: [("worker", worker_home)],
    )
    monkeypatch.setattr("hermes_cli.profiles.get_profile_dir", lambda _name: worker_home)

    adapter = WebhookAdapter(PlatformConfig(enabled=True))
    adapter.gateway_runner = SimpleNamespace(
        config=GatewayConfig(multiplex_profiles=True),
        _shared_bot_target_allowed=lambda *_a, **_kw: True,
    )
    adapter._routes = {
        "ping": {
            "secret": "allow-without-hmac",
            "profile": "worker",
            "deliver_only": True,
            "deliver": "log",
            "prompt": "hello {event_type}",
        }
    }
    monkeypatch.setattr(adapter, "_reload_dynamic_routes", lambda: None)
    monkeypatch.setattr(
        adapter,
        "_read_authenticated_body",
        lambda _req, _rname, _rcfg: asyncio.sleep(0, result=(b'{"event_type":"push"}', None)),
    )
    monkeypatch.setattr("gateway.platforms.webhook_ingress.parked_profile_refusal", lambda *_a, **_kw: None)
    ss.set_multiplex_active(True)

    release_hydration = threading.Event()
    hydration_threads: list[int] = []

    def _slow_hydrate(_hermes_home: str | Path) -> dict[str, str]:
        hydration_threads.append(threading.get_ident())
        release_hydration.wait(0.25)
        return {}

    monkeypatch.setattr("hermes_cli.env_loader.hydrate_profile_secret_sources", _slow_hydrate)

    app = web.Application()
    app.router.add_post("/p/{profile}/webhooks/{route_name}", adapter._handle_webhook)

    importlib.import_module("gateway.run")  # warm cold import before loop-lag monitor arms

    loop = asyncio.get_running_loop()
    loop_thread_id = threading.get_ident()
    mon = ws_mod.install_loop_lag_monitor(
        loop,
        logger=logging.getLogger("test.gateway.webhook_lag"),
        interval_s=0.02,
        stall_threshold_s=0.10,
    )
    try:
        armed_at = time.monotonic()
        await async_wait_until(lambda: mon.last_tick_at >= armed_at, timeout=2.0)

        async with TestClient(TestServer(app)) as client:
            resp = await client.post("/p/worker/webhooks/ping", data=b'{"event_type":"push"}')

        done_at = time.monotonic()
        await async_wait_until(lambda: mon.last_tick_at >= done_at, timeout=2.0)

        assert resp.status == 200
        assert mon.stall_count == 0
        assert loop_thread_id not in hydration_threads
    finally:
        release_hydration.set()
        mon.stop()


@pytest.mark.asyncio
async def test_async_scopes_honor_monkeypatched_sync_scopes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Existing tests that monkeypatch ``gateway.run._profile_runtime_scope`` or ``adapter._profile_scope``
    with a 1-arg sync contextmanager continue to work without ``TypeError``."""
    import gateway.run as gateway_run

    seen_homes: list[Path] = []

    @contextmanager
    def _fake_runtime_scope(home: Path):
        seen_homes.append(Path(home))
        yield

    monkeypatch.setattr(gateway_run, "_profile_runtime_scope", _fake_runtime_scope)
    async with gateway_run._async_profile_runtime_scope(tmp_path):
        pass
    assert seen_homes == [tmp_path]

    seen_profiles: list[str | None] = []

    @contextmanager
    def _fake_adapter_scope(profile: str | None):
        seen_profiles.append(profile)
        yield

    api_adapter = APIServerAdapter(PlatformConfig(enabled=True))
    monkeypatch.setattr(api_adapter, "_profile_scope", _fake_adapter_scope)
    async with api_adapter._async_profile_scope("worker"):
        pass
    assert seen_profiles == ["worker"]


def test_no_async_def_in_gateway_calls_hydrating_profile_scope_directly() -> None:
    """Structural AST guard: 0 ``async def`` functions in ``gateway/`` call hydrating
    ``_profile_runtime_scope(...)`` or ``._profile_scope(...)`` directly."""
    violations = _find_async_hydrating_scope_violations()
    assert not violations, (
        "Hydrating profile-scope calls found directly inside `async def` in gateway/ "
        "(use `async with _async_profile_runtime_scope(...)` or `async with self._async_profile_scope(...)`):\n"
        + "\n".join(f"  {v}" for v in violations)
    )
