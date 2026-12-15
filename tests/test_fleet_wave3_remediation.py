"""Regression tests for Wave 3 fleet audit remediations:
- F-P1-10: agent/runtime_cwd.py non-local TERMINAL_ENV host is_dir warning suppression
- F-P2-06: gateway/status.py startup stale/dead writer_pid platform GC
- F-P2-03: gateway/platforms/api_server.py post-freeze late plugin route dispatch
- F-P3-05: speech/voice/live.py unconfigured readiness probe log downgrade to DEBUG
- F-P2-07: hermes_cli/dashboard_auth/routes.py ws-ticket 401 Retry-After & no_cookie audit rate-limit
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from agent import runtime_cwd
from agent.runtime_cwd import (
    resolve_agent_cwd,
    resolve_context_cwd,
    set_session_cwd,
)


class TestRuntimeCwdNonLocalBackend:
    """F-P1-10: non-local TERMINAL_ENV must not probe host filesystem or spam warnings."""

    @pytest.mark.parametrize(
        "backend",
        ["ssh", "docker", "singularity", "modal", "daytona", "SSH"],
    )
    def test_runtime_cwd_skips_host_isdir_warning_for_non_local_terminal_env(
        self, monkeypatch, caplog, tmp_path, backend
    ):
        remote_missing = "/home/hermes-sandbox/nonexistent-remote-workspace"
        monkeypatch.setenv("TERMINAL_ENV", backend)
        monkeypatch.setenv("TERMINAL_CWD", remote_missing)
        monkeypatch.chdir(tmp_path)

        with caplog.at_level(logging.WARNING, logger="agent.runtime_cwd"):
            assert resolve_context_cwd() is None
            assert resolve_agent_cwd() == tmp_path

        assert not [
            rec for rec in caplog.records if "does not exist" in rec.getMessage()
        ]

    def test_runtime_cwd_respects_scoped_terminal_env_over_process_env(
        self, monkeypatch, caplog, tmp_path
    ):
        from terminal_backends.terminal_scope import (
            reset_terminal_scope,
            set_terminal_scope,
        )

        monkeypatch.setenv("TERMINAL_ENV", "local")
        monkeypatch.chdir(tmp_path)
        token = set_terminal_scope(
            {
                "TERMINAL_ENV": "ssh",
                "TERMINAL_CWD": "/home/hermes-sandbox/workspace",
            }
        )
        try:
            with caplog.at_level(logging.WARNING, logger="agent.runtime_cwd"):
                assert resolve_context_cwd() is None
                assert resolve_agent_cwd() == tmp_path
            assert not [
                rec for rec in caplog.records if "does not exist" in rec.getMessage()
            ]
        finally:
            reset_terminal_scope(token)

    @pytest.mark.parametrize("backend", ["", "local", "LOCAL"])
    def test_runtime_cwd_local_backend_still_warns_on_missing_and_resolves_existing(
        self, monkeypatch, caplog, tmp_path, backend
    ):
        missing = str(tmp_path / "does-not-exist")
        if backend:
            monkeypatch.setenv("TERMINAL_ENV", backend)
        else:
            monkeypatch.delenv("TERMINAL_ENV", raising=False)
        monkeypatch.setenv("TERMINAL_CWD", missing)
        monkeypatch.chdir(tmp_path)

        with caplog.at_level(logging.WARNING, logger="agent.runtime_cwd"):
            assert resolve_context_cwd() is None
            assert resolve_agent_cwd() == tmp_path

        warnings = [
            rec.getMessage()
            for rec in caplog.records
            if "does not exist" in rec.getMessage()
        ]
        assert len(warnings) == 2

        existing = tmp_path / "real-workspace"
        existing.mkdir()
        monkeypatch.setenv("TERMINAL_CWD", str(existing))
        assert resolve_context_cwd() == existing
        assert resolve_agent_cwd() == existing

    def test_runtime_cwd_non_local_session_override_also_skips_warning(
        self, monkeypatch, caplog, tmp_path
    ):
        monkeypatch.setenv("TERMINAL_ENV", "ssh")
        monkeypatch.chdir(tmp_path)
        tok = set_session_cwd("/remote/ssh/project")
        try:
            with caplog.at_level(logging.WARNING, logger="agent.runtime_cwd"):
                assert resolve_context_cwd() is None
                assert resolve_agent_cwd() == tmp_path
            assert not [
                rec for rec in caplog.records if "does not exist" in rec.getMessage()
            ]
        finally:
            runtime_cwd.reset_session_cwd(tok)


class TestGatewayStatusStartupStalePlatformPurge:
    """F-P2-06: gateway startup purges missing/dead writer_pid ghost platforms while keeping live writers."""

    def test_gateway_status_starting_purges_missing_and_dead_writer_pid_platforms(
        self, tmp_path, monkeypatch
    ):
        import json
        import os

        from gateway import status

        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        live_peer_pid = 424242
        dead_old_pid = 6712
        current_pid = os.getpid()

        (tmp_path / "gateway_state.json").write_text(
            json.dumps(
                {
                    "pid": dead_old_pid,
                    "gateway_state": "running",
                    "platforms": {
                        # hp_15s ghost entry: missing writer_pid
                        "matrix": {
                            "state": "connected",
                            "updated_at": "2026-08-17T00:00:00+00:00",
                        },
                        # asus-vb ghost entry: dead writer_pid
                        "telegram": {
                            "state": "connected",
                            "writer_pid": dead_old_pid,
                            "updated_at": "2026-08-20T00:00:00+00:00",
                        },
                        # malformed writer_pid values
                        "discord": {"state": "connected", "writer_pid": True},
                        "slack": {"state": "connected", "writer_pid": "invalid"},
                        # profile-prefixed entry with live writer_pid must still clear when clear_profile_platforms=True
                        "reviewer:discord": {
                            "state": "connected",
                            "writer_pid": live_peer_pid,
                        },
                        # live external multi-writer entry
                        "webhook": {
                            "state": "connected",
                            "writer_pid": live_peer_pid,
                        },
                        # current process entry
                        "api_server": {
                            "state": "connected",
                            "writer_pid": current_pid,
                        },
                    },
                }
            ),
            encoding="utf-8",
        )

        monkeypatch.setattr(
            status,
            "pid_exists_stdlib",
            lambda pid: int(pid) in {current_pid, live_peer_pid},
        )

        assert status.write_runtime_status(
            gateway_state="starting",
            exit_reason=None,
            clear_profile_platforms=True,
            reload_existing=True,
            wait_timeout=2.0,
        )

        persisted = status.read_runtime_status()
        assert persisted is not None
        assert persisted["gateway_state"] == "starting"
        assert set(persisted["platforms"].keys()) == {"webhook", "api_server"}
        assert persisted["platforms"]["webhook"]["writer_pid"] == live_peer_pid
        assert persisted["platforms"]["api_server"]["writer_pid"] == current_pid


class TestApiServerLatePluginRouteDispatch:
    """F-P2-03: late plugin route registration after AppRunner.setup() freezes self._app.router."""

    def test_plugin_route_late_register_api_route_serves_post_freeze(
        self, tmp_path, monkeypatch
    ):
        import asyncio
        from unittest.mock import patch

        import aiohttp
        from aiohttp import web

        from gateway.config import PlatformConfig
        from gateway.platforms.api_server import APIServerAdapter
        from hermes_cli.plugins import PluginContext, PluginManager, PluginManifest

        monkeypatch.setenv("HERMES_HOME", str(tmp_path))
        mgr = PluginManager()

        async def scenario():
            cfg = PlatformConfig(
                enabled=True,
                extra={
                    "host": "127.0.0.1",
                    "port": 0,
                    "key": "strong-test-api-server-key-0123456789",
                },
            )
            adapter = APIServerAdapter(cfg)
            with patch("hermes_cli.plugins.get_plugin_manager", return_value=mgr):
                connected = await adapter.connect()
                assert connected is True
                try:
                    assert adapter._app is not None
                    assert adapter._app.router.frozen is True

                    # 1) Direct post-freeze adapter.register_api_route call (including path params & re-register)
                    async def quest_v1(request: web.Request) -> web.Response:
                        return web.json_response(
                            {"version": 1, "quest_id": request.match_info["quest_id"]}
                        )

                    async def quest_v2(request: web.Request) -> web.Response:
                        return web.json_response(
                            {"version": 2, "quest_id": request.match_info["quest_id"]}
                        )

                    adapter.register_api_route(
                        "GET", "/deskrpg/quests/{quest_id}", quest_v1
                    )
                    # Re-registering the same route on plugin hot-reload replaces cleanly without raising
                    adapter.register_api_route(
                        "GET", "/deskrpg/quests/{quest_id}", quest_v2
                    )

                    # 2) deskrpg-style late plugin factory calling app.router.add_route + cleanup_ctx post-freeze
                    cleanup_events: list[str] = []
                    ctx = PluginContext(
                        manifest=PluginManifest(
                            name="deskrpg_late", version="0.1", description="test"
                        ),
                        manager=mgr,
                    )

                    async def _late_cleanup(_app):
                        cleanup_events.append("started")
                        yield
                        cleanup_events.append("stopped")

                    def _wire(app, _adapter):
                        async def events_handler(_req: web.Request) -> web.Response:
                            return web.json_response({"ok": True, "source": "deskrpg"})

                        async def action_handler(_req: web.Request) -> web.Response:
                            return web.json_response({"ok": True, "action": "accepted"})

                        app.router.add_route("GET", "/deskrpg/events", events_handler)
                        app.router.add_routes([web.post("/deskrpg/action", action_handler)])
                        app.cleanup_ctx.append(_late_cleanup)

                    ctx.register_platform_handler("api_server", _wire)
                    adapter.rewire_plugin_handlers()
                    await asyncio.sleep(0)

                    # Discover actual bound ephemeral port from the TCP site socket
                    sockets = adapter._site._server.sockets  # type: ignore[union-attr]
                    port = sockets[0].getsockname()[1]
                    base_url = f"http://127.0.0.1:{port}"

                    async with aiohttp.ClientSession() as session:
                        async with session.get(
                            f"{base_url}/deskrpg/quests/dragon-42"
                        ) as resp:
                            assert resp.status == 200
                            assert await resp.json() == {
                                "version": 2,
                                "quest_id": "dragon-42",
                            }

                        async with session.delete(
                            f"{base_url}/deskrpg/quests/dragon-42"
                        ) as resp_405:
                            assert resp_405.status == 405

                        async with session.get(
                            f"{base_url}/deskrpg/events"
                        ) as resp_late:
                            assert resp_late.status == 200
                            assert await resp_late.json() == {
                                "ok": True,
                                "source": "deskrpg",
                            }

                        async with session.post(
                            f"{base_url}/deskrpg/action"
                        ) as resp_action:
                            assert resp_action.status == 200
                            assert await resp_action.json() == {
                                "ok": True,
                                "action": "accepted",
                            }

                        # Core pre-frozen route still works normally
                        async with session.get(f"{base_url}/health") as resp_health:
                            assert resp_health.status == 200
                finally:
                    await adapter.disconnect()
                assert cleanup_events == ["started", "stopped"]

        asyncio.run(scenario())


class TestVoiceLiveReadinessProbeLogLevel:
    """F-P3-05: unconfigured ChatGPT sign-in / Nous credits probes log at DEBUG, not WARNING."""

    def test_voice_live_readiness_probes_log_debug_not_warning_when_unconfigured(
        self, monkeypatch, caplog
    ):
        from hermes_cli import auth_codex
        from hermes_cli.auth_constants import AuthError
        from speech.voice import live
        from tools import managed_tool_gateway, tool_backend_helpers

        def _missing_codex(**_kw):
            raise AuthError(
                "No Codex credentials stored",
                provider="openai-codex",
                code="codex_auth_missing",
            )

        def _missing_nous(*_a, **_kw):
            raise OSError("auth store unreadable on headless VM")

        monkeypatch.setattr(
            auth_codex, "resolve_codex_runtime_credentials", _missing_codex
        )
        monkeypatch.setattr(
            managed_tool_gateway, "nous_route_readiness", _missing_nous
        )
        monkeypatch.setattr(
            tool_backend_helpers,
            "resolve_openai_audio_api_key_source",
            lambda: ("", ""),
        )

        with caplog.at_level(logging.DEBUG, logger="speech.voice.live"):
            result = live.gpt_live_status({})

        assert result["available"] is False
        warnings_or_higher = [
            rec
            for rec in caplog.records
            if rec.name == "speech.voice.live" and rec.levelno >= logging.WARNING
        ]
        assert warnings_or_higher == []
        debug_messages = [
            rec.getMessage()
            for rec in caplog.records
            if rec.name == "speech.voice.live" and rec.levelno == logging.DEBUG
        ]
        assert any("ChatGPT sign-in is unavailable" in m for m in debug_messages)
        assert any("Nous credits are unavailable" in m for m in debug_messages)


class TestWsTicketUnauthenticatedRetryAfterAndAuditRateLimit:
    """F-P2-07: unauthenticated /api/auth/ws-ticket returns 401 + Retry-After: 30 and rate-limits no_cookie audit logs."""

    def test_ws_ticket_unauthenticated_401_sets_retry_after_and_rate_limits_no_cookie_audit(
        self, tmp_path, monkeypatch
    ):
        import json

        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from hermes_cli.dashboard_auth import routes as auth_routes

        home = tmp_path / "hermes_home"
        home.mkdir()
        monkeypatch.setenv("HERMES_HOME", str(home))

        if hasattr(auth_routes, "_reset_ws_ticket_no_cookie_audit_rate_limit"):
            auth_routes._reset_ws_ticket_no_cookie_audit_rate_limit()

        clock = {"now": 10_000.0}
        monkeypatch.setattr(auth_routes.time, "monotonic", lambda: clock["now"])
        monkeypatch.setattr(
            auth_routes,
            "_client_ip",
            lambda req: req.headers.get("X-Test-IP", "2a09:bac5:d46b:2646::3d0:69"),
        )

        app = FastAPI()
        app.include_router(auth_routes.router)
        client = TestClient(app)

        # Simulate stale unauthenticated browser tab polling every 3s (5 times in 12s)
        for step in range(5):
            clock["now"] = 10_000.0 + step * 3.0
            resp = client.post(
                "/api/auth/ws-ticket",
                headers={"X-Test-IP": "2a09:bac5:d46b:2646::3d0:69"},
            )
            assert resp.status_code == 401
            assert resp.headers.get("retry-after") == "30"

        log_path = home / "logs" / "dashboard-auth.log"
        assert log_path.exists()
        events = [
            json.loads(line)
            for line in log_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        no_cookie_events = [
            e
            for e in events
            if e.get("event") == "session_verify_failure"
            and e.get("reason") == "no_cookie"
        ]
        assert len(no_cookie_events) == 1
        assert no_cookie_events[0]["ip"] == "2a09:bac5:d46b:2646::3d0:69"

        # Another IP within the same 60s window still gets its own single audit record
        resp_other = client.post(
            "/api/auth/ws-ticket",
            headers={"X-Test-IP": "10.8.0.55"},
        )
        assert resp_other.status_code == 401
        assert resp_other.headers.get("retry-after") == "30"
        events = [
            json.loads(line)
            for line in log_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert len(events) == 2

        # After 60s window expires for the first IP, one fresh audit record is emitted
        clock["now"] = 10_061.0
        resp_after_window = client.post(
            "/api/auth/ws-ticket",
            headers={"X-Test-IP": "2a09:bac5:d46b:2646::3d0:69"},
        )
        assert resp_after_window.status_code == 401
        assert resp_after_window.headers.get("retry-after") == "30"
        events = [
            json.loads(line)
            for line in log_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        first_ip_events = [
            e for e in events if e.get("ip") == "2a09:bac5:d46b:2646::3d0:69"
        ]
        assert len(first_ip_events) == 2

    def test_ws_ticket_gated_app_unauthenticated_and_authenticated_round_trip(
        self, tmp_path, monkeypatch
    ):
        import json

        from fastapi.testclient import TestClient

        from hermes_cli import web_server
        from hermes_cli.dashboard_auth import clear_providers, register_provider
        from hermes_cli.dashboard_auth import routes as auth_routes
        from hermes_cli.dashboard_auth.ws_tickets import (
            _reset_for_tests,
            consume_ticket,
        )
        from tests.hermes_cli.conftest_dashboard_auth import StubAuthProvider

        home = tmp_path / "hermes_gated_home"
        home.mkdir()
        monkeypatch.setenv("HERMES_HOME", str(home))
        _reset_for_tests()
        if hasattr(auth_routes, "_reset_ws_ticket_no_cookie_audit_rate_limit"):
            auth_routes._reset_ws_ticket_no_cookie_audit_rate_limit()

        clear_providers()
        register_provider(StubAuthProvider())
        monkeypatch.setattr(
            web_server.app.state, "bound_host", "fly-app.fly.dev", raising=False
        )
        monkeypatch.setattr(web_server.app.state, "bound_port", 443, raising=False)
        monkeypatch.setattr(web_server.app.state, "auth_required", True, raising=False)

        try:
            client = TestClient(web_server.app, base_url="https://fly-app.fly.dev")

            # Unauthenticated polls through gated_auth_middleware get Retry-After: 30 and rate-limited audit
            for _ in range(4):
                unauth = client.post("/api/auth/ws-ticket")
                assert unauth.status_code == 401
                assert unauth.headers.get("retry-after") == "30"

            log_path = home / "logs" / "dashboard-auth.log"
            events = [
                json.loads(line)
                for line in log_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            no_cookie = [
                e
                for e in events
                if e.get("event") == "session_verify_failure"
                and e.get("reason") == "no_cookie"
            ]
            assert len(no_cookie) == 1

            # Complete login -> authenticated ws-ticket minting still works cleanly
            r1 = client.get("/auth/login?provider=stub", follow_redirects=False)
            state = r1.headers["location"].split("state=")[1]
            r2 = client.get(
                f"/auth/callback?code=stub_code&state={state}",
                follow_redirects=False,
            )
            assert r2.status_code == 302

            minted = client.post(
                "/api/auth/ws-ticket",
                headers={"Origin": "https://fly-app.fly.dev"},
            )
            assert minted.status_code == 200
            assert "retry-after" not in minted.headers
            payload = minted.json()
            assert payload["ttl_seconds"] == 30
            info = consume_ticket(payload["ticket"])
            assert info["user_id"] == "stub-user-1"
        finally:
            clear_providers()
            _reset_for_tests()
