"""A gateway whose private dashboard listener the auth gate refuses prints why and exits EX_CONFIG (78),
or 1 when a restart may register a provider (#142281).

The gate raises ``DashboardAuthRefusal``, a ``SystemExit`` carrying the message, which the Webapp listener
reports when it falls back (``test_webapp_specific_address_sign_in``).
"""
import types

import pytest

import gateway.run as gateway_run
import hermes_cli.gateway as gateway_cli
from gateway import run_bootstrap


@pytest.fixture
def gated_without_provider(monkeypatch):
    """The reporter's config: an external ``dashboard.public_url`` engages the gate on the loopback
    listener, and no provider is registered."""
    from hermes_cli import dashboard_auth
    from hermes_constants import get_hermes_home

    monkeypatch.delenv("HERMES_DESKTOP", raising=False)
    monkeypatch.delenv("HERMES_DASHBOARD_PUBLIC_URL", raising=False)
    (get_hermes_home() / "config.yaml").write_text(
        "dashboard:\n  public_url: https://dashboard.example.invalid\n", encoding="utf-8")
    monkeypatch.setattr(dashboard_auth, "list_providers", list)


class _ProcessExit(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def _stub_run_gateway_shell(monkeypatch):
    """Neutralise what ``run_gateway`` does around ``start_gateway`` (host guards, unit refresh)."""
    for name in ("_guard_official_docker_root_gateway", "_attach_to_host_gateway_or_guard",
                 "_guard_supervised_gateway_conflict", "_guard_existing_gateway_process_conflict",
                 "_apply_startup_watchdog_config", "_respawn_storm_backoff"):
        monkeypatch.setattr(gateway_cli, name, lambda *a, **k: None)
    monkeypatch.setattr(gateway_cli, "supports_systemd_services", lambda *a, **k: False)
    monkeypatch.setattr(gateway_cli, "_stdin_is_tty", lambda: False)
    monkeypatch.setattr(gateway_cli, "_windows_console_window_attached", lambda: False)
    monkeypatch.setattr(gateway_cli, "_windows_gateway_breakaway_state", lambda: None)
    monkeypatch.setattr(gateway_cli, "_windows_gateway_should_absorb_console_controls", lambda: False)
    monkeypatch.setattr(gateway_cli, "_gateway_detached_env", lambda: False)
    monkeypatch.setattr(gateway_cli, "is_linux", lambda: False)
    monkeypatch.setattr(gateway_cli, "_make_exit_diag", lambda: (lambda *a, **k: None))
    monkeypatch.setattr(gateway_run, "_exit_after_graceful_shutdown",
                        lambda code: (_ for _ in ()).throw(_ProcessExit(code)))


def _write_plugin(home, name, source):
    plugin = home / "plugins" / name
    plugin.mkdir(parents=True)
    (plugin / "plugin.yaml").write_text(f"name: {name}\nversion: 0.1.0\n", encoding="utf-8")
    (plugin / "__init__.py").write_text(source, encoding="utf-8")


def _run_gateway_through_the_listener(monkeypatch, capsys):
    _stub_run_gateway_shell(monkeypatch)

    async def start_gateway(**_kwargs):
        # The real listener start: binds the private loopback listener, whose dashboard mount the gate refuses.
        runner = types.SimpleNamespace(session_authority=None, session_control_server=None,
                                       session_runtime_descriptor={})
        await run_bootstrap._start_gateway_listener_and_runner(runner, [False], idle_exit=True)
        return True

    monkeypatch.setattr(gateway_run, "start_gateway", start_gateway)
    with pytest.raises(_ProcessExit) as exited:
        gateway_cli.run_gateway()
    return exited.value.code, capsys.readouterr().err


def test_run_gateway_exits_78_and_prints_why_when_the_dashboard_gate_refuses(
        monkeypatch, capsys, gated_without_provider):
    from hermes_cli.plugins import discover_plugins
    from hermes_constants import get_hermes_home

    # Installed but not enabled: recorded with an error, yet never loaded, so not a failed load.
    _write_plugin(get_hermes_home(), "not_enabled", "def register(ctx):\n    pass\n")
    discover_plugins(force=True)
    code, err = _run_gateway_through_the_listener(monkeypatch, capsys)

    assert code == 78, "a permanent config refusal must exit EX_CONFIG, not 1"
    assert "no auth providers are registered" in err
    assert "dashboard.public_url" in err


def test_a_failed_plugin_load_keeps_the_restartable_exit(monkeypatch, capsys, gated_without_provider):
    from hermes_cli.plugins import discover_plugins
    from hermes_constants import get_hermes_home

    home = get_hermes_home()
    _write_plugin(home, "broken_signin", "def register(ctx):\n    raise RuntimeError()\n")
    _write_plugin(home, "leaky_signin", "def register(ctx):\n    raise RuntimeError("
                  "'https://user:' + 'hun' + 'ter2' + '@idp.example.invalid/jwks?token=' + 'Q' * 24)\n")
    with (home / "config.yaml").open("a", encoding="utf-8") as config:
        config.write("plugins:\n  enabled: [broken_signin, leaky_signin]\n")
    discover_plugins(force=True)

    code, err = _run_gateway_through_the_listener(monkeypatch, capsys)

    assert code == 1, "a provider plugin that failed to load may load on the next start"
    assert "broken_signin failed to load" in err
    assert "leaky_signin failed to load" in err
    assert "hun" + "ter2" not in err and "Q" * 24 not in err


def test_plugin_loading_that_never_finished_keeps_the_restartable_exit(
        monkeypatch, capsys, gated_without_provider):
    code, err = _run_gateway_through_the_listener(monkeypatch, capsys)

    assert code == 1
    assert "plugin loading has not finished" in err


def test_dashboard_auth_refusal_explicit_exit_code_overrides_default():
    from gateway.restart import GATEWAY_FATAL_CONFIG_EXIT_CODE, GATEWAY_SERVICE_RESTART_EXIT_CODE
    from hermes_cli.web_server_boundary import DashboardAuthRefusal

    assert DashboardAuthRefusal("static").exit_status == GATEWAY_FATAL_CONFIG_EXIT_CODE
    assert DashboardAuthRefusal("gap", retryable=True).exit_status == 1
    assert (
        DashboardAuthRefusal("transient", retryable=True, exit_code=GATEWAY_SERVICE_RESTART_EXIT_CODE).exit_status
        == GATEWAY_SERVICE_RESTART_EXIT_CODE
    )


def test_webapp_listener_propagates_exit_75_without_private_fallback_or_token_rotation(
        tmp_path, monkeypatch):
    import asyncio
    from gateway import run_api, run_runtime, run_runtime_listener, webapp_listener
    from gateway.restart import GATEWAY_FATAL_CONFIG_EXIT_CODE, GATEWAY_SERVICE_RESTART_EXIT_CODE
    from hermes_cli.web_server_boundary import DashboardAuthRefusal
    from hermes_constants import get_hermes_home

    home = get_hermes_home()
    dist = tmp_path / "webapp-dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html></html>", encoding="utf-8")
    mount = webapp_listener.WebappMount(dist=dist, home=home, public_url="https://webapp.example.invalid")

    monkeypatch.setattr(webapp_listener, "register_control_verbs", lambda *a, **k: None)
    monkeypatch.setattr(webapp_listener, "listener_plan", lambda _h: ("127.0.0.1", 9120, mount, None))
    monkeypatch.setattr(run_runtime, "_authorities", lambda _r: ())

    rotated_calls = []
    private_calls = []

    def _track_browser_token(_h, *, rotate=False):
        if rotate:
            rotated_calls.append(True)
        return "A" * 43

    async def _fake_private_listener(_run_api, _runner):
        private_calls.append(True)
        return types.SimpleNamespace(api_origin="http://127.0.0.1:59999")

    monkeypatch.setattr(webapp_listener, "browser_session_token", _track_browser_token)
    monkeypatch.setattr(run_runtime_listener, "_start_private_listener", _fake_private_listener)

    # 1. Exhausted transient secret boot race (exit_status == 75) MUST re-raise without fallback/rotation.
    async def _raise_75(*_a, **_kw):
        raise DashboardAuthRefusal(
            "transient vaultwarden boot race",
            retryable=True,
            exit_code=GATEWAY_SERVICE_RESTART_EXIT_CODE,
        )

    monkeypatch.setattr(run_api, "start_gateway_api", _raise_75)
    runner_75 = types.SimpleNamespace(session_runtime_descriptor={}, _shutdown_event=None)
    with pytest.raises(DashboardAuthRefusal) as exc_75:
        asyncio.run(run_runtime_listener.start_gateway_runtime_api(runner_75, address_wait=0.0))
    assert exc_75.value.exit_status == GATEWAY_SERVICE_RESTART_EXIT_CODE
    assert rotated_calls == []
    assert private_calls == []

    # 2. Non-75 static auth-gate refusal (exit_status == 78) on Webapp preserves private-listener fallback.
    async def _raise_78(*_a, **_kw):
        raise DashboardAuthRefusal("static config refusal", retryable=False)

    monkeypatch.setattr(run_api, "start_gateway_api", _raise_78)
    runner_78 = types.SimpleNamespace(session_runtime_descriptor={}, _shutdown_event=None)
    asyncio.run(run_runtime_listener.start_gateway_runtime_api(runner_78, address_wait=0.0))
    assert exc_75.value.exit_status != GATEWAY_FATAL_CONFIG_EXIT_CODE
    assert runner_78.webapp_status["state"] == "unavailable"
    assert rotated_calls == [True]
    assert private_calls == [True]


def test_run_gateway_exits_75_across_webapp_when_transient_secret_boot_race_exhausts(
        tmp_path, monkeypatch, capsys):
    from gateway import webapp_listener
    from hermes_cli import secret_source_health, web_server
    from hermes_cli.dashboard_auth import clear_providers
    from hermes_cli.plugins import discover_plugins
    from hermes_constants import get_hermes_home

    home = get_hermes_home()
    dist = tmp_path / "webapp-dist"
    dist.mkdir()
    (dist / "index.html").write_text("<!doctype html><html><body>WEBAPP</body></html>", encoding="utf-8")
    mount = webapp_listener.WebappMount(dist=dist, home=home, public_url="https://webapp.example.invalid")

    (home / "config.yaml").write_text(
        "dashboard:\n  public_url: https://dashboard.example.invalid\n",
        encoding="utf-8",
    )
    clear_providers()
    discover_plugins(force=True)
    secret_source_health.record_pass(
        home,
        failed={"vaultwarden": "network"},
        missing=["HERMES_DASHBOARD_OIDC_CLIENT_SECRET"],
        preserved=0,
    )

    discover_calls = []

    def _fake_discover(*, force=False):
        discover_calls.append(force)
        secret_source_health.record_pass(
            home,
            failed={"vaultwarden": "network"},
            missing=["HERMES_DASHBOARD_OIDC_CLIENT_SECRET"],
            preserved=0,
        )

    monkeypatch.setattr("hermes_cli.plugins.discover_plugins", _fake_discover)
    monkeypatch.setattr(webapp_listener, "listener_plan", lambda _h: ("127.0.0.1", 0, mount, None))
    monkeypatch.setattr(web_server, "_SECRET_BOOT_RETRY_DELAYS", (0.01, 0.01), raising=False)

    try:
        code, err = _run_gateway_through_the_listener(monkeypatch, capsys)
        assert code == 75, f"exhausted transient boot race must exit 75 (EX_TEMPFAIL), got {code}"
        assert len(discover_calls) == 2, "must not run a second 122s retry pass on private-listener fallback"
        assert "vaultwarden" in err
    finally:
        secret_source_health.forget()


def test_run_gateway_exits_78_immediately_on_static_secret_source_failure(
        monkeypatch, capsys, gated_without_provider):
    import time
    from hermes_cli import secret_source_health, web_server
    from hermes_cli.plugins import discover_plugins
    from hermes_constants import get_hermes_home

    home = get_hermes_home()
    discover_plugins(force=True)
    secret_source_health.record_pass(
        home,
        failed={"vaultwarden": "auth_failed"},
        missing=["HERMES_DASHBOARD_OIDC_CLIENT_SECRET"],
        preserved=0,
    )
    monkeypatch.setattr(web_server, "_SECRET_BOOT_RETRY_DELAYS", (5.0, 5.0), raising=False)

    try:
        t0 = time.monotonic()
        code, err = _run_gateway_through_the_listener(monkeypatch, capsys)
        elapsed = time.monotonic() - t0
        assert code == 78
        assert elapsed < 2.5
        assert "no auth providers are registered" in err
    finally:
        secret_source_health.forget()
