"""Regression harness for the dashboard auth gate.

Phase 0 — establish a baseline pin on the current (pre-OAuth) behavior so
later phases can prove they didn't break loopback mode.
"""
import asyncio
import logging

import pytest
import hermes_cli.web_server_lifecycle as _web_server_lifecycle

# Phase 5 / Phase 6: these tests mutate ``web_server.app.state.auth_required``
# at module level. Run them in the same xdist worker so they don't race
# against each other (and against any other file that also touches
# ``app.state``) — the marker name is shared across all dashboard-auth test
# files that gate the app.
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from hermes_cli import web_server


# ---------------------------------------------------------------------------
# should_require_auth predicate (Task 0.2)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("host,allow_public,expected", [
    ("127.0.0.1", False, False),
    ("127.0.0.1", True,  False),
    ("localhost", False, False),
    ("::1",       False, False),
    # --insecure (allow_public=True) NO LONGER bypasses the gate on a public
    # bind (June 2026 hermes-0day hardening). Non-loopback always requires auth.
    ("0.0.0.0",   True,  True),
    ("0.0.0.0",   False, True),
    ("192.168.1.5", False, True),
    ("10.0.0.1",  True,  True),     # allow_public ignored — LAN IP is public
    ("100.64.0.1", False, True),    # Tailscale CGNAT — treated as public
    ("hermes-agent-prod-abc.fly.dev", False, True),
])
def test_should_require_auth_truth_table(host, allow_public, expected):
    from hermes_cli.web_server import should_require_auth
    assert should_require_auth(host, allow_public) is expected




# ---------------------------------------------------------------------------
# start_server stashes auth_required on app.state (Task 0.3)
# ---------------------------------------------------------------------------


def _stub_uvicorn_run(monkeypatch):
    """Replace uvicorn.Config/Server with no-op fakes so start_server
    returns immediately (rather than blocking on the event loop). Returns the dict
    that will capture the keyword args.
    """
    import contextlib
    import uvicorn
    captured: dict = {"kwargs": {}}

    class _FakeConfig:
        loaded = True
        host = "127.0.0.1"
        port = 8000

        def __init__(self, *args, **kwargs):
            captured["kwargs"] = kwargs

        def load(self):
            pass

        class lifespan_class:
            should_exit = False
            state: dict = {}

            def __init__(self, *a, **kw):
                pass

            async def startup(self):
                pass

            async def shutdown(self):
                pass

    class _FakeServer:
        should_exit = False
        started = True
        servers: list = []
        lifespan = None

        @staticmethod
        def capture_signals():
            return contextlib.nullcontext()

        async def startup(self, sockets=None):
            pass

        async def main_loop(self):
            pass

        async def shutdown(self, sockets=None):
            pass

    monkeypatch.setattr(uvicorn, "Config", _FakeConfig)
    # Nothing binds here: never let a live dashboard on the host's 9119 trip the pre-bind probe.
    monkeypatch.setattr(web_server, "_port_bind_conflict", lambda *a, **k: False)
    monkeypatch.setattr(uvicorn, "Server", lambda config: _FakeServer())
    monkeypatch.setattr(web_server, "_port_bind_conflict", lambda host, port: False)
    monkeypatch.setattr(_web_server_lifecycle, "_port_bind_conflict", lambda host, port: False)
    return captured


def _restore_app_state_after_test(monkeypatch, *names):
    """Restore app.state attributes after start_server mutates them."""
    for name in names:
        monkeypatch.setattr(
            web_server.app.state,
            name,
            getattr(web_server.app.state, name, None),
            raising=False,
        )


def test_start_server_loopback_sets_auth_required_false(monkeypatch):
    """Loopback bind: app.state.auth_required is False after start_server."""
    _stub_uvicorn_run(monkeypatch)
    import hermes_cli.config
    monkeypatch.setattr(hermes_cli.config, "load_config", lambda *a, **kw: {})
    # Force a fresh state to detect that start_server actually set it.
    web_server.app.state.auth_required = None
    web_server.start_server(
        host="127.0.0.1", port=9119,
        open_browser=False, allow_public=False,
    )
    assert web_server.app.state.auth_required is False


def test_start_server_insecure_public_no_longer_bypasses_gate(monkeypatch):
    """``--insecure`` (allow_public=True) on a public host: gate now ENGAGES.

    June 2026 hardening: --insecure no longer disables auth. With no providers
    registered, the bind fails closed (SystemExit) and auth_required is True.
    """
    from hermes_cli.dashboard_auth import clear_providers
    clear_providers()
    _stub_uvicorn_run(monkeypatch)
    web_server.app.state.auth_required = None
    with pytest.raises(SystemExit):
        web_server.start_server(
            host="0.0.0.0", port=9119,
            open_browser=False, allow_public=True,
        )
    assert web_server.app.state.auth_required is True


def test_start_server_public_without_insecure_records_auth_required(monkeypatch):
    """Public bind without --insecure: the gate engages and auth_required=True.

    With no providers registered, this fails closed with SystemExit. The
    flag-stashing happens BEFORE the exit so the rest of the system can
    branch on it. (See task 3.5 tests below for the with-provider path.)
    """
    from hermes_cli.dashboard_auth import clear_providers
    clear_providers()
    _stub_uvicorn_run(monkeypatch)
    web_server.app.state.auth_required = None
    with pytest.raises(SystemExit):
        web_server.start_server(
            host="0.0.0.0", port=9119,
            open_browser=False, allow_public=False,
        )
    assert web_server.app.state.auth_required is True


# ---------------------------------------------------------------------------
# Task 3.5: start_server fail-closed + proxy_headers + index-token suppression
# ---------------------------------------------------------------------------


def test_start_server_gate_with_provider_proceeds_and_sets_proxy_headers(monkeypatch):
    """With at least one provider, public bind + no --insecure starts the server.

    The SystemExit-refusing-to-bind guard is REPLACED in gated mode by
    "the gate engages", so as long as a provider is registered the bind
    succeeds.  uvicorn is called with proxy_headers=True so X-Forwarded-Proto
    from Fly's TLS terminator is honoured for cookie Secure-flag decisions.
    """
    from hermes_cli.dashboard_auth import clear_providers, register_provider
    from tests.hermes_cli.conftest_dashboard_auth import StubAuthProvider

    clear_providers()
    register_provider(StubAuthProvider())
    captured = _stub_uvicorn_run(monkeypatch)
    try:
        web_server.app.state.auth_required = None
        web_server.start_server(
            host="0.0.0.0", port=9119,
            open_browser=False, allow_public=False,
        )
        assert web_server.app.state.auth_required is True
        assert captured["kwargs"].get("host") == "0.0.0.0"
        assert captured["kwargs"].get("proxy_headers") is True
        assert captured["kwargs"].get("forwarded_allow_ips") == [
            "127.0.0.1",
            "::1",
        ]
    finally:
        clear_providers()


def test_start_server_passes_bounded_trusted_proxy_networks(monkeypatch, caplog):
    """A configured proxy network reaches uvicorn without broadening to all peers."""
    from hermes_cli.dashboard_auth import clear_providers, register_provider
    from tests.hermes_cli.conftest_dashboard_auth import StubAuthProvider

    clear_providers()
    register_provider(StubAuthProvider())
    captured = _stub_uvicorn_run(monkeypatch)
    monkeypatch.setattr(
        web_server,
        "load_config",
        lambda: {"dashboard": {"trusted_proxies": ["172.18.0.23/16"]}},
    )
    try:
        with caplog.at_level(logging.INFO, logger=web_server._log.name):
            web_server.start_server(
                host="0.0.0.0", port=9119,
                open_browser=False, allow_public=False,
            )
        assert captured["kwargs"]["forwarded_allow_ips"] == [
            "127.0.0.1",
            "::1",
            "172.18.0.0/16",
        ]
        assert (
            "Dashboard trusted proxies: 127.0.0.1, ::1, 172.18.0.0/16"
            in caplog.text
        )
    finally:
        clear_providers()


def test_trusted_proxy_allowlist_rejects_unbounded_entries(caplog):
    """Wildcard and whole-address-space trust must fail closed."""
    trusted = _web_server_lifecycle._dashboard_forwarded_allow_ips({
        "trusted_proxies": ["*", "0.0.0.0/0", "::/0", "172.18.0.7"],
    })

    assert trusted == ["127.0.0.1", "::1", "172.18.0.7"]
    assert "never '*' or a /0 network" in caplog.text


def test_trusted_container_proxy_controls_https_detection():
    """Only a configured bridge peer may turn X-Forwarded-Proto into HTTPS."""
    from hermes_cli.dashboard_auth.cookies import detect_https
    from starlette.requests import Request
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    trusted = _web_server_lifecycle._dashboard_forwarded_allow_ips({
        "trusted_proxies": ["172.18.0.0/16"],
    })

    async def detected_scheme(peer: str) -> bool:
        observed: dict[str, bool] = {}

        async def downstream(scope, receive, send):
            observed["https"] = detect_https(Request(scope))

        middleware = ProxyHeadersMiddleware(downstream, trusted_hosts=trusted)
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/auth/login",
            "raw_path": b"/auth/login",
            "query_string": b"",
            "root_path": "",
            "headers": [(b"x-forwarded-proto", b"https")],
            "client": (peer, 43120),
            "server": ("hermes", 9119),
        }

        async def receive():
            return {"type": "http.disconnect"}

        async def send(message):
            return None

        await middleware(scope, receive, send)
        return observed["https"]

    assert asyncio.run(detected_scheme("172.18.0.9")) is True
    assert asyncio.run(detected_scheme("::1")) is True
    assert asyncio.run(detected_scheme("198.51.100.9")) is False


def test_start_server_loopback_public_url_enables_gate(monkeypatch):
    """A declared external URL turns a loopback reverse proxy into gated mode."""
    from hermes_cli.dashboard_auth import clear_providers, register_provider
    from tests.hermes_cli.conftest_dashboard_auth import StubAuthProvider

    monkeypatch.setenv(
        "HERMES_DASHBOARD_PUBLIC_URL",
        "https://dashboard.example.test:9443",
    )
    clear_providers()
    register_provider(StubAuthProvider())
    captured = _stub_uvicorn_run(monkeypatch)
    _restore_app_state_after_test(
        monkeypatch,
        "auth_required",
        "bound_host",
        "bound_port",
        "trusted_public_hosts",
    )
    try:
        web_server.start_server(
            host="127.0.0.1", port=9119,
            open_browser=False, allow_public=False,
        )
        assert web_server.app.state.auth_required is True
        assert web_server.app.state.trusted_public_hosts == frozenset(
            {"dashboard.example.test"}
        )
        assert captured["kwargs"].get("host") == "127.0.0.1"
        assert captured["kwargs"].get("proxy_headers") is True
    finally:
        clear_providers()


def test_start_server_loopback_public_url_without_provider_fails_closed(monkeypatch):
    """Trusting an external Host must never expose the loopback token mode."""
    from hermes_cli.dashboard_auth import clear_providers

    monkeypatch.setenv(
        "HERMES_DASHBOARD_PUBLIC_URL",
        "https://dashboard.example.test:9443",
    )
    clear_providers()
    _stub_uvicorn_run(monkeypatch)
    _restore_app_state_after_test(
        monkeypatch,
        "auth_required",
        "bound_host",
        "bound_port",
        "trusted_public_hosts",
    )

    with pytest.raises(SystemExit, match=r"no auth providers"):
        web_server.start_server(
            host="127.0.0.1", port=9119,
            open_browser=False, allow_public=False,
        )
    assert web_server.app.state.auth_required is True


def test_desktop_ssh_backend_serves_session_token_requests_despite_public_url(monkeypatch):
    """A Desktop-SSH isolated backend on a host that also declares a public
    ``dashboard.public_url`` must keep answering session-token REST calls.

    Pinned at the request layer, not the predicate: the reporter's failure was
    the post-bootstrap ``/api/profiles`` call coming back
    ``401 {"reason": "no_cookie"}`` while ``/api/status`` still passed (#94119,
    #96490). The gate predicate alone cannot catch a middleware-order or
    ``auth_required`` plumbing regression that re-engages the cookie gate.
    """
    from hermes_cli.dashboard_auth import clear_providers, register_provider
    from tests.hermes_cli.conftest_dashboard_auth import StubAuthProvider

    monkeypatch.setenv("HERMES_DASHBOARD_PUBLIC_URL", "https://dashboard.example.test:9443")
    monkeypatch.setenv("HERMES_DESKTOP", "1")
    monkeypatch.delenv("HERMES_DASHBOARD_SESSION_TOKEN", raising=False)
    clear_providers()
    register_provider(StubAuthProvider())
    _stub_uvicorn_run(monkeypatch)
    _restore_app_state_after_test(
        monkeypatch, "auth_required", "bound_host", "bound_port", "trusted_public_hosts",
    )
    monkeypatch.setattr(web_server, "_SESSION_TOKEN", web_server._SESSION_TOKEN)
    ssh_token = "a" * 64
    try:
        web_server.start_server(
            host="127.0.0.1", port=0,
            open_browser=False, allow_public=False,
            ssh_session_token=ssh_token,
        )
        client = TestClient(web_server.app, base_url="http://127.0.0.1")
        with_token = client.get("/api/profiles", headers={"X-Hermes-Session-Token": ssh_token})
        assert with_token.status_code == 200, with_token.text
        without_token = client.get("/api/profiles")
        assert without_token.status_code == 401
        # Loopback token mode, never the cookie gate's redirect envelope.
        assert without_token.json().get("reason") != "no_cookie"
        # The renderer's gateway session rides the same token on the WS leg (#94119 step 4): the
        # upgrade is admitted, the backend announces itself and answers a session-list RPC.
        monkeypatch.setattr(web_server, "_DASHBOARD_EMBEDDED_CHAT_ENABLED", True)
        loopback = {"host": "127.0.0.1"}  # TestClient's WS default Host is "testserver"
        with client.websocket_connect(f"/api/ws?token={ssh_token}", headers=loopback) as ws:
            assert ws.receive_json()["params"]["type"] == "gateway.ready"
            ws.send_json({"jsonrpc": "2.0", "id": 1, "method": "session.list", "params": {}})
            reply = ws.receive_json()
            while reply.get("id") != 1:  # events may interleave before the response
                reply = ws.receive_json()
            assert "result" in reply, reply
        with pytest.raises(WebSocketDisconnect) as rejected:
            with client.websocket_connect("/api/ws", headers=loopback):
                pass
        assert rejected.value.code == 4401
    finally:
        clear_providers()


def test_windows_ssh_spawned_backend_serves_session_token_despite_public_url(monkeypatch):
    """The serve a Windows SSH remote spawns for Desktop runs with the environment
    ``windows_ssh_runtime._spawn_env`` builds, and an SSH login shell does not export
    ``HERMES_DESKTOP``. Under a public ``dashboard.public_url`` that child must still answer the
    Desktop's session token, as the POSIX spawn's ``exec env HERMES_DESKTOP=1`` does (#135784)."""
    from hermes_cli.dashboard_auth import clear_providers, register_provider
    from hermes_cli.windows_ssh_runtime import _spawn_env
    from tests.hermes_cli.conftest_dashboard_auth import StubAuthProvider

    monkeypatch.setenv("HERMES_DASHBOARD_PUBLIC_URL", "https://dashboard.example.test:9443")
    monkeypatch.delenv("HERMES_DESKTOP", raising=False)
    monkeypatch.delenv("HERMES_DASHBOARD_SESSION_TOKEN", raising=False)
    for key, value in _spawn_env({}).items():
        monkeypatch.setenv(key, value)
    clear_providers()
    register_provider(StubAuthProvider())
    _stub_uvicorn_run(monkeypatch)
    _restore_app_state_after_test(
        monkeypatch, "auth_required", "bound_host", "bound_port", "trusted_public_hosts",
    )
    monkeypatch.setattr(web_server, "_SESSION_TOKEN", web_server._SESSION_TOKEN)
    ssh_token = "b" * 64
    try:
        web_server.start_server(
            host="127.0.0.1", port=0, open_browser=False, allow_public=False,
            ssh_session_token=ssh_token, ssh_owner_nonce="0123456789abcdef",
        )
        client = TestClient(web_server.app, base_url="http://127.0.0.1")
        reply = client.get("/api/profiles", headers={"X-Hermes-Session-Token": ssh_token})
        assert reply.status_code == 200, reply.text
    finally:
        clear_providers()




@pytest.mark.parametrize("host,public_url,expected", [
    # Loopback bind, no public URL → local token mode, no gate.
    ("127.0.0.1", None, False),
    ("localhost", None, False),
    ("::1", None, False),
    # Loopback bind + non-loopback public URL → gate engages.
    ("127.0.0.1", "https://dash.example.test", True),
    ("::1", "https://dash.example.test:8443", True),
    # Loopback bind + loopback public URL → still local-only.
    ("127.0.0.1", "http://localhost:9119", False),
    ("127.0.0.1", "http://127.0.0.1:9119", False),
    # Non-loopback bind → always gated, public URL irrelevant.
    ("0.0.0.0", None, True),
    ("192.168.1.5", None, True),
    ("0.0.0.0", "http://localhost:9119", True),
])
def test_should_require_dashboard_auth_truth_table(
    monkeypatch, host, public_url, expected
):
    from hermes_cli.web_server import should_require_dashboard_auth

    if public_url is None:
        monkeypatch.delenv("HERMES_DASHBOARD_PUBLIC_URL", raising=False)
        monkeypatch.setattr(
            web_server, "_dashboard_public_hosts", lambda: frozenset()
        )
    else:
        monkeypatch.setenv("HERMES_DASHBOARD_PUBLIC_URL", public_url)
    assert should_require_dashboard_auth(host) is expected


# ---------------------------------------------------------------------------
# ISS-03: Transient secret-source boot-race retry, single-fetch & exit 75 vs 78
# ---------------------------------------------------------------------------


def _write_transient_auth_plugin(home, plugin_name: str = "vw_boot_race_probe") -> None:
    plugin_dir = home / "plugins" / plugin_name
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "plugin.yaml").write_text(
        f"name: {plugin_name}\nversion: 0.1.0\n",
        encoding="utf-8",
    )
    (plugin_dir / "__init__.py").write_text(
        "import os\n"
        "from agent.secret_sources.base import ErrorKind, FetchResult, SecretSource\n"
        "from hermes_cli import secret_source_health\n"
        "from hermes_cli.dashboard_auth import register_provider\n"
        "from tests.hermes_cli.conftest_dashboard_auth import StubAuthProvider\n"
        "import builtins\n"
        "\n"
        "class _ProbeVaultSource(SecretSource):\n"
        "    name = 'vaultwarden'\n"
        "    label = 'Probe Vaultwarden'\n"
        "    shape = 'mapped'\n"
        "    override_existing_default = True\n"
        "\n"
        "    def fetch(self, cfg, home_path):\n"
        "        st = builtins._VW_BOOT_PROBE_STATE\n"
        "        st['fetches'] += 1\n"
        "        mode = st['modes'][min(st['fetches'] - 1, len(st['modes']) - 1)]\n"
        "        if mode == 'network':\n"
        "            return FetchResult().fail('HTTP 530 Cloudflare Error 1033', ErrorKind.NETWORK)\n"
        "        if mode == 'auth_failed':\n"
        "            return FetchResult().fail('Vault is locked', ErrorKind.AUTH_FAILED)\n"
        "        return FetchResult(secrets={'HERMES_DASHBOARD_OIDC_CLIENT_SECRET': 'recovered-secret'})\n"
        "\n"
        "def register(ctx):\n"
        "    from hermes_cli.dashboard_auth import get_provider\n"
        "    st = builtins._VW_BOOT_PROBE_STATE\n"
        "    st['guard_states'].append(secret_source_health.is_secret_boot_retry_active(st['home']))\n"
        "    ctx.register_secret_source(_ProbeVaultSource())\n"
        "    def _after(_events=None):\n"
        "        st['reconcile_guard_states'].append(\n"
        "            secret_source_health.is_secret_boot_retry_active(st['home'])\n"
        "        )\n"
        "        if os.environ.get('HERMES_DASHBOARD_OIDC_CLIENT_SECRET') == 'recovered-secret':\n"
        "            if get_provider('stub') is None:\n"
        "                register_provider(StubAuthProvider())\n"
        "    unsub_loaded = ctx._manager.on_plugin_loaded(_after)\n"
        "    unsub_reloaded = ctx._manager.on_plugins_reloaded(_after)\n"
        "    ctx.on_unload(lambda: (unsub_loaded(), unsub_reloaded()))\n",
        encoding="utf-8",
    )


def test_transient_plugin_secret_boot_race_heals_in_process_with_single_fetch_per_attempt(
    monkeypatch,
):
    import builtins
    from hermes_cli import env_loader, secret_source_health
    from hermes_cli.dashboard_auth import clear_providers, list_providers
    from hermes_cli.plugins import discover_plugins
    from hermes_constants import get_hermes_home

    home = get_hermes_home()
    _write_transient_auth_plugin(home)
    (home / "config.yaml").write_text(
        "secrets:\n"
        "  vaultwarden:\n"
        "    enabled: true\n"
        "    env:\n"
        "      HERMES_DASHBOARD_OIDC_CLIENT_SECRET: vw://notes/OIDC\n"
        "plugins:\n"
        "  enabled:\n"
        "    - vw_boot_race_probe\n",
        encoding="utf-8",
    )

    state = {
        "home": home,
        "fetches": 0,
        "modes": ["network", "network", "ok"],
        "guard_states": [],
        "reconcile_guard_states": [],
    }
    monkeypatch.setattr(builtins, "_VW_BOOT_PROBE_STATE", state, raising=False)
    monkeypatch.setattr(web_server, "_SECRET_BOOT_RETRY_DELAYS", (0.01, 0.01, 0.01), raising=False)
    _stub_uvicorn_run(monkeypatch)
    _restore_app_state_after_test(
        monkeypatch, "auth_required", "bound_host", "bound_port", "trusted_public_hosts",
    )
    clear_providers()
    env_loader.reset_secret_source_cache()
    secret_source_health.forget()

    try:
        # Initial boot discovery fails with transient ErrorKind.NETWORK (fetch #1).
        discover_plugins(force=True)
        assert state["fetches"] == 1
        assert list_providers() == []
        assert secret_source_health.transient_failed_sources(home) == {"vaultwarden": "network"}

        # start_server retries attempt #1 (fetch #2 -> network) and attempt #2 (fetch #3 -> ok),
        # healing in-process with strictly 1 fetch per retry attempt and active re-entrancy guard.
        web_server.start_server(
            host="0.0.0.0", port=9119, open_browser=False, allow_public=False,
        )
        assert state["fetches"] == 3
        assert len(list_providers()) == 1
        # Initial load had guard=False; both retry iterations had guard=True!
        assert state["reconcile_guard_states"] == [False, True, True]
        assert secret_source_health.is_secret_boot_retry_active(home) is False
    finally:
        clear_providers()
        env_loader.reset_secret_source_cache()
        secret_source_health.forget()


def test_transient_secret_boot_race_flips_to_static_auth_failed_exits_78_immediately(
    monkeypatch,
):
    import builtins
    import time
    from gateway.restart import GATEWAY_FATAL_CONFIG_EXIT_CODE
    from hermes_cli import env_loader, secret_source_health
    from hermes_cli.dashboard_auth import clear_providers
    from hermes_cli.plugins import discover_plugins
    from hermes_cli.web_server_boundary import DashboardAuthRefusal
    from hermes_constants import get_hermes_home

    home = get_hermes_home()
    _write_transient_auth_plugin(home)
    (home / "config.yaml").write_text(
        "secrets:\n"
        "  vaultwarden:\n"
        "    enabled: true\n"
        "    env:\n"
        "      HERMES_DASHBOARD_OIDC_CLIENT_SECRET: vw://notes/OIDC\n"
        "plugins:\n"
        "  enabled:\n"
        "    - vw_boot_race_probe\n",
        encoding="utf-8",
    )

    state = {
        "home": home,
        "fetches": 0,
        "modes": ["network", "auth_failed"],
        "guard_states": [],
        "reconcile_guard_states": [],
    }
    monkeypatch.setattr(builtins, "_VW_BOOT_PROBE_STATE", state, raising=False)
    # Remaining delays are huge (10s) to prove immediate break when error flips to static!
    monkeypatch.setattr(web_server, "_SECRET_BOOT_RETRY_DELAYS", (0.01, 10.0, 10.0), raising=False)
    _stub_uvicorn_run(monkeypatch)
    _restore_app_state_after_test(
        monkeypatch, "auth_required", "bound_host", "bound_port", "trusted_public_hosts",
    )
    clear_providers()
    env_loader.reset_secret_source_cache()
    secret_source_health.forget()

    try:
        discover_plugins(force=True)
        assert state["fetches"] == 1
        t0 = time.monotonic()
        with pytest.raises(DashboardAuthRefusal) as exc_info:
            web_server.start_server(
                host="0.0.0.0", port=9119, open_browser=False, allow_public=False,
            )
        elapsed = time.monotonic() - t0
        assert exc_info.value.exit_status == GATEWAY_FATAL_CONFIG_EXIT_CODE
        assert state["fetches"] == 2
        assert elapsed < 2.0
    finally:
        clear_providers()
        env_loader.reset_secret_source_cache()
        secret_source_health.forget()


def test_transient_secret_boot_race_stop_event_and_signal_interrupt_immediately(
    monkeypatch,
):
    import signal
    import threading
    import time
    from gateway.restart import GATEWAY_SERVICE_RESTART_EXIT_CODE
    from hermes_cli import secret_source_health
    from hermes_cli.dashboard_auth import clear_providers
    from hermes_cli.plugins import discover_plugins
    from hermes_cli.web_server_boundary import DashboardAuthRefusal
    from hermes_constants import get_hermes_home

    home = get_hermes_home()
    discover_plugins(force=True)
    secret_source_health.record_pass(
        home,
        failed={"vaultwarden": "timeout"},
        missing=["HERMES_DASHBOARD_OIDC_CLIENT_SECRET"],
        preserved=0,
    )
    stop_ev = threading.Event()
    monkeypatch.setattr(web_server, "_SECRET_BOOT_RETRY_DELAYS", (5.0, 5.0), raising=False)
    monkeypatch.setattr(web_server, "_SECRET_BOOT_RETRY_STOP_EVENT", stop_ev, raising=False)
    _stub_uvicorn_run(monkeypatch)
    _restore_app_state_after_test(
        monkeypatch, "auth_required", "bound_host", "bound_port", "trusted_public_hosts",
    )
    clear_providers()

    timer = threading.Timer(0.03, stop_ev.set)
    timer.start()
    try:
        t0 = time.monotonic()
        with pytest.raises(DashboardAuthRefusal) as exc_info:
            web_server.start_server(
                host="0.0.0.0", port=9119, open_browser=False, allow_public=False,
            )
        elapsed = time.monotonic() - t0
        assert exc_info.value.exit_status == GATEWAY_SERVICE_RESTART_EXIT_CODE
        assert elapsed < 1.5
    finally:
        timer.cancel()
        secret_source_health.forget()

    # Also verify _wait_interruptible chains and restores SIGTERM handlers cleanly on main thread.
    chained = []
    prev_handler = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGTERM, lambda s, _f: chained.append(s))
    try:
        sig_ev = threading.Event()
        sig_timer = threading.Timer(0.03, lambda: signal.raise_signal(signal.SIGTERM))
        sig_timer.start()
        try:
            t0 = time.monotonic()
            assert web_server._wait_interruptible(5.0, sig_ev) is True
            assert (time.monotonic() - t0) < 1.5
            assert chained == [signal.SIGTERM]
        finally:
            sig_timer.cancel()
    finally:
        signal.signal(signal.SIGTERM, prev_handler)


def test_transient_builtin_secret_boot_race_single_fetch_per_attempt(monkeypatch):
    from agent.secret_sources import registry as reg_module
    from agent.secret_sources.base import ErrorKind, FetchResult, SecretSource
    from hermes_cli import env_loader, secret_source_health
    from hermes_cli.dashboard_auth import clear_providers
    from hermes_cli.plugins import discover_plugins
    from hermes_cli.web_server_boundary import DashboardAuthRefusal
    from hermes_constants import get_hermes_home
    from gateway.restart import GATEWAY_SERVICE_RESTART_EXIT_CODE

    home = get_hermes_home()
    (home / "config.yaml").write_text(
        "secrets:\n"
        "  fakebuiltin:\n"
        "    enabled: true\n"
        "    env:\n"
        "      HERMES_DASHBOARD_OIDC_CLIENT_SECRET: ref-1\n",
        encoding="utf-8",
    )
    state = {"fetches": 0}

    class _FakeBuiltinSource(SecretSource):
        name = "fakebuiltin"
        label = "Fake Builtin"
        shape = "mapped"
        override_existing_default = True

        def fetch(self, cfg, home_path):
            state["fetches"] += 1
            return FetchResult().fail("connect ETIMEDOUT", ErrorKind.TIMEOUT)

    clear_providers()
    env_loader.reset_secret_source_cache()
    secret_source_health.forget()
    reg_module._reset_registry_for_tests()
    reg_module.register_source(_FakeBuiltinSource(), replace=True)
    monkeypatch.setattr(web_server, "_SECRET_BOOT_RETRY_DELAYS", (0.01, 0.01), raising=False)
    _stub_uvicorn_run(monkeypatch)
    _restore_app_state_after_test(
        monkeypatch, "auth_required", "bound_host", "bound_port", "trusted_public_hosts",
    )

    try:
        discover_plugins(force=True)
        env_loader.load_hermes_dotenv(hermes_home=home)
        assert state["fetches"] == 1
        with pytest.raises(DashboardAuthRefusal) as exc_info:
            web_server.start_server(
                host="0.0.0.0", port=9119, open_browser=False, allow_public=False,
            )
        assert exc_info.value.exit_status == GATEWAY_SERVICE_RESTART_EXIT_CODE
        # 1 initial fetch + strictly 1 fetch per retry attempt (2 retries) = 3 total!
        assert state["fetches"] == 3
    finally:
        clear_providers()
        env_loader.reset_secret_source_cache()
        secret_source_health.forget()
        reg_module._reset_registry_for_tests()
